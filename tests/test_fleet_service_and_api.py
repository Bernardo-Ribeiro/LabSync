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

from labsync.config import APP_CONFIG
from labsync.fleet_db import FleetDB
from labsync.fleet_dispatcher import WAKE_HMAC_CONTEXT, FleetWakeDispatcher
from labsync.fleet_security import (
    AdminSessionManager,
    NonceCache,
    hash_admin_password,
    sign_payload,
    verify_payload,
)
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
            "$NextHbSeconds",
            "$HbJitterMax",
            "Invoke-AgentSelfUpdate",
            "server->agent:GET:/api/fleet/agent/script",
            "update_agent",
            "Start-ScheduledTask -TaskName 'LabSyncAgent'",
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
        self.assertIn("SecurityProtocolType]::Tls12", ps1)
        self.assertIn("HttpWebRequest", ps1)
        self.assertIn("GetResponseStream", ps1)
        # Não envolve ConvertFrom-Json em @(...) (bug de array aninhado no PowerShell 5.1)
        self.assertNotIn("@([System.Text.Encoding]::UTF8.GetString", ps1)
        self.assertIn("Registry::HKEY_USERS\\*\\Software\\Microsoft\\Windows\\CurrentVersion\\Uninstall", ps1)
        self.assertIn('Send-BootCheckin -ForceFull', ps1)
        self.assertIn('@("wake", "rescan", "update_agent")', ps1)
        self.assertIn("-MultipleInstances IgnoreNew", bat_inst)
        self.assertIn("Stop-ScheduledTask -TaskName 'LabSyncAgent'", bat_inst)
        self.assertIn("$_.ProcessId -ne $PID", bat_inst)
        # Nunca usa \" dentro de powershell -Command "..." no cmd.exe (quebra aspas)
        for line in bat_inst.splitlines():
            if line.strip().lower().startswith("powershell"):
                self.assertNotIn('\\"', line)

    def test_windows_service_https_dns_and_explicit_firewall_ip(self) -> None:
        # Domínio DNS sem firewall_ip deve resolver IPv4 em tempo de instalação no Windows
        bat_dns = gerar_instalador_servico_bat(
            server_url="https://labsync.campus.local",
            fleet_secret="b" * 64,
            agent_port=8766,
        )
        self.assertIn("GetHostAddresses('labsync.campus.local')", bat_dns)
        self.assertIn("-RemoteAddress $ips", bat_dns)

        # Domínio DNS com firewall_ip explícito usa o IPv4 privado diretamente
        bat_ip = gerar_instalador_servico_bat(
            server_url="https://labsync.campus.local",
            fleet_secret="b" * 64,
            agent_port=8766,
            firewall_ip="192.168.10.5",
        )
        self.assertIn("-RemoteAddress '192.168.10.5'", bat_ip)
        self.assertNotIn("GetHostAddresses", bat_ip)

        # firewall_ip público ou inválido deve ser rejeitado
        with self.assertRaises(ValueError):
            gerar_instalador_servico_bat(
                server_url="https://labsync.campus.local",
                fleet_secret="b" * 64,
                firewall_ip="8.8.8.8",
            )

    def test_reverse_proxy_https_disables_loopback_bypass_and_validates_headers(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            old_db = STATE.fleet_db
            old_secret = STATE.fleet_secret
            old_disp = STATE.fleet_dispatcher
            old_trust = STATE.trust_proxy
            old_host = STATE.server_host
            old_token = STATE.fleet_admin_token
            old_hash = STATE.fleet_admin_password_hash
            old_hash_path = STATE.fleet_admin_hash_path
            old_sessions = STATE.fleet_admin_sessions
            old_cfg_url = APP_CONFIG.get("server_url")
            old_cfg_ip = APP_CONFIG.get("server_ip")

            test_db = FleetDB(Path(td) / "fleet.db")
            test_secret = "c" * 64
            test_admin_password = "SenhaTI-LabSync#2026"
            STATE.fleet_db = test_db
            STATE.fleet_secret = test_secret
            STATE.fleet_dispatcher = FleetWakeDispatcher(test_db, test_secret)
            STATE.trust_proxy = True
            STATE.server_host = "127.0.0.1"
            STATE.fleet_admin_hash_path = Path(td) / "fleet_admin.hash"
            STATE.fleet_admin_password_hash = hash_admin_password(test_admin_password, iterations=20_000)
            STATE.fleet_admin_sessions = AdminSessionManager()
            APP_CONFIG["server_url"] = ""
            APP_CONFIG["server_ip"] = ""

            server = ThreadingHTTPServer(("127.0.0.1", 0), RequestHandler)
            port = server.server_address[1]
            base = f"http://127.0.0.1:{port}"
            th = threading.Thread(target=server.serve_forever, daemon=True)
            th.start()
            try:
                proxy_hdrs = {
                    "Host": "labsync.campus.local",
                    "X-Forwarded-Proto": "https",
                    "X-Forwarded-For": "127.0.0.1, 10.50.1.99",
                }

                # 1. Mesmo vindo de 127.0.0.1, trust_proxy=True bloqueia acesso sem autenticação
                req_unauth = Request(f"{base}/api/fleet/locations", headers=proxy_hdrs)
                with self.assertRaises(HTTPError) as ctx_unauth:
                    urlopen(req_unauth)
                self.assertEqual(ctx_unauth.exception.code, 401)
                ctx_unauth.exception.close()

                with urlopen(Request(f"{base}/api/fleet/admin/status", headers=proxy_hdrs)) as r:
                    st = json.loads(r.read().decode())
                    self.assertFalse(st["authenticated"])
                    self.assertFalse(st["local_access"])
                    self.assertTrue(st["requires_login"])

                # 2. Origin http:// em requisição HTTPS deve ser bloqueado (403)
                req_downgrade = Request(
                    f"{base}/api/fleet/admin/login",
                    data=json.dumps({"password": test_admin_password}).encode(),
                    headers={
                        **proxy_hdrs,
                        "Content-Type": "application/json",
                        "Origin": "http://labsync.campus.local",
                        "X-LabSync-UI": "1",
                    },
                    method="POST",
                )
                with self.assertRaises(HTTPError) as ctx_down:
                    urlopen(req_downgrade)
                self.assertEqual(ctx_down.exception.code, 403)
                ctx_down.exception.close()

                # 3. Login HTTPS válido define cookie de sessão Secure (sem Max-Age) e registra o último salto do X-Forwarded-For
                req_login = Request(
                    f"{base}/api/fleet/admin/login",
                    data=json.dumps({"password": test_admin_password}).encode(),
                    headers={
                        **proxy_hdrs,
                        "Content-Type": "application/json",
                        "Origin": "https://labsync.campus.local",
                        "X-LabSync-UI": "1",
                    },
                    method="POST",
                )
                with urlopen(req_login) as r:
                    set_cookie = r.headers.get("Set-Cookie", "")
                    self.assertIn("HttpOnly", set_cookie)
                    self.assertIn("SameSite=Strict", set_cookie)
                    self.assertIn("Secure", set_cookie)
                    self.assertNotIn("Max-Age", set_cookie)
                    cookie_pair = set_cookie.split(";", 1)[0]

                audit = test_db.list_audit_logs(limit=5)
                self.assertTrue(audit)
                self.assertEqual(audit[0]["action"], "admin_login_ok")
                self.assertEqual(audit[0]["source_ip"], "10.50.1.99")

                # 4. Com cookie autenticado, kit do agente usa https://labsync.campus.local e DNS no firewall
                req_kit = Request(
                    f"{base}/api/fleet/agent-kit",
                    data=b"{}",
                    headers={
                        **proxy_hdrs,
                        "Content-Type": "application/json",
                        "Origin": "https://labsync.campus.local",
                        "X-LabSync-UI": "1",
                        "Cookie": cookie_pair,
                    },
                    method="POST",
                )
                with urlopen(req_kit) as r:
                    kit = json.loads(r.read().decode())
                    self.assertEqual(kit["server_url"], "https://labsync.campus.local")
                    self.assertIn("GetHostAddresses('labsync.campus.local')", kit["install_bat"])

                # 5. Estado da bancada reporta URL HTTPS e exposição em rede ativa mesmo escutando em 127.0.0.1
                with urlopen(Request(f"{base}/api/workbench/state", headers=proxy_hdrs)) as r:
                    wb = json.loads(r.read().decode())
                    self.assertEqual(wb["server_url"], "https://labsync.campus.local")
                    self.assertTrue(wb["is_network_exposed"])
            finally:
                server.shutdown()
                server.server_close()
                test_db.close()
                STATE.fleet_db = old_db
                STATE.fleet_secret = old_secret
                STATE.fleet_dispatcher = old_disp
                STATE.trust_proxy = old_trust
                STATE.server_host = old_host
                STATE.fleet_admin_token = old_token
                STATE.fleet_admin_password_hash = old_hash
                STATE.fleet_admin_hash_path = old_hash_path
                STATE.fleet_admin_sessions = old_sessions
                if old_cfg_url is None:
                    APP_CONFIG.pop("server_url", None)
                else:
                    APP_CONFIG["server_url"] = old_cfg_url
                if old_cfg_ip is None:
                    APP_CONFIG.pop("server_ip", None)
                else:
                    APP_CONFIG["server_ip"] = old_cfg_ip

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

                # Comando rescan assinado com HMAC
                ok_scan, err_scan = disp.send_rescan("192.168.10.55", 8766, "pc_1", "https://labsync.campus.local")
                self.assertTrue(ok_scan, err_scan)
                self.assertEqual(len(sent), 2)
                _, _, scan_body = sent[1]
                self.assertEqual(json.loads(scan_body.decode())["action"], "rescan")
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

                # 4. Consulta paginada server-side e logs de console da frota
                with urlopen(f"{base}/api/fleet/machines?room_id={room['id']}&page=1&page_size=10") as r:
                    listed = json.loads(r.read().decode())
                    self.assertEqual(listed["total"], 1)
                    self.assertEqual(listed["items"][0]["hostname"], "LAB10-01")

                with urlopen(f"{base}/api/fleet/logs") as r:
                    flogs = json.loads(r.read().decode())
                    self.assertTrue(flogs["ok"])
                    self.assertTrue(any("LAB10-01" in ln for ln in flogs["logs"]))

                # Sincronização Bancada -> Frota atualiza inventário na máquina correspondente
                synced = test_db.sync_inventory_from_workbench(
                    "LAB10-01",
                    ["git", "vscode"],
                    detected_map={"git": r"C:\Program Files\Git\cmd\git.exe", "vscode": "VS Code"},
                )
                self.assertIsNotNone(synced)
                self.assertEqual(synced["installed_count"], 2)
                det = test_db.resolve_effective_softwares(synced["machine_id"])
                self.assertEqual(det["installed_ids"], ["git", "vscode"])

                # 4b. Pré-verificação de deploy detecta falta de instalador na pasta e bloqueia deploy sem instalador
                test_db.set_location_softwares("global", {"git": "include", "7zip": "include"})
                empty_inst_dir = Path(td) / "instaladores_vazios"
                empty_inst_dir.mkdir()
                req_prev = Request(
                    f"{base}/api/fleet/deploy-preview",
                    data=json.dumps(
                        {
                            "scope_type": "room",
                            "scope_id": room["id"],
                            "destino": str(empty_inst_dir),
                        }
                    ).encode(),
                    headers=ui_hdrs,
                    method="POST",
                )
                with urlopen(req_prev) as r:
                    prev = json.loads(r.read().decode())
                    self.assertTrue(prev["ok"])
                    self.assertEqual(prev["summary"]["available_count"], 0)
                    self.assertEqual(prev["summary"]["unavailable_count"], 1)
                    self.assertEqual(prev["softwares"][0]["id"], "7zip")
                    self.assertFalse(prev["softwares"][0]["available"])

                req_dep_block = Request(
                    f"{base}/api/fleet/deploy",
                    data=json.dumps(
                        {
                            "scope_type": "room",
                            "scope_id": room["id"],
                            "software_ids": ["7zip"],
                            "destino": str(empty_inst_dir),
                        }
                    ).encode(),
                    headers=ui_hdrs,
                    method="POST",
                )
                with self.assertRaises(HTTPError) as ctx_dep:
                    urlopen(req_dep_block)
                self.assertEqual(ctx_dep.exception.code, 400)
                err_payload = json.loads(ctx_dep.exception.read().decode())
                self.assertIn("instalador disponível", err_payload["error"].lower())
                ctx_dep.exception.close()

                # 4c. Limpeza do histórico de implantações via POST /api/fleet/deployments/clear
                test_db.create_deployment("Teste Limpeza", "room", room["id"], [(synced["machine_id"], ["git"])])
                self.assertEqual(len(test_db.list_deployments(limit=10)), 1)
                req_clr = Request(f"{base}/api/fleet/deployments/clear", data=b"{}", headers=ui_hdrs, method="POST")
                with urlopen(req_clr) as r:
                    clr = json.loads(r.read().decode())
                    self.assertTrue(clr["ok"])
                    self.assertEqual(clr["removed"], 1)
                self.assertEqual(test_db.list_deployments(limit=10), [])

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

                # 7. POST /api/fleet/machines/probe sonda máquinas via TCP (com anti-SSRF) e atualiza status
                m_on = test_db.upsert_machine({"hostname": "PROBE-ON", "ip_address": "192.168.10.21", "status": "offline"})
                m_off = test_db.upsert_machine({"hostname": "PROBE-OFF", "ip_address": "192.168.10.22", "status": "sleeping"})

                def fake_prober(ip: str, port_p: int, timeout: float) -> tuple[bool, str]:
                    return (ip == "192.168.10.21", "online" if ip == "192.168.10.21" else "timeout")

                STATE.fleet_dispatcher = FleetWakeDispatcher(test_db, test_secret, tcp_prober=fake_prober)
                req_probe = Request(
                    f"{base}/api/fleet/machines/probe",
                    data=json.dumps({"machine_ids": [m_on["id"], m_off["id"]]}).encode(),
                    headers=ui_hdrs,
                    method="POST",
                )
                with urlopen(req_probe) as r:
                    probe_res = json.loads(r.read().decode())
                    self.assertTrue(probe_res["ok"])
                    self.assertEqual(probe_res["total"], 2)
                    self.assertEqual(probe_res["online"], 1)
                    self.assertEqual(probe_res["offline"], 1)

                self.assertEqual(test_db.get_machine(m_on["id"])["status"], "sleeping")
                self.assertEqual(test_db.get_machine(m_off["id"])["status"], "offline")

                # SSRF bloqueado no probe_machine
                ok_ssrf, msg_ssrf = STATE.fleet_dispatcher.probe_machine("169.254.169.254", 8766)
                self.assertFalse(ok_ssrf)
                self.assertIn("não permitido", msg_ssrf.lower())

                # 8. GET /api/fleet/agent/script assinado com HMAC + update_agent no heartbeat + POST /api/fleet/agent/update
                with urlopen(f"{base}/api/fleet/agent/script?port=8766") as r:
                    ag_bytes = r.read()
                    a_ok, a_err = verify_payload(
                        test_secret,
                        ag_bytes,
                        r.headers.get("X-LabSync-Timestamp", ""),
                        r.headers.get("X-LabSync-Nonce", ""),
                        r.headers.get("X-LabSync-Signature", ""),
                        nonce_cache=NonceCache(),
                        context="server->agent:GET:/api/fleet/agent/script",
                    )
                    self.assertTrue(a_ok, a_err)
                    self.assertTrue(ag_bytes.decode("utf-8").startswith("# LabSync Fleet Agent"))

                import hashlib

                current_hash = hashlib.sha256(ag_bytes).hexdigest()

                # Heartbeat com hash antigo -> servidor pede update_agent=True
                hb_old_body = json.dumps(
                    {"machine_id": m_on["id"], "ip_address": "192.168.10.21", "status": "sleeping", "agent_hash": "0" * 64}
                ).encode("utf-8")
                hb_old_hdrs = sign_payload(test_secret, hb_old_body, context="agent->server:POST:/api/fleet/agent/heartbeat")
                hb_old_hdrs["Content-Type"] = "application/json"
                with urlopen(Request(f"{base}/api/fleet/agent/heartbeat", data=hb_old_body, headers=hb_old_hdrs, method="POST")) as r:
                    hb_old_res = json.loads(r.read().decode())
                    self.assertTrue(hb_old_res.get("update_agent"))

                # Heartbeat com hash atual -> sem update_agent
                hb_cur_body = json.dumps(
                    {"machine_id": m_on["id"], "ip_address": "192.168.10.21", "status": "sleeping", "agent_hash": current_hash}
                ).encode("utf-8")
                hb_cur_hdrs = sign_payload(test_secret, hb_cur_body, context="agent->server:POST:/api/fleet/agent/heartbeat")
                hb_cur_hdrs["Content-Type"] = "application/json"
                with urlopen(Request(f"{base}/api/fleet/agent/heartbeat", data=hb_cur_body, headers=hb_cur_hdrs, method="POST")) as r:
                    hb_cur_res = json.loads(r.read().decode())
                    self.assertFalse(hb_cur_res.get("update_agent", False))

                # POST /api/fleet/agent/update envia action='update_agent' assinado para a máquina
                sent_updates: list[tuple[str, bytes]] = []

                def fake_upd_sender(url: str, headers: dict[str, str], body: bytes, timeout: float) -> tuple[bool, str]:
                    sent_updates.append((url, body))
                    return True, '{"ok":true,"status":"updating"}'

                STATE.fleet_dispatcher = FleetWakeDispatcher(test_db, test_secret, http_sender=fake_upd_sender)
                req_upd = Request(
                    f"{base}/api/fleet/agent/update",
                    data=json.dumps({"machine_id": m_on["id"]}).encode(),
                    headers=ui_hdrs,
                    method="POST",
                )
                with urlopen(req_upd) as r:
                    upd_res = json.loads(r.read().decode())
                    self.assertTrue(upd_res["ok"])
                    self.assertEqual(upd_res["count"], 1)
                self.assertEqual(len(sent_updates), 1)
                self.assertEqual(json.loads(sent_updates[0][1].decode())["action"], "update_agent")

                # 9. Rotas SPA por menu (/downloads, /computadores, /laboratorios, /frota e /bancada com Accept: text/html) + partials resolvidos
                for spa_path in ("/downloads", "/computadores", "/laboratorios", "/frota"):
                    with urlopen(f"{base}{spa_path}") as r:
                        self.assertIn("text/html", r.headers.get("Content-Type", ""))
                        html_body = r.read()
                        self.assertNotIn(b"@include", html_body)
                        for expected_id in (b'id="view-downloads"', b'id="view-maquinas"', b'id="view-bancada"', b'id="view-frota"', b'id="modal-ps1"', b'id="modal-fleet-auth"'):
                            self.assertIn(expected_id, html_body)

                req_bancada_html = Request(f"{base}/bancada", headers={"Accept": "text/html,application/xhtml+xml"})
                with urlopen(req_bancada_html) as r:
                    self.assertIn("text/html", r.headers.get("Content-Type", ""))
                    self.assertIn(b'id="tab-bancada"', r.read())

                # 10. GET /manual serve o manual interativo atualizado
                with urlopen(f"{base}/manual") as r:
                    self.assertIn("text/html", r.headers.get("Content-Type", ""))
                    manual_body = r.read()
                    self.assertIn(b"Manual Interativo do LabSync", manual_body)
                    self.assertIn(b"/laboratorios", manual_body)
            finally:
                server.shutdown()
                server.server_close()
                test_db.close()
                STATE.fleet_db = old_db
                STATE.fleet_secret = old_secret
                STATE.fleet_dispatcher = old_disp


if __name__ == "__main__":
    unittest.main()
