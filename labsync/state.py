#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""Estado thread-safe da aplicação, varredura SMB/local e motor de downloads com SSE."""

from __future__ import annotations

import atexit
import concurrent.futures
import fnmatch
import hashlib
import hmac
import json
import logging
import os
import queue
import re
import tempfile
import threading
import time
from pathlib import Path
from typing import Any
from urllib.error import HTTPError, URLError
from urllib.parse import unquote, urlparse

from . import downloader as engine
from . import smb_client
from .config import (
    APP_CONFIG,
    CONFIG_PADRAO,
    EXTENSOES_ARQUIVO,
    FLEET_ADMIN_HASH_PATH,
    FLEET_ADMIN_TOKEN_PATH,
    FLEET_DB_PATH,
    FLEET_SECRET_PATH,
)
from .fleet_db import FleetDB
from .fleet_dispatcher import FleetWakeDispatcher
from .fleet_security import (
    AdminSessionManager,
    NonceCache,
    ensure_fleet_secret,
    load_admin_password_hash,
    verify_admin_password,
)
from .inventory import carregar_catalogo, carregar_maquinas, salvar_catalogo
from .workbench import WorkbenchManager, detectar_ip_rede

logger = logging.getLogger("labsync.state")


class AppState:
    def __init__(self) -> None:
        self.lock = threading.RLock()
        self.catalogo = carregar_catalogo()
        self.maquinas_data = carregar_maquinas(self.catalogo)
        self.destino_config = APP_CONFIG.get("default_destino", engine.DESTINO_PADRAO)
        self.destino_resolvido = ""
        self.destino_erro = ""
        self.is_running = False
        self.cancel_requested = False
        self.logs: list[str] = []
        self.fleet_logs: list[str] = []
        self.items: dict[str, dict] = {}
        self.subscribers: list[queue.Queue] = []
        self.smb_auth: dict | None = None
        self.server_host: str = "0.0.0.0"
        self.server_port: int = 8765
        self.trust_proxy: bool = bool(APP_CONFIG.get("trust_proxy", False))
        self.fleet_db = FleetDB(FLEET_DB_PATH)
        self.fleet_secret = ensure_fleet_secret(FLEET_SECRET_PATH)
        cfg_admin_tok = str(APP_CONFIG.get("fleet_admin_token") or "").strip()
        self.fleet_admin_token = cfg_admin_tok if len(cfg_admin_tok) >= 16 else ensure_fleet_secret(FLEET_ADMIN_TOKEN_PATH)
        self.fleet_admin_hash_path: Path = FLEET_ADMIN_HASH_PATH
        self.fleet_admin_password_hash: str = str(APP_CONFIG.get("fleet_admin_password_hash") or "").strip()
        self.fleet_admin_sessions = AdminSessionManager()
        self.fleet_nonce_cache = NonceCache(ttl_seconds=120)
        self.fleet_dispatcher = FleetWakeDispatcher(self.fleet_db, self.fleet_secret)
        self._init_items()

    def clear_smb_auth(self) -> None:
        with self.lock:
            if self.smb_auth:
                self.smb_auth["password"] = ""
                self.smb_auth["username"] = ""
                self.smb_auth = None
        self.emit("status", {"smb_authenticated": False, "smb_username": ""})

    def get_smb_auth(self) -> dict | None:
        with self.lock:
            return dict(self.smb_auth) if self.smb_auth else None

    def _active_admin_password_hash(self) -> str:
        if self.fleet_admin_password_hash:
            return self.fleet_admin_password_hash
        return load_admin_password_hash(self.fleet_admin_hash_path)

    def has_admin_password(self) -> bool:
        if self._active_admin_password_hash():
            return True
        env_pw = os.environ.get("LABSYNC_ADMIN_PASSWORD", "")
        cfg_pw = str(APP_CONFIG.get("fleet_admin_password") or "")
        return len(env_pw) >= 8 or len(cfg_pw) >= 8

    def verify_admin_credential(self, credential: str) -> bool:
        """Valida senha administrativa (hash PBKDF2) ou, na ausência dela, o token legado."""
        if not credential:
            return False
        pw_hash = self._active_admin_password_hash()
        if pw_hash:
            return verify_admin_password(credential, pw_hash)
        env_pw = os.environ.get("LABSYNC_ADMIN_PASSWORD", "")
        if len(env_pw) >= 8:
            return hmac.compare_digest(credential, env_pw)
        cfg_pw = str(APP_CONFIG.get("fleet_admin_password") or "")
        if len(cfg_pw) >= 8:
            return hmac.compare_digest(credential, cfg_pw)
        return bool(self.fleet_admin_token) and hmac.compare_digest(credential.strip(), self.fleet_admin_token)

    def _init_items(self) -> None:
        for sw in self.catalogo:
            self.items.setdefault(sw["id"], self._default_item_state(sw))

    @staticmethod
    def _default_item_state(sw: dict) -> dict:
        eh_manual_puro = not sw.get("winget_id") and not sw.get("url_fallback")
        return {
            "id": sw["id"],
            "status": "manual" if eh_manual_puro else "pendente",
            "message": sw.get("nota", "") if eh_manual_puro else "Aguardando verificação.",
            "progress_pct": 0,
            "downloaded_mb": 0.0,
            "total_mb": 0.0,
            "filename": "",
            "file_size_mb": 0.0,
            "resolved_url": sw.get("url_fallback", ""),
            "origin": "",
            "sha256_ok": False,
        }

    def subscribe(self) -> queue.Queue:
        q: queue.Queue = queue.Queue(maxsize=200)
        with self.lock:
            self.subscribers.append(q)
        return q

    def unsubscribe(self, q: queue.Queue) -> None:
        with self.lock:
            if q in self.subscribers:
                self.subscribers.remove(q)

    def emit(self, event_type: str, payload: dict) -> None:
        msg = f"event: {event_type}\ndata: {json.dumps(payload, ensure_ascii=False)}\n\n"
        with self.lock:
            mortos = []
            for q in self.subscribers:
                try:
                    q.put_nowait(msg)
                except queue.Full:
                    mortos.append(q)
            for q in mortos:
                self.subscribers.remove(q)

    def log(self, texto: str) -> None:
        linha = f"[{time.strftime('%H:%M:%S')}] {texto}"
        with self.lock:
            self.logs.append(linha)
            if len(self.logs) > 350:
                self.logs = self.logs[-350:]
        self.emit("log", {"line": linha})

    def fleet_log(self, texto: str) -> None:
        linha = f"[{time.strftime('%H:%M:%S')}] {texto}"
        with self.lock:
            self.fleet_logs.append(linha)
            if len(self.fleet_logs) > 250:
                self.fleet_logs = self.fleet_logs[-250:]
        self.emit("fleet_log", {"line": linha})

    def update_item(self, sw_id: str, **kwargs) -> None:
        with self.lock:
            st = self.items.setdefault(sw_id, {"id": sw_id})
            st.update(kwargs)
            snapshot = dict(st)
        self.emit("item", snapshot)

    def snapshot(self) -> dict:
        with self.lock:
            counts = {"existente": 0, "ok": 0, "baixando": 0, "manual": 0, "falha": 0, "pendente": 0}
            for st in self.items.values():
                s = st.get("status", "pendente")
                if s in ("existente",):
                    counts["existente"] += 1
                elif s in ("ok",):
                    counts["ok"] += 1
                elif s in ("baixando", "resolvendo"):
                    counts["baixando"] += 1
                elif s == "manual":
                    counts["manual"] += 1
                elif s == "falha":
                    counts["falha"] += 1
                else:
                    counts["pendente"] += 1
            return {
                "catalogo": self.catalogo,
                "items": self.items,
                "app_title": APP_CONFIG.get("app_title", CONFIG_PADRAO["app_title"]),
                "default_profile": APP_CONFIG.get("default_profile", CONFIG_PADRAO["default_profile"]),
                "scripts_share_subpath": APP_CONFIG.get("scripts_share_subpath", "Scripts"),
                "destino_config": self.destino_config,
                "destino_resolvido": self.destino_resolvido,
                "destino_erro": self.destino_erro,
                "is_running": self.is_running,
                "smb_authenticated": bool(self.smb_auth),
                "smb_username": self.smb_auth.get("username", "") if self.smb_auth else "",
                "server_host": self.server_host,
                "server_port": self.server_port,
                "lan_ip": detectar_ip_rede(),
                "logs": self.logs[-120:],
                "counts": counts,
            }


STATE = AppState()
atexit.register(STATE.fleet_db.close)
WORKBENCH = WorkbenchManager()


def encontrar_instalador_em_lista(arquivos: list[tuple[str, int]], sw: dict) -> tuple[str, int] | None:
    """Verifica por nome preferido, arquivos já memorizados, prefixo/token ou padrão glob em [(nome, tamanho)]."""
    nome_software = sw["nome"]
    nome_preferido = sw.get("nome_preferido", "")
    padrao = (sw.get("padrao_arquivo") or "").strip().lower()
    conhecidos = {n.lower() for n in sw.get("arquivos_conhecidos", []) if n}
    if nome_preferido:
        conhecidos.add(nome_preferido.lower())

    if conhecidos:
        for fname, fsize in arquivos:
            if fsize <= 1024:
                continue
            sem_prefixo_nome = re.sub(r"^\d+(?:\.\d+)*[\s._-]*", "", fname)
            if fname.lower() in conhecidos or sem_prefixo_nome.lower() in conhecidos:
                return fname, fsize

    tokens = [re.sub(r"[^a-z0-9]", "", nome_software.lower())]
    for al in sw.get("aliases", []):
        t = re.sub(r"[^a-z0-9]", "", al.lower())
        if len(t) >= 5 and t not in tokens:
            tokens.append(t)

    for fname, fsize in arquivos:
        if fsize <= 1024:
            continue
        p = Path(fname)
        if p.suffix.lower() not in EXTENSOES_ARQUIVO:
            continue
        sem_prefixo_stem = re.sub(r"^\d+(?:\.\d+)*[\s._-]*", "", p.stem)
        arq_token = re.sub(r"[^a-z0-9]", "", sem_prefixo_stem.lower())
        for tk in tokens:
            if len(tk) >= 4 and arq_token.startswith(tk):
                return fname, fsize
        if padrao and fnmatch.fnmatch(fname.lower(), padrao):
            return fname, fsize
    return None


def memorizar_arquivo_software(sw_id: str, filename: str) -> None:
    """Memoriza no catálogo o nome real do instalador baixado/detectado para reconhecê-lo em futuras verificações."""
    if not filename or Path(filename).suffix.lower() not in EXTENSOES_ARQUIVO:
        return
    with STATE.lock:
        sw = next((x for x in STATE.catalogo if x["id"] == sw_id), None)
        if not sw:
            return
        if encontrar_instalador_em_lista([(filename, 100_000)], sw):
            return
        lista = sw.setdefault("arquivos_conhecidos", [])
        if filename.lower() not in {n.lower() for n in lista}:
            lista.append(filename)
            salvar_catalogo(STATE.catalogo)


def listar_arquivos_locais(destino: Path) -> list[tuple[str, int]]:
    if not destino.is_dir():
        return []
    return [(e.name, e.stat().st_size) for e in destino.iterdir() if e.is_file()]


def _verificar_fonte_web_item(sw: dict, arquivos: list[tuple[str, int]]) -> dict:
    url = sw.get("url_fallback", "")
    filtro = sw.get("filtro", "")
    nota = sw.get("nota", "")
    try:
        tipo, res, _ = engine.resolver_pagina(url, False, filtro)
        if tipo in ("direct", "candidate") and res:
            remote_name = engine.nome_seguro(unquote(Path(urlparse(res).path).name))
            ja_remoto = next(
                ((fn, sz) for fn, sz in arquivos if fn.lower() == remote_name.lower() and sz > 1024),
                None,
            )
            if ja_remoto:
                ex_nome, ex_size = ja_remoto
                memorizar_arquivo_software(sw["id"], ex_nome)
                size_mb = round(ex_size / 1048576, 2)
                return {
                    "status": "existente",
                    "message": f"Presente na pasta ({ex_nome}, {size_mb:.2f} MB)",
                    "filename": ex_nome,
                    "file_size_mb": size_mb,
                    "progress_pct": 100,
                    "resolved_url": res,
                }
            return {
                "status": "pendente",
                "message": "Não encontrado na pasta (link direto verificado).",
                "resolved_url": res,
            }
        return {
            "status": "manual",
            "message": f"Manual: página sem link direto ({url}). {nota}".strip(),
            "resolved_url": url,
        }
    except Exception as exc:
        return {
            "status": "manual",
            "message": f"Manual: não foi possível extrair link de {url} ({exc}). {nota}".strip(),
            "resolved_url": url,
        }


def _atualizar_estado_scan(arquivos: list[tuple[str, int]]) -> int:
    existentes = 0
    verificar_web: list[dict] = []
    for sw in STATE.catalogo:
        arq = encontrar_instalador_em_lista(arquivos, sw)
        if arq:
            existentes += 1
            fname, fsize = arq
            size_mb = round(fsize / 1048576, 2)
            STATE.update_item(
                sw["id"],
                status="existente",
                message=f"Presente na pasta ({fname}, {size_mb:.2f} MB)",
                filename=fname,
                file_size_mb=size_mb,
                progress_pct=100,
            )
        else:
            d = STATE._default_item_state(sw)
            if d["status"] != "manual":
                d["message"] = "Não encontrado na pasta (pronto para baixar)."
            STATE.update_item(sw["id"], **d)
            if sw.get("url_fallback") and (not sw.get("winget_id") or sw.get("preferir_url_fallback")):
                verificar_web.append(sw)

    if verificar_web:
        STATE.log(f"Verificando disponibilidade de link direto para {len(verificar_web)} item(ns) web...")
        with concurrent.futures.ThreadPoolExecutor(max_workers=6) as ex:
            futuros = {ex.submit(_verificar_fonte_web_item, sw, arquivos): sw for sw in verificar_web}
            for fut in concurrent.futures.as_completed(futuros):
                sw = futuros[fut]
                update = fut.result()
                if update.get("status") == "existente":
                    existentes += 1
                STATE.update_item(sw["id"], **update)
    return existentes


def escanear_destino(destino_arg: str) -> dict:
    STATE.log(f"Verificando pasta de destino: {destino_arg}")
    with STATE.lock:
        if not STATE.is_running:
            STATE.catalogo = carregar_catalogo()
            STATE._init_items()
        STATE.destino_config = destino_arg
        STATE.destino_erro = ""

    smb_info = smb_client.parse_smb_url(destino_arg)
    if smb_info:
        host, share, subpath = smb_info
        creds = STATE.get_smb_auth()
        if not creds:
            # Verifica sem senha apenas para confirmar necessidade de login
            probe = smb_client.list_files(host, share, subpath, creds=None)
            msg = probe.get("error") or "Autenticação da TI necessária para acessar e gravar no Samba."
            if not probe.get("needs_auth") and not probe.get("ok"):
                with STATE.lock:
                    STATE.destino_resolvido = ""
                    STATE.destino_erro = msg
                STATE.log(f"Erro SMB: {msg}")
                STATE.emit("status", {"is_running": STATE.is_running, "destino_resolvido": "", "destino_erro": msg})
                return {"ok": False, "needs_auth": False, "error": msg}

            with STATE.lock:
                STATE.destino_resolvido = ""
                STATE.destino_erro = "Autenticação SMB necessária."
            STATE.log("Servidor Samba requer autenticação da TI.")
            STATE.emit("status", {"is_running": STATE.is_running, "destino_resolvido": "", "destino_erro": "Autenticação SMB necessária."})
            return {"ok": False, "needs_auth": True, "error": "Informe o login e senha da TI para acessar o compartilhamento Samba."}

        res = smb_client.list_files(host, share, subpath, creds=creds)
        if res.get("needs_auth"):
            STATE.clear_smb_auth()
            err = res.get("error") or "Credenciais SMB inválidas ou expiradas."
            with STATE.lock:
                STATE.destino_resolvido = ""
                STATE.destino_erro = err
            STATE.log(f"Falha de autenticação SMB: {err}")
            STATE.emit("status", {"is_running": STATE.is_running, "destino_resolvido": "", "destino_erro": err})
            return {"ok": False, "needs_auth": True, "error": err}

        if not res.get("ok"):
            err = res.get("error") or "Falha ao listar compartilhamento SMB."
            with STATE.lock:
                STATE.destino_resolvido = ""
                STATE.destino_erro = err
            STATE.log(f"Erro SMB: {err}")
            STATE.emit("status", {"is_running": STATE.is_running, "destino_resolvido": "", "destino_erro": err})
            return {"ok": False, "needs_auth": False, "error": err}

        smb_label = f"smb://{host}/{share}/{subpath}".rstrip("/")
        with STATE.lock:
            STATE.destino_resolvido = smb_label
            STATE.destino_erro = ""
        existentes = _atualizar_estado_scan(res["files"])
        STATE.log(f"Verificação SMB concluída: {existentes} instalador(es) encontrados em {smb_label}")
        STATE.emit("status", {"is_running": STATE.is_running, "destino_resolvido": smb_label, "destino_erro": ""})
        return {"ok": True, "destino_resolvido": smb_label, "existentes": existentes}

    destino = Path(destino_arg).expanduser()
    with STATE.lock:
        STATE.destino_resolvido = str(destino)
        STATE.destino_erro = ""

    if not destino.exists():
        STATE.log(f"Pasta local ainda não existe (será criada ao baixar): {destino}")
        _atualizar_estado_scan([])
        STATE.emit("status", {"is_running": STATE.is_running, "destino_resolvido": str(destino), "destino_erro": ""})
        return {"ok": True, "destino_resolvido": str(destino), "existentes": 0}

    existentes = _atualizar_estado_scan(listar_arquivos_locais(destino))
    STATE.log(f"Verificação concluída: {existentes} instalador(es) encontrados em {destino}")
    STATE.emit("status", {"is_running": STATE.is_running, "destino_resolvido": str(destino), "destino_erro": ""})
    return {"ok": True, "destino_resolvido": str(destino), "existentes": existentes}


def baixar_com_progresso(sw_id: str, url: str, destino: Path, sha256_esperado: str, nome_fallback: str) -> tuple[bool, str, Path]:
    destino.parent.mkdir(parents=True, exist_ok=True)
    if destino.exists() and destino.stat().st_size > 1024:
        mb = round(destino.stat().st_size / 1048576, 2)
        return True, f"Já existe ({destino.name}, {mb:.2f} MB); preservado.", destino

    parsed = urlparse(url)
    referer = f"{parsed.scheme}://{parsed.netloc}/"
    tmp = None
    try:
        with engine.requisicao(url, extra_headers={"Referer": referer}) as resp:
            ctype = resp.headers.get_content_type().lower()
            if ctype == "text/html":
                return False, "O endereço retornou HTML, não um instalador.", destino

            final_url = resp.geturl()
            if destino.suffix.lower() not in EXTENSOES_ARQUIVO:
                destino = destino.parent / engine.extrair_nome_arquivo(resp.headers, final_url, nome_fallback)
                if destino.exists() and destino.stat().st_size > 1024:
                    mb = round(destino.stat().st_size / 1048576, 2)
                    return True, f"Já existe ({destino.name}, {mb:.2f} MB); preservado.", destino

            tmp = destino.with_suffix(destino.suffix + ".part")
            content_len = resp.headers.get("Content-Length")
            total_esperado = int(content_len) if content_len and content_len.isdigit() else 0
            total_mb = round(total_esperado / 1048576, 2) if total_esperado else 0.0
            hasher = hashlib.sha256()
            total = 0
            ultimo_emit = 0.0

            STATE.update_item(
                sw_id,
                status="baixando",
                filename=destino.name,
                total_mb=total_mb,
                downloaded_mb=0.0,
                progress_pct=0,
                message=f"Baixando {destino.name}...",
            )

            with open(tmp, "wb") as f:
                while True:
                    if STATE.cancel_requested:
                        tmp.unlink(missing_ok=True)
                        return False, "Cancelado pelo usuário.", destino
                    bloco = resp.read(512 * 1024)
                    if not bloco:
                        break
                    f.write(bloco)
                    hasher.update(bloco)
                    total += len(bloco)
                    agora = time.monotonic()
                    if agora - ultimo_emit >= 0.25:
                        ultimo_emit = agora
                        dl_mb = round(total / 1048576, 2)
                        pct = min(99, int(total * 100 / total_esperado)) if total_esperado > 0 else 0
                        STATE.update_item(
                            sw_id,
                            status="baixando",
                            filename=destino.name,
                            downloaded_mb=dl_mb,
                            total_mb=total_mb,
                            progress_pct=pct,
                            message=f"Baixando {destino.name} ({dl_mb:.1f} MB" + (f" / {total_mb:.1f} MB)" if total_mb else ")"),
                        )

        if total < 1024:
            tmp.unlink(missing_ok=True)
            return False, f"Arquivo muito pequeno ({total} bytes); descartado.", destino

        if sha256_esperado:
            sha_obtido = hasher.hexdigest().lower()
            if sha_obtido != sha256_esperado.lower():
                tmp.unlink(missing_ok=True)
                return False, f"SHA256 divergente (esperado {sha256_esperado[:12]}..., obtido {sha_obtido[:12]}...).", destino

        tmp.replace(destino)
        final_mb = round(total / 1048576, 2)
        extra_sha = " [SHA256 OK]" if sha256_esperado else ""
        return True, f"Baixado: {destino.name} ({final_mb:.2f} MB){extra_sha}", destino
    except Exception as exc:
        if tmp is not None:
            tmp.unlink(missing_ok=True)
        return False, f"Falha no download: {exc}", destino


def executar_lote_downloads(
    ids: list[str],
    destino_arg: str,
    forcar_atualizacao: bool,
    somente_diretos: bool,
    github_token: str,
) -> None:
    temp_dir_ctx = None
    try:
        if github_token.strip():
            os.environ["GITHUB_TOKEN"] = github_token.strip()

        with STATE.lock:
            STATE.destino_config = destino_arg
            STATE.destino_erro = ""
        STATE.emit("status", {"is_running": True})

        smb_info = smb_client.parse_smb_url(destino_arg)
        creds = STATE.get_smb_auth() if smb_info else None
        remote_files: list[tuple[str, int]] = []

        if smb_info:
            host, share, subpath = smb_info
            if not creds:
                STATE.log("Autenticação SMB necessária antes de iniciar downloads.")
                STATE.emit("auth_required", {"destino": destino_arg})
                return
            res_list = smb_client.list_files(host, share, subpath, creds=creds)
            if res_list.get("needs_auth"):
                STATE.clear_smb_auth()
                STATE.emit("auth_required", {"destino": destino_arg, "error": res_list.get("error", "")})
                return
            if not res_list.get("ok"):
                err = res_list.get("error") or "Erro ao acessar destino SMB."
                with STATE.lock:
                    STATE.destino_erro = err
                STATE.log(f"ERRO SMB: {err}")
                STATE.emit("status", {"destino_erro": err})
                return
            remote_files = res_list["files"]
            temp_dir_ctx = tempfile.TemporaryDirectory(prefix="sw2027_smb_")
            destino_local = Path(temp_dir_ctx.name)
            destino_exibicao = f"smb://{host}/{share}/{subpath}".rstrip("/")
            with STATE.lock:
                STATE.destino_resolvido = destino_exibicao
        else:
            destino_local = Path(destino_arg).expanduser()
            destino_local.mkdir(parents=True, exist_ok=True)
            destino_exibicao = str(destino_local)
            remote_files = listar_arquivos_locais(destino_local)
            with STATE.lock:
                STATE.destino_resolvido = destino_exibicao

        mapa = {sw["id"]: sw for sw in STATE.catalogo}
        selecionados = [mapa[i] for i in ids if i in mapa]
        STATE.log(f"Iniciando lote de {len(selecionados)} software(s) -> {destino_exibicao}")

        linhas_relatorio = [
            "RELATÓRIO DE DOWNLOADS - INTERFACE WEB 2027",
            f"Destino: {destino_exibicao}",
            f"Data/hora: {time.strftime('%Y-%m-%d %H:%M:%S')}",
            "=" * 78,
        ]
        resumo = {"baixados": 0, "existentes": 0, "manual": 0, "falhas": 0}

        for sw in selecionados:
            if STATE.cancel_requested:
                STATE.log("Execução cancelada pelo usuário.")
                break

            sw_id = sw["id"]
            nome = sw["nome"]
            winget_id = sw.get("winget_id", "")
            url_fallback = sw.get("url_fallback", "")
            nome_preferido = sw.get("nome_preferido", "")
            filtro = sw.get("filtro", "")
            nota = sw.get("nota", "")

            if not forcar_atualizacao:
                existente = encontrar_instalador_em_lista(remote_files, sw)
                if existente:
                    ex_nome, ex_size = existente
                    mb = round(ex_size / 1048576, 2)
                    msg = f"Já existe na pasta ({ex_nome}, {mb:.2f} MB); preservado."
                    STATE.update_item(
                        sw_id,
                        status="existente",
                        message=msg,
                        filename=ex_nome,
                        file_size_mb=mb,
                        progress_pct=100,
                    )
                    STATE.log(f"[{nome}] {msg}")
                    linhas_relatorio.append(f"{nome}: EXISTENTE - {msg}")
                    resumo["existentes"] += 1
                    continue

            STATE.update_item(sw_id, status="resolvendo", message="Consultando fonte oficial...", progress_pct=0)
            resolved_url = ""
            sha256_esperado = ""
            origem = ""

            preferir_url = bool(sw.get("preferir_url_fallback"))
            if not preferir_url and winget_id == "Google.Flutter" and url_fallback.endswith("releases_windows.json"):
                try:
                    resolved_url, sha256_esperado, ver_fl = engine.resolver_flutter_json(url_fallback)
                    origem = f"Flutter JSON (v{ver_fl})"
                except Exception as exc:
                    STATE.log(f"[{nome}] Aviso Flutter JSON: {exc}")
            elif not preferir_url and winget_id:
                try:
                    resolved_url, sha256_esperado, ver_wg = engine.resolver_winget(winget_id, filtro)
                    origem = f"Winget ({winget_id} v{ver_wg})"
                except Exception as exc:
                    STATE.log(f"[{nome}] Aviso Winget ({winget_id}): {exc}")

            if not resolved_url and url_fallback:
                try:
                    tipo, res, _ = engine.resolver_pagina(url_fallback, somente_diretos, filtro)
                    if tipo in ("direct", "candidate"):
                        resolved_url = res
                        origem = f"Web ({url_fallback})"
                    else:
                        msg = f"Manual: página sem link direto ({url_fallback}). {nota}"
                        STATE.update_item(sw_id, status="manual", message=msg, resolved_url=url_fallback)
                        STATE.log(f"[{nome}] {msg}")
                        linhas_relatorio.append(f"{nome}: {msg}")
                        resumo["manual"] += 1
                        continue
                except (HTTPError, URLError, TimeoutError, OSError) as exc:
                    msg = f"Falha ao consultar {url_fallback}: {exc}"
                    STATE.update_item(sw_id, status="falha", message=msg, resolved_url=url_fallback)
                    STATE.log(f"[{nome}] {msg}")
                    linhas_relatorio.append(f"{nome}: FALHA - {msg}")
                    resumo["falhas"] += 1
                    continue

            if not resolved_url:
                if winget_id:
                    msg = f"Falha ao resolver {winget_id}. {nota}"
                    STATE.update_item(sw_id, status="falha", message=msg)
                    STATE.log(f"[{nome}] {msg}")
                    linhas_relatorio.append(f"{nome}: FALHA - {msg}")
                    resumo["falhas"] += 1
                else:
                    msg = f"Manual/sem link direto. {nota}"
                    STATE.update_item(sw_id, status="manual", message=msg)
                    STATE.log(f"[{nome}] {msg}")
                    linhas_relatorio.append(f"{nome}: {msg}")
                    resumo["manual"] += 1
                continue

            STATE.update_item(sw_id, resolved_url=resolved_url, origin=origem)
            remote_name = engine.nome_seguro(unquote(Path(urlparse(resolved_url).path).name))
            filename = nome_preferido or (
                remote_name if Path(remote_name).suffix.lower() in EXTENSOES_ARQUIVO else engine.nome_seguro(nome) + ".download"
            )
            if not forcar_atualizacao:
                ja_remoto = next(
                    ((fn, sz) for fn, sz in remote_files if fn.lower() == filename.lower() and sz > 1024),
                    None,
                )
                if ja_remoto:
                    ex_nome, ex_size = ja_remoto
                    memorizar_arquivo_software(sw_id, ex_nome)
                    mb = round(ex_size / 1048576, 2)
                    msg = f"Já existe na pasta ({ex_nome}, {mb:.2f} MB); preservado."
                    STATE.update_item(
                        sw_id,
                        status="existente",
                        message=msg,
                        filename=ex_nome,
                        file_size_mb=mb,
                        progress_pct=100,
                    )
                    STATE.log(f"[{nome}] {msg}")
                    linhas_relatorio.append(f"{nome}: EXISTENTE - {msg}")
                    resumo["existentes"] += 1
                    continue

            target = destino_local / filename
            ok, status_msg, final_path = baixar_com_progresso(sw_id, resolved_url, target, sha256_esperado, nome)

            if ok and smb_info:
                host, share, subpath = smb_info
                try:
                    file_size_bytes = final_path.stat().st_size if final_path.exists() else 0
                    mb = round(file_size_bytes / 1048576, 2)
                    STATE.update_item(
                        sw_id,
                        status="baixando",
                        message=f"Enviando {final_path.name} ({mb:.2f} MB) para o Samba...",
                        filename=final_path.name,
                        progress_pct=99,
                    )
                    up_ok, up_err = smb_client.upload_file(
                        host, share, subpath, creds, final_path, final_path.name, overwrite=forcar_atualizacao
                    )
                    if not up_ok:
                        ok = False
                        status_msg = f"Falha ao enviar para o Samba: {up_err}"
                    else:
                        remote_files.append((final_path.name, file_size_bytes))
                        extra_sha = " [SHA256 OK]" if sha256_esperado else ""
                        status_msg = f"Salvo no Samba: {final_path.name} ({mb:.2f} MB){extra_sha}"
                finally:
                    # Remove imediatamente o arquivo temporário local após envio
                    final_path.unlink(missing_ok=True)
            elif ok:
                file_size_bytes = final_path.stat().st_size if final_path.exists() else 0
                mb = round(file_size_bytes / 1048576, 2)
                remote_files.append((final_path.name, file_size_bytes))

            if ok:
                memorizar_arquivo_software(sw_id, final_path.name)
                status_final = "existente" if "Já existe" in status_msg else "ok"
                STATE.update_item(
                    sw_id,
                    status=status_final,
                    message=status_msg,
                    filename=final_path.name,
                    file_size_mb=mb,
                    progress_pct=100,
                    sha256_ok=bool(sha256_esperado),
                )
                if status_final == "existente":
                    resumo["existentes"] += 1
                else:
                    resumo["baixados"] += 1
                linhas_relatorio.append(f"{nome}: OK - {status_msg} | {origem} | {resolved_url}")
            else:
                STATE.update_item(sw_id, status="falha", message=status_msg, progress_pct=0)
                resumo["falhas"] += 1
                linhas_relatorio.append(f"{nome}: FALHA - {status_msg} | {origem} | {resolved_url}")
            STATE.log(f"[{nome}] {status_msg}")

        linhas_relatorio += ["", "=" * 78, f"Resumo: {resumo}"]
        relatorio_texto = "\n".join(linhas_relatorio)
        relatorio_local = destino_local / "relatorio_downloads_2027.txt"
        relatorio_local.write_text(relatorio_texto, encoding="utf-8")
        if smb_info and creds:
            host, share, subpath = smb_info
            up_ok, up_err = smb_client.upload_file(
                host, share, subpath, creds, relatorio_local, "relatorio_downloads_2027.txt", overwrite=True
            )
            relatorio_local.unlink(missing_ok=True)
            if up_ok:
                STATE.log(f"Lote finalizado! Relatório salvo em {destino_exibicao}/relatorio_downloads_2027.txt -> {resumo}")
            else:
                STATE.log(f"Lote finalizado, mas houve aviso ao salvar relatório no Samba: {up_err}")
        else:
            STATE.log(f"Lote finalizado! Relatório salvo em {relatorio_local} -> {resumo}")
    finally:
        if temp_dir_ctx is not None:
            temp_dir_ctx.cleanup()
        with STATE.lock:
            STATE.is_running = False
            STATE.cancel_requested = False
        STATE.emit("status", {"is_running": False})
