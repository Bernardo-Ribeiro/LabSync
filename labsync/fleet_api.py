#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""Handlers HTTP para /api/fleet/*: autenticação TI, anti-CSRF, hierarquia, paginação server-side, OCS CSV, deploy e agente HMAC."""

from __future__ import annotations

import hmac
import json
from http import HTTPStatus
from http.cookies import SimpleCookie
from pathlib import Path
from typing import Any
from urllib.parse import ParseResult, parse_qs, urlparse

from . import smb_client
from .config import APP_CONFIG
from .fleet_security import (
    DEFAULT_AGENT_PORT,
    is_loopback_ip,
    sign_payload,
    validate_agent_port,
    verify_payload,
)
from .fleet_windows_service import (
    AGENT_SCRIPT_HMAC_CONTEXT,
    calcular_hash_agente,
    gerar_agente_servico_ps1,
    gerar_desinstalador_servico_bat,
    gerar_instalador_servico_bat,
)
from .state import STATE, encontrar_instalador_em_lista, listar_arquivos_locais

ADMIN_COOKIE_NAME = "labsync_fleet_session"


def _first_q(qs: dict[str, list[str]], key: str, default: str = "") -> str:
    vals = qs.get(key)
    return (vals[0] if vals else default).strip()


def _client_ip(handler: Any) -> str:
    if hasattr(handler, "_client_ip"):
        return str(handler._client_ip() or "")
    return (handler.client_address[0] if handler.client_address else "") or ""


def _is_https_request(handler: Any) -> bool:
    if hasattr(handler, "_request_scheme"):
        return handler._request_scheme() == "https"
    return False


def _read_session_cookie(handler: Any) -> str:
    raw = handler.headers.get("Cookie") or ""
    if not raw:
        return ""
    jar = SimpleCookie()
    try:
        jar.load(raw)
    except Exception:
        return ""
    morsel = jar.get(ADMIN_COOKIE_NAME)
    return morsel.value.strip() if morsel else ""


def _is_admin_authenticated(handler: Any) -> tuple[bool, bool]:
    """
    Retorna (authorized, is_local_bypass).
    - Acesso local direto (127.0.0.1 / ::1) SEM proxy reverso: permitido para o operador na máquina do servidor.
    - Acesso via rede (LAN) ou atrás de proxy reverso (STATE.trust_proxy=True): exige sessão autenticada
      (cookie HttpOnly SameSite=Strict) ou header X-LabSync-Admin-Token.
    """
    src_ip = _client_ip(handler)
    hdr_tok = (handler.headers.get("X-LabSync-Admin-Token") or "").strip()
    if hdr_tok and STATE.verify_admin_credential(hdr_tok):
        return True, False
    sid = _read_session_cookie(handler)
    if sid and STATE.fleet_admin_sessions.is_valid(sid):
        return True, False
    if not STATE.trust_proxy and is_loopback_ip(src_ip):
        return True, True
    return False, False


def _verify_csrf_for_post(handler: Any) -> tuple[bool, str]:
    """Bloqueia requisições CSRF cross-site exigindo mesma origem e cabeçalho não-simples."""
    sec_fetch = (handler.headers.get("Sec-Fetch-Site") or "").strip().lower()
    if sec_fetch and sec_fetch not in ("same-origin", "none"):
        return False, "Requisição cross-site bloqueada (Sec-Fetch-Site)."

    origin = (handler.headers.get("Origin") or "").strip()
    host_hdr = (handler.headers.get("Host") or "").strip().lower()
    if origin and origin != "null":
        parsed_org = urlparse(origin)
        org_host = (parsed_org.netloc or "").strip().lower()
        if host_hdr and org_host != host_hdr:
            return False, "Origem HTTP não autorizada (proteção anti-CSRF)."
        if _is_https_request(handler) and (parsed_org.scheme or "").lower() != "https":
            return False, "Origem HTTP insegura bloqueada em sessão HTTPS (proteção anti-CSRF)."
    elif origin == "null":
        return False, "Origem nula não autorizada (proteção anti-CSRF)."

    ui_hdr = (handler.headers.get("X-LabSync-UI") or "").strip()
    tok_hdr = (handler.headers.get("X-LabSync-Admin-Token") or "").strip()
    if ui_hdr != "1" and not tok_hdr:
        return False, "Cabeçalho anti-CSRF ausente (X-LabSync-UI: 1)."
    return True, ""


def _require_admin(handler: Any, require_csrf: bool = False) -> bool:
    """Valida autenticação administrativa (e anti-CSRF em POST). Retorna True se autorizado."""
    if require_csrf:
        ok_csrf, err_csrf = _verify_csrf_for_post(handler)
        if not ok_csrf:
            handler._send_json({"ok": False, "error": err_csrf}, HTTPStatus.FORBIDDEN)
            return False

    ok_auth, _ = _is_admin_authenticated(handler)
    if not ok_auth:
        handler._send_json(
            {
                "ok": False,
                "auth_required": True,
                "error": "Autenticação de operador TI necessária para gerenciar os laboratórios pela rede.",
            },
            HTTPStatus.UNAUTHORIZED,
        )
        return False
    return True


def _resolve_deploy_scope_machines(db: Any, data: dict[str, Any]) -> list[dict[str, Any]]:
    scope_type = str(data.get("scope_type") or "room").strip().lower()
    scope_id = str(data.get("scope_id") or "").strip()
    machine_ids = data.get("machine_ids") if isinstance(data.get("machine_ids"), list) else []
    target_machines: list[dict[str, Any]] = []
    if scope_type == "machines" and machine_ids:
        for mid in machine_ids:
            m = db.get_machine(str(mid).strip())
            if m:
                target_machines.append(m)
    elif scope_type in ("room", "category") and scope_id:
        target_machines = db.list_machines_for_scope(scope_type, scope_id)
    elif scope_type == "global":
        target_machines = db.list_machines_for_scope("global", "global")
    return target_machines


def _inspect_installer_source(destino: str) -> dict[str, Any]:
    """Verifica se o destino (Samba ou pasta local) está acessível e lista os instaladores presentes."""
    dest = (destino or STATE.destino_config or "").strip()
    smb_info = smb_client.parse_smb_url(dest)
    if smb_info:
        creds = STATE.get_smb_auth()
        if not creds:
            return {
                "ok": False,
                "is_smb": True,
                "smb_authenticated": False,
                "needs_auth": True,
                "destino": dest,
                "files": [],
                "error": "Autentique a TI no Samba para verificar e entregar os instaladores aos computadores.",
            }
        host, share, subpath = smb_info
        res_ls = smb_client.list_files(host, share, subpath, creds=creds)
        if res_ls.get("needs_auth"):
            STATE.clear_smb_auth()
            return {
                "ok": False,
                "is_smb": True,
                "smb_authenticated": False,
                "needs_auth": True,
                "destino": dest,
                "files": [],
                "error": res_ls.get("error") or "Sessão SMB expirada. Autentique a TI novamente.",
            }
        if not res_ls.get("ok"):
            return {
                "ok": False,
                "is_smb": True,
                "smb_authenticated": True,
                "needs_auth": False,
                "destino": dest,
                "files": [],
                "error": res_ls.get("error") or "Falha ao listar instaladores no compartilhamento Samba.",
            }
        return {
            "ok": True,
            "is_smb": True,
            "smb_authenticated": True,
            "needs_auth": False,
            "destino": dest,
            "files": res_ls.get("files") or [],
            "error": "",
        }

    local_dir = Path(dest).expanduser()
    files = listar_arquivos_locais(local_dir)
    if not local_dir.exists():
        return {
            "ok": True,
            "is_smb": False,
            "smb_authenticated": False,
            "needs_auth": False,
            "destino": str(local_dir),
            "files": [],
            "error": f"Pasta de instaladores ainda não existe ({local_dir}).",
        }
    return {
        "ok": True,
        "is_smb": False,
        "smb_authenticated": False,
        "needs_auth": False,
        "destino": str(local_dir),
        "files": files,
        "error": "",
    }


def handle_fleet_get(handler: Any, parsed: ParseResult) -> bool:
    """Processa rotas GET /api/fleet/*. Retorna True se a rota foi tratada."""
    path = parsed.path
    if not path.startswith("/api/fleet/"):
        return False

    qs = parse_qs(parsed.query)
    db = STATE.fleet_db

    if path == "/api/fleet/admin/status":
        ok_auth, is_local = _is_admin_authenticated(handler)
        handler._send_json(
            {
                "ok": True,
                "authenticated": ok_auth,
                "local_access": is_local,
                "requires_login": not ok_auth,
                "has_password": STATE.has_admin_password(),
            }
        )
        return True

    if path == "/api/fleet/agent-kit":
        handler._send_json(
            {"ok": False, "error": "Use POST /api/fleet/agent-kit autenticado para gerar o kit com segredo HMAC."},
            HTTPStatus.METHOD_NOT_ALLOWED,
        )
        return True

    if path == "/api/fleet/agent/script":
        server_url = handler._server_base_url()
        ok_p, port_v = validate_agent_port(_first_q(qs, "port", str(DEFAULT_AGENT_PORT)))
        agent_port = int(port_v) if ok_p else DEFAULT_AGENT_PORT
        with STATE.lock:
            catalogo = list(STATE.catalogo)
        try:
            ps1 = gerar_agente_servico_ps1(server_url, catalogo, agent_port=agent_port)
        except ValueError as exc:
            handler._send_json({"ok": False, "error": str(exc)}, HTTPStatus.BAD_REQUEST)
            return True
        sig_headers = sign_payload(
            STATE.fleet_secret,
            ps1.encode("utf-8"),
            context=AGENT_SCRIPT_HMAC_CONTEXT,
        )
        handler._send_text(ps1, content_type="text/plain; charset=utf-8", extra_headers=sig_headers)
        return True

    if not _require_admin(handler, require_csrf=False):
        return True

    if path == "/api/fleet/locations":
        handler._send_json({"ok": True, "locations": db.list_locations()})
        return True

    if path == "/api/fleet/locations/softwares":
        loc_id = _first_q(qs, "location_id", "global") or "global"
        if not db.get_location(loc_id):
            handler._send_json({"ok": False, "error": "Local não encontrado."}, HTTPStatus.NOT_FOUND)
            return True
        resolved = db.resolve_location_effective_softwares(loc_id)
        handler._send_json({"ok": True, **resolved})
        return True

    if path == "/api/fleet/machines":
        try:
            page = int(_first_q(qs, "page", "1") or "1")
            page_size = int(_first_q(qs, "page_size", "25") or "25")
        except ValueError:
            handler._send_json({"ok": False, "error": "Parâmetros de paginação inválidos."}, HTTPStatus.BAD_REQUEST)
            return True

        res = db.query_machines(
            q=_first_q(qs, "q"),
            category_id=_first_q(qs, "category_id"),
            room_id=_first_q(qs, "room_id"),
            status=_first_q(qs, "status"),
            model=_first_q(qs, "model"),
            software_id=_first_q(qs, "software_id"),
            compliance=_first_q(qs, "compliance"),
            page=page,
            page_size=page_size,
            sort_by=_first_q(qs, "sort_by", "hostname") or "hostname",
            sort_dir=_first_q(qs, "sort_dir", "asc") or "asc",
        )
        handler._send_json({"ok": True, **res})
        return True

    if path == "/api/fleet/machine-detail":
        mid = _first_q(qs, "machine_id")
        machine = db.get_machine(mid) if mid else None
        if not machine:
            handler._send_json({"ok": False, "error": "Máquina não encontrada."}, HTTPStatus.NOT_FOUND)
            return True
        resolved = db.resolve_effective_softwares(mid)
        handler._send_json({"ok": True, "machine": machine, "softwares": resolved})
        return True

    if path == "/api/fleet/deployments":
        try:
            limit = int(_first_q(qs, "limit", "15") or "15")
        except ValueError:
            limit = 15
        handler._send_json({"ok": True, "deployments": db.list_deployments(limit=limit)})
        return True

    if path == "/api/fleet/audit":
        try:
            limit = int(_first_q(qs, "limit", "50") or "50")
        except ValueError:
            limit = 50
        handler._send_json({"ok": True, "logs": db.list_audit_logs(limit=limit)})
        return True

    if path == "/api/fleet/logs":
        with STATE.lock:
            logs_copy = list(STATE.fleet_logs[-150:])
        handler._send_json({"ok": True, "logs": logs_copy})
        return True

    if path == "/api/fleet/agent-script.ps1":
        server_url = handler._server_base_url()
        ok_p, port_v = validate_agent_port(_first_q(qs, "port", str(DEFAULT_AGENT_PORT)))
        agent_port = int(port_v) if ok_p else DEFAULT_AGENT_PORT
        with STATE.lock:
            catalogo = list(STATE.catalogo)
        try:
            ps1 = gerar_agente_servico_ps1(server_url, catalogo, agent_port=agent_port)
        except ValueError as exc:
            handler._send_json({"ok": False, "error": str(exc)}, HTTPStatus.BAD_REQUEST)
            return True
        handler._send_text(ps1, content_type="text/plain; charset=utf-8", download_name="LabSyncAgent.ps1")
        return True

    return False


def _resolve_target_machines(db: Any, data: dict[str, Any]) -> list[dict[str, Any]]:
    """Resolve máquinas alvo a partir de machine_id, machine_ids ou scope_type/scope_id."""
    single_id = str(data.get("machine_id") or "").strip()
    machine_ids = data.get("machine_ids") if isinstance(data.get("machine_ids"), list) else []
    scope_type = str(data.get("scope_type") or "").strip().lower()
    scope_id = str(data.get("scope_id") or "").strip()

    if single_id:
        m = db.get_machine(single_id)
        return [m] if m else []
    if machine_ids:
        targets: list[dict[str, Any]] = []
        for mid in machine_ids:
            m = db.get_machine(str(mid).strip())
            if m:
                targets.append(m)
        return targets
    if scope_type in ("room", "category", "global"):
        return db.list_machines_for_scope(scope_type, scope_id)
    return []


def handle_fleet_post(handler: Any, parsed: ParseResult) -> bool:
    """Processa rotas POST /api/fleet/*. Retorna True se a rota foi tratada."""
    path = parsed.path
    if not path.startswith("/api/fleet/"):
        return False

    db = STATE.fleet_db
    src_ip = _client_ip(handler)

    # ── Endpoints autenticados do agente Windows (HMAC-SHA256 + domínio + anti-replay) ──
    if path in ("/api/fleet/agent/checkin", "/api/fleet/agent/heartbeat"):
        try:
            raw_body = handler._read_body()
        except ValueError as exc:
            handler._send_json({"ok": False, "error": str(exc)}, HTTPStatus.REQUEST_ENTITY_TOO_LARGE)
            return True

        ts_hdr = (handler.headers.get("X-LabSync-Timestamp") or "").strip()
        nonce_hdr = (handler.headers.get("X-LabSync-Nonce") or "").strip()
        sig_hdr = (handler.headers.get("X-LabSync-Signature") or "").strip()
        hmac_context = f"agent->server:POST:{path}"
        ok_sig, err_sig = verify_payload(
            STATE.fleet_secret,
            raw_body,
            ts_hdr,
            nonce_hdr,
            sig_hdr,
            nonce_cache=STATE.fleet_nonce_cache,
            context=hmac_context,
        )
        if not ok_sig:
            db.record_audit("agent_unauth", "hmac_rejected", "endpoint", path, err_sig, src_ip)
            STATE.fleet_log(f"[Segurança] Assinatura HMAC rejeitada em {path} ({src_ip}): {err_sig}")
            handler._send_json({"ok": False, "error": err_sig}, HTTPStatus.UNAUTHORIZED)
            return True

        try:
            data = json.loads(raw_body.decode("utf-8")) if raw_body else {}
        except (UnicodeDecodeError, json.JSONDecodeError):
            handler._send_json({"ok": False, "error": "Payload JSON inválido."}, HTTPStatus.BAD_REQUEST)
            return True
        if not isinstance(data, dict):
            handler._send_json({"ok": False, "error": "Payload JSON deve ser um objeto."}, HTTPStatus.BAD_REQUEST)
            return True

        agent_hash = str(data.get("agent_hash") or "").strip().lower()
        needs_agent_update = False
        if agent_hash:
            try:
                ok_p, port_v = validate_agent_port(data.get("agent_port") or DEFAULT_AGENT_PORT)
                ag_port = int(port_v) if ok_p else DEFAULT_AGENT_PORT
                with STATE.lock:
                    catalogo_cur = list(STATE.catalogo)
                expected_ps1 = gerar_agente_servico_ps1(handler._server_base_url(), catalogo_cur, agent_port=ag_port)
                needs_agent_update = calcular_hash_agente(expected_ps1) != agent_hash
            except ValueError:
                needs_agent_update = False

        if path == "/api/fleet/agent/checkin":
            res = db.process_agent_checkin(data, source_ip=src_ip)
            if needs_agent_update:
                res["update_agent"] = True
            host_lbl = str(data.get("hostname") or res["machine_id"])
            ip_lbl = str(data.get("ip_address") or src_ip)
            if isinstance(data.get("installed"), list):
                valid_cnt = sum(1 for it in data["installed"] if isinstance(it, dict) and isinstance(it.get("software_id"), str) and it.get("software_id", "").strip())
                bad_cnt = len(data["installed"]) - valid_cnt
                extra = f" ({bad_cnt} item(ns) inválido(s) ignorado(s) — atualize o LabSyncAgent.ps1!)" if bad_cnt else ""
                STATE.fleet_log(f"[Check-in] {host_lbl} ({ip_lbl}): inventário completo recebido — {valid_cnt} software(s) detectado(s).{extra}")
            elif res.get("needs_full_inventory"):
                STATE.fleet_log(f"[Check-in] {host_lbl} ({ip_lbl}): conectado; solicitando envio completo do inventário...")
            else:
                STATE.fleet_log(f"[Check-in] {host_lbl} ({ip_lbl}): check-in leve aceito (inventário inalterado).")
            STATE.emit("fleet_update", {"event": "checkin", "machine_id": res["machine_id"]})
            handler._send_json(res)
            return True

        res = db.process_agent_heartbeat(data, source_ip=src_ip)
        if needs_agent_update:
            res["update_agent"] = True
        host_hb = str(data.get("machine_id") or data.get("smbios_uuid") or src_ip)
        STATE.fleet_log(f"[Heartbeat] {host_hb} ({src_ip}): dormente (needs_checkin={res.get('needs_checkin')}, wake_now={res.get('wake_now')}, update_agent={needs_agent_update}).")
        handler._send_json(res)
        return True

    # ── Login / Logout do operador TI (para acesso pela rede interna) ──────
    if path == "/api/fleet/admin/login":
        ok_csrf, err_csrf = _verify_csrf_for_post(handler)
        if not ok_csrf:
            handler._send_json({"ok": False, "error": err_csrf}, HTTPStatus.FORBIDDEN)
            return True
        try:
            body = handler._read_json()
        except (ValueError, json.JSONDecodeError):
            handler._send_json({"ok": False, "error": "JSON inválido."}, HTTPStatus.BAD_REQUEST)
            return True
        raw_cred = ""
        if isinstance(body, dict):
            raw_cred = str(body.get("password") or body.get("token") or "")
        if not STATE.verify_admin_credential(raw_cred):
            db.record_audit("operador_unauth", "admin_login_failed", "auth", "fleet", "credencial inválida", src_ip)
            handler._send_json({"ok": False, "error": "Senha ou token administrativo inválido."}, HTTPStatus.UNAUTHORIZED)
            return True
        sid = STATE.fleet_admin_sessions.create_session()
        db.record_audit("operador", "admin_login_ok", "auth", "fleet", "sessão criada", src_ip)
        secure_attr = "; Secure" if _is_https_request(handler) else ""
        # Cookie de sessão (sem Max-Age): expira ao fechar o navegador e só vive em memória no servidor
        cookie_val = f"{ADMIN_COOKIE_NAME}={sid}; HttpOnly; SameSite=Strict{secure_attr}; Path=/api/fleet"
        handler._send_json({"ok": True, "authenticated": True}, extra_headers={"Set-Cookie": cookie_val})
        return True

    if path == "/api/fleet/admin/logout":
        ok_csrf, err_csrf = _verify_csrf_for_post(handler)
        if not ok_csrf:
            handler._send_json({"ok": False, "error": err_csrf}, HTTPStatus.FORBIDDEN)
            return True
        sid = _read_session_cookie(handler)
        if sid:
            STATE.fleet_admin_sessions.revoke(sid)
        secure_attr = "; Secure" if _is_https_request(handler) else ""
        cookie_clear = f"{ADMIN_COOKIE_NAME}=; HttpOnly; SameSite=Strict{secure_attr}; Path=/api/fleet; Max-Age=0"
        handler._send_json({"ok": True}, extra_headers={"Set-Cookie": cookie_clear})
        return True

    # ── Endpoints de gestão da frota (operador TI — autenticados + anti-CSRF) ──
    if not _require_admin(handler, require_csrf=True):
        return True

    if path == "/api/fleet/import-ocs":
        try:
            raw_body = handler._read_body()
        except ValueError as exc:
            handler._send_json({"ok": False, "error": str(exc)}, HTTPStatus.REQUEST_ENTITY_TOO_LARGE)
            return True
        if not raw_body:
            handler._send_json({"ok": False, "error": "Arquivo CSV vazio."}, HTTPStatus.BAD_REQUEST)
            return True
        try:
            try:
                csv_text = raw_body.decode("utf-8-sig")
            except UnicodeDecodeError:
                csv_text = raw_body.decode("latin-1")
            default_cat = (handler.headers.get("X-Category-Id") or "global").strip() or "global"
            summary = db.import_ocs_csv(csv_text, default_category_id=default_cat)
            db.record_audit(
                "operador",
                "import_ocs_csv",
                "category",
                default_cat,
                f"importadas={summary['imported']}, salas_criadas={summary['rooms_created']}",
                src_ip,
            )
            STATE.emit("fleet_update", {"event": "import_ocs"})
            handler._send_json({"ok": True, **summary})
        except ValueError as exc:
            handler._send_json({"ok": False, "error": str(exc)}, HTTPStatus.BAD_REQUEST)
        return True

    try:
        data = handler._read_json()
    except (ValueError, json.JSONDecodeError) as exc:
        handler._send_json({"ok": False, "error": f"JSON inválido: {exc}"}, HTTPStatus.BAD_REQUEST)
        return True
    if not isinstance(data, dict):
        handler._send_json({"ok": False, "error": "Corpo JSON deve ser um objeto."}, HTTPStatus.BAD_REQUEST)
        return True

    if path == "/api/fleet/agent-kit":
        server_url = handler._server_base_url()
        ok_p, port_v = validate_agent_port(data.get("port", DEFAULT_AGENT_PORT))
        agent_port = int(port_v) if ok_p else DEFAULT_AGENT_PORT
        with STATE.lock:
            catalogo = list(STATE.catalogo)
        firewall_ip = str(APP_CONFIG.get("server_ip") or "").strip()
        try:
            agent_ps1 = gerar_agente_servico_ps1(server_url, catalogo, agent_port=agent_port)
            install_bat = gerar_instalador_servico_bat(
                server_url,
                STATE.fleet_secret,
                agent_port=agent_port,
                firewall_ip=firewall_ip,
            )
            uninstall_bat = gerar_desinstalador_servico_bat()
        except ValueError as exc:
            handler._send_json({"ok": False, "error": str(exc)}, HTTPStatus.BAD_REQUEST)
            return True
        db.record_audit("operador", "export_agent_kit", "agent_kit", server_url, f"porta={agent_port}", src_ip)
        handler._send_json(
            {
                "ok": True,
                "server_url": server_url,
                "agent_port": agent_port,
                "agent_ps1": agent_ps1,
                "install_bat": install_bat,
                "uninstall_bat": uninstall_bat,
            }
        )
        return True

    if path == "/api/fleet/locations":
        try:
            loc = db.create_location(
                name=str(data.get("name") or ""),
                kind=str(data.get("kind") or "room"),
                parent_id=str(data.get("parent_id") or "global"),
                description=str(data.get("description") or ""),
            )
            db.record_audit("operador", "create_location", loc["kind"], loc["id"], loc["name"], src_ip)
            STATE.emit("fleet_update", {"event": "locations"})
            handler._send_json({"ok": True, "location": loc, "locations": db.list_locations()})
        except ValueError as exc:
            handler._send_json({"ok": False, "error": str(exc)}, HTTPStatus.BAD_REQUEST)
        return True

    if path == "/api/fleet/locations/update":
        loc_id = str(data.get("id") or "").strip()
        try:
            loc = db.update_location(
                loc_id,
                name=data.get("name"),
                parent_id=data.get("parent_id"),
                description=data.get("description"),
            )
            db.record_audit("operador", "update_location", loc["kind"], loc["id"], loc["name"], src_ip)
            STATE.emit("fleet_update", {"event": "locations"})
            handler._send_json({"ok": True, "location": loc, "locations": db.list_locations()})
        except ValueError as exc:
            handler._send_json({"ok": False, "error": str(exc)}, HTTPStatus.BAD_REQUEST)
        return True

    if path == "/api/fleet/locations/delete":
        loc_id = str(data.get("id") or "").strip()
        try:
            ok = db.delete_location(loc_id)
            if not ok:
                handler._send_json({"ok": False, "error": "Local não encontrado."}, HTTPStatus.NOT_FOUND)
                return True
            db.record_audit("operador", "delete_location", "location", loc_id, "", src_ip)
            STATE.emit("fleet_update", {"event": "locations"})
            handler._send_json({"ok": True, "locations": db.list_locations()})
        except ValueError as exc:
            handler._send_json({"ok": False, "error": str(exc)}, HTTPStatus.BAD_REQUEST)
        return True

    if path == "/api/fleet/locations/softwares":
        loc_id = str(data.get("location_id") or "").strip()
        rules = data.get("rules") if isinstance(data.get("rules"), dict) else {}
        try:
            db.set_location_softwares(loc_id, rules)
            resolved = db.resolve_location_effective_softwares(loc_id)
            db.record_audit(
                "operador",
                "set_location_softwares",
                "location",
                loc_id,
                f"regras={len(rules)}, efetivos={len(resolved['effective_ids'])}",
                src_ip,
            )
            STATE.emit("fleet_update", {"event": "profile", "location_id": loc_id})
            handler._send_json({"ok": True, **resolved})
        except ValueError as exc:
            handler._send_json({"ok": False, "error": str(exc)}, HTTPStatus.BAD_REQUEST)
        return True

    if path == "/api/fleet/machines":
        try:
            machine = db.upsert_machine(data)
            db.record_audit("operador", "upsert_machine", "machine", machine["id"], machine["hostname"], src_ip)
            STATE.emit("fleet_update", {"event": "machine", "machine_id": machine["id"]})
            handler._send_json({"ok": True, "machine": machine})
        except ValueError as exc:
            handler._send_json({"ok": False, "error": str(exc)}, HTTPStatus.BAD_REQUEST)
        return True

    if path == "/api/fleet/machines/delete":
        mid = str(data.get("id") or "").strip()
        if not mid or not db.delete_machine(mid):
            handler._send_json({"ok": False, "error": "Máquina não encontrada."}, HTTPStatus.NOT_FOUND)
            return True
        db.record_audit("operador", "delete_machine", "machine", mid, "", src_ip)
        STATE.emit("fleet_update", {"event": "machine_delete", "machine_id": mid})
        handler._send_json({"ok": True})
        return True

    if path == "/api/fleet/machines/move":
        machine_ids = data.get("machine_ids") if isinstance(data.get("machine_ids"), list) else []
        location_id = str(data.get("location_id") or "").strip()
        try:
            moved = db.move_machines([str(m) for m in machine_ids], location_id)
            loc = db.get_location(location_id)
            loc_name = loc["name"] if loc else location_id
            db.record_audit("operador", "move_machines", "location", location_id, f"movidas={moved}", src_ip)
            STATE.fleet_log(f"[Laboratórios] {moved} máquina(s) movida(s) para '{loc_name}'.")
            STATE.emit("fleet_update", {"event": "move_machines", "location_id": location_id})
            handler._send_json({"ok": True, "moved": moved, "location_id": location_id})
        except ValueError as exc:
            handler._send_json({"ok": False, "error": str(exc)}, HTTPStatus.BAD_REQUEST)
        return True

    if path == "/api/fleet/machines/overrides":
        mid = str(data.get("machine_id") or "").strip()
        rules = data.get("rules") if isinstance(data.get("rules"), dict) else {}
        try:
            db.set_machine_overrides(mid, rules)
            resolved = db.resolve_effective_softwares(mid)
            db.record_audit(
                "operador",
                "set_machine_overrides",
                "machine",
                mid,
                f"excecoes={len(rules)}, efetivos={len(resolved['effective_ids'])}",
                src_ip,
            )
            STATE.emit("fleet_update", {"event": "overrides", "machine_id": mid})
            handler._send_json({"ok": True, **resolved})
        except ValueError as exc:
            handler._send_json({"ok": False, "error": str(exc)}, HTTPStatus.BAD_REQUEST)
        return True

    if path == "/api/fleet/rescan":
        try:
            max_concurrent = int(data.get("max_concurrent") if data.get("max_concurrent") is not None else 5)
        except (TypeError, ValueError):
            handler._send_json({"ok": False, "error": "Parâmetro max_concurrent inválido."}, HTTPStatus.BAD_REQUEST)
            return True

        scope_type = str(data.get("scope_type") or "").strip().lower()
        scope_id = str(data.get("scope_id") or "").strip()
        target_machines = _resolve_target_machines(db, data)

        if not target_machines:
            handler._send_json({"ok": False, "error": "Nenhuma máquina encontrada para varredura."}, HTTPStatus.BAD_REQUEST)
            return True

        server_url = handler._server_base_url()
        db.record_audit(
            "operador",
            "fleet_rescan",
            "machine" if len(target_machines) == 1 else (scope_type or "machines"),
            target_machines[0]["id"] if len(target_machines) == 1 else (scope_id or str(len(target_machines))),
            f"alvos={len(target_machines)}",
            src_ip,
        )

        if len(target_machines) == 1:
            m = target_machines[0]
            STATE.fleet_log(f"[Varredura] Acionando {m['hostname']} ({m.get('ip_address')}:{m.get('agent_port', DEFAULT_AGENT_PORT)})...")
            ok_scan, msg_scan = STATE.fleet_dispatcher.send_rescan(
                str(m.get("ip_address") or ""),
                int(m.get("agent_port") or DEFAULT_AGENT_PORT),
                m["id"],
                server_url,
            )
            if not ok_scan:
                STATE.fleet_log(f"[Varredura] FALHA em {m['hostname']}: {msg_scan}")
                handler._send_json(
                    {
                        "ok": False,
                        "machine_id": m["id"],
                        "hostname": m["hostname"],
                        "error": f"Não foi possível acionar {m['hostname']}: {msg_scan}",
                    },
                    HTTPStatus.BAD_GATEWAY,
                )
                return True
            STATE.fleet_log(f"[Varredura] {m['hostname']} aceitou o comando; aguardando inventário...")
            handler._send_json(
                {
                    "ok": True,
                    "count": 1,
                    "async": False,
                    "machine_id": m["id"],
                    "hostname": m["hostname"],
                }
            )
            return True

        STATE.fleet_log(f"[Varredura] Disparando varredura em lote para {len(target_machines)} máquina(s)...")
        STATE.fleet_dispatcher.dispatch_rescan_async(
            target_machines,
            server_url,
            max_concurrent=max_concurrent,
            on_result=lambda m, ok_r, msg_r: STATE.fleet_log(
                f"[Varredura] {m['hostname']}: {'comando aceito' if ok_r else 'FALHA — ' + msg_r}"
            ),
        )
        handler._send_json({"ok": True, "count": len(target_machines), "async": True})
        return True

    if path == "/api/fleet/machines/probe":
        try:
            max_concurrent = int(data.get("max_concurrent") if data.get("max_concurrent") is not None else 10)
        except (TypeError, ValueError):
            handler._send_json({"ok": False, "error": "Parâmetro max_concurrent inválido."}, HTTPStatus.BAD_REQUEST)
            return True

        scope_type = str(data.get("scope_type") or "").strip().lower()
        scope_id = str(data.get("scope_id") or "").strip()
        target_machines = _resolve_target_machines(db, data)
        if not target_machines:
            handler._send_json({"ok": False, "error": "Nenhuma máquina encontrada para verificação."}, HTTPStatus.BAD_REQUEST)
            return True

        results = STATE.fleet_dispatcher.probe_machines(target_machines, max_concurrent=max_concurrent)
        online_count = sum(1 for r in results if r["reachable"])
        offline_count = len(results) - online_count
        db.record_audit(
            "operador",
            "fleet_probe",
            "machine" if len(target_machines) == 1 else (scope_type or "machines"),
            target_machines[0]["id"] if len(target_machines) == 1 else (scope_id or str(len(target_machines))),
            f"alvos={len(results)}, online={online_count}, offline={offline_count}",
            src_ip,
        )
        STATE.fleet_log(f"[Sonda] {len(results)} máquina(s) verificada(s): {online_count} acessível(is), {offline_count} offline.")
        STATE.emit("fleet_update", {"event": "probe", "online": online_count, "offline": offline_count})
        handler._send_json(
            {
                "ok": True,
                "total": len(results),
                "online": online_count,
                "offline": offline_count,
                "results": results,
            }
        )
        return True

    if path == "/api/fleet/agent/update":
        try:
            max_concurrent = int(data.get("max_concurrent") if data.get("max_concurrent") is not None else 5)
        except (TypeError, ValueError):
            handler._send_json({"ok": False, "error": "Parâmetro max_concurrent inválido."}, HTTPStatus.BAD_REQUEST)
            return True

        scope_type = str(data.get("scope_type") or "").strip().lower()
        scope_id = str(data.get("scope_id") or "").strip()
        target_machines = _resolve_target_machines(db, data)
        if not target_machines:
            handler._send_json({"ok": False, "error": "Nenhuma máquina encontrada para atualização do agente."}, HTTPStatus.BAD_REQUEST)
            return True

        server_url = handler._server_base_url()
        db.record_audit(
            "operador",
            "fleet_update_agent",
            "machine" if len(target_machines) == 1 else (scope_type or "machines"),
            target_machines[0]["id"] if len(target_machines) == 1 else (scope_id or str(len(target_machines))),
            f"alvos={len(target_machines)}",
            src_ip,
        )

        if len(target_machines) == 1:
            m = target_machines[0]
            STATE.fleet_log(f"[Agente] Enviando atualização para {m['hostname']} ({m.get('ip_address')}:{m.get('agent_port', DEFAULT_AGENT_PORT)})...")
            ok_upd, msg_upd = STATE.fleet_dispatcher.send_update_agent(
                str(m.get("ip_address") or ""),
                int(m.get("agent_port") or DEFAULT_AGENT_PORT),
                m["id"],
                server_url,
            )
            if not ok_upd:
                STATE.fleet_log(f"[Agente] FALHA ao atualizar {m['hostname']}: {msg_upd}")
                handler._send_json(
                    {
                        "ok": False,
                        "machine_id": m["id"],
                        "hostname": m["hostname"],
                        "error": f"Não foi possível acionar {m['hostname']}: {msg_upd}",
                    },
                    HTTPStatus.BAD_GATEWAY,
                )
                return True
            STATE.fleet_log(f"[Agente] {m['hostname']} aceitou a atualização e reiniciará o serviço.")
            handler._send_json({"ok": True, "count": 1, "async": False, "machine_id": m["id"], "hostname": m["hostname"]})
            return True

        STATE.fleet_log(f"[Agente] Disparando atualização remota do agente para {len(target_machines)} máquina(s)...")
        STATE.fleet_dispatcher.dispatch_update_agent_async(
            target_machines,
            server_url,
            max_concurrent=max_concurrent,
            on_result=lambda m, ok_r, msg_r: STATE.fleet_log(
                f"[Agente] {m['hostname']}: {'atualização aceita' if ok_r else 'offline/falha — ' + msg_r}"
            ),
        )
        handler._send_json({"ok": True, "count": len(target_machines), "async": True})
        return True

    if path == "/api/fleet/deploy-preview":
        target_machines = _resolve_deploy_scope_machines(db, data)
        if not target_machines:
            handler._send_json(
                {"ok": False, "error": "Nenhuma máquina encontrada neste escopo para implantar."},
                HTTPStatus.BAD_REQUEST,
            )
            return True

        destino = str(data.get("destino") or STATE.destino_config or "").strip()
        only_missing = bool(data.get("only_missing", True))
        src_info = _inspect_installer_source(destino)
        arquivos_origem = src_info["files"]

        with STATE.lock:
            catalogo_map = {sw["id"]: dict(sw) for sw in STATE.catalogo}
            items_state_copy = {k: dict(v) for k, v in STATE.items.items()}

        sw_machine_counts: dict[str, int] = {}
        machines_summary: list[dict[str, Any]] = []
        for m in target_machines:
            res = db.resolve_effective_softwares(m["id"])
            sw_list = res["missing_ids"] if only_missing else res["effective_ids"]
            machines_summary.append(
                {
                    "id": m["id"],
                    "hostname": m["hostname"],
                    "ip_address": m.get("ip_address", ""),
                    "status": m.get("status", "offline"),
                    "missing_ids": sw_list,
                }
            )
            for sid in sw_list:
                sw_machine_counts[sid] = sw_machine_counts.get(sid, 0) + 1

        softwares_out: list[dict[str, Any]] = []
        available_count = 0
        unavailable_count = 0
        for sid, mcount in sorted(
            sw_machine_counts.items(),
            key=lambda kv: (catalogo_map.get(kv[0], {}).get("nome", kv[0]).lower()),
        ):
            sw = catalogo_map.get(sid) or {"id": sid, "nome": sid, "categoria": "", "fase_ps1": "silencioso"}
            fname = ""
            if src_info["ok"]:
                cached_fn = (items_state_copy.get(sid) or {}).get("filename", "")
                if cached_fn and any(fn == cached_fn for fn, _ in arquivos_origem):
                    fname = cached_fn
                else:
                    arq = encontrar_instalador_em_lista(arquivos_origem, sw)
                    fname = arq[0] if arq else ""
            is_avail = bool(fname)
            if src_info["ok"]:
                if is_avail:
                    available_count += 1
                else:
                    unavailable_count += 1
            reason = ""
            if src_info["needs_auth"]:
                reason = "Autentique no Samba para verificar disponibilidade"
            elif not src_info["ok"]:
                reason = src_info["error"] or "Pasta de instaladores inacessível"
            elif not is_avail:
                origem_lbl = "no Samba" if src_info["is_smb"] else "na pasta de instaladores"
                reason = f"Instalador não encontrado {origem_lbl}"

            softwares_out.append(
                {
                    "id": sid,
                    "nome": sw.get("nome") or sid,
                    "categoria": sw.get("categoria") or "",
                    "fase_ps1": sw.get("fase_ps1") or "silencioso",
                    "missing_machine_count": mcount,
                    "available": is_avail,
                    "filename": fname,
                    "reason": reason,
                }
            )

        handler._send_json(
            {
                "ok": True,
                "destino": src_info["destino"],
                "is_smb": src_info["is_smb"],
                "smb_authenticated": src_info["smb_authenticated"],
                "needs_auth": src_info["needs_auth"],
                "source_ok": src_info["ok"],
                "source_error": src_info["error"],
                "machines": machines_summary,
                "softwares": softwares_out,
                "summary": {
                    "total_machines": len(machines_summary),
                    "machines_with_missing": sum(1 for m in machines_summary if m["missing_ids"]),
                    "total_missing_softwares": len(softwares_out),
                    "available_count": available_count,
                    "unavailable_count": unavailable_count,
                },
            }
        )
        return True

    if path == "/api/fleet/deploy":
        scope_type = str(data.get("scope_type") or "room").strip().lower()
        scope_id = str(data.get("scope_id") or "").strip()
        only_missing = bool(data.get("only_missing", True))
        destino = str(data.get("destino") or STATE.destino_config or "").strip()
        skip_installer_check = bool(data.get("skip_installer_check", False))
        try:
            max_concurrent = int(data.get("max_concurrent") if data.get("max_concurrent") is not None else 5)
        except (TypeError, ValueError):
            handler._send_json({"ok": False, "error": "Parâmetro max_concurrent inválido."}, HTTPStatus.BAD_REQUEST)
            return True
        explicit_sws = [str(s).strip() for s in (data.get("software_ids") or []) if str(s).strip()]

        target_machines = _resolve_deploy_scope_machines(db, data)
        if not target_machines:
            handler._send_json({"ok": False, "error": "Escopo de implantação inválido ou sem máquinas."}, HTTPStatus.BAD_REQUEST)
            return True

        targets: list[tuple[str, list[str]]] = []
        for m in target_machines:
            res = db.resolve_effective_softwares(m["id"])
            if explicit_sws:
                if only_missing:
                    missing_set = set(res["missing_ids"])
                    sw_list = [sid for sid in explicit_sws if sid in missing_set]
                else:
                    sw_list = list(explicit_sws)
            else:
                sw_list = res["missing_ids"] if only_missing else res["effective_ids"]
            if sw_list:
                targets.append((m["id"], sw_list))

        if not targets:
            handler._send_json(
                {"ok": False, "error": "Nenhuma máquina do escopo possui os softwares selecionados pendentes."},
                HTTPStatus.BAD_REQUEST,
            )
            return True

        # Verifica disponibilidade dos instaladores no Samba / pasta antes de acordar os PCs
        missing_installers: list[str] = []
        if not skip_installer_check:
            src_info = _inspect_installer_source(destino)
            if src_info["needs_auth"]:
                STATE.fleet_log(f"[Implantação] Bloqueada: {src_info['error']}")
                handler._send_json(
                    {
                        "ok": False,
                        "needs_auth": True,
                        "error": src_info["error"],
                    },
                    HTTPStatus.UNAUTHORIZED,
                )
                return True
            if not src_info["ok"]:
                STATE.fleet_log(f"[Implantação] Bloqueada: {src_info['error']}")
                handler._send_json({"ok": False, "error": src_info["error"]}, HTTPStatus.BAD_REQUEST)
                return True

            with STATE.lock:
                catalogo_map = {sw["id"]: dict(sw) for sw in STATE.catalogo}
                items_state_copy = {k: dict(v) for k, v in STATE.items.items()}

            arquivos_origem = src_info["files"]
            all_requested_ids = sorted({sid for _, sws in targets for sid in sws})
            available_ids: set[str] = set()
            for sid in all_requested_ids:
                sw = catalogo_map.get(sid)
                if not sw:
                    continue
                cached_fn = (items_state_copy.get(sid) or {}).get("filename", "")
                if cached_fn and any(fn == cached_fn for fn, _ in arquivos_origem):
                    available_ids.add(sid)
                elif encontrar_instalador_em_lista(arquivos_origem, sw):
                    available_ids.add(sid)
                else:
                    missing_installers.append(sw.get("nome") or sid)

            if not available_ids:
                origem_lbl = "no compartilhamento Samba" if src_info["is_smb"] else "na pasta de instaladores"
                nomes_txt = ", ".join(missing_installers[:6]) + ("..." if len(missing_installers) > 6 else "")
                err_msg = (
                    f"Nenhum dos softwares selecionados possui instalador disponível {origem_lbl} "
                    f"({src_info['destino']}): {nomes_txt}. Baixe os instaladores na aba Downloads primeiro."
                )
                STATE.fleet_log(f"[Implantação] Cancelada: {err_msg}")
                handler._send_json(
                    {
                        "ok": False,
                        "missing_installers": missing_installers,
                        "error": err_msg,
                    },
                    HTTPStatus.BAD_REQUEST,
                )
                return True

            # Filtra os alvos apenas para os softwares que realmente possuem instalador disponível
            targets = [(mid, [sid for sid in sws if sid in available_ids]) for mid, sws in targets]
            targets = [(mid, sws) for mid, sws in targets if sws]
            if missing_installers:
                STATE.fleet_log(
                    f"[Implantação] Aviso: {len(missing_installers)} software(s) ignorado(s) por não terem instalador disponível: "
                    + ", ".join(missing_installers[:5])
                )

        dep_name = str(data.get("name") or f"Implantação ({scope_type}: {scope_id or len(targets)})").strip()
        dep = db.create_deployment(dep_name, scope_type, scope_id or "custom", targets, max_concurrent=max_concurrent)
        db.record_audit(
            "operador",
            "fleet_deploy",
            scope_type,
            scope_id or dep["id"],
            f"alvos={len(targets)}, max_concurrent={dep['max_concurrent']}",
            src_ip,
        )
        server_url = handler._server_base_url()
        STATE.fleet_log(f"[Implantação] Fila '{dep_name}' iniciada para {len(targets)} máquina(s) (concorrência: {dep['max_concurrent']}).")
        STATE.fleet_dispatcher.dispatch_deployment_async(
            dep["id"],
            server_url,
            on_update=lambda updated: STATE.emit("fleet_update", {"event": "deployment", "deployment": updated}),
            on_log=STATE.fleet_log,
        )
        STATE.emit("fleet_update", {"event": "deployment", "deployment": dep})
        handler._send_json({"ok": True, "deployment": dep, "skipped_missing_installers": missing_installers})
        return True

    if path == "/api/fleet/deployments/clear":
        removed = db.clear_deployments()
        db.record_audit("operador", "clear_deployments", "deployment", "*", f"removidos={removed}", src_ip)
        STATE.fleet_log(f"[Implantação] Histórico de implantações limpo ({removed} registro(s) removido(s)).")
        STATE.emit("fleet_update", {"event": "deployments_cleared", "removed": removed})
        handler._send_json({"ok": True, "removed": removed})
        return True

    return False
