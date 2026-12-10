#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""Servidor HTTP local com Server-Sent Events (SSE) e API REST do LabSync."""

from __future__ import annotations

import ipaddress
import json
import logging
import queue
import re
import threading
import time
import webbrowser
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any
from urllib.parse import parse_qs, unquote, urlparse

from . import smb_client, software_discovery
from .config import APP_CONFIG, BASE_DIR, FLEET_ADMIN_TOKEN_PATH, MAX_UPLOAD_BYTES, OUTPUT_DIR, STATIC_DIR
from .fleet_api import handle_fleet_get, handle_fleet_post
from .fleet_security import is_loopback_ip, sign_payload, validate_server_url
from .inventory import (
    _slug_maquina,
    aplicar_relatorio_maquina,
    mesclar_planilha_maquinas,
    parsear_log_instalacao,
    salvar_catalogo,
    salvar_maquinas,
)
from .script_generator import gerar_launcher_bat, gerar_script_ps1
from .spreadsheet_parser import analisar_planilha
from .state import (
    STATE,
    WORKBENCH,
    encontrar_instalador_em_lista,
    escanear_destino,
    executar_lote_downloads,
    listar_arquivos_locais,
)
from .workbench import (
    detectar_ip_rede,
    gerar_conectar_bancada_bat,
    gerar_script_bancada_ps1,
)

logger = logging.getLogger("labsync.server")


_HTML_INCLUDE_RE = re.compile(r"<!--\s*@include\s+([a-zA-Z0-9_./-]+)\s*-->")


def _render_html_with_partials(html_file: Path, static_root: Path) -> bytes:
    """Resolve diretivas <!-- @include partials/... --> dentro de STATIC_DIR sem dependências externas."""
    raw = html_file.read_text(encoding="utf-8")

    def _replace(match: re.Match[str]) -> str:
        rel = match.group(1).strip()
        target = (static_root / rel).resolve()
        if not target.is_relative_to(static_root) or not target.is_file():
            logger.warning("Partial HTML não encontrado ou inválido: %s", rel)
            return ""
        return target.read_text(encoding="utf-8")

    return _HTML_INCLUDE_RE.sub(_replace, raw).encode("utf-8")


class RequestHandler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"

    def log_message(self, format: str, *args) -> None:
        return

    def _send_security_headers(self) -> None:
        self.send_header("X-Content-Type-Options", "nosniff")
        self.send_header("X-Frame-Options", "DENY")
        self.send_header("Referrer-Policy", "no-referrer")

    def _send_json(
        self,
        data: dict | list,
        status: int = HTTPStatus.OK,
        extra_headers: dict[str, str] | None = None,
    ) -> None:
        body = json.dumps(data, ensure_ascii=False).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        if extra_headers:
            for k, v in extra_headers.items():
                self.send_header(k, v)
        self._send_security_headers()
        self.end_headers()
        self.wfile.write(body)

    def _read_body(self) -> bytes:
        try:
            length = int(self.headers.get("Content-Length", "0"))
        except ValueError:
            return b""
        if length <= 0:
            return b""
        if length > MAX_UPLOAD_BYTES:
            raise ValueError(f"Arquivo excede o limite máximo permitido ({MAX_UPLOAD_BYTES // (1024 * 1024)} MB).")
        return self.rfile.read(length)

    def _read_json(self) -> dict:
        raw = self._read_body()
        return json.loads(raw.decode("utf-8")) if raw else {}

    def _send_text(
        self,
        text: str,
        content_type: str = "text/plain; charset=utf-8",
        status: int = HTTPStatus.OK,
        download_name: str = "",
        extra_headers: dict[str, str] | None = None,
    ) -> None:
        body = text.encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        if download_name:
            safe_name = download_name.replace('"', "").replace("\r", "").replace("\n", "")
            self.send_header("Content-Disposition", f'attachment; filename="{safe_name}"')
        if extra_headers:
            for k, v in extra_headers.items():
                self.send_header(k, v)
        self._send_security_headers()
        self.end_headers()
        self.wfile.write(body)

    def _is_trusted_proxy_request(self) -> bool:
        if not STATE.trust_proxy:
            return False
        peer_ip = (self.client_address[0] if self.client_address else "") or ""
        return is_loopback_ip(peer_ip)

    def _client_ip(self) -> str:
        peer_ip = (self.client_address[0] if self.client_address else "") or ""
        if self._is_trusted_proxy_request():
            xff = (self.headers.get("X-Forwarded-For") or "").strip()
            if xff:
                # Usa o último IP anexado pelo proxy reverso local (imune a X-Forwarded-For forjado pelo cliente)
                candidate = xff.split(",")[-1].strip()
                if candidate.startswith("::ffff:"):
                    candidate = candidate[7:]
                try:
                    return str(ipaddress.ip_address(candidate))
                except ValueError:
                    pass
        return peer_ip

    def _request_scheme(self) -> str:
        if self._is_trusted_proxy_request():
            xfp = (self.headers.get("X-Forwarded-Proto") or "").strip().lower()
            if xfp:
                proto = xfp.split(",")[-1].strip()
                if proto in ("http", "https"):
                    return proto
        return "http"

    def _server_base_url(self) -> str:
        cfg_url = str(APP_CONFIG.get("server_url") or "").strip().rstrip("/")
        if cfg_url:
            ok_cfg, clean_cfg = validate_server_url(cfg_url)
            if ok_cfg:
                return clean_cfg
        host_hdr = (self.headers.get("Host") or "").strip()
        if host_hdr and not host_hdr.startswith(("127.0.0.1", "localhost", "[::1]")):
            scheme = self._request_scheme()
            ok_hdr, clean_hdr = validate_server_url(f"{scheme}://{host_hdr}")
            if ok_hdr:
                return clean_hdr
        lan_ip = detectar_ip_rede()
        return f"http://{lan_ip}:{STATE.server_port}"

    def _workbench_snapshot_payload(self) -> dict[str, Any]:
        snap = WORKBENCH.snapshot()
        lan_ip = detectar_ip_rede()
        is_exposed = STATE.trust_proxy or STATE.server_host not in ("127.0.0.1", "localhost", "::1")
        snap["server_url"] = self._server_base_url()
        snap["lan_ip"] = lan_ip
        snap["port"] = STATE.server_port
        snap["server_host"] = STATE.server_host
        snap["is_network_exposed"] = is_exposed
        return snap

    def _emit_workbench(self) -> None:
        STATE.emit("workbench_update", self._workbench_snapshot_payload())

    def _send_static_file(self, filename: str, content_type: str) -> None:
        static_root = STATIC_DIR.resolve()
        static_file = (static_root / filename).resolve()
        if not static_file.is_relative_to(static_root) or not static_file.exists():
            self.send_error(HTTPStatus.NOT_FOUND, f"{filename} não encontrado")
            return
        body = (
            _render_html_with_partials(static_file, static_root)
            if content_type.startswith("text/html")
            else static_file.read_bytes()
        )
        self.send_response(HTTPStatus.OK)
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-cache")
        self._send_security_headers()
        self.end_headers()
        self.wfile.write(body)

    STATIC_ROUTES: dict[str, tuple[str, str]] = {
        "/": ("index.html", "text/html; charset=utf-8"),
        "/index.html": ("index.html", "text/html; charset=utf-8"),
        "/downloads": ("index.html", "text/html; charset=utf-8"),
        "/computadores": ("index.html", "text/html; charset=utf-8"),
        "/laboratorios": ("index.html", "text/html; charset=utf-8"),
        "/frota": ("index.html", "text/html; charset=utf-8"),
        "/styles.css": ("styles.css", "text/css; charset=utf-8"),
        "/app.js": ("app.js", "application/javascript; charset=utf-8"),
        "/fleet.js": ("fleet.js", "application/javascript; charset=utf-8"),
        "/favicon.svg": ("favicon.svg", "image/svg+xml"),
        "/assets/labsync-icon.svg": ("assets/labsync-icon.svg", "image/svg+xml"),
        "/assets/labsync-icon-dark.svg": ("assets/labsync-icon-dark.svg", "image/svg+xml"),
        "/assets/labsync-logo-horizontal.svg": ("assets/labsync-logo-horizontal.svg", "image/svg+xml"),
        "/assets/labsync-logo-horizontal-dark.svg": ("assets/labsync-logo-horizontal-dark.svg", "image/svg+xml"),
        "/assets/labsync-logo-vertical.svg": ("assets/labsync-logo-vertical.svg", "image/svg+xml"),
        "/assets/labsync-logo-vertical-dark.svg": ("assets/labsync-logo-vertical-dark.svg", "image/svg+xml"),
    }

    def do_GET(self) -> None:
        parsed = urlparse(self.path)
        if parsed.path in self.STATIC_ROUTES:
            filename, content_type = self.STATIC_ROUTES[parsed.path]
            self._send_static_file(filename, content_type)
            return

        if parsed.path in ("/manual", "/docs/manual-labsync.html"):
            docs_root = (BASE_DIR / "docs").resolve()
            manual_file = (docs_root / "manual-labsync.html").resolve()
            if not manual_file.is_relative_to(docs_root) or not manual_file.is_file():
                self.send_error(HTTPStatus.NOT_FOUND, "Manual não encontrado")
                return
            body = manual_file.read_bytes()
            self.send_response(HTTPStatus.OK)
            self.send_header("Content-Type", "text/html; charset=utf-8")
            self.send_header("Content-Length", str(len(body)))
            self.send_header("Cache-Control", "no-cache")
            self._send_security_headers()
            self.end_headers()
            self.wfile.write(body)
            return

        if parsed.path == "/api/state":
            self._send_json(STATE.snapshot())
            return

        if parsed.path == "/api/machines":
            with STATE.lock:
                self._send_json({
                    "maquinas": STATE.maquinas_data.get("maquinas", []),
                    "instalacoes": STATE.maquinas_data.get("instalacoes", {}),
                })
            return

        if parsed.path in ("/bancada", "/api/workbench/script.ps1"):
            accept_hdr = (self.headers.get("Accept") or "").lower()
            if parsed.path == "/bancada" and "text/html" in accept_hdr:
                self._send_static_file("index.html", "text/html; charset=utf-8")
                return
            with STATE.lock:
                catalogo_copy = list(STATE.catalogo)
            ps1 = gerar_script_bancada_ps1(self._server_base_url(), catalogo_copy)
            sig_headers = sign_payload(
                STATE.fleet_secret,
                ps1.encode("utf-8"),
                context="server->agent:GET:/bancada",
            )
            self._send_text(ps1, content_type="text/plain; charset=utf-8", extra_headers=sig_headers)
            return

        if parsed.path == "/api/workbench/launcher.bat":
            bat = gerar_conectar_bancada_bat(self._server_base_url())
            self._send_text(
                bat,
                content_type="application/octet-stream",
                download_name="Conectar_LabSync.bat",
            )
            return

        if parsed.path == "/api/workbench/state":
            self._send_json(self._workbench_snapshot_payload())
            return

        if parsed.path == "/api/workbench/poll":
            qs = parse_qs(parsed.query)
            session_id = (qs.get("session_id") or [""])[0].strip()
            token = (qs.get("token") or [""])[0].strip()
            res = WORKBENCH.poll(session_id, token)
            if not res:
                self._send_json({"ok": False, "error": "Sessão inválida ou expirada."}, HTTPStatus.UNAUTHORIZED)
                return
            if res.get("command"):
                self._emit_workbench()
            self._send_json(res)
            return

        if parsed.path.startswith("/api/workbench/job-script/"):
            job_id = unquote(parsed.path.removeprefix("/api/workbench/job-script/")).strip("/")
            qs = parse_qs(parsed.query)
            token = (qs.get("token") or [""])[0].strip()
            script_txt = WORKBENCH.get_job_script(job_id, token)
            if script_txt is None:
                self._send_json({"ok": False, "error": "Job ou token inválido."}, HTTPStatus.UNAUTHORIZED)
                return
            self._send_text(script_txt, content_type="text/plain; charset=utf-8")
            return

        if parsed.path.startswith("/api/workbench/installer/"):
            resto = parsed.path.removeprefix("/api/workbench/installer/").strip("/")
            partes = resto.split("/", 1)
            if len(partes) != 2:
                self.send_error(HTTPStatus.BAD_REQUEST, "Caminho de instalador inválido.")
                return
            job_id, sw_id = unquote(partes[0]), unquote(partes[1])
            qs = parse_qs(parsed.query)
            token = (qs.get("token") or [""])[0].strip()
            local_path, fname, remove_after, err = WORKBENCH.fetch_installer_for_job(
                job_id, token, sw_id, STATE.get_smb_auth()
            )
            if err or local_path is None:
                status = HTTPStatus.UNAUTHORIZED if "token" in err.lower() else HTTPStatus.NOT_FOUND
                self._send_json({"ok": False, "error": err or "Instalador não encontrado."}, status)
                return
            try:
                file_size = local_path.stat().st_size
                safe_name = fname.replace('"', "").replace("\r", "").replace("\n", "")
                self.send_response(HTTPStatus.OK)
                self.send_header("Content-Type", "application/octet-stream")
                self.send_header("Content-Length", str(file_size))
                self.send_header("Content-Disposition", f'attachment; filename="{safe_name}"')
                self.send_header("Cache-Control", "no-store")
                self.end_headers()
                with open(local_path, "rb") as fh:
                    while True:
                        chunk = fh.read(512 * 1024)
                        if not chunk:
                            break
                        self.wfile.write(chunk)
            except (BrokenPipeError, ConnectionResetError, OSError):
                pass
            finally:
                if remove_after:
                    local_path.unlink(missing_ok=True)
            return

        if parsed.path == "/api/events":
            self.send_response(HTTPStatus.OK)
            self.send_header("Content-Type", "text/event-stream; charset=utf-8")
            self.send_header("Cache-Control", "no-cache, no-transform")
            self.send_header("Connection", "keep-alive")
            self.send_header("X-Accel-Buffering", "no")
            self._send_security_headers()
            self.end_headers()
            q = STATE.subscribe()
            try:
                self.wfile.write(f"event: ping\ndata: {json.dumps({'ok': True})}\n\n".encode("utf-8"))
                self.wfile.flush()
                while True:
                    try:
                        msg = q.get(timeout=15)
                        self.wfile.write(msg.encode("utf-8"))
                        self.wfile.flush()
                    except queue.Empty:
                        self.wfile.write(b": keepalive\n\n")
                        self.wfile.flush()
            except (BrokenPipeError, ConnectionResetError, OSError):
                pass
            finally:
                STATE.unsubscribe(q)
            return

        if handle_fleet_get(self, parsed):
            return

        self.send_error(HTTPStatus.NOT_FOUND)

    def do_POST(self) -> None:
        parsed = urlparse(self.path)

        if handle_fleet_post(self, parsed):
            return

        if parsed.path == "/api/scan":
            data = self._read_json()
            destino = data.get("destino") or STATE.destino_config
            res = escanear_destino(destino)
            if res.get("ok"):
                status = HTTPStatus.OK
            elif res.get("needs_auth"):
                status = HTTPStatus.UNAUTHORIZED
            else:
                status = HTTPStatus.BAD_REQUEST
            self._send_json(res, status)
            return

        if parsed.path == "/api/smb/auth":
            data = self._read_json()
            destino = data.get("destino") or STATE.destino_config
            smb_info = smb_client.parse_smb_url(destino)
            if not smb_info:
                self._send_json({"ok": False, "error": "O destino informado não é um caminho SMB."}, HTTPStatus.BAD_REQUEST)
                return

            username = (data.get("username") or "").strip()
            password = data.get("password") or ""
            domain = (data.get("domain") or "").strip()
            if not username or not password:
                self._send_json({"ok": False, "error": "Informe usuário e senha da TI."}, HTTPStatus.BAD_REQUEST)
                return

            creds = {"username": username, "password": password, "domain": domain}
            host, share, subpath = smb_info
            res = smb_client.verify_auth_and_write(host, share, subpath, creds)
            if not res.get("ok"):
                STATE.log(f"Falha na autenticação SMB para '{username}': {res.get('error')}")
                self._send_json({"ok": False, "error": res.get("error") or "Credenciais inválidas."}, HTTPStatus.UNAUTHORIZED)
                return

            with STATE.lock:
                STATE.smb_auth = creds
                STATE.destino_config = destino
            STATE.log(f"Sessão SMB autenticada para '{username}' (credenciais mantidas apenas em memória).")
            STATE.emit("status", {"smb_authenticated": True, "smb_username": username})
            self._send_json({"ok": True, "smb_username": username})
            return

        if parsed.path == "/api/smb/logout":
            STATE.clear_smb_auth()
            STATE.log("Sessão SMB encerrada e credenciais removidas da memória.")
            self._send_json({"ok": True})
            return

        if parsed.path == "/api/upload-sheet":
            filename = unquote(self.headers.get("X-Filename", "planilha.ods"))
            conteudo = self._read_body()
            if not conteudo:
                self._send_json({"error": "Arquivo vazio."}, HTTPStatus.BAD_REQUEST)
                return
            try:
                res = analisar_planilha(filename, conteudo, STATE.catalogo)
                STATE.log(
                    f"Planilha '{filename}' analisada: {len(res['detectados'])} softwares detectados, "
                    f"{len(res['duvidas'])} dúvidas, {len(res['nao_catalogados'])} não catalogados."
                )
                self._send_json(res)
            except Exception as exc:
                self._send_json({"error": str(exc)}, HTTPStatus.BAD_REQUEST)
            return

        if parsed.path == "/api/download":
            data = self._read_json()
            destino = data.get("destino") or STATE.destino_config
            if smb_client.parse_smb_url(destino) and not STATE.get_smb_auth():
                self._send_json(
                    {"ok": False, "needs_auth": True, "error": "Autenticação TI necessária para gravar no Samba."},
                    HTTPStatus.UNAUTHORIZED,
                )
                return

            with STATE.lock:
                if STATE.is_running:
                    self._send_json({"error": "Já existe um lote de downloads em andamento."}, HTTPStatus.CONFLICT)
                    return
                STATE.is_running = True
                STATE.cancel_requested = False

            ids = data.get("ids") or [sw["id"] for sw in STATE.catalogo]
            forcar = bool(data.get("forcar_atualizacao", False))
            somente_diretos = bool(data.get("somente_diretos", False))
            github_token = str(data.get("github_token", ""))

            t = threading.Thread(
                target=executar_lote_downloads,
                args=(ids, destino, forcar, somente_diretos, github_token),
                daemon=True,
            )
            t.start()
            self._send_json({"ok": True, "count": len(ids)})
            return

        if parsed.path == "/api/cancel":
            with STATE.lock:
                STATE.cancel_requested = True
            STATE.log("Cancelamento solicitado...")
            self._send_json({"ok": True})
            return

        if parsed.path == "/api/generate-ps1":
            data = self._read_json()
            ids = set(data.get("ids") or [])
            destino = data.get("destino") or STATE.destino_config
            perfil = re.sub(r"[^a-zA-Z0-9_-]+", "_", data.get("perfil") or "personalizado").strip("_") or "personalizado"
            salvar_em_pasta = bool(data.get("salvar_em_pasta", False))

            itens = [sw for sw in STATE.catalogo if not ids or sw["id"] in ids]
            ps1_texto = gerar_script_ps1(itens, destino, nome_perfil=perfil, items_state=STATE.items)
            nome_arquivo = f"instalar_softwares_{perfil.lower()}.ps1"
            bat_filename = f"instalar_softwares_{perfil.lower()}.bat"
            bat_texto = gerar_launcher_bat(nome_arquivo, destino, nome_perfil=perfil)

            saved_path = ""
            saved_smb = ""
            if salvar_em_pasta:
                try:
                    OUTPUT_DIR.mkdir(parents=True, exist_ok=True)
                    alvo_ps1 = OUTPUT_DIR / nome_arquivo
                    alvo_bat = OUTPUT_DIR / bat_filename
                    alvo_ps1.write_text(ps1_texto, encoding="utf-8-sig")
                    alvo_bat.write_text(bat_texto, encoding="ascii", errors="ignore")
                    saved_path = str(alvo_bat)
                    STATE.log(f"Scripts salvos localmente em output/: {alvo_ps1.name} e {alvo_bat.name}")

                    smb_info = smb_client.parse_smb_url(destino)
                    creds = STATE.get_smb_auth() if smb_info else None
                    if smb_info and creds:
                        host, share, _ = smb_info
                        scripts_sub = str(APP_CONFIG.get("scripts_share_subpath", "Scripts")).strip("/\\") or "Scripts"
                        ok1, err1 = smb_client.upload_file(host, share, scripts_sub, creds, alvo_ps1, nome_arquivo, overwrite=True)
                        ok2, err2 = smb_client.upload_file(host, share, scripts_sub, creds, alvo_bat, bat_filename, overwrite=True)
                        if ok1 and ok2:
                            scripts_win = scripts_sub.replace("/", "\\")
                            saved_smb = f"\\\\{host}\\{share}\\{scripts_win}\\{bat_filename}"
                            STATE.log(f"Scripts enviados para o Samba: {saved_smb}")
                        else:
                            STATE.log(f"Aviso ao enviar scripts para o Samba: {err1 or err2}")
                except Exception as exc:
                    self._send_json({"error": f"Erro ao salvar arquivos: {exc}"}, HTTPStatus.INTERNAL_SERVER_ERROR)
                    return

            self._send_json({
                "ok": True,
                "filename": nome_arquivo,
                "content": ps1_texto,
                "bat_filename": bat_filename,
                "bat_content": bat_texto,
                "saved_path": saved_path,
                "saved_smb": saved_smb,
            })
            return

        if parsed.path == "/api/discover":
            data = self._read_json()
            nome = (data.get("nome") or "").strip()
            url_hint = (data.get("url_fallback") or "").strip()
            if not nome:
                self._send_json({"ok": False, "error": "Informe o nome do software."}, HTTPStatus.BAD_REQUEST)
                return
            STATE.log(f"Buscando repositórios e links para '{nome}'...")
            res = software_discovery.descobrir_fontes(nome, url_hint=url_hint)
            encontrados = len(res.get("candidatos") or [])
            melhor = res.get("melhor")
            if melhor:
                fonte_desc = melhor.get("winget_id") or melhor.get("url_fallback") or melhor.get("origem")
                STATE.log(f"Descoberta para '{nome}': {encontrados} opção(ões), melhor: {melhor['origem']} ({fonte_desc}).")
            else:
                STATE.log(f"Nenhuma fonte automática encontrada para '{nome}'.")
            self._send_json(res)
            return

        if parsed.path == "/api/catalog/add":
            data = self._read_json()
            nome = (data.get("nome") or "").strip()
            if not nome:
                self._send_json({"error": "Informe o nome do software."}, HTTPStatus.BAD_REQUEST)
                return

            winget_id = (data.get("winget_id") or "").strip()
            url_fallback = (data.get("url_fallback") or "").strip()
            padrao_arquivo = (data.get("padrao_arquivo") or "").strip()
            fase_ps1 = (data.get("fase_ps1") or "").strip()
            args_ps1 = (data.get("args_ps1") or "").strip()
            check_registry = (data.get("check_registry") or "").strip()
            check_path = (data.get("check_path") or "").strip()
            nota = (data.get("nota") or "").strip()
            auto_discover = data.get("auto_discover", True)
            descoberto = None

            # Se o usuário não informou Winget ID nem URL, detecta automaticamente!
            if auto_discover and not winget_id and not url_fallback:
                STATE.log(f"Detectando automaticamente repositório/link para '{nome}'...")
                disc = software_discovery.descobrir_fontes(nome)
                melhor = disc.get("melhor")
                if melhor:
                    descoberto = melhor
                    winget_id = melhor.get("winget_id", "")
                    url_fallback = melhor.get("url_fallback", "")
                    if not padrao_arquivo:
                        padrao_arquivo = melhor.get("padrao_arquivo", "")
                    if not fase_ps1:
                        fase_ps1 = melhor.get("fase_ps1", "silencioso")
                    if not args_ps1:
                        args_ps1 = melhor.get("args_ps1", "")
                    if not check_registry:
                        check_registry = melhor.get("check_registry", "")
                    if not nota:
                        nota = f"Detectado automaticamente via {melhor['origem']}" + (
                            f" ({melhor['publisher']})" if melhor.get("publisher") else ""
                        ) + "."

            fase_final = fase_ps1 or "silencioso"
            args_final = args_ps1 if args_ps1 else ("" if fase_final in ("portatil", "manual") else "AUTO")

            slug = re.sub(r"[^a-z0-9]+", "_", nome.lower()).strip("_") or f"sw_{int(time.time())}"
            with STATE.lock:
                existentes_ids = {sw["id"] for sw in STATE.catalogo}
                base_slug = slug
                n = 2
                while slug in existentes_ids:
                    slug = f"{base_slug}_{n}"
                    n += 1
                novo = {
                    "id": slug,
                    "nome": nome,
                    "aliases": [nome.lower()],
                    "categoria": data.get("categoria") or "Personalizados",
                    "winget_id": winget_id,
                    "url_fallback": url_fallback,
                    "nome_preferido": "",
                    "filtro": "",
                    "nota": nota or "Adicionado via interface web.",
                    "fase_ps1": fase_final,
                    "padrao_arquivo": padrao_arquivo or f"*{nome.split()[0]}*.exe",
                    "args_ps1": args_final,
                    "create_shortcut": bool(data.get("create_shortcut", True)),
                    "ordem": 99,
                }
                if check_registry:
                    novo["check_registry"] = check_registry
                if check_path:
                    novo["check_path"] = check_path
                shortcut_path = (data.get("shortcut_path") or "").strip()
                if shortcut_path:
                    novo["shortcut_path"] = shortcut_path
                STATE.catalogo.append(novo)
                salvar_catalogo(STATE.catalogo)
                STATE.items[slug] = STATE._default_item_state(novo)
            STATE.log(
                f"Software '{nome}' adicionado ao catálogo"
                + (f" (fonte: {winget_id or url_fallback} | args: {args_final or 'nenhum'})." if (winget_id or url_fallback) else " (manual).")
            )
            self._send_json({"ok": True, "item": novo, "descoberto": descoberto, "catalogo": STATE.catalogo})
            return

        if parsed.path == "/api/catalog/update":
            data = self._read_json()
            sw_id = (data.get("id") or "").strip()
            if not sw_id:
                self._send_json({"ok": False, "error": "ID do software não informado."}, HTTPStatus.BAD_REQUEST)
                return
            alvo = None
            with STATE.lock:
                for sw in STATE.catalogo:
                    if sw["id"] == sw_id:
                        if (data.get("nome") or "").strip():
                            sw["nome"] = data["nome"].strip()
                        sw["winget_id"] = (data.get("winget_id") or "").strip()
                        sw["url_fallback"] = (data.get("url_fallback") or "").strip()
                        sw["fase_ps1"] = (data.get("fase_ps1") or sw.get("fase_ps1") or "silencioso").strip()
                        if "padrao_arquivo" in data:
                            sw["padrao_arquivo"] = (data.get("padrao_arquivo") or "").strip()
                        args_in = (data.get("args_ps1") or "").strip()
                        sw["args_ps1"] = args_in if args_in else ("" if sw["fase_ps1"] in ("portatil", "manual") else "AUTO")
                        sw["nota"] = (data.get("nota") or "").strip()
                        sw["create_shortcut"] = bool(data.get("create_shortcut", sw.get("create_shortcut", True)))
                        chk_reg = (data.get("check_registry") or "").strip()
                        chk_path = (data.get("check_path") or "").strip()
                        sc_path = (data.get("shortcut_path") or "").strip()
                        if chk_reg:
                            sw["check_registry"] = chk_reg
                        else:
                            sw.pop("check_registry", None)
                        if chk_path:
                            sw["check_path"] = chk_path
                        else:
                            sw.pop("check_path", None)
                        if sc_path:
                            sw["shortcut_path"] = sc_path
                        else:
                            sw.pop("shortcut_path", None)
                        alvo = sw
                        break
                if not alvo:
                    self._send_json({"ok": False, "error": "Software não encontrado no catálogo."}, HTTPStatus.NOT_FOUND)
                    return
                salvar_catalogo(STATE.catalogo)
            STATE.log(f"[{alvo['nome']}] Configurações atualizadas no catálogo (fase: {alvo['fase_ps1']}, args: {alvo['args_ps1'] or 'nenhum'}).")
            self._send_json({"ok": True, "item": alvo, "catalogo": STATE.catalogo})
            return

        if parsed.path == "/api/catalog/delete":
            data = self._read_json()
            sw_id = (data.get("id") or "").strip()
            if not sw_id:
                self._send_json({"ok": False, "error": "ID do software não informado."}, HTTPStatus.BAD_REQUEST)
                return
            removido = None
            with STATE.lock:
                nova_lista = []
                for sw in STATE.catalogo:
                    if sw["id"] == sw_id:
                        removido = sw
                    else:
                        nova_lista.append(sw)
                if not removido:
                    self._send_json({"ok": False, "error": "Software não encontrado no catálogo."}, HTTPStatus.NOT_FOUND)
                    return
                STATE.catalogo = nova_lista
                STATE.items.pop(sw_id, None)
                salvar_catalogo(STATE.catalogo)
            STATE.log(f"Software '{removido['nome']}' removido do catálogo.")
            self._send_json({"ok": True, "id": sw_id, "catalogo": STATE.catalogo})
            return

        if parsed.path == "/api/catalog/set-url":
            data = self._read_json()
            sw_id = (data.get("id") or "").strip()
            url = (data.get("url") or "").strip()
            if not sw_id:
                self._send_json({"ok": False, "error": "Software não informado."}, HTTPStatus.BAD_REQUEST)
                return
            if not url.startswith(("http://", "https://")):
                self._send_json({"ok": False, "error": "Informe uma URL válida começando com http:// ou https://."}, HTTPStatus.BAD_REQUEST)
                return

            alvo = None
            with STATE.lock:
                for sw in STATE.catalogo:
                    if sw["id"] == sw_id:
                        sw["url_fallback"] = url
                        sw["preferir_url_fallback"] = True
                        alvo = sw
                        break
                if not alvo:
                    self._send_json({"ok": False, "error": "Software não encontrado no catálogo."}, HTTPStatus.NOT_FOUND)
                    return
                salvar_catalogo(STATE.catalogo)

            STATE.update_item(
                sw_id,
                status="pendente",
                resolved_url=url,
                message="Link de download salvo (pronto para baixar).",
                progress_pct=0,
            )
            STATE.log(f"[{alvo['nome']}] Link de download salvo no catálogo: {url}")
            self._send_json({"ok": True, "item": alvo, "catalogo": STATE.catalogo})
            return

        if parsed.path == "/api/catalog/upload-installer":
            import shutil
            import tempfile
            from .config import EXTENSOES_ARQUIVO

            sw_id = (self.headers.get("X-Software-Id") or "").strip()
            raw_fname = unquote((self.headers.get("X-Filename") or "").strip())
            filename = Path(raw_fname).name.strip()
            destino = unquote((self.headers.get("X-Destino") or "").strip()) or STATE.destino
            force = (self.headers.get("X-Force") or "").strip() in ("1", "true", "yes")
            as_portable = (self.headers.get("X-As-Portable") or "1").strip().lower() not in ("0", "false", "no")

            if not sw_id or not filename:
                self._send_json({"ok": False, "error": "Informe o software e o arquivo a enviar."}, HTTPStatus.BAD_REQUEST)
                return
            ext = Path(filename).suffix.lower()
            if ext not in EXTENSOES_ARQUIVO:
                self._send_json(
                    {"ok": False, "error": f"Extensão '{ext or '(sem extensão)'}' não suportada. Use: {', '.join(EXTENSOES_ARQUIVO)}."},
                    HTTPStatus.BAD_REQUEST,
                )
                return

            with STATE.lock:
                alvo = next((sw for sw in STATE.catalogo if sw["id"] == sw_id), None)
            if not alvo:
                self._send_json({"ok": False, "error": "Software não encontrado no catálogo."}, HTTPStatus.NOT_FOUND)
                return

            smb_info = smb_client.parse_smb_url(destino)
            creds = STATE.get_smb_auth() if smb_info else None
            if smb_info and not creds:
                self._send_json(
                    {"ok": False, "needs_auth": True, "error": "Autentique-se no Samba antes de enviar o arquivo."},
                    HTTPStatus.UNAUTHORIZED,
                )
                return

            try:
                content_len = int(self.headers.get("Content-Length") or "0")
            except ValueError:
                self._send_json({"ok": False, "error": "Cabeçalho Content-Length inválido."}, HTTPStatus.BAD_REQUEST)
                return
            max_installer_bytes = 512 * 1024 * 1024
            if content_len <= 0 or content_len > max_installer_bytes:
                self._send_json(
                    {"ok": False, "error": "Arquivo vazio ou maior que o limite de 512 MB."},
                    HTTPStatus.REQUEST_ENTITY_TOO_LARGE if content_len > max_installer_bytes else HTTPStatus.BAD_REQUEST,
                )
                return

            tmp_path = None
            try:
                with tempfile.NamedTemporaryFile(prefix="labsync_up_", suffix=ext, delete=False) as tf:
                    tmp_path = Path(tf.name)
                    remaining = content_len
                    while remaining > 0:
                        chunk = self.rfile.read(min(256 * 1024, remaining))
                        if not chunk:
                            break
                        tf.write(chunk)
                        remaining -= len(chunk)

                size_bytes = tmp_path.stat().st_size
                if smb_info:
                    host, share, subpath = smb_info
                    ok_up, err_up = smb_client.upload_file(
                        host, share, subpath, creds, tmp_path, filename, overwrite=force
                    )
                    if not ok_up:
                        needs_auth = smb_client.is_auth_error(err_up)
                        self._send_json(
                            {"ok": False, "needs_auth": needs_auth, "error": err_up},
                            HTTPStatus.UNAUTHORIZED if needs_auth else HTTPStatus.BAD_GATEWAY,
                        )
                        return
                else:
                    dest_dir = Path(destino).expanduser()
                    dest_dir.mkdir(parents=True, exist_ok=True)
                    dest_file = dest_dir / filename
                    if dest_file.exists() and not force:
                        self._send_json(
                            {"ok": False, "error": f"O arquivo '{filename}' já existe na pasta (marque 'Forçar atualização' para substituir)."},
                            HTTPStatus.CONFLICT,
                        )
                        return
                    shutil.copy2(tmp_path, dest_file)
            finally:
                if tmp_path and tmp_path.exists():
                    try:
                        tmp_path.unlink()
                    except OSError:
                        pass

            is_archive = ext in (".zip", ".rar", ".7z")
            glob_safe = re.sub(r"[\[\]]", "*", filename)
            with STATE.lock:
                for sw in STATE.catalogo:
                    if sw["id"] == sw_id:
                        sw["nome_preferido"] = filename
                        sw["padrao_arquivo"] = glob_safe
                        if is_archive and as_portable:
                            sw["fase_ps1"] = "portatil"
                            sw["args_ps1"] = ""
                            if not sw.get("portable"):
                                pasta = re.sub(r"[^A-Za-z0-9_-]+", "_", sw["nome"]).strip("_") or sw_id
                                sw["portable"] = {
                                    "tipo": "zip" if ext == ".zip" else "archive",
                                    "destino": f"C:\\Tools\\{pasta}",
                                    "add_path": "",
                                }
                            if "create_shortcut" not in sw:
                                sw["create_shortcut"] = True
                        alvo = sw
                        break
                salvar_catalogo(STATE.catalogo)

            mb = size_bytes / (1024 * 1024)
            STATE.update_item(
                sw_id,
                status="existente",
                filename=filename,
                size_bytes=size_bytes,
                progress_pct=100,
                message=f"Enviado manualmente ({filename}, {mb:.2f} MB).",
            )
            STATE.log(f"[{alvo['nome']}] Arquivo '{filename}' ({mb:.2f} MB) enviado para {destino} e registrado no catálogo.")
            self._send_json({"ok": True, "item": alvo, "filename": filename, "size_bytes": size_bytes, "catalogo": STATE.catalogo})
            return

        if parsed.path == "/api/machines/add":
            data = self._read_json()
            nome = (data.get("nome") or "").strip()
            descricao = (data.get("descricao") or "").strip()
            if not nome:
                self._send_json({"ok": False, "error": "Informe o modelo/nome do computador."}, HTTPStatus.BAD_REQUEST)
                return
            with STATE.lock:
                existentes_nomes = {m["nome"].strip().lower() for m in STATE.maquinas_data["maquinas"]}
                if nome.lower() in existentes_nomes:
                    self._send_json({"ok": False, "error": "Já existe uma máquina cadastrada com esse nome."}, HTTPStatus.CONFLICT)
                    return
                slug = _slug_maquina(nome)
                existentes_ids = {m["id"] for m in STATE.maquinas_data["maquinas"]}
                base_slug = slug
                n = 2
                while slug in existentes_ids:
                    slug = f"{base_slug}_{n}"
                    n += 1
                nova = {
                    "id": slug,
                    "nome": nome,
                    "descricao": descricao,
                    "criado_em": time.strftime("%Y-%m-%d %H:%M:%S"),
                }
                STATE.maquinas_data["maquinas"].append(nova)
                salvar_maquinas(STATE.maquinas_data)
                payload = {
                    "ok": True,
                    "maquina": nova,
                    "maquinas": STATE.maquinas_data["maquinas"],
                    "instalacoes": STATE.maquinas_data["instalacoes"],
                }
            STATE.log(f"Modelo de computador adicionado: {nome}")
            STATE.emit("machine_update", {"maquinas": payload["maquinas"], "instalacoes": payload["instalacoes"]})
            self._send_json(payload)
            return

        if parsed.path == "/api/machines/delete":
            data = self._read_json()
            mid = (data.get("id") or "").strip()
            if not mid:
                self._send_json({"ok": False, "error": "ID da máquina não informado."}, HTTPStatus.BAD_REQUEST)
                return
            with STATE.lock:
                antes = len(STATE.maquinas_data["maquinas"])
                STATE.maquinas_data["maquinas"] = [m for m in STATE.maquinas_data["maquinas"] if m["id"] != mid]
                if len(STATE.maquinas_data["maquinas"]) == antes:
                    self._send_json({"ok": False, "error": "Máquina não encontrada."}, HTTPStatus.NOT_FOUND)
                    return
                STATE.maquinas_data["instalacoes"].pop(mid, None)
                salvar_maquinas(STATE.maquinas_data)
                payload = {
                    "ok": True,
                    "maquinas": STATE.maquinas_data["maquinas"],
                    "instalacoes": STATE.maquinas_data["instalacoes"],
                }
            STATE.log(f"Modelo de computador removido: {mid}")
            STATE.emit("machine_update", {"maquinas": payload["maquinas"], "instalacoes": payload["instalacoes"]})
            self._send_json(payload)
            return

        if parsed.path == "/api/machines/toggle":
            data = self._read_json()
            mid = (data.get("machine_id") or "").strip()
            sw_id = (data.get("software_id") or "").strip()
            status = (data.get("status") or "pendente").strip().lower()
            motivo = (data.get("motivo") or "").strip()
            if status not in ("instalado", "pendente", "erro", "nao_instalado"):
                self._send_json({"ok": False, "error": "Status inválido."}, HTTPStatus.BAD_REQUEST)
                return
            with STATE.lock:
                if not any(m["id"] == mid for m in STATE.maquinas_data["maquinas"]):
                    self._send_json({"ok": False, "error": "Máquina não encontrada."}, HTTPStatus.NOT_FOUND)
                    return
                inst_m = STATE.maquinas_data["instalacoes"].setdefault(mid, {})
                if status == "pendente" and not motivo:
                    inst_m.pop(sw_id, None)
                else:
                    inst_m[sw_id] = {
                        "status": status,
                        "motivo": motivo,
                        "atualizado_em": time.strftime("%Y-%m-%d %H:%M:%S"),
                        "origem": "manual",
                    }
                salvar_maquinas(STATE.maquinas_data)
                payload = {
                    "ok": True,
                    "maquinas": STATE.maquinas_data["maquinas"],
                    "instalacoes": STATE.maquinas_data["instalacoes"],
                }
            STATE.emit("machine_update", {"maquinas": payload["maquinas"], "instalacoes": payload["instalacoes"]})
            self._send_json(payload)
            return

        if parsed.path == "/api/machines/import-sheet":
            filename = unquote(self.headers.get("X-Filename", "planilha.ods"))
            conteudo = self._read_body()
            if not conteudo:
                self._send_json({"ok": False, "error": "Arquivo vazio."}, HTTPStatus.BAD_REQUEST)
                return
            try:
                analise = analisar_planilha(filename, conteudo, STATE.catalogo)
                with STATE.lock:
                    res_merge = mesclar_planilha_maquinas(STATE.maquinas_data, analise)
                    salvar_maquinas(STATE.maquinas_data)
                    payload = {
                        "ok": True,
                        **res_merge,
                        "maquinas": STATE.maquinas_data["maquinas"],
                        "instalacoes": STATE.maquinas_data["instalacoes"],
                    }
                STATE.log(
                    f"Planilha '{filename}' sincronizada em Computadores: "
                    f"+{res_merge['novas_maquinas']} modelo(s), +{res_merge['novas_marcacoes']} marcação(ões)."
                )
                STATE.emit("machine_update", {"maquinas": payload["maquinas"], "instalacoes": payload["instalacoes"]})
                self._send_json(payload)
            except Exception as exc:
                self._send_json({"ok": False, "error": str(exc)}, HTTPStatus.BAD_REQUEST)
            return

        if parsed.path == "/api/machines/import-report":
            filename = unquote(self.headers.get("X-Filename", "relatorio.json"))
            machine_id_override = unquote(self.headers.get("X-Machine-Id", "")).strip()
            conteudo = self._read_body()
            if not conteudo:
                self._send_json({"ok": False, "error": "Arquivo vazio."}, HTTPStatus.BAD_REQUEST)
                return
            try:
                try:
                    texto = conteudo.decode("utf-8-sig")
                except UnicodeDecodeError:
                    texto = conteudo.decode("latin-1")
                texto_strip = texto.lstrip()
                eh_json = filename.lower().endswith(".json") or texto_strip.startswith("{")
                if eh_json:
                    try:
                        dados_rel = json.loads(texto)
                    except json.JSONDecodeError as exc:
                        raise ValueError(f"Arquivo JSON inválido: {exc}") from exc
                    if not isinstance(dados_rel, dict) or "resultados" not in dados_rel:
                        raise ValueError("JSON inválido: campo 'resultados' não encontrado.")
                else:
                    dados_rel = parsear_log_instalacao(texto, STATE.catalogo)
                    if not dados_rel.get("resultados"):
                        raise ValueError("Nenhum software reconhecido no arquivo de log enviado.")

                with STATE.lock:
                    resumo = aplicar_relatorio_maquina(
                        STATE.maquinas_data,
                        STATE.catalogo,
                        dados_rel,
                        origem=f"importação ({Path(filename).name})",
                        machine_id_override=machine_id_override,
                    )
                    salvar_maquinas(STATE.maquinas_data)
                    payload = {
                        **resumo,
                        "filename": filename,
                        "maquinas": STATE.maquinas_data["maquinas"],
                        "instalacoes": STATE.maquinas_data["instalacoes"],
                    }
                STATE.log(
                    f"Relatório '{filename}' importado para '{resumo['maquina']['nome']}' "
                    f"({resumo['hostname'] or 'sem hostname'}): {resumo['instalados']} instalado(s), "
                    f"{resumo['erros']} erro(s), {resumo['nao_instalados']} não instalado(s)."
                )
                STATE.emit("machine_update", {"maquinas": payload["maquinas"], "instalacoes": payload["instalacoes"]})
                self._send_json(payload)
            except Exception as exc:
                self._send_json({"ok": False, "error": str(exc)}, HTTPStatus.BAD_REQUEST)
            return

        if parsed.path == "/api/workbench/register":
            data = self._read_json()
            client_ip = self._client_ip()
            with STATE.lock:
                sess = WORKBENCH.register_session(data, client_ip, STATE.maquinas_data, STATE.catalogo)
                if sess.get("machine_id") and sess.get("installed_ids"):
                    salvar_maquinas(STATE.maquinas_data)
                    mq_payload = {
                        "maquinas": STATE.maquinas_data["maquinas"],
                        "instalacoes": STATE.maquinas_data["instalacoes"],
                    }
                else:
                    mq_payload = None
            STATE.log(
                f"Bancada conectada: {sess['hostname']} ({client_ip}) — {sess['machine_name']} "
                f"({len(sess['installed_ids'])} software(s) já detectados)."
            )
            synced = STATE.fleet_db.sync_inventory_from_workbench(
                sess.get("hostname", ""),
                sess.get("installed_ids") or [],
                detected_map=data.get("detected") if isinstance(data.get("detected"), dict) else None,
                ip_address=client_ip,
            )
            if synced:
                STATE.fleet_log(
                    f"[Bancada → Laboratórios] {synced['hostname']} ({client_ip}): "
                    f"{synced['installed_count']} software(s) sincronizado(s)."
                )
                STATE.emit("fleet_update", {"event": "workbench_sync", "machine_id": synced["machine_id"]})
            if mq_payload:
                STATE.emit("machine_update", mq_payload)
            self._emit_workbench()
            self._send_json({"ok": True, "session": sess})
            return

        if parsed.path == "/api/workbench/scan-result":
            data = self._read_json()
            session_id = str(data.get("session_id") or "").strip()
            token = str(data.get("token") or "").strip()
            with STATE.lock:
                sess = WORKBENCH.update_scan_result(session_id, token, data, STATE.maquinas_data, STATE.catalogo)
                if not sess:
                    self._send_json({"ok": False, "error": "Sessão inválida."}, HTTPStatus.UNAUTHORIZED)
                    return
                if sess.get("machine_id"):
                    salvar_maquinas(STATE.maquinas_data)
                mq_payload = {
                    "maquinas": STATE.maquinas_data["maquinas"],
                    "instalacoes": STATE.maquinas_data["instalacoes"],
                }
            STATE.log(f"Bancada [{sess['hostname']}] scan atualizado: {len(sess['installed_ids'])} software(s) instalados.")
            synced = STATE.fleet_db.sync_inventory_from_workbench(
                sess.get("hostname", ""),
                sess.get("installed_ids") or [],
                detected_map=data.get("detected") if isinstance(data.get("detected"), dict) else None,
            )
            if synced:
                STATE.fleet_log(
                    f"[Bancada → Laboratórios] {synced['hostname']}: "
                    f"inventário atualizado ({synced['installed_count']} software(s))."
                )
                STATE.emit("fleet_update", {"event": "workbench_sync", "machine_id": synced["machine_id"]})
            STATE.emit("machine_update", mq_payload)
            self._emit_workbench()
            self._send_json({"ok": True, "session": sess})
            return

        if parsed.path == "/api/workbench/disconnect":
            data = self._read_json()
            session_id = str(data.get("session_id") or "").strip()
            token = str(data.get("token") or "").strip()
            ok = WORKBENCH.disconnect_session(session_id, token)
            if ok:
                STATE.log(f"PC desconectado da bancada (sessão {session_id}).")
                self._emit_workbench()
            self._send_json({"ok": ok})
            return

        if parsed.path == "/api/workbench/remove":
            data = self._read_json()
            session_id = str(data.get("session_id") or "").strip()
            ok = WORKBENCH.remove_session(session_id)
            self._emit_workbench()
            self._send_json({"ok": ok})
            return

        if parsed.path == "/api/workbench/bind-machine":
            data = self._read_json()
            session_id = str(data.get("session_id") or "").strip()
            machine_id = str(data.get("machine_id") or "").strip()
            with STATE.lock:
                sess = WORKBENCH.bind_machine(session_id, machine_id, STATE.maquinas_data)
            if not sess:
                self._send_json({"ok": False, "error": "Sessão ou modelo não encontrado."}, HTTPStatus.NOT_FOUND)
                return
            self._emit_workbench()
            self._send_json({"ok": True, "session": sess})
            return

        if parsed.path == "/api/workbench/rescan":
            data = self._read_json()
            session_id = str(data.get("session_id") or "").strip()
            ok, err = WORKBENCH.request_rescan(session_id)
            if not ok:
                self._send_json({"ok": False, "error": err}, HTTPStatus.BAD_REQUEST)
                return
            self._emit_workbench()
            self._send_json({"ok": True})
            return

        if parsed.path == "/api/workbench/save-bat-smb":
            destino = str(self._read_json().get("destino") or STATE.destino_config).strip()
            bat_texto = gerar_conectar_bancada_bat(self._server_base_url())
            bat_filename = "Conectar_LabSync.bat"
            try:
                OUTPUT_DIR.mkdir(parents=True, exist_ok=True)
                alvo_bat = OUTPUT_DIR / bat_filename
                alvo_bat.write_text(bat_texto, encoding="ascii", errors="ignore")
                saved_smb = ""
                smb_info = smb_client.parse_smb_url(destino)
                creds = STATE.get_smb_auth() if smb_info else None
                if smb_info and not creds:
                    self._send_json(
                        {"ok": False, "needs_auth": True, "error": "Autentique a TI no Samba para salvar o .bat na pasta Scripts."},
                        HTTPStatus.UNAUTHORIZED,
                    )
                    return
                if smb_info and creds:
                    host, share, _ = smb_info
                    scripts_sub = str(APP_CONFIG.get("scripts_share_subpath", "Scripts")).strip("/\\") or "Scripts"
                    ok_up, err_up = smb_client.upload_file(host, share, scripts_sub, creds, alvo_bat, bat_filename, overwrite=True)
                    if not ok_up:
                        self._send_json({"ok": False, "error": err_up or "Falha ao enviar para o Samba."}, HTTPStatus.BAD_REQUEST)
                        return
                    scripts_win = scripts_sub.replace("/", "\\")
                    saved_smb = f"\\\\{host}\\{share}\\{scripts_win}\\{bat_filename}"
                    STATE.log(f"Launcher de bancada enviado para o Samba: {saved_smb}")
                self._send_json({"ok": True, "saved_path": str(alvo_bat), "saved_smb": saved_smb})
            except Exception as exc:
                self._send_json({"ok": False, "error": str(exc)}, HTTPStatus.INTERNAL_SERVER_ERROR)
            return

        if parsed.path == "/api/workbench/start-job":
            data = self._read_json()
            session_id = str(data.get("session_id") or "").strip()
            ids = list(data.get("ids") or [])
            destino = str(data.get("destino") or STATE.destino_config).strip()
            pular_interativos = bool(data.get("pular_interativos", False))
            forcar_reinstalacao = bool(data.get("forcar_reinstalacao", False))

            smb_info = smb_client.parse_smb_url(destino)
            creds = STATE.get_smb_auth() if smb_info else None
            if smb_info and not creds:
                self._send_json(
                    {
                        "ok": False,
                        "needs_auth": True,
                        "error": "Autentique a TI no Samba para o LabSync entregar os instaladores ao PC da bancada.",
                    },
                    HTTPStatus.UNAUTHORIZED,
                )
                return

            with STATE.lock:
                itens = [sw for sw in STATE.catalogo if not ids or sw["id"] in set(ids)]
                items_state_copy = {k: dict(v) for k, v in STATE.items.items()}

            if not itens:
                self._send_json({"ok": False, "error": "Nenhum software selecionado para instalar."}, HTTPStatus.BAD_REQUEST)
                return

            # Garante o mapeamento real dos arquivos na pasta/Samba mesmo sem scan prévio
            arquivos_origem: list[tuple[str, int]] = []
            if smb_info:
                host, share, subpath = smb_info
                res_ls = smb_client.list_files(host, share, subpath, creds=creds)
                if res_ls.get("needs_auth"):
                    STATE.clear_smb_auth()
                    self._send_json(
                        {"ok": False, "needs_auth": True, "error": res_ls.get("error") or "Credenciais SMB expiradas."},
                        HTTPStatus.UNAUTHORIZED,
                    )
                    return
                if not res_ls.get("ok"):
                    self._send_json(
                        {"ok": False, "error": res_ls.get("error") or "Falha ao listar instaladores no Samba."},
                        HTTPStatus.BAD_REQUEST,
                    )
                    return
                arquivos_origem = res_ls.get("files") or []
            else:
                arquivos_origem = listar_arquivos_locais(Path(destino).expanduser())

            file_map: dict[str, str] = {}
            for sw in itens:
                sw_id = sw["id"]
                fname = (items_state_copy.get(sw_id) or {}).get("filename", "")
                if not fname or not any(fn == fname for fn, _ in arquivos_origem):
                    arq = encontrar_instalador_em_lista(arquivos_origem, sw)
                    fname = arq[0] if arq else ""
                if fname:
                    file_map[sw_id] = fname
                    items_state_copy.setdefault(sw_id, {})["filename"] = fname

            snap_wb = WORKBENCH.snapshot()
            sess_info = next((s for s in snap_wb["sessions"] if s["session_id"] == session_id), None)
            perfil = re.sub(r"[^a-zA-Z0-9_-]+", "_", (sess_info or {}).get("machine_name") or "bancada").strip("_") or "bancada"
            ps1_texto = gerar_script_ps1(itens, destino, nome_perfil=perfil, items_state=items_state_copy)

            job, err = WORKBENCH.create_install_job(
                session_id=session_id,
                itens=itens,
                destino=destino,
                file_map=file_map,
                ps1_content=ps1_texto,
                pular_interativos=pular_interativos,
                forcar_reinstalacao=forcar_reinstalacao,
            )
            if err or not job:
                self._send_json({"ok": False, "error": err or "Não foi possível iniciar o job."}, HTTPStatus.BAD_REQUEST)
                return

            STATE.log(f"Instalação remota iniciada na bancada [{job['hostname']}] ({job['total']} software(s)).")
            self._emit_workbench()
            self._send_json({"ok": True, "job": job})
            return

        if parsed.path == "/api/workbench/cancel-job":
            data = self._read_json()
            job_id = str(data.get("job_id") or "").strip()
            ok, err = WORKBENCH.cancel_job(job_id)
            if not ok:
                self._send_json({"ok": False, "error": err}, HTTPStatus.NOT_FOUND)
                return
            STATE.log(f"Cancelamento solicitado para o job da bancada {job_id}.")
            self._emit_workbench()
            self._send_json({"ok": True})
            return

        if parsed.path.startswith("/api/workbench/job-progress/"):
            job_id = unquote(parsed.path.removeprefix("/api/workbench/job-progress/")).strip("/")
            qs = parse_qs(parsed.query)
            token = (qs.get("token") or [""])[0].strip()
            data = self._read_json()
            with STATE.lock:
                job, cancel_req = WORKBENCH.record_job_progress(job_id, token, data, STATE.maquinas_data)
                if not job:
                    self._send_json({"ok": False, "error": "Job ou token inválido."}, HTTPStatus.UNAUTHORIZED)
                    return
                estado = str(data.get("estado") or "").strip().lower()
                if estado in ("instalado", "erro", "nao_instalado"):
                    salvar_maquinas(STATE.maquinas_data)
                    mq_payload = {
                        "maquinas": STATE.maquinas_data["maquinas"],
                        "instalacoes": STATE.maquinas_data["instalacoes"],
                    }
                else:
                    mq_payload = None
            if data.get("log"):
                STATE.log(f"[Bancada {job['hostname']}] {data['log']}")
            if mq_payload:
                STATE.emit("machine_update", mq_payload)
            self._emit_workbench()
            self._send_json({"ok": True, "cancel": cancel_req})
            return

        if parsed.path.startswith("/api/workbench/job-finish/"):
            job_id = unquote(parsed.path.removeprefix("/api/workbench/job-finish/")).strip("/")
            qs = parse_qs(parsed.query)
            token = (qs.get("token") or [""])[0].strip()
            data = self._read_json()
            with STATE.lock:
                job, resumo = WORKBENCH.finish_job(job_id, token, data, STATE.maquinas_data, STATE.catalogo)
                if not job:
                    self._send_json({"ok": False, "error": "Job ou token inválido."}, HTTPStatus.UNAUTHORIZED)
                    return
                if resumo:
                    salvar_maquinas(STATE.maquinas_data)
                mq_payload = {
                    "maquinas": STATE.maquinas_data["maquinas"],
                    "instalacoes": STATE.maquinas_data["instalacoes"],
                }
            STATE.log(
                f"Bancada [{job['hostname']}] finalizada ({job['status_final']}): "
                f"{job['instalados']} instalado(s), {job['erros']} erro(s), {job['nao_instalados']} ausente(s)."
            )
            STATE.emit("machine_update", mq_payload)
            self._emit_workbench()
            self._send_json({"ok": True, "job": job, "resumo": resumo})
            return

        if parsed.path == "/api/machines/report":
            # Endpoint para o script .ps1/.bat enviar relatório automático das instalações da máquina
            data = self._read_json()
            try:
                with STATE.lock:
                    resumo = aplicar_relatorio_maquina(
                        STATE.maquinas_data,
                        STATE.catalogo,
                        data,
                        origem="script",
                    )
                    salvar_maquinas(STATE.maquinas_data)
                    payload = {
                        **resumo,
                        "maquinas": STATE.maquinas_data["maquinas"],
                        "instalacoes": STATE.maquinas_data["instalacoes"],
                    }
                STATE.log(
                    f"Relatório recebido de '{resumo['maquina']['nome']}' ({resumo['hostname'] or 'sem hostname'}): "
                    f"{resumo['instalados']} instalado(s), {resumo['erros']} erro(s), {resumo['nao_instalados']} não instalado(s)."
                )
                STATE.emit("machine_update", {"maquinas": payload["maquinas"], "instalacoes": payload["instalacoes"]})
                self._send_json(payload)
            except ValueError as exc:
                self._send_json({"ok": False, "error": str(exc)}, HTTPStatus.BAD_REQUEST)
            return

        self.send_error(HTTPStatus.NOT_FOUND)


def run_server(
    host: str = "0.0.0.0",
    port: int = 8765,
    open_browser: bool = True,
    trust_proxy: bool | None = None,
) -> None:
    """Inicia o servidor HTTP local/LAN com suporte a múltiplas threads e encerramento limpo."""
    STATIC_DIR.mkdir(parents=True, exist_ok=True)
    STATE.server_host = host
    STATE.server_port = port
    if trust_proxy is not None:
        STATE.trust_proxy = bool(trust_proxy)
    server = ThreadingHTTPServer((host, port), RequestHandler)
    local_host = "127.0.0.1" if host in ("0.0.0.0", "", "::") else host
    local_url = f"http://{local_host}:{port}"
    lan_ip = detectar_ip_rede()
    lan_url = f"http://{lan_ip}:{port}"
    logger.info("Interface Web iniciada em %s (rede: %s, trust_proxy=%s)", local_url, lan_url, STATE.trust_proxy)
    print(f"Interface Web local:        {local_url}")
    if STATE.trust_proxy:
        cfg_url = str(APP_CONFIG.get("server_url") or "").strip().rstrip("/")
        print(f"Modo Proxy Reverso:         ATIVO (X-Forwarded-For/Proto confiáveis de localhost)")
        if cfg_url:
            print(f"URL externa (Apache):       {cfg_url}")
        print(f"Token Admin TI (Laboratórios): {FLEET_ADMIN_TOKEN_PATH} (obrigatório em todas as sessões)")
    elif host in ("0.0.0.0", "", "::"):
        print(f"Acesso na rede (Bancada):   {lan_url}")
        print(f"Comando no PC da bancada:   irm {lan_url}/bancada | iex")
        print(f"Token Admin TI (Laboratórios): {FLEET_ADMIN_TOKEN_PATH} (exigido fora de localhost)")
    else:
        print("Aviso: servidor escutando apenas localmente. Use --host 0.0.0.0 ou --trust-proxy atrás do Apache.")
    print("Pressione Ctrl+C para encerrar.")
    if open_browser:
        threading.Timer(0.6, lambda: webbrowser.open(local_url)).start()
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        print("\nEncerrando servidor...")
    finally:
        STATE.clear_smb_auth()
        WORKBENCH.cleanup()
        STATE.fleet_db.close()
        server.server_close()
