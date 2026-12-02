#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""Testes TDD do dispatcher HMAC /wake, gerador de serviço Windows e endpoints HTTP /api/fleet/*."""

from __future__ import annotations

import base64
import json
import tempfile
import threading
import unittest
from http.server import ThreadingHTTPServer
from pathlib import Path
from urllib.error import HTTPError
from urllib.request import Request, urlopen

from labsync.fleet_db import FleetDB
from labsync.fleet_dispatcher import WAKE_HMAC_CONTEXT, FleetWakeDispatcher
from labsync.fleet_security import NonceCache, sign_payload, verify_payload
from labsync.fleet_windows_service import (
    gerar_agente_servico_ps1,
    gerar_desinstalador_servico_bat,
    gerar_instalador_servico_bat,
)
from labsync.server import RequestHandler
from labsync.state import STATE


class TestFleetServiceAndAPI(unittest.TestCase):
    def test_windows_service_scripts_contain_security_and_jitter(self) -> None:
        # Inclui aspas simples Unicode (\u2019) para validar imunidade a injeção PowerShell
        ps1 = gerar_agente_servico_ps1(
            server_url="http://192.168.10.5:8765",
            catalogo=[
                {"id": "npp", "nome": "Notepad++ (x64)", "check_registry": "", "check_path": ""},
                {"id": "evil", "nome": "Test\u2019; Start-Process calc; #", "check_registry": "", "check_path": ""},
            ],
            agent_port=8766,
            heartbeat_seconds=1200,
        )
        for esperado in (
            "Win32_ComputerSystemProduct",
            "Get-Random -Minimum 15 -Maximum 90",
            "HMACSHA256",
            "HttpListener",
            "/wake/",
            "/api/fleet/agent/checkin",
            "/api/fleet/agent/heartbeat",
            "server->agent:GET:/bancada",
            "server->agent:POST:/wake/",
            "ConvertFrom-Json",
            "FromBase64String",
            "$maxBodyBytes = 65536",
            "C:\\ProgramData\\LabSync\\fleet.secret",
        ):
            self.assertIn(esperado, ps1)
        # Nunca usa irm | iex sem verificação de assinatura
        self.assertNotIn("| iex", ps1)
        # Conteúdo do catálogo está encapsulado em Base64 (sem interpolação direta do nome malicioso)
        self.assertNotIn("Start-Process calc", ps1)
        # Verifica que o fallback regex escapado para Notepad++ está no Base64 JSON
        marker = "$CatalogoChecksB64 = '"
        b64_part = ps1.split(marker, 1)[1].split("'", 1)[0]
        decoded = json.loads(base64.b64decode(b64_part).decode("utf-8"))
        self.assertEqual(decoded[0]["reg"], r"Notepad\+\+\ \(x64\)")

        # Rejeita URL ou segredo com tentativa de injeção
        with self.assertRaises(ValueError):
            gerar_agente_servico_ps1("http://192.168.10.5:8765$(calc)", [])
        with self.assertRaises(ValueError):
            gerar_instalador_servico_bat("http://192.168.10.5:8765", "'; whoami; #")

        bat_inst = gerar_instalador_servico_bat(
            server_url="http://192.168.10.5:8765",
            fleet_secret="a" * 64,
            agent_port=8766,
        )
        for esperado in (
            "New-NetFirewallRule",
            "-RemoteAddress '192.168.10.5'",
            "LocalPort 8766",
            "icacls",
            "*S-1-5-18:(OI)(CI)(F)",
            "*S-1-5-32-544:(OI)(CI)(F)",
            "$env:LABSYNC_SECRET",
            "LabSyncAgent",
        ):
            self.assertIn(esperado, bat_inst)
        # Segredo não aparece dentro da linha de comando do powershell.exe
        for line in bat_inst.splitlines():
            if line.strip().lower().startswith("powershell"):
                self.assertNotIn("a" * 64, line)

        bat_uninst = gerar_desinstalador_servico_bat()
        self.assertIn("Unregister-ScheduledTask", bat_uninst)
        self.assertIn("Remove-NetFirewallRule", bat_uninst)

    def test_wake_dispatcher_blocks_ssrf_and_signs_valid_lan_request(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            db = FleetDB(Path(td) / "fleet.db")
            secret = "f" * 64
            sent: list[tuple[str, dict[str, str], bytes]] = []

            def fake_sender(url: str, headers: dict[str, str], body: bytes, timeout: float) -> tuple[bool, str]:
                sent.append((url, headers, body))
                return True, "ok"

            disp = FleetWakeDispatcher(db, secret, http_sender=fake_sender)
            try:
                # SSRF bloqueado
                ok_bad, err_bad = disp.send_wake("169.254.169.254", 8766, {"deployment_id": "d1"})
                self.assertFalse(ok_bad)
                self.assertIn("não permitido", err_bad.lower())
                self.assertEqual(len(sent), 0)

                # IP privado válido assinado com HMAC + separação de domínio verificável
                ok_good, err_good = disp.send_wake("192.168.10.55", 8766, {"deployment_id": "d1", "machine_id": "pc_1"})
                self.assertTrue(ok_good, err_good)
                self.assertEqual(len(sent), 1)
                url, hdrs, body = sent[0]
                self.assertEqual(url, "http://192.168.10.55:8766/wake/")
                v_ok, v_err = verify_payload(
                    secret,
                    body,
                    hdrs["X-LabSync-Timestamp"],
                    hdrs["X-LabSync-Nonce"],
                    hdrs["X-LabSync-Signature"],
                    nonce_cache=NonceCache(),
                    context=WAKE_HMAC_CONTEXT,
                )
                self.assertTrue(v_ok, v_err)
            finally:
                db.close()

    def test_fleet_http_api_e2e_security_csrf_and_pagination(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            old_db = STATE.fleet_db
            old_secret = STATE.fleet_secret
            old_disp = STATE.fleet_dispatcher
            test_db = FleetDB(Path(td) / "fleet.db")
            test_secret = "e" * 64
            STATE.fleet_db = test_db
            STATE.fleet_secret = test_secret
            STATE.fleet_dispatcher = FleetWakeDispatcher(test_db, test_secret)

            server = ThreadingHTTPServer(("127.0.0.1", 0), RequestHandler)
            port = server.server_address[1]
            base = f"http://127.0.0.1:{port}"
            th = threading.Thread(target=server.serve_forever, daemon=True)
            th.start()
            try:
                # 0. POST administrativo SEM cabeçalho anti-CSRF X-LabSync-UI deve retornar 403
                req_csrf = Request(
                    f"{base}/api/fleet/locations",
                    data=json.dumps({"name": "Evil", "kind": "category"}).encode(),
                    headers={"Content-Type": "application/json"},
                    method="POST",
                )
                with self.assertRaises(HTTPError) as ctx_csrf:
                    urlopen(req_csrf)
                self.assertEqual(ctx_csrf.exception.code, 403)
                ctx_csrf.exception.close()

                # 1. Cria categoria + sala com cabeçalho anti-CSRF válido
                ui_hdrs = {"Content-Type": "application/json", "X-LabSync-UI": "1"}
                req_cat = Request(
                    f"{base}/api/fleet/locations",
                    data=json.dumps({"name": "Bloco B", "kind": "category", "parent_id": "global"}).encode(),
                    headers=ui_hdrs,
                    method="POST",
                )
                with urlopen(req_cat) as r:
                    self.assertEqual(r.headers.get("X-Content-Type-Options"), "nosniff")
                    self.assertEqual(r.headers.get("X-Frame-Options"), "DENY")
                    cat = json.loads(r.read().decode())["location"]

                req_room = Request(
                    f"{base}/api/fleet/locations",
                    data=json.dumps({"name": "Lab 10", "kind": "room", "parent_id": cat["id"]}).encode(),
                    headers=ui_hdrs,
                    method="POST",
                )
                with urlopen(req_room) as r:
                    room = json.loads(r.read().decode())["location"]

                # 2. Check-in SEM assinatura HMAC deve falhar com 401
                bad_body = json.dumps({"smbios_uuid": "U1", "hostname": "LAB10-01"}).encode()
                req_bad = Request(
                    f"{base}/api/fleet/agent/checkin",
                    data=bad_body,
                    headers={"Content-Type": "application/json"},
                    method="POST",
                )
                with self.assertRaises(HTTPError) as ctx:
                    urlopen(req_bad)
                self.assertEqual(ctx.exception.code, 401)
                ctx.exception.close()

                # 2b. Assinatura com contexto errado (reflexão de /wake/) deve falhar com 401
                reflected_hdrs = sign_payload(test_secret, bad_body, context=WAKE_HMAC_CONTEXT)
                reflected_hdrs["Content-Type"] = "application/json"
                req_refl = Request(f"{base}/api/fleet/agent/checkin", data=bad_body, headers=reflected_hdrs, method="POST")
                with self.assertRaises(HTTPError) as ctx_refl:
                    urlopen(req_refl)
                self.assertEqual(ctx_refl.exception.code, 401)
                ctx_refl.exception.close()

                # 3. Check-in COM assinatura HMAC + domínio correto deve passar
                good_body = json.dumps(
                    {
                        "smbios_uuid": "U-LAB10-01",
                        "hostname": "LAB10-01",
                        "ip_address": "10.20.1.11",
                        "mac_address": "AA:BB:CC:11:22:33",
                        "location_id": room["id"],
                        "inventory_hash": "hash1",
                        "installed": [{"software_id": "git", "status": "instalado"}],
                    }
                ).encode()
                sig_headers = sign_payload(test_secret, good_body, context="agent->server:POST:/api/fleet/agent/checkin")
                sig_headers["Content-Type"] = "application/json"
                req_good = Request(f"{base}/api/fleet/agent/checkin", data=good_body, headers=sig_headers, method="POST")
                with urlopen(req_good) as r:
                    res = json.loads(r.read().decode())
                    self.assertTrue(res["ok"])
                    self.assertFalse(res["needs_full_inventory"])

                # 4. Consulta paginada server-side
                with urlopen(f"{base}/api/fleet/machines?room_id={room['id']}&page=1&page_size=10") as r:
                    listed = json.loads(r.read().decode())
                    self.assertEqual(listed["total"], 1)
                    self.assertEqual(listed["items"][0]["hostname"], "LAB10-01")

                # 5. GET /api/fleet/agent-kit é bloqueado (405); apenas POST autenticado retorna o kit
                with self.assertRaises(HTTPError) as ctx_kit_get:
                    urlopen(f"{base}/api/fleet/agent-kit")
                self.assertEqual(ctx_kit_get.exception.code, 405)
                ctx_kit_get.exception.close()

                req_kit = Request(f"{base}/api/fleet/agent-kit", data=b"{}", headers=ui_hdrs, method="POST")
                with urlopen(req_kit) as r:
                    kit = json.loads(r.read().decode())
                    self.assertIn("agent_ps1", kit)
                    self.assertIn("install_bat", kit)
                    self.assertIn("uninstall_bat", kit)

                # 6. GET /bancada retorna cabeçalhos HMAC verificáveis pelo agente
                with urlopen(f"{base}/bancada") as r:
                    bancada_bytes = r.read()
                    b_ok, b_err = verify_payload(
                        test_secret,
                        bancada_bytes,
                        r.headers.get("X-LabSync-Timestamp", ""),
                        r.headers.get("X-LabSync-Nonce", ""),
                        r.headers.get("X-LabSync-Signature", ""),
                        nonce_cache=NonceCache(),
                        context="server->agent:GET:/bancada",
                    )
                    self.assertTrue(b_ok, b_err)
            finally:
                server.shutdown()
                server.server_close()
                test_db.close()
                STATE.fleet_db = old_db
                STATE.fleet_secret = old_secret
                STATE.fleet_dispatcher = old_disp


if __name__ == "__main__":
    unittest.main()
