#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""Servidor HTTP local com Server-Sent Events (SSE) e API REST do LabSync."""

from __future__ import annotations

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
from urllib.parse import unquote, urlparse

from . import smb_client, software_discovery
from .config import APP_CONFIG, MAX_UPLOAD_BYTES, OUTPUT_DIR, STATIC_DIR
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
from .state import STATE, escanear_destino, executar_lote_downloads

logger = logging.getLogger("labsync.server")


class RequestHandler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"

    def log_message(self, format: str, *args) -> None:
        return

    def _send_json(self, data: dict | list, status: int = HTTPStatus.OK) -> None:
        body = json.dumps(data, ensure_ascii=False).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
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

    STATIC_ROUTES: dict[str, tuple[str, str]] = {
        "/": ("index.html", "text/html; charset=utf-8"),
        "/index.html": ("index.html", "text/html; charset=utf-8"),
        "/styles.css": ("styles.css", "text/css; charset=utf-8"),
        "/app.js": ("app.js", "application/javascript; charset=utf-8"),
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
            static_root = STATIC_DIR.resolve()
            static_file = (static_root / filename).resolve()
            if not static_file.is_relative_to(static_root) or not static_file.exists():
                self.send_error(HTTPStatus.NOT_FOUND, f"{filename} não encontrado")
                return
            body = static_file.read_bytes()
            self.send_response(HTTPStatus.OK)
            self.send_header("Content-Type", content_type)
            self.send_header("Content-Length", str(len(body)))
            self.send_header("Cache-Control", "no-cache")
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

        if parsed.path == "/api/events":
            self.send_response(HTTPStatus.OK)
            self.send_header("Content-Type", "text/event-stream; charset=utf-8")
            self.send_header("Cache-Control", "no-cache")
            self.send_header("Connection", "keep-alive")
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

        self.send_error(HTTPStatus.NOT_FOUND)

    def do_POST(self) -> None:
        parsed = urlparse(self.path)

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
                        sw["padrao_arquivo"] = (data.get("padrao_arquivo") or sw.get("padrao_arquivo") or "").strip()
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


def run_server(host: str = "127.0.0.1", port: int = 8765, open_browser: bool = True) -> None:
    """Inicia o servidor HTTP local com suporte a múltiplas threads e encerramento limpo."""
    STATIC_DIR.mkdir(parents=True, exist_ok=True)
    server = ThreadingHTTPServer((host, port), RequestHandler)
    url = f"http://{host}:{port}"
    logger.info("Interface Web iniciada em %s", url)
    print(f"Interface Web iniciada em {url}")
    print("Pressione Ctrl+C para encerrar.")
    if open_browser:
        threading.Timer(0.6, lambda: webbrowser.open(url)).start()
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        print("\nEncerrando servidor...")
    finally:
        STATE.clear_smb_auth()
        server.server_close()
