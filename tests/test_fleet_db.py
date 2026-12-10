#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""Testes TDD do banco SQLite de frota, hierarquia, herança de softwares, paginação e OCS CSV."""

from __future__ import annotations

import tempfile
import unittest
from pathlib import Path

from labsync.fleet_db import FleetDB


class TestFleetDB(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.db_path = Path(self._tmp.name) / "fleet.db"
        self.db = FleetDB(self.db_path)

    def tearDown(self) -> None:
        self.db.close()
        self._tmp.cleanup()

    def test_hierarchy_and_software_inheritance(self) -> None:
        tree = self.db.list_locations()
        self.assertTrue(any(loc["id"] == "global" and loc["kind"] == "global" for loc in tree))

        cat = self.db.create_location("Bloco A — Laboratórios", "category", parent_id="global")
        room = self.db.create_location("Lab 01", "room", parent_id=cat["id"])

        # Base global: git, vscode, chrome
        self.db.set_location_softwares("global", {"git": "include", "vscode": "include", "chrome": "include"})
        # Categoria Bloco A adiciona python
        self.db.set_location_softwares(cat["id"], {"python": "include"})
        # Sala Lab 01 adiciona autocad e remove chrome
        self.db.set_location_softwares(room["id"], {"autocad": "include", "chrome": "exclude"})

        pc = self.db.upsert_machine(
            {
                "smbios_uuid": "UUID-LAB01-01",
                "hostname": "LAB01-PC01",
                "ip_address": "192.168.10.11",
                "mac_address": "AA:BB:CC:DD:EE:01",
                "location_id": room["id"],
            }
        )
        # Exceção individual na máquina: inclui obs, exclui vscode
        self.db.set_machine_overrides(pc["id"], {"obs": "include", "vscode": "exclude"})

        resolved = self.db.resolve_effective_softwares(pc["id"])
        self.assertEqual(set(resolved["effective_ids"]), {"git", "python", "autocad", "obs"})
        self.assertEqual(resolved["sources"]["git"], "global")
        self.assertEqual(resolved["sources"]["python"], cat["id"])
        self.assertEqual(resolved["sources"]["autocad"], room["id"])
        self.assertEqual(resolved["sources"]["obs"], "machine")

    def test_server_side_filtering_pagination_and_sqli_safety(self) -> None:
        cat_a = self.db.create_location("Bloco A", "category", parent_id="global")
        cat_b = self.db.create_location("Administrativo", "category", parent_id="global")
        r1 = self.db.create_location("Lab 01", "room", parent_id=cat_a["id"])
        r2 = self.db.create_location("Lab 02", "room", parent_id=cat_a["id"])
        r3 = self.db.create_location("Secretaria", "room", parent_id=cat_b["id"])

        self.db.set_location_softwares("global", {"git": "include", "vscode": "include"})

        for i in range(1, 61):
            room_id = r1["id"] if i <= 25 else (r2["id"] if i <= 45 else r3["id"])
            status = "sleeping" if i % 3 != 0 else "offline"
            pc = self.db.upsert_machine(
                {
                    "smbios_uuid": f"UUID-{i:03d}",
                    "hostname": f"PC-{i:03d}",
                    "ip_address": f"10.0.1.{i}",
                    "location_id": room_id,
                    "status": status,
                    "hardware_model": "OptiPlex 7070" if i <= 30 else "ThinkCentre M70q",
                }
            )
            if i <= 10:
                self.db.replace_machine_inventory(
                    pc["id"],
                    [
                        {"software_id": "git", "status": "instalado"},
                        {"software_id": "vscode", "status": "instalado"},
                    ],
                    inventory_hash="hash_full",
                )
            elif i <= 25:
                self.db.replace_machine_inventory(
                    pc["id"],
                    [{"software_id": "git", "status": "instalado"}],
                    inventory_hash="hash_partial",
                )

        # Paginação server-side em Lab 01 (25 máquinas -> página 2 com 10 = 10 itens)
        p2 = self.db.query_machines(room_id=r1["id"], page=2, page_size=10)
        self.assertEqual(p2["total"], 25)
        self.assertEqual(len(p2["items"]), 10)
        self.assertEqual(p2["total_pages"], 3)

        # Filtro por categoria pai (Bloco A = Lab 01 + Lab 02 = 45 máquinas)
        by_cat = self.db.query_machines(category_id=cat_a["id"], page=1, page_size=20)
        self.assertEqual(by_cat["total"], 45)
        self.assertEqual(len(by_cat["items"]), 20)

        # Filtro de conformidade: em Lab 01, 10 têm tudo e 15 faltam softwares
        missing = self.db.query_machines(room_id=r1["id"], compliance="missing", page=1, page_size=50)
        self.assertEqual(missing["total"], 15)

        # Teste anti-SQLi no campo de busca
        sqli = self.db.query_machines(q="' OR 1=1 --", page=1, page_size=10)
        self.assertEqual(sqli["total"], 0)

    def test_boot_checkin_inventory_hash_optimization(self) -> None:
        r1 = self.db.create_location("Lab Redes", "room", parent_id="global")
        res1 = self.db.process_agent_checkin(
            {
                "smbios_uuid": "UUID-HASH-1",
                "hostname": "LABREDES-01",
                "ip_address": "10.10.2.15",
                "mac_address": "11:22:33:44:55:66",
                "location_id": r1["id"],
                "inventory_hash": "sha256_aaa",
                "installed": [{"software_id": "git", "status": "instalado", "detail": "Git 2.47"}],
            }
        )
        self.assertFalse(res1["needs_full_inventory"])

        # Novo boot com mesmo hash sem reenviar lista: não precisa reenviar inventário
        res2 = self.db.process_agent_checkin(
            {
                "smbios_uuid": "UUID-HASH-1",
                "hostname": "LABREDES-01",
                "ip_address": "10.10.2.15",
                "inventory_hash": "sha256_aaa",
            }
        )
        self.assertFalse(res2["needs_full_inventory"])

        # Novo boot com hash diferente sem lista: servidor pede inventário completo
        res3 = self.db.process_agent_checkin(
            {
                "smbios_uuid": "UUID-HASH-1",
                "hostname": "LABREDES-01",
                "ip_address": "10.10.2.15",
                "inventory_hash": "sha256_bbb",
            }
        )
        self.assertTrue(res3["needs_full_inventory"])

    def test_import_ocs_inventory_csv(self) -> None:
        csv_text = (
            "Computer;IP address;MAC;Tag;Manufacturer;Model;OS\n"
            "LAB03-PC01;192.168.30.11;AA:BB:CC:00:00:01;Lab 03;Dell Inc.;OptiPlex 7070;Windows 11 Pro\n"
            "LAB03-PC02;192.168.30.12;AA:BB:CC:00:00:02;Lab 03;Dell Inc.;OptiPlex 7070;Windows 11 Pro\n"
            "SEC-PC01;192.168.40.5;AA:BB:CC:00:00:03;Secretaria;Lenovo;ThinkCentre M70q;Windows 10 Pro\n"
        )
        summary = self.db.import_ocs_csv(csv_text)
        self.assertEqual(summary["imported"], 3)
        self.assertEqual(summary["rooms_created"], 2)

        q = self.db.query_machines(q="LAB03", page=1, page_size=10)
        self.assertEqual(q["total"], 2)
        self.assertEqual(q["items"][0]["location_name"], "Lab 03")

    def test_audit_log_records_actions(self) -> None:
        self.db.record_audit("operador", "deploy_room", "room", "lab_01", "5 maquinas", "127.0.0.1")
        logs = self.db.list_audit_logs(limit=10)
        self.assertEqual(len(logs), 1)
        self.assertEqual(logs[0]["action"], "deploy_room")

    def test_list_machines_for_scope_exceeds_page_cap_and_sanitizes_id(self) -> None:
        cat = self.db.create_location("Bloco Grande", "category", parent_id="global")
        r1 = self.db.create_location("Lab A", "room", parent_id=cat["id"])
        r2 = self.db.create_location("Lab B", "room", parent_id=cat["id"])
        for i in range(120):
            self.db.upsert_machine(
                {
                    "smbios_uuid": f"U-BIG-{i}",
                    "hostname": f"BIG-PC-{i:03d}",
                    "location_id": r1["id"] if i < 60 else r2["id"],
                }
            )
        all_in_cat = self.db.list_machines_for_scope("category", cat["id"])
        self.assertEqual(len(all_in_cat), 120)

        # ID explícito malicioso é sanitizado para slug seguro
        xss_pc = self.db.upsert_machine({"id": "pc');alert(1)//", "hostname": "PC'TEST"})
        self.assertRegex(xss_pc["id"], r"^[a-z0-9_]+$")

    def test_multilevel_floors_sorting_and_bulk_move(self) -> None:
        bloco = self.db.create_location("Bloco A", "category", parent_id="global")
        andar2 = self.db.create_location("2º Andar", "category", parent_id=bloco["id"])
        lab204 = self.db.create_location("Lab 204", "room", parent_id=andar2["id"])
        lab205 = self.db.create_location("Lab 205", "room", parent_id=andar2["id"])

        m1 = self.db.upsert_machine({"hostname": "PC-10", "ip_address": "192.168.0.10", "location_id": lab204["id"]})
        m2 = self.db.upsert_machine({"hostname": "PC-02", "ip_address": "192.168.0.2", "location_id": lab204["id"]})

        # Ordenação natural por IPv4 (192.168.0.2 antes de 192.168.0.10) e caminho completo
        by_ip = self.db.query_machines(category_id=bloco["id"], sort_by="ip", sort_dir="asc")
        self.assertEqual([x["hostname"] for x in by_ip["items"]], ["PC-02", "PC-10"])
        self.assertEqual(by_ip["items"][0]["location_path"], "Bloco A › 2º Andar › Lab 204")

        # Ordenação decrescente por hostname
        by_host_desc = self.db.query_machines(category_id=andar2["id"], sort_by="hostname", sort_dir="desc")
        self.assertEqual([x["hostname"] for x in by_host_desc["items"]], ["PC-10", "PC-02"])

        # Mover em lote para Lab 205
        moved = self.db.move_machines([m1["id"], m2["id"]], lab205["id"])
        self.assertEqual(moved, 2)
        in_205 = self.db.query_machines(room_id=lab205["id"])
        self.assertEqual(in_205["total"], 2)
        self.assertEqual(in_205["items"][0]["location_path"], "Bloco A › 2º Andar › Lab 205")

    def test_deployment_history_auto_pruning_and_clear(self) -> None:
        from labsync.fleet_db import MAX_DEPLOYMENT_HISTORY

        m = self.db.upsert_machine({"hostname": "LAB-HIST-01", "ip_address": "10.0.0.50"})
        total_created = MAX_DEPLOYMENT_HISTORY + 8
        for i in range(total_created):
            self.db.create_deployment(f"Deploy #{i + 1}", "machines", "custom", [(m["id"], ["git"])])

        listed = self.db.list_deployments(limit=MAX_DEPLOYMENT_HISTORY)
        self.assertEqual(len(listed), MAX_DEPLOYMENT_HISTORY)
        # Mais recente primeiro; os 8 mais antigos foram podados automaticamente
        self.assertEqual(listed[0]["name"], f"Deploy #{total_created}")
        self.assertEqual(listed[-1]["name"], "Deploy #9")

        removed = self.db.clear_deployments()
        self.assertEqual(removed, MAX_DEPLOYMENT_HISTORY)
        self.assertEqual(self.db.list_deployments(limit=10), [])

    def test_expire_stale_machines_and_reachability_update(self) -> None:
        from labsync.fleet_db import _past_str

        m_stale = self.db.upsert_machine({"hostname": "PC-STALE", "ip_address": "10.0.0.11", "status": "sleeping"})
        m_fresh = self.db.upsert_machine({"hostname": "PC-FRESH", "ip_address": "10.0.0.12", "status": "sleeping"})
        m_manual = self.db.upsert_machine({"hostname": "PC-MANUAL", "ip_address": "10.0.0.13", "status": "online"})

        # Simula last_seen_at antigo para PC-STALE e recente para PC-FRESH; PC-MANUAL fica sem last_seen_at
        self.db._conn.execute(
            "UPDATE fleet_machines SET last_seen_at = ? WHERE id = ?",
            (_past_str(3600), m_stale["id"]),
        )
        self.db._conn.execute(
            "UPDATE fleet_machines SET last_seen_at = ? WHERE id = ?",
            (_past_str(30), m_fresh["id"]),
        )
        self.db._conn.commit()

        res = self.db.query_machines()
        by_host = {x["hostname"]: x for x in res["items"]}
        self.assertEqual(by_host["PC-STALE"]["status"], "offline")
        self.assertEqual(by_host["PC-FRESH"]["status"], "sleeping")
        self.assertEqual(by_host["PC-MANUAL"]["status"], "online")

        # Sonda positiva tira máquina de offline para sleeping e atualiza last_seen_at
        revived = self.db.update_machine_reachability(m_stale["id"], True)
        self.assertIsNotNone(revived)
        self.assertEqual(revived["status"], "sleeping")
        self.assertNotEqual(revived["last_seen_at"], _past_str(3600))

        # Sonda negativa marca offline preservando last_seen_at anterior
        prev_seen = revived["last_seen_at"]
        down = self.db.update_machine_reachability(m_stale["id"], False)
        self.assertIsNotNone(down)
        self.assertEqual(down["status"], "offline")
        self.assertEqual(down["last_seen_at"], prev_seen)


if __name__ == "__main__":
    unittest.main()
