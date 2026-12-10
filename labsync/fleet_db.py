#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""Armazenamento SQLite (WAL) da frota: hierarquia de salas/setores, herança de softwares, busca server-side e OCS CSV."""

from __future__ import annotations

import csv
import io
import json
import math
import secrets
import sqlite3
import threading
import time
from pathlib import Path
from typing import Any

from .fleet_security import DEFAULT_AGENT_PORT, normalize_mac, slugify_id, validate_agent_port

VALID_LOCATION_KINDS = ("global", "category", "room")
VALID_SW_MODES = ("include", "exclude")
VALID_MACHINE_STATUSES = ("online", "sleeping", "installing", "waiting_manual", "offline")
VALID_INSTALLED_STATUSES = ("instalado", "erro", "nao_instalado")
MAX_PAGE_SIZE = 100
MAX_DEPLOYMENT_HISTORY = 50
HEARTBEAT_STALE_SECONDS = 1350  # 22m30s (metade de uma aula de 45 min; ~2.25x o heartbeat padrão de 10 min)


def _now_str() -> str:
    return time.strftime("%Y-%m-%d %H:%M:%S")


def _past_str(seconds_ago: int) -> str:
    return time.strftime("%Y-%m-%d %H:%M:%S", time.localtime(time.time() - max(0, int(seconds_ago))))


class FleetDB:
    """Repositório SQLite thread-safe para ~200+ máquinas com consultas paginadas server-side."""

    def __init__(self, db_path: Path) -> None:
        self.db_path = Path(db_path)
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        self._lock = threading.RLock()
        self._conn = sqlite3.connect(str(self.db_path), check_same_thread=False)
        self._conn.row_factory = sqlite3.Row
        with self._lock:
            self._conn.execute("PRAGMA journal_mode=WAL;")
            self._conn.execute("PRAGMA foreign_keys=ON;")
            self._conn.execute("PRAGMA busy_timeout=5000;")
            self._init_schema()

    def close(self) -> None:
        with self._lock:
            self._conn.close()

    def _init_schema(self) -> None:
        self._conn.executescript(
            """
            CREATE TABLE IF NOT EXISTS locations (
                id TEXT PRIMARY KEY,
                parent_id TEXT REFERENCES locations(id) ON DELETE CASCADE,
                name TEXT NOT NULL,
                kind TEXT NOT NULL CHECK (kind IN ('global', 'category', 'room')),
                description TEXT NOT NULL DEFAULT '',
                created_at TEXT NOT NULL,
                updated_at TEXT NOT NULL
            );

            CREATE INDEX IF NOT EXISTS idx_locations_parent ON locations(parent_id);
            CREATE INDEX IF NOT EXISTS idx_locations_kind ON locations(kind);

            CREATE TABLE IF NOT EXISTS location_softwares (
                location_id TEXT NOT NULL REFERENCES locations(id) ON DELETE CASCADE,
                software_id TEXT NOT NULL,
                mode TEXT NOT NULL CHECK (mode IN ('include', 'exclude')),
                PRIMARY KEY (location_id, software_id)
            );

            CREATE TABLE IF NOT EXISTS fleet_machines (
                id TEXT PRIMARY KEY,
                smbios_uuid TEXT UNIQUE,
                hostname TEXT NOT NULL,
                mac_address TEXT NOT NULL DEFAULT '',
                ip_address TEXT NOT NULL DEFAULT '',
                agent_port INTEGER NOT NULL DEFAULT 8766,
                location_id TEXT NOT NULL DEFAULT 'global' REFERENCES locations(id) ON DELETE SET DEFAULT,
                manufacturer TEXT NOT NULL DEFAULT '',
                hardware_model TEXT NOT NULL DEFAULT '',
                os_caption TEXT NOT NULL DEFAULT '',
                status TEXT NOT NULL DEFAULT 'offline' CHECK (status IN ('online', 'sleeping', 'installing', 'waiting_manual', 'offline')),
                inventory_hash TEXT NOT NULL DEFAULT '',
                last_boot_at TEXT NOT NULL DEFAULT '',
                last_seen_at TEXT NOT NULL DEFAULT '',
                notes TEXT NOT NULL DEFAULT '',
                created_at TEXT NOT NULL,
                updated_at TEXT NOT NULL
            );

            CREATE INDEX IF NOT EXISTS idx_fleet_machines_loc ON fleet_machines(location_id);
            CREATE INDEX IF NOT EXISTS idx_fleet_machines_host ON fleet_machines(hostname COLLATE NOCASE);
            CREATE INDEX IF NOT EXISTS idx_fleet_machines_ip ON fleet_machines(ip_address);
            CREATE INDEX IF NOT EXISTS idx_fleet_machines_status ON fleet_machines(status);

            CREATE TABLE IF NOT EXISTS machine_software_overrides (
                machine_id TEXT NOT NULL REFERENCES fleet_machines(id) ON DELETE CASCADE,
                software_id TEXT NOT NULL,
                mode TEXT NOT NULL CHECK (mode IN ('include', 'exclude')),
                PRIMARY KEY (machine_id, software_id)
            );

            CREATE TABLE IF NOT EXISTS machine_installed (
                machine_id TEXT NOT NULL REFERENCES fleet_machines(id) ON DELETE CASCADE,
                software_id TEXT NOT NULL,
                status TEXT NOT NULL CHECK (status IN ('instalado', 'erro', 'nao_instalado')),
                detail TEXT NOT NULL DEFAULT '',
                updated_at TEXT NOT NULL,
                PRIMARY KEY (machine_id, software_id)
            );

            CREATE INDEX IF NOT EXISTS idx_machine_installed_sw ON machine_installed(software_id, status);

            CREATE TABLE IF NOT EXISTS fleet_deployments (
                id TEXT PRIMARY KEY,
                name TEXT NOT NULL,
                scope_type TEXT NOT NULL,
                scope_id TEXT NOT NULL,
                max_concurrent INTEGER NOT NULL DEFAULT 5,
                status TEXT NOT NULL DEFAULT 'running',
                created_at TEXT NOT NULL,
                finished_at TEXT NOT NULL DEFAULT ''
            );

            CREATE TABLE IF NOT EXISTS fleet_deployment_targets (
                deployment_id TEXT NOT NULL REFERENCES fleet_deployments(id) ON DELETE CASCADE,
                machine_id TEXT NOT NULL REFERENCES fleet_machines(id) ON DELETE CASCADE,
                software_ids_json TEXT NOT NULL,
                status TEXT NOT NULL DEFAULT 'queued',
                workbench_job_id TEXT NOT NULL DEFAULT '',
                error TEXT NOT NULL DEFAULT '',
                updated_at TEXT NOT NULL,
                PRIMARY KEY (deployment_id, machine_id)
            );

            CREATE TABLE IF NOT EXISTS audit_log (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                ts TEXT NOT NULL,
                actor TEXT NOT NULL,
                action TEXT NOT NULL,
                target_type TEXT NOT NULL,
                target_id TEXT NOT NULL,
                details TEXT NOT NULL DEFAULT '',
                source_ip TEXT NOT NULL DEFAULT ''
            );

            CREATE INDEX IF NOT EXISTS idx_audit_ts ON audit_log(ts DESC);
            """
        )
        now = _now_str()
        self._conn.execute(
            """
            INSERT OR IGNORE INTO locations (id, parent_id, name, kind, description, created_at, updated_at)
            VALUES ('global', NULL, 'Global (Base do Campus)', 'global', 'Softwares padrão herdados por todas as salas e setores.', ?, ?)
            """,
            (now, now),
        )
        self._conn.commit()

    # ── Hierarquia de Locais (Global -> Categorias -> Salas) ──────────────

    def list_locations(self) -> list[dict[str, Any]]:
        with self._lock:
            rows = self._conn.execute(
                """
                SELECT l.*,
                       (SELECT COUNT(*) FROM fleet_machines fm WHERE fm.location_id = l.id) AS direct_machine_count,
                       (SELECT COUNT(*) FROM location_softwares ls WHERE ls.location_id = l.id AND ls.mode = 'include') AS include_count,
                       (SELECT COUNT(*) FROM location_softwares ls WHERE ls.location_id = l.id AND ls.mode = 'exclude') AS exclude_count
                FROM locations l
                ORDER BY CASE l.kind WHEN 'global' THEN 0 WHEN 'category' THEN 1 ELSE 2 END,
                         l.name COLLATE NOCASE ASC
                """
            ).fetchall()
            items = [dict(r) for r in rows]

            # Calcula contagem total incluindo filhos (para categorias e global)
            children_map: dict[str, list[str]] = {}
            direct_map: dict[str, int] = {}
            for it in items:
                direct_map[it["id"]] = int(it["direct_machine_count"])
                pid = it.get("parent_id")
                if pid:
                    children_map.setdefault(pid, []).append(it["id"])

            def _total_desc(loc_id: str) -> int:
                total = direct_map.get(loc_id, 0)
                for cid in children_map.get(loc_id, []):
                    total += _total_desc(cid)
                return total

            for it in items:
                it["total_machine_count"] = _total_desc(it["id"])
            return items

    def get_location(self, location_id: str) -> dict[str, Any] | None:
        with self._lock:
            row = self._conn.execute("SELECT * FROM locations WHERE id = ?", (location_id,)).fetchone()
            return dict(row) if row else None

    def create_location(
        self,
        name: str,
        kind: str,
        parent_id: str = "global",
        description: str = "",
        loc_id: str | None = None,
    ) -> dict[str, Any]:
        clean_name = (name or "").strip()
        if not clean_name:
            raise ValueError("Nome do local é obrigatório.")
        if kind not in ("category", "room"):
            raise ValueError("Tipo de local inválido (use 'category' ou 'room').")

        parent_clean = (parent_id or "global").strip()
        now = _now_str()
        with self._lock:
            parent = self._conn.execute("SELECT id, kind FROM locations WHERE id = ?", (parent_clean,)).fetchone()
            if not parent:
                raise ValueError(f"Local pai '{parent_clean}' não encontrado.")
            if kind == "category" and parent["kind"] == "room":
                raise ValueError("Uma categoria não pode ficar abaixo de uma sala.")

            base_id = slugify_id(loc_id or clean_name, fallback=kind)
            final_id = base_id
            suffix = 2
            while self._conn.execute("SELECT 1 FROM locations WHERE id = ?", (final_id,)).fetchone():
                final_id = f"{base_id}_{suffix}"
                suffix += 1

            self._conn.execute(
                """
                INSERT INTO locations (id, parent_id, name, kind, description, created_at, updated_at)
                VALUES (?, ?, ?, ?, ?, ?, ?)
                """,
                (final_id, parent_clean, clean_name[:120], kind, (description or "").strip()[:300], now, now),
            )
            self._conn.commit()
            return dict(self._conn.execute("SELECT * FROM locations WHERE id = ?", (final_id,)).fetchone())

    def update_location(
        self,
        location_id: str,
        name: str | None = None,
        parent_id: str | None = None,
        description: str | None = None,
    ) -> dict[str, Any]:
        with self._lock:
            existing = self.get_location(location_id)
            if not existing:
                raise ValueError("Local não encontrado.")
            if location_id == "global" and parent_id is not None:
                raise ValueError("O nó Global não pode ter pai.")

            new_name = (name if name is not None else existing["name"]).strip()
            if not new_name:
                raise ValueError("Nome do local não pode ser vazio.")
            new_desc = (description if description is not None else existing["description"]).strip()[:300]
            new_parent = existing["parent_id"]
            if parent_id is not None and location_id != "global":
                pid = parent_id.strip() or "global"
                if pid == location_id or pid in self._descendant_location_ids(location_id):
                    raise ValueError("Ciclo inválido na hierarquia de locais.")
                if not self.get_location(pid):
                    raise ValueError("Local pai não encontrado.")
                new_parent = pid

            self._conn.execute(
                "UPDATE locations SET name = ?, parent_id = ?, description = ?, updated_at = ? WHERE id = ?",
                (new_name[:120], new_parent, new_desc, _now_str(), location_id),
            )
            self._conn.commit()
            return self.get_location(location_id) or existing

    def delete_location(self, location_id: str) -> bool:
        if location_id == "global":
            raise ValueError("Não é possível excluir o nó Global.")
        with self._lock:
            existing = self.get_location(location_id)
            if not existing:
                return False
            fallback_parent = existing["parent_id"] or "global"
            # Reassocia máquinas filhas ao pai antes de excluir
            desc_ids = [location_id] + list(self._descendant_location_ids(location_id))
            placeholders = ",".join("?" for _ in desc_ids)
            self._conn.execute(
                f"UPDATE fleet_machines SET location_id = ?, updated_at = ? WHERE location_id IN ({placeholders})",
                [fallback_parent, _now_str(), *desc_ids],
            )
            self._conn.execute("DELETE FROM locations WHERE id = ?", (location_id,))
            self._conn.commit()
            return True

    def _descendant_location_ids(self, root_id: str) -> set[str]:
        rows = self._conn.execute("SELECT id, parent_id FROM locations").fetchall()
        children: dict[str, list[str]] = {}
        for r in rows:
            if r["parent_id"]:
                children.setdefault(r["parent_id"], []).append(r["id"])
        out: set[str] = set()
        stack = list(children.get(root_id, []))
        while stack:
            cur = stack.pop()
            if cur not in out:
                out.add(cur)
                stack.extend(children.get(cur, []))
        return out

    def _ancestor_chain(self, location_id: str) -> list[dict[str, Any]]:
        """Retorna cadeia ordenada do topo ('global') até location_id."""
        rows = self._conn.execute("SELECT id, parent_id, name, kind FROM locations").fetchall()
        by_id = {r["id"]: dict(r) for r in rows}
        chain: list[dict[str, Any]] = []
        seen: set[str] = set()
        cur = location_id if location_id in by_id else "global"
        while cur and cur not in seen and cur in by_id:
            seen.add(cur)
            chain.append(by_id[cur])
            cur = by_id[cur]["parent_id"]
        chain.reverse()
        return chain

    # ── Perfis de Software e Herança ──────────────────────────────────────

    def get_location_softwares(self, location_id: str) -> dict[str, str]:
        with self._lock:
            rows = self._conn.execute(
                "SELECT software_id, mode FROM location_softwares WHERE location_id = ?",
                (location_id,),
            ).fetchall()
            return {r["software_id"]: r["mode"] for r in rows}

    def set_location_softwares(self, location_id: str, rules: dict[str, str]) -> dict[str, str]:
        with self._lock:
            if not self.get_location(location_id):
                raise ValueError(f"Local '{location_id}' não encontrado.")
            self._conn.execute("DELETE FROM location_softwares WHERE location_id = ?", (location_id,))
            for sw_id, mode in (rules or {}).items():
                sw_clean = str(sw_id).strip()
                m_clean = str(mode).strip().lower()
                if sw_clean and m_clean in VALID_SW_MODES:
                    self._conn.execute(
                        "INSERT INTO location_softwares (location_id, software_id, mode) VALUES (?, ?, ?)",
                        (location_id, sw_clean, m_clean),
                    )
            self._conn.execute("UPDATE locations SET updated_at = ? WHERE id = ?", (_now_str(), location_id))
            self._conn.commit()
            return self.get_location_softwares(location_id)

    def resolve_location_effective_softwares(self, location_id: str) -> dict[str, Any]:
        with self._lock:
            chain = self._ancestor_chain(location_id)
            effective: set[str] = set()
            sources: dict[str, str] = {}
            inherited_from_parent: set[str] = set()
            direct_rules: dict[str, str] = {}

            for idx, node in enumerate(chain):
                nid = node["id"]
                rules = self.get_location_softwares(nid)
                if idx == len(chain) - 1:
                    inherited_from_parent = set(effective)
                    direct_rules = dict(rules)
                for sw_id, mode in rules.items():
                    if mode == "include":
                        effective.add(sw_id)
                        sources[sw_id] = nid
                    elif mode == "exclude":
                        effective.discard(sw_id)
                        sources.pop(sw_id, None)

            return {
                "location_id": location_id,
                "chain": chain,
                "effective_ids": sorted(effective),
                "inherited_ids": sorted(inherited_from_parent),
                "direct_rules": direct_rules,
                "sources": sources,
            }

    def get_machine_overrides(self, machine_id: str) -> dict[str, str]:
        with self._lock:
            rows = self._conn.execute(
                "SELECT software_id, mode FROM machine_software_overrides WHERE machine_id = ?",
                (machine_id,),
            ).fetchall()
            return {r["software_id"]: r["mode"] for r in rows}

    def set_machine_overrides(self, machine_id: str, rules: dict[str, str]) -> dict[str, str]:
        with self._lock:
            if not self.get_machine(machine_id):
                raise ValueError(f"Máquina '{machine_id}' não encontrada.")
            self._conn.execute("DELETE FROM machine_software_overrides WHERE machine_id = ?", (machine_id,))
            for sw_id, mode in (rules or {}).items():
                sw_clean = str(sw_id).strip()
                m_clean = str(mode).strip().lower()
                if sw_clean and m_clean in VALID_SW_MODES:
                    self._conn.execute(
                        "INSERT INTO machine_software_overrides (machine_id, software_id, mode) VALUES (?, ?, ?)",
                        (machine_id, sw_clean, m_clean),
                    )
            self._conn.execute("UPDATE fleet_machines SET updated_at = ? WHERE id = ?", (_now_str(), machine_id))
            self._conn.commit()
            return self.get_machine_overrides(machine_id)

    def resolve_effective_softwares(self, machine_id: str) -> dict[str, Any]:
        with self._lock:
            m = self._conn.execute("SELECT id, location_id FROM fleet_machines WHERE id = ?", (machine_id,)).fetchone()
            if not m:
                raise ValueError(f"Máquina '{machine_id}' não encontrada.")
            loc_res = self.resolve_location_effective_softwares(m["location_id"])
            effective = set(loc_res["effective_ids"])
            sources = dict(loc_res["sources"])
            overrides = self.get_machine_overrides(machine_id)
            for sw_id, mode in overrides.items():
                if mode == "include":
                    effective.add(sw_id)
                    sources[sw_id] = "machine"
                elif mode == "exclude":
                    effective.discard(sw_id)
                    sources.pop(sw_id, None)

            inst_rows = self._conn.execute(
                "SELECT software_id, status, detail, updated_at FROM machine_installed WHERE machine_id = ?",
                (machine_id,),
            ).fetchall()
            inst_map = {r["software_id"]: dict(r) for r in inst_rows}
            installed_ok = {sid for sid, d in inst_map.items() if d["status"] == "instalado"}
            error_ids = sorted(sid for sid in effective if inst_map.get(sid, {}).get("status") == "erro")
            missing_ids = sorted(sid for sid in effective if sid not in installed_ok)

            return {
                "machine_id": machine_id,
                "location_id": m["location_id"],
                "chain": loc_res["chain"],
                "inherited_ids": loc_res["effective_ids"],
                "overrides": overrides,
                "effective_ids": sorted(effective),
                "sources": sources,
                "installed_ids": sorted(installed_ok),
                "missing_ids": missing_ids,
                "error_ids": error_ids,
                "installed_map": inst_map,
            }

    # ── Gestão de Máquinas e Inventário ───────────────────────────────────

    def get_machine(self, machine_id: str) -> dict[str, Any] | None:
        with self._lock:
            row = self._conn.execute(
                """
                SELECT fm.*, l.name AS location_name, l.parent_id AS location_parent_id, l.kind AS location_kind
                FROM fleet_machines fm
                LEFT JOIN locations l ON l.id = fm.location_id
                WHERE fm.id = ?
                """,
                (machine_id,),
            ).fetchone()
            return dict(row) if row else None

    def upsert_machine(self, data: dict[str, Any]) -> dict[str, Any]:
        hostname = "".join(ch for ch in str(data.get("hostname") or "").strip() if ord(ch) >= 32)[:120]
        smbios = "".join(ch for ch in str(data.get("smbios_uuid") or "").strip() if ord(ch) >= 32)[:120] or None
        mac = normalize_mac(str(data.get("mac_address") or ""))
        ip = str(data.get("ip_address") or "").strip()[:45]
        ok_port, port_val = validate_agent_port(data.get("agent_port", DEFAULT_AGENT_PORT))
        agent_port = int(port_val) if ok_port else DEFAULT_AGENT_PORT
        location_id = str(data.get("location_id") or "").strip() or "global"
        manufacturer = str(data.get("manufacturer") or "").strip()[:120]
        hardware_model = str(data.get("hardware_model") or "").strip()[:120]
        os_caption = str(data.get("os_caption") or "").strip()[:160]
        status = str(data.get("status") or "offline").strip().lower()
        if status not in VALID_MACHINE_STATUSES:
            status = "offline"
        notes = str(data.get("notes") or "").strip()[:500]
        now = _now_str()

        if not hostname and not smbios:
            raise ValueError("Informe ao menos o hostname ou SMBIOS UUID da máquina.")
        if not hostname:
            hostname = smbios or "PC-SEM-NOME"

        with self._lock:
            if not self.get_location(location_id):
                location_id = "global"

            existing = None
            raw_explicit_id = str(data.get("id") or "").strip()
            explicit_id = slugify_id(raw_explicit_id, fallback="") if raw_explicit_id else ""
            if explicit_id:
                existing = self._conn.execute("SELECT * FROM fleet_machines WHERE id = ?", (explicit_id,)).fetchone()
            if not existing and smbios:
                existing = self._conn.execute("SELECT * FROM fleet_machines WHERE smbios_uuid = ?", (smbios,)).fetchone()
            if not existing and mac:
                existing = self._conn.execute("SELECT * FROM fleet_machines WHERE mac_address = ?", (mac,)).fetchone()
            if not existing:
                existing = self._conn.execute(
                    "SELECT * FROM fleet_machines WHERE hostname = ? COLLATE NOCASE",
                    (hostname,),
                ).fetchone()

            if existing:
                mid = existing["id"]
                final_loc = str(data["location_id"]).strip() if data.get("location_id") and self.get_location(str(data["location_id"]).strip()) else existing["location_id"]
                self._conn.execute(
                    """
                    UPDATE fleet_machines
                    SET smbios_uuid = COALESCE(?, smbios_uuid),
                        hostname = ?,
                        mac_address = CASE WHEN ? != '' THEN ? ELSE mac_address END,
                        ip_address = CASE WHEN ? != '' THEN ? ELSE ip_address END,
                        agent_port = ?,
                        location_id = ?,
                        manufacturer = CASE WHEN ? != '' THEN ? ELSE manufacturer END,
                        hardware_model = CASE WHEN ? != '' THEN ? ELSE hardware_model END,
                        os_caption = CASE WHEN ? != '' THEN ? ELSE os_caption END,
                        status = ?,
                        notes = CASE WHEN ? != '' THEN ? ELSE notes END,
                        updated_at = ?
                    WHERE id = ?
                    """,
                    (
                        smbios,
                        hostname,
                        mac,
                        mac,
                        ip,
                        ip,
                        agent_port,
                        final_loc,
                        manufacturer,
                        manufacturer,
                        hardware_model,
                        hardware_model,
                        os_caption,
                        os_caption,
                        status if "status" in data else existing["status"],
                        notes,
                        notes,
                        now,
                        mid,
                    ),
                )
            else:
                mid = explicit_id or f"pc_{secrets.token_hex(6)}"
                self._conn.execute(
                    """
                    INSERT INTO fleet_machines (
                        id, smbios_uuid, hostname, mac_address, ip_address, agent_port,
                        location_id, manufacturer, hardware_model, os_caption, status,
                        notes, created_at, updated_at
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                    """,
                    (
                        mid,
                        smbios,
                        hostname,
                        mac,
                        ip,
                        agent_port,
                        location_id,
                        manufacturer,
                        hardware_model,
                        os_caption,
                        status,
                        notes,
                        now,
                        now,
                    ),
                )
            self._conn.commit()
            return self.get_machine(mid)  # type: ignore[return-value]

    def delete_machine(self, machine_id: str) -> bool:
        with self._lock:
            cur = self._conn.execute("DELETE FROM fleet_machines WHERE id = ?", (machine_id,))
            self._conn.commit()
            return cur.rowcount > 0

    def move_machines(self, machine_ids: list[str], location_id: str) -> int:
        """Move uma ou mais máquinas para outro local/sala da hierarquia."""
        loc_clean = (location_id or "").strip()
        clean_ids = [str(mid).strip() for mid in (machine_ids or []) if str(mid).strip()]
        if not clean_ids:
            raise ValueError("Nenhuma máquina informada para mover.")
        now = _now_str()
        with self._lock:
            if not self.get_location(loc_clean):
                raise ValueError(f"Local de destino '{loc_clean}' não encontrado.")
            ph = ",".join("?" for _ in clean_ids)
            cur = self._conn.execute(
                f"UPDATE fleet_machines SET location_id = ?, updated_at = ? WHERE id IN ({ph})",
                [loc_clean, now, *clean_ids],
            )
            self._conn.commit()
            return cur.rowcount

    def replace_machine_inventory(
        self,
        machine_id: str,
        installed_items: list[dict[str, Any]],
        inventory_hash: str = "",
    ) -> None:
        now = _now_str()
        with self._lock:
            self._conn.execute("DELETE FROM machine_installed WHERE machine_id = ?", (machine_id,))
            for it in installed_items:
                if not isinstance(it, dict):
                    continue
                raw_sw_id = it.get("software_id")
                if not isinstance(raw_sw_id, str):
                    continue
                sw_id = raw_sw_id.strip()
                st = str(it.get("status") or "instalado").strip().lower()
                if not sw_id or st not in VALID_INSTALLED_STATUSES:
                    continue
                detail = str(it.get("detail") or it.get("motivo") or "").strip()[:300]
                self._conn.execute(
                    """
                    INSERT OR REPLACE INTO machine_installed (machine_id, software_id, status, detail, updated_at)
                    VALUES (?, ?, ?, ?, ?)
                    """,
                    (machine_id, sw_id, st, detail, now),
                )
            self._conn.execute(
                "UPDATE fleet_machines SET inventory_hash = ?, last_seen_at = ?, updated_at = ? WHERE id = ?",
                (inventory_hash[:128], now, now, machine_id),
            )
            self._conn.commit()

    def sync_inventory_from_workbench(
        self,
        hostname: str,
        installed_ids: list[str],
        detected_map: dict[str, str] | None = None,
        ip_address: str = "",
    ) -> dict[str, Any] | None:
        """Sincroniza inventário detectado pela Bancada na máquina correspondente da Frota (se cadastrada)."""
        host = (hostname or "").strip()
        if not host:
            return None
        det = detected_map if isinstance(detected_map, dict) else {}
        with self._lock:
            row = self._conn.execute(
                "SELECT id, hostname FROM fleet_machines WHERE hostname = ? COLLATE NOCASE",
                (host,),
            ).fetchone()
            if not row:
                return None
            mid = row["id"]
            items = [
                {
                    "software_id": str(sid).strip(),
                    "status": "instalado",
                    "detail": str(det.get(sid) or "Detectado via Bancada"),
                }
                for sid in (installed_ids or [])
                if isinstance(sid, str) and sid.strip()
            ]
            # Recalcula hash canônico igual ao agente
            import hashlib

            canon = "|".join(f"{it['software_id']}:instalado" for it in sorted(items, key=lambda x: x["software_id"]))
            inv_hash = hashlib.sha256(canon.encode("utf-8")).hexdigest()
            self.replace_machine_inventory(mid, items, inventory_hash=inv_hash)
            if ip_address:
                self._conn.execute(
                    "UPDATE fleet_machines SET ip_address = ?, updated_at = ? WHERE id = ?",
                    (ip_address[:45], _now_str(), mid),
                )
                self._conn.commit()
            return {"machine_id": mid, "hostname": row["hostname"], "installed_count": len(items)}

    def process_agent_checkin(self, payload: dict[str, Any], source_ip: str = "") -> dict[str, Any]:
        """Processa check-in no boot: só exige envio completo do inventário se o hash mudou."""
        now = _now_str()
        inv_hash = str(payload.get("inventory_hash") or "").strip()[:128]
        ip_addr = str(payload.get("ip_address") or source_ip or "").strip()

        with self._lock:
            existing_hash = ""
            smbios = str(payload.get("smbios_uuid") or "").strip()
            mac = normalize_mac(str(payload.get("mac_address") or ""))
            hostname = str(payload.get("hostname") or "").strip()
            row = None
            if smbios:
                row = self._conn.execute("SELECT id, inventory_hash FROM fleet_machines WHERE smbios_uuid = ?", (smbios,)).fetchone()
            if not row and mac:
                row = self._conn.execute("SELECT id, inventory_hash FROM fleet_machines WHERE mac_address = ?", (mac,)).fetchone()
            if not row and hostname:
                row = self._conn.execute("SELECT id, inventory_hash FROM fleet_machines WHERE hostname = ? COLLATE NOCASE", (hostname,)).fetchone()
            if row:
                existing_hash = row["inventory_hash"] or ""

            machine = self.upsert_machine(
                {
                    "smbios_uuid": smbios,
                    "hostname": hostname or smbios or "PC-AGENTE",
                    "mac_address": mac,
                    "ip_address": ip_addr,
                    "agent_port": payload.get("agent_port", DEFAULT_AGENT_PORT),
                    "location_id": payload.get("location_id") or None,
                    "manufacturer": payload.get("manufacturer", ""),
                    "hardware_model": payload.get("hardware_model", ""),
                    "os_caption": payload.get("os_caption", ""),
                    "status": "sleeping",
                }
            )
            self._conn.execute(
                "UPDATE fleet_machines SET last_boot_at = ?, last_seen_at = ?, status = 'sleeping', updated_at = ? WHERE id = ?",
                (now, now, now, machine["id"]),
            )

            installed_payload = payload.get("installed")
            if isinstance(installed_payload, list):
                self.replace_machine_inventory(machine["id"], installed_payload, inventory_hash=inv_hash)
                needs_full = False
            else:
                needs_full = bool(inv_hash and inv_hash != existing_hash) or (not existing_hash and not inv_hash)

            pending_target = self._conn.execute(
                """
                SELECT deployment_id, software_ids_json FROM fleet_deployment_targets
                WHERE machine_id = ? AND status IN ('queued', 'waking')
                ORDER BY updated_at ASC LIMIT 1
                """,
                (machine["id"],),
            ).fetchone()
            self._conn.commit()

            return {
                "ok": True,
                "machine_id": machine["id"],
                "location_id": machine["location_id"],
                "needs_full_inventory": needs_full,
                "pending_deployment": dict(pending_target) if pending_target else None,
            }

    def process_agent_heartbeat(self, payload: dict[str, Any], source_ip: str = "") -> dict[str, Any]:
        """Ping leve de repouso (a cada 15-30 min): atualiza IP/last_seen e informa se há job pendente."""
        now = _now_str()
        smbios = str(payload.get("smbios_uuid") or "").strip()
        machine_id = str(payload.get("machine_id") or "").strip()
        ip_addr = str(payload.get("ip_address") or source_ip or "").strip()
        status = str(payload.get("status") or "sleeping").strip().lower()
        if status not in VALID_MACHINE_STATUSES:
            status = "sleeping"

        with self._lock:
            row = None
            if machine_id:
                row = self._conn.execute("SELECT id FROM fleet_machines WHERE id = ?", (machine_id,)).fetchone()
            if not row and smbios:
                row = self._conn.execute("SELECT id FROM fleet_machines WHERE smbios_uuid = ?", (smbios,)).fetchone()
            if not row:
                return {"ok": False, "needs_checkin": True}

            mid = row["id"]
            self._conn.execute(
                """
                UPDATE fleet_machines
                SET ip_address = CASE WHEN ? != '' THEN ? ELSE ip_address END,
                    status = ?,
                    last_seen_at = ?,
                    updated_at = ?
                WHERE id = ?
                """,
                (ip_addr, ip_addr, status, now, now, mid),
            )
            pending = self._conn.execute(
                """
                SELECT deployment_id, software_ids_json FROM fleet_deployment_targets
                WHERE machine_id = ? AND status IN ('queued', 'waking')
                ORDER BY updated_at ASC LIMIT 1
                """,
                (mid,),
            ).fetchone()
            self._conn.commit()
            return {
                "ok": True,
                "machine_id": mid,
                "wake_now": pending is not None,
                "pending_deployment": dict(pending) if pending else None,
            }

    def expire_stale_machines(self, stale_seconds: int = HEARTBEAT_STALE_SECONDS) -> int:
        """Marca como 'offline' máquinas que já enviaram heartbeat/check-in mas ultrapassaram o limite sem contato."""
        sec = max(1, int(stale_seconds))
        cutoff = _past_str(sec)
        now = _now_str()
        with self._lock:
            cur = self._conn.execute(
                """
                UPDATE fleet_machines
                SET status = 'offline', updated_at = ?
                WHERE status != 'offline' AND last_seen_at != '' AND last_seen_at < ?
                """,
                (now, cutoff),
            )
            if cur.rowcount:
                self._conn.commit()
            return cur.rowcount

    def update_machine_reachability(self, machine_id: str, reachable: bool) -> dict[str, Any] | None:
        """Atualiza status e last_seen_at após sonda ativa de rede (sem sobrescrever instalação em andamento)."""
        now = _now_str()
        with self._lock:
            row = self._conn.execute("SELECT * FROM fleet_machines WHERE id = ?", (machine_id,)).fetchone()
            if not row:
                return None
            current_status = row["status"]
            if reachable:
                new_status = current_status if current_status in ("installing", "waiting_manual", "online", "sleeping") else "sleeping"
                self._conn.execute(
                    "UPDATE fleet_machines SET status = ?, last_seen_at = ?, updated_at = ? WHERE id = ?",
                    (new_status, now, now, machine_id),
                )
            else:
                self._conn.execute(
                    "UPDATE fleet_machines SET status = 'offline', updated_at = ? WHERE id = ?",
                    (now, machine_id),
                )
            self._conn.commit()
            return self.get_machine(machine_id)

    # ── Busca, Filtragem e Paginação 100% Server-Side ─────────────────────

    def query_machines(
        self,
        q: str = "",
        category_id: str = "",
        room_id: str = "",
        status: str = "",
        model: str = "",
        software_id: str = "",
        compliance: str = "",
        page: int = 1,
        page_size: int = 25,
        sort_by: str = "hostname",
        sort_dir: str = "asc",
    ) -> dict[str, Any]:
        """Consulta filtrada, ordenada e paginada no servidor para suportar 200+ PCs sem travar a interface."""
        page_num = max(1, int(page or 1))
        size_num = max(1, min(MAX_PAGE_SIZE, int(page_size or 25)))
        q_clean = (q or "").strip()
        cat_clean = (category_id or "").strip()
        room_clean = (room_id or "").strip()
        status_clean = (status or "").strip().lower()
        model_clean = (model or "").strip()
        sw_clean = (software_id or "").strip()
        comp_clean = (compliance or "").strip().lower()
        sort_col = (sort_by or "hostname").strip().lower()
        if sort_col not in ("hostname", "location", "ip", "status", "last_seen", "compliance", "installed"):
            sort_col = "hostname"
        sort_desc = (sort_dir or "asc").strip().lower() == "desc"

        with self._lock:
            self.expire_stale_machines()
            clauses: list[str] = []
            params: list[Any] = []

            if q_clean:
                like = f"%{q_clean}%"
                clauses.append(
                    "(fm.hostname LIKE ? COLLATE NOCASE OR fm.ip_address LIKE ? COLLATE NOCASE "
                    "OR fm.mac_address LIKE ? COLLATE NOCASE OR fm.hardware_model LIKE ? COLLATE NOCASE "
                    "OR l.name LIKE ? COLLATE NOCASE)"
                )
                params.extend([like, like, like, like, like])

            if room_clean:
                clauses.append("fm.location_id = ?")
                params.append(room_clean)
            elif cat_clean and cat_clean != "global":
                loc_ids = [cat_clean] + sorted(self._descendant_location_ids(cat_clean))
                ph = ",".join("?" for _ in loc_ids)
                clauses.append(f"fm.location_id IN ({ph})")
                params.extend(loc_ids)

            if status_clean and status_clean in VALID_MACHINE_STATUSES:
                clauses.append("fm.status = ?")
                params.append(status_clean)

            if model_clean:
                clauses.append("fm.hardware_model LIKE ? COLLATE NOCASE")
                params.append(f"%{model_clean}%")

            where_sql = ("WHERE " + " AND ".join(clauses)) if clauses else ""
            base_sql = f"""
                SELECT fm.*, l.name AS location_name, l.parent_id AS location_parent_id, l.kind AS location_kind
                FROM fleet_machines fm
                LEFT JOIN locations l ON l.id = fm.location_id
                {where_sql}
                ORDER BY l.name COLLATE NOCASE ASC, fm.hostname COLLATE NOCASE ASC
            """
            rows = [dict(r) for r in self._conn.execute(base_sql, params).fetchall()]

            # Enriquecimento com herança/conformidade e caminho completo (em lote, com cache por localização)
            loc_eff_cache: dict[str, set[str]] = {}
            loc_path_cache: dict[str, str] = {}
            enriched: list[dict[str, Any]] = []
            for r in rows:
                lid = r["location_id"]
                if lid not in loc_eff_cache:
                    resolved_loc = self.resolve_location_effective_softwares(lid)
                    loc_eff_cache[lid] = set(resolved_loc["effective_ids"])
                    chain_names = [c["name"] for c in resolved_loc.get("chain", []) if c["id"] != "global"]
                    loc_path_cache[lid] = " › ".join(chain_names) if chain_names else (r.get("location_name") or "Global (Base do Campus)")
                eff = set(loc_eff_cache[lid])
                r["location_path"] = loc_path_cache[lid]
                overrides = self.get_machine_overrides(r["id"])
                for sid, mode in overrides.items():
                    if mode == "include":
                        eff.add(sid)
                    elif mode == "exclude":
                        eff.discard(sid)

                inst_rows = self._conn.execute(
                    "SELECT software_id, status FROM machine_installed WHERE machine_id = ?",
                    (r["id"],),
                ).fetchall()
                inst_map = {ir["software_id"]: ir["status"] for ir in inst_rows}
                installed_ok = {sid for sid, st in inst_map.items() if st == "instalado"}
                missing = sorted(sid for sid in eff if sid not in installed_ok)
                errors = sorted(sid for sid in eff if inst_map.get(sid) == "erro")

                if errors:
                    comp_state = "error"
                elif missing:
                    comp_state = "missing"
                else:
                    comp_state = "compliant"

                if sw_clean and sw_clean not in eff and sw_clean not in inst_map:
                    continue
                if comp_clean and comp_clean != "all" and comp_state != comp_clean:
                    continue

                r["expected_count"] = len(eff)
                r["installed_count"] = len(eff.intersection(installed_ok))
                r["missing_count"] = len(missing)
                r["error_count"] = len(errors)
                r["missing_ids"] = missing
                r["compliance"] = comp_state
                r["overrides_count"] = len(overrides)
                enriched.append(r)

            # Ordenação server-side antes da paginação
            status_rank = {"installing": 0, "waiting_manual": 1, "online": 2, "sleeping": 3, "offline": 4}
            comp_rank = {"error": 0, "missing": 1, "compliant": 2}

            def _ip_key(ip_str: str) -> tuple[int, tuple[int, ...], str]:
                parts = (ip_str or "").strip().split(".")
                if len(parts) == 4 and all(p.isdigit() for p in parts):
                    return (0, tuple(int(p) for p in parts), ip_str)
                return (1, (), (ip_str or "").lower())

            def _sort_key(item: dict[str, Any]) -> Any:
                h = (item.get("hostname") or "").lower()
                if sort_col == "location":
                    return ((item.get("location_path") or "").lower(), h)
                if sort_col == "ip":
                    return (_ip_key(item.get("ip_address") or ""), h)
                if sort_col == "status":
                    return (status_rank.get(item.get("status") or "offline", 9), h)
                if sort_col == "last_seen":
                    return (item.get("last_seen_at") or "", h)
                if sort_col == "compliance":
                    return (
                        comp_rank.get(item.get("compliance") or "compliant", 9),
                        -int(item.get("missing_count") or 0),
                        h,
                    )
                if sort_col == "installed":
                    return (int(item.get("installed_count") or 0), h)
                return h

            enriched.sort(key=_sort_key, reverse=sort_desc)

            total = len(enriched)
            total_pages = max(1, math.ceil(total / size_num))
            if page_num > total_pages:
                page_num = total_pages
            start = (page_num - 1) * size_num
            page_items = enriched[start : start + size_num]

            status_counts: dict[str, int] = {s: 0 for s in VALID_MACHINE_STATUSES}
            compliance_counts = {"compliant": 0, "missing": 0, "error": 0}
            for item in enriched:
                status_counts[item["status"]] = status_counts.get(item["status"], 0) + 1
                compliance_counts[item["compliance"]] = compliance_counts.get(item["compliance"], 0) + 1

            return {
                "items": page_items,
                "total": total,
                "page": page_num,
                "page_size": size_num,
                "total_pages": total_pages,
                "sort_by": sort_col,
                "sort_dir": "desc" if sort_desc else "asc",
                "facets": {
                    "status_counts": status_counts,
                    "compliance_counts": compliance_counts,
                },
            }

    def list_machines_for_scope(self, scope_type: str, scope_id: str) -> list[dict[str, Any]]:
        """Retorna todas as máquinas de um escopo ('room', 'category' ou 'global') sem limite de paginação (uso interno de deploy)."""
        st = (scope_type or "").strip().lower()
        sid = (scope_id or "").strip()
        with self._lock:
            if st == "room" and sid:
                rows = self._conn.execute(
                    "SELECT * FROM fleet_machines WHERE location_id = ? ORDER BY hostname COLLATE NOCASE ASC",
                    (sid,),
                ).fetchall()
                return [dict(r) for r in rows]
            if st == "category" and sid:
                loc_ids = [sid] + sorted(self._descendant_location_ids(sid))
                ph = ",".join("?" for _ in loc_ids)
                rows = self._conn.execute(
                    f"SELECT * FROM fleet_machines WHERE location_id IN ({ph}) ORDER BY hostname COLLATE NOCASE ASC",
                    loc_ids,
                ).fetchall()
                return [dict(r) for r in rows]
            if st == "global":
                rows = self._conn.execute(
                    "SELECT * FROM fleet_machines ORDER BY hostname COLLATE NOCASE ASC"
                ).fetchall()
                return [dict(r) for r in rows]
            return []

    # ── Importação CSV do OCS Inventory ───────────────────────────────────

    def import_ocs_csv(self, csv_text: str, default_category_id: str = "global") -> dict[str, Any]:
        """Importa inventário exportado do OCS Inventory (.csv com ';' ou ',') criando salas/setores por TAG."""
        raw = (csv_text or "").lstrip("\ufeff").strip()
        if not raw:
            raise ValueError("Arquivo CSV vazio.")

        sample = raw[:2048]
        delimiter = ";" if sample.count(";") >= sample.count(",") else ","
        reader = csv.DictReader(io.StringIO(raw), delimiter=delimiter)
        if not reader.fieldnames:
            raise ValueError("Cabeçalho CSV não reconhecido.")

        def _pick(row: dict[str, Any], candidates: tuple[str, ...]) -> str:
            lowered = {(k or "").strip().lower(): (v or "").strip() for k, v in row.items()}
            for cand in candidates:
                if cand in lowered and lowered[cand]:
                    return lowered[cand]
            for k, v in lowered.items():
                if v and any(cand in k for cand in candidates):
                    return v
            return ""

        imported = 0
        rooms_created = 0
        skipped = 0
        with self._lock:
            existing_locs = {l["name"].lower(): l["id"] for l in self.list_locations()}
            parent_id = default_category_id if self.get_location(default_category_id) else "global"

            for row in reader:
                hostname = _pick(row, ("computer", "name", "hostname", "maquina", "computador"))
                if not hostname:
                    skipped += 1
                    continue
                ip = _pick(row, ("ip address", "ipaddr", "ip", "endereco ip"))
                mac = _pick(row, ("mac", "macaddr", "mac address"))
                tag = _pick(row, ("tag", "room", "sala", "setor", "location", "local", "grupo"))
                manufacturer = _pick(row, ("manufacturer", "fabricante", "smanufacturer"))
                model = _pick(row, ("model", "modelo", "smodel"))
                os_cap = _pick(row, ("os", "osname", "sistema", "operating system"))
                uuid_val = _pick(row, ("uuid", "smbios", "smbios_uuid"))

                loc_id = parent_id
                if tag:
                    key = tag.lower()
                    if key in existing_locs:
                        loc_id = existing_locs[key]
                    else:
                        new_room = self.create_location(tag, "room", parent_id=parent_id)
                        loc_id = new_room["id"]
                        existing_locs[key] = loc_id
                        rooms_created += 1

                self.upsert_machine(
                    {
                        "smbios_uuid": uuid_val,
                        "hostname": hostname,
                        "ip_address": ip,
                        "mac_address": mac,
                        "location_id": loc_id,
                        "manufacturer": manufacturer,
                        "hardware_model": model,
                        "os_caption": os_cap,
                        "status": "offline",
                    }
                )
                imported += 1

        return {"imported": imported, "rooms_created": rooms_created, "skipped": skipped}

    # ── Deployments em Fila Controlada e Auditoria ────────────────────────

    def create_deployment(
        self,
        name: str,
        scope_type: str,
        scope_id: str,
        targets: list[tuple[str, list[str]]],
        max_concurrent: int = 5,
    ) -> dict[str, Any]:
        if not targets:
            raise ValueError("Nenhuma máquina elegível para a implantação.")
        conc = max(1, min(20, int(max_concurrent or 5)))
        dep_id = f"dep_{secrets.token_hex(6)}"
        now = _now_str()
        with self._lock:
            self._conn.execute(
                """
                INSERT INTO fleet_deployments (id, name, scope_type, scope_id, max_concurrent, status, created_at)
                VALUES (?, ?, ?, ?, ?, 'running', ?)
                """,
                (dep_id, name[:160], scope_type[:40], scope_id[:80], conc, now),
            )
            for mid, sw_ids in targets:
                self._conn.execute(
                    """
                    INSERT INTO fleet_deployment_targets (
                        deployment_id, machine_id, software_ids_json, status, updated_at
                    ) VALUES (?, ?, ?, 'queued', ?)
                    """,
                    (dep_id, mid, json.dumps(sw_ids), now),
                )
            # Retenção automática: mantém somente as últimas MAX_DEPLOYMENT_HISTORY implantações no banco
            self._conn.execute(
                """
                DELETE FROM fleet_deployments
                WHERE id NOT IN (
                    SELECT id FROM fleet_deployments
                    ORDER BY created_at DESC, rowid DESC
                    LIMIT ?
                )
                """,
                (MAX_DEPLOYMENT_HISTORY,),
            )
            self._conn.commit()
            return self.get_deployment(dep_id)  # type: ignore[return-value]

    def get_deployment(self, deployment_id: str) -> dict[str, Any] | None:
        with self._lock:
            row = self._conn.execute("SELECT * FROM fleet_deployments WHERE id = ?", (deployment_id,)).fetchone()
            if not row:
                return None
            dep = dict(row)
            t_rows = self._conn.execute(
                """
                SELECT dt.*, fm.hostname, fm.ip_address, fm.agent_port, fm.location_id
                FROM fleet_deployment_targets dt
                JOIN fleet_machines fm ON fm.id = dt.machine_id
                WHERE dt.deployment_id = ?
                ORDER BY fm.hostname COLLATE NOCASE ASC
                """,
                (deployment_id,),
            ).fetchall()
            targets = []
            for tr in t_rows:
                d = dict(tr)
                d["software_ids"] = json.loads(d.pop("software_ids_json", "[]"))
                targets.append(d)
            dep["targets"] = targets
            return dep

    def list_deployments(self, limit: int = 15) -> list[dict[str, Any]]:
        with self._lock:
            rows = self._conn.execute(
                "SELECT id FROM fleet_deployments ORDER BY created_at DESC, rowid DESC LIMIT ?",
                (max(1, min(MAX_DEPLOYMENT_HISTORY, int(limit))),),
            ).fetchall()
            return [self.get_deployment(r["id"]) for r in rows if r]  # type: ignore[misc]

    def clear_deployments(self) -> int:
        """Remove o histórico de implantações da frota (e seus alvos em cascata)."""
        with self._lock:
            cur = self._conn.execute("DELETE FROM fleet_deployments")
            self._conn.commit()
            return int(cur.rowcount or 0)

    def update_deployment_target(
        self,
        deployment_id: str,
        machine_id: str,
        status: str,
        workbench_job_id: str = "",
        error: str = "",
    ) -> None:
        now = _now_str()
        with self._lock:
            self._conn.execute(
                """
                UPDATE fleet_deployment_targets
                SET status = ?,
                    workbench_job_id = CASE WHEN ? != '' THEN ? ELSE workbench_job_id END,
                    error = ?,
                    updated_at = ?
                WHERE deployment_id = ? AND machine_id = ?
                """,
                (status, workbench_job_id, workbench_job_id, (error or "")[:300], now, deployment_id, machine_id),
            )
            remaining = self._conn.execute(
                """
                SELECT COUNT(*) FROM fleet_deployment_targets
                WHERE deployment_id = ? AND status IN ('queued', 'waking', 'running')
                """,
                (deployment_id,),
            ).fetchone()[0]
            if remaining == 0:
                self._conn.execute(
                    "UPDATE fleet_deployments SET status = 'completed', finished_at = ? WHERE id = ?",
                    (now, deployment_id),
                )
            self._conn.commit()

    def record_audit(
        self,
        actor: str,
        action: str,
        target_type: str,
        target_id: str,
        details: str = "",
        source_ip: str = "",
    ) -> None:
        with self._lock:
            self._conn.execute(
                """
                INSERT INTO audit_log (ts, actor, action, target_type, target_id, details, source_ip)
                VALUES (?, ?, ?, ?, ?, ?, ?)
                """,
                (_now_str(), actor[:80], action[:80], target_type[:40], target_id[:120], details[:500], source_ip[:45]),
            )
            self._conn.commit()

    def list_audit_logs(self, limit: int = 50) -> list[dict[str, Any]]:
        with self._lock:
            rows = self._conn.execute(
                "SELECT * FROM audit_log ORDER BY id DESC LIMIT ?",
                (max(1, min(200, int(limit))),),
            ).fetchall()
            return [dict(r) for r in rows]
