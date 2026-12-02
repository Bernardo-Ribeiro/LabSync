#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""Testes do Modo Bancada (sessões, fila de jobs, entrega HTTP de instaladores e scripts)."""

from __future__ import annotations

import json
import tempfile
import threading
import unittest
from http.server import ThreadingHTTPServer
from pathlib import Path
from urllib.error import HTTPError
from urllib.request import Request, urlopen

from labsync.inventory import carregar_catalogo
from labsync.script_generator import gerar_script_ps1
from labsync.server import RequestHandler
from labsync.state import STATE, WORKBENCH
from labsync.workbench import (
    WorkbenchManager,
    gerar_conectar_bancada_bat,
    gerar_script_bancada_ps1,
)


class TestWorkbench(unittest.TestCase):
    def setUp(self) -> None:
        self.catalogo = carregar_catalogo()
        self.maquinas_data = {
            "maquinas": [
                {"id": "dell_optiplex_7070", "nome": "DELL OptiPlex 7070", "descricao": "", "criado_em": ""},
                {"id": "lenovo_11r9s02k00", "nome": "LENOVO 11R9S02K00", "descricao": "", "criado_em": ""},
            ],
            "instalacoes": {},
        }

    def test_geracao_scripts_bancada(self) -> None:
        ps1 = gerar_script_bancada_ps1("http://192.168.10.5:8765", self.catalogo[:5])
        self.assertIn('$ServerUrl = "http://192.168.10.5:8765"', ps1)
        self.assertIn("/api/workbench/register", ps1)
        self.assertIn("/api/workbench/poll", ps1)
        self.assertIn("${jobId}?token=${Token}", ps1)
        self.assertNotIn("$jobId?token=", ps1)
        self.assertIn("-JobId", ps1)
        self.assertIn("-TokenBancada", ps1)
        self.assertIn("-Verb RunAs", ps1)

        bat = gerar_conectar_bancada_bat("http://192.168.10.5:8765")
        self.assertIn('set "LABSYNC_URL=http://192.168.10.5:8765"', bat)
        self.assertIn("irm '%LABSYNC_URL%/bancada' | iex", bat)
        self.assertIn("-Verb RunAs", bat)

        ps1_escape = gerar_script_bancada_ps1(
            "http://192.168.10.5:8765",
            [{"id": "npp", "nome": "Notepad++ (x64)", "check_registry": "", "check_path": ""}],
        )
        self.assertIn(r"reg = 'Notepad\+\+\ \(x64\)'", ps1_escape)

    def test_ps1_instalador_inclui_hooks_bancada(self) -> None:
        itens = self.catalogo[:3]
        ps1 = gerar_script_ps1(itens, "smb://192.168.0.10/Softwares/2027", nome_perfil="bancada_teste")
        for esperado in (
            '[string]$JobId = ""',
            '[string]$TokenBancada = ""',
            "function Send-ProgressoBancada",
            "function Download-InstaladorBancada",
            "/api/workbench/job-progress/${JobId}?token=${TokenBancada}",
            "/api/workbench/job-finish/${JobId}?token=${TokenBancada}",
            'aguardando_manual',
        ):
            self.assertIn(esperado, ps1)
        self.assertNotIn("$JobId?token=", ps1)

    def test_ciclo_completo_manager_sessao_job_e_progresso(self) -> None:
        mgr = WorkbenchManager()
        try:
            sess = mgr.register_session(
                {
                    "hostname": "BANCADA-01",
                    "username": "TI",
                    "manufacturer": "Dell Inc.",
                    "hardware_model": "OptiPlex 7070",
                    "installed_ids": ["7zip"],
                    "detected": {"7zip": "7-Zip 24.09 (x64)"},
                },
                "192.168.10.99",
                self.maquinas_data,
                self.catalogo,
            )
            self.assertEqual(sess["machine_id"], "dell_optiplex_7070")
            self.assertTrue(sess["online"])
            self.assertIn("7zip", self.maquinas_data["instalacoes"]["dell_optiplex_7070"])

            sid = sess["session_id"]
            token = sess["token"]

            # Poll sem comando
            p0 = mgr.poll(sid, token)
            self.assertIsNotNone(p0)
            self.assertIsNone(p0["command"])

            # Cria job com 2 softwares
            itens = [sw for sw in self.catalogo if sw["id"] in ("git", "vscode")]
            with tempfile.TemporaryDirectory() as tmp:
                fake_installer = Path(tmp) / "Git-Setup.exe"
                fake_installer.write_bytes(b"MZ" + b"0" * 2048)

                job, err = mgr.create_install_job(
                    session_id=sid,
                    itens=itens,
                    destino=tmp,
                    file_map={"git": "Git-Setup.exe"},
                    ps1_content="# fake ps1",
                )
                self.assertEqual(err, "")
                self.assertIsNotNone(job)
                jid = job["job_id"]

                # Poll entrega o comando install
                p1 = mgr.poll(sid, token)
                self.assertEqual(p1["command"]["type"], "install")
                self.assertEqual(p1["command"]["job_id"], jid)

                # Busca instalador com token válido vs inválido
                path_bad, _, _, err_bad = mgr.fetch_installer_for_job(jid, "token-errado", "git", None)
                self.assertIsNone(path_bad)
                self.assertIn("token", err_bad.lower())

                path_ok, fname_ok, remove_after, err_ok = mgr.fetch_installer_for_job(jid, token, "git", None)
                self.assertEqual(err_ok, "")
                self.assertEqual(path_ok, fake_installer)
                self.assertEqual(fname_ok, "Git-Setup.exe")
                self.assertFalse(remove_after)

                # Progresso: aguardando_manual -> instalado
                j_man, cancel_req = mgr.record_job_progress(
                    jid,
                    token,
                    {"software_id": "git", "nome": "Git", "estado": "aguardando_manual", "motivo": "Confirme na tela"},
                    self.maquinas_data,
                )
                self.assertFalse(cancel_req)
                self.assertEqual(j_man["status"], "waiting_manual")
                self.assertEqual(j_man["waiting_manual_software"]["software_id"], "git")

                j_ok, _ = mgr.record_job_progress(
                    jid,
                    token,
                    {"software_id": "git", "nome": "Git", "estado": "instalado", "motivo": "Instalado agora"},
                    self.maquinas_data,
                )
                self.assertEqual(j_ok["status"], "running")
                self.assertIsNone(j_ok["waiting_manual_software"])
                self.assertEqual(self.maquinas_data["instalacoes"]["dell_optiplex_7070"]["git"]["status"], "instalado")

                # Finaliza job
                j_fin, resumo = mgr.finish_job(
                    jid,
                    token,
                    {
                        "hostname": "BANCADA-01",
                        "manufacturer": "Dell Inc.",
                        "hardware_model": "OptiPlex 7070",
                        "status_final": "Concluído normalmente",
                        "resultados": [
                            {"software_id": "git", "nome": "Git", "status": "instalado", "exit_code": 0},
                            {"software_id": "vscode", "nome": "VS Code", "status": "nao_instalado", "exit_code": -1},
                        ],
                    },
                    self.maquinas_data,
                    self.catalogo,
                )
                self.assertEqual(j_fin["status"], "completed")
                self.assertEqual(resumo["instalados"], 1)
                self.assertEqual(resumo["nao_instalados"], 1)
        finally:
            mgr.cleanup()

    def test_fluxo_http_e2e_servidor(self) -> None:
        server = ThreadingHTTPServer(("127.0.0.1", 0), RequestHandler)
        port = server.server_address[1]
        base = f"http://127.0.0.1:{port}"
        STATE.server_host = "0.0.0.0"
        STATE.server_port = port
        th = threading.Thread(target=server.serve_forever, daemon=True)
        th.start()

        def http_json(method: str, path: str, body: dict | None = None) -> tuple[int, dict]:
            data = json.dumps(body).encode("utf-8") if body is not None else None
            headers = {"Content-Type": "application/json"} if data is not None else {}
            req = Request(base + path, data=data, headers=headers, method=method)
            try:
                with urlopen(req, timeout=5) as resp:
                    return resp.status, json.loads(resp.read().decode("utf-8"))
            except HTTPError as exc:
                try:
                    return exc.code, json.loads(exc.read().decode("utf-8"))
                finally:
                    exc.close()

        sid = ""
        try:
            # 1. GET /bancada entrega o script PowerShell
            with urlopen(base + "/bancada", timeout=5) as resp:
                self.assertEqual(resp.status, 200)
                script_txt = resp.read().decode("utf-8")
                self.assertIn("/api/workbench/register", script_txt)

            # 2. Registra PC na bancada
            code, reg = http_json(
                "POST",
                "/api/workbench/register",
                {
                    "hostname": "TEST-PC-HTTP",
                    "manufacturer": "TestCorp",
                    "hardware_model": "ModelX",
                    "installed_ids": [],
                },
            )
            self.assertEqual(code, 200)
            sid = reg["session"]["session_id"]
            token = reg["session"]["token"]

            # 3. Inicia job com pasta local contendo instalador
            with tempfile.TemporaryDirectory() as tmp:
                exe = Path(tmp) / "7z2409-x64.exe"
                exe.write_bytes(b"FAKEBIN" * 512)

                code, start = http_json(
                    "POST",
                    "/api/workbench/start-job",
                    {"session_id": sid, "ids": ["7zip"], "destino": tmp},
                )
                self.assertEqual(code, 200)
                jid = start["job"]["job_id"]

                # 4. PC faz poll e recebe comando install
                code, polled = http_json("GET", f"/api/workbench/poll?session_id={sid}&token={token}")
                self.assertEqual(code, 200)
                self.assertEqual(polled["command"]["job_id"], jid)

                # 5. PC baixa o instalador via HTTP do LabSync
                with urlopen(f"{base}/api/workbench/installer/{jid}/7zip?token={token}", timeout=5) as resp:
                    self.assertEqual(resp.status, 200)
                    self.assertEqual(resp.read(), b"FAKEBIN" * 512)

                # 6. Token inválido é recusado com 401
                code_bad, _ = http_json("GET", f"/api/workbench/poll?session_id={sid}&token=invalido")
                self.assertEqual(code_bad, 401)
        finally:
            if sid:
                WORKBENCH.remove_session(sid)
            server.shutdown()
            server.server_close()


if __name__ == "__main__":
    unittest.main()
