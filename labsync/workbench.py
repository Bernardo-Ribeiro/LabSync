#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""Modo Bancada do LabSync: conexão de PCs Windows da bancada, fila de instalação ao vivo e entrega HTTP."""

from __future__ import annotations

import logging
import re
import secrets
import socket
import tempfile
import threading
import time
from pathlib import Path
from typing import Any

from . import smb_client
from .inventory import _casar_modelo_hardware, aplicar_relatorio_maquina

logger = logging.getLogger("labsync.workbench")

SESSION_OFFLINE_SECONDS = 25.0


def detectar_ip_rede() -> str:
    """Detecta o IP LAN preferencial desta máquina usando apenas stdlib (sem enviar pacotes)."""
    sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    try:
        sock.connect(("8.8.8.8", 80))
        ip = sock.getsockname()[0]
        if ip and not ip.startswith("127."):
            return ip
    except OSError:
        pass
    finally:
        sock.close()

    try:
        hostname = socket.gethostname()
        for info in socket.getaddrinfo(hostname, None, socket.AF_INET):
            ip = info[4][0]
            if ip and not ip.startswith("127."):
                return ip
    except OSError:
        pass
    return "127.0.0.1"


def _ps_single_quote(texto: str) -> str:
    return (texto or "").replace("'", "''")


class WorkbenchManager:
    """Gerencia sessões conectadas na bancada, comandos pendentes e jobs em andamento."""

    def __init__(self) -> None:
        self.lock = threading.RLock()
        self.sessions: dict[str, dict[str, Any]] = {}
        self.jobs: dict[str, dict[str, Any]] = {}
        self._tmp_dir: tempfile.TemporaryDirectory | None = None

    def _ensure_tmp_dir(self) -> Path:
        with self.lock:
            if self._tmp_dir is None:
                self._tmp_dir = tempfile.TemporaryDirectory(prefix="labsync_bancada_")
            return Path(self._tmp_dir.name)

    def cleanup(self) -> None:
        with self.lock:
            if self._tmp_dir is not None:
                self._tmp_dir.cleanup()
                self._tmp_dir = None

    def register_session(
        self,
        payload: dict[str, Any],
        client_ip: str,
        maquinas_data: dict[str, Any],
        catalogo: list[dict[str, Any]],
    ) -> dict[str, Any]:
        hostname = str(payload.get("hostname") or "PC-BANCADA").strip()
        manufacturer = str(payload.get("manufacturer") or "").strip()
        hardware_model = str(payload.get("hardware_model") or "").strip()
        username = str(payload.get("username") or "").strip()
        os_caption = str(payload.get("os_caption") or "").strip()
        is_admin = bool(payload.get("is_admin", True))
        installed_ids = [
            str(x).strip()
            for x in (payload.get("installed_ids") or [])
            if str(x).strip()
        ]
        detected_map = payload.get("detected") if isinstance(payload.get("detected"), dict) else {}

        matched = _casar_modelo_hardware(
            maquinas_data.get("maquinas", []),
            str(payload.get("machine_id") or "").strip(),
            str(payload.get("machine_name") or "").strip(),
            manufacturer,
            hardware_model,
        )
        machine_id = matched["id"] if matched else ""
        if matched:
            machine_name = matched["nome"]
        elif hardware_model:
            fab = manufacturer.split()[0] if manufacturer else ""
            if fab and not hardware_model.lower().startswith(fab.lower()):
                machine_name = f"{fab} {hardware_model}".strip()
            else:
                machine_name = hardware_model
        else:
            machine_name = hostname

        now_str = time.strftime("%Y-%m-%d %H:%M:%S")
        now_mono = time.monotonic()

        with self.lock:
            # Reaproveita/substitui sessão anterior do mesmo hostname+ip se existir
            old_ids = [
                sid
                for sid, s in self.sessions.items()
                if s["hostname"].lower() == hostname.lower() and s["ip"] == client_ip
            ]
            for old_id in old_ids:
                self.sessions.pop(old_id, None)

            session_id = secrets.token_hex(6)
            token = secrets.token_hex(16)
            sess = {
                "session_id": session_id,
                "token": token,
                "hostname": hostname,
                "ip": client_ip,
                "username": username,
                "manufacturer": manufacturer,
                "hardware_model": hardware_model,
                "hardware": f"{manufacturer} {hardware_model}".strip() or hostname,
                "os_caption": os_caption,
                "is_admin": is_admin,
                "machine_id": machine_id,
                "machine_name": machine_name,
                "installed_ids": sorted(set(installed_ids)),
                "detected": {str(k): str(v) for k, v in detected_map.items()},
                "connected_at": now_str,
                "last_seen": now_str,
                "last_seen_mono": now_mono,
                "status": "idle",
                "current_job_id": "",
                "pending_command": None,
            }
            self.sessions[session_id] = sess

            # Se casou com um modelo cadastrado, sincroniza itens já detectados no inventário
            if matched and installed_ids:
                inst_m = maquinas_data.setdefault("instalacoes", {}).setdefault(machine_id, {})
                cat_ids = {sw["id"] for sw in catalogo}
                for sw_id in installed_ids:
                    if sw_id in cat_ids:
                        inst_m[sw_id] = {
                            "status": "instalado",
                            "motivo": f"Detectado na bancada ({detected_map.get(sw_id, 'instalado')})"
                            if detected_map.get(sw_id)
                            else "Detectado na bancada",
                            "exit_code": 0,
                            "hostname": hostname,
                            "atualizado_em": now_str,
                            "origem": "bancada",
                        }

            return self._serialize_session(sess, include_token=True)

    def verify_session(self, session_id: str, token: str) -> dict[str, Any] | None:
        with self.lock:
            sess = self.sessions.get(session_id)
            if not sess or not token or not secrets.compare_digest(sess["token"], token):
                return None
            return sess

    def verify_job_token(self, job_id: str, token: str) -> tuple[dict[str, Any] | None, dict[str, Any] | None]:
        with self.lock:
            job = self.jobs.get(job_id)
            if not job:
                return None, None
            sess = self.sessions.get(job["session_id"])
            if not sess or not token or not secrets.compare_digest(sess["token"], token):
                return None, None
            return job, sess

    def poll(self, session_id: str, token: str) -> dict[str, Any] | None:
        with self.lock:
            sess = self.verify_session(session_id, token)
            if not sess:
                return None
            sess["last_seen"] = time.strftime("%Y-%m-%d %H:%M:%S")
            sess["last_seen_mono"] = time.monotonic()
            cmd = sess.get("pending_command")
            if cmd:
                sess["pending_command"] = None
                if cmd.get("type") == "rescan":
                    sess["status"] = "scanning"
                elif cmd.get("type") == "install":
                    sess["status"] = "installing"
                    job = self.jobs.get(cmd.get("job_id", ""))
                    if job and job["status"] == "pending":
                        job["status"] = "running"
            return {"ok": True, "command": cmd}

    def update_scan_result(
        self,
        session_id: str,
        token: str,
        payload: dict[str, Any],
        maquinas_data: dict[str, Any],
        catalogo: list[dict[str, Any]],
    ) -> dict[str, Any] | None:
        with self.lock:
            sess = self.verify_session(session_id, token)
            if not sess:
                return None
            installed_ids = sorted(
                {str(x).strip() for x in (payload.get("installed_ids") or []) if str(x).strip()}
            )
            detected_map = payload.get("detected") if isinstance(payload.get("detected"), dict) else {}
            sess["installed_ids"] = installed_ids
            sess["detected"] = {str(k): str(v) for k, v in detected_map.items()}
            sess["last_seen"] = time.strftime("%Y-%m-%d %H:%M:%S")
            sess["last_seen_mono"] = time.monotonic()
            if sess["status"] == "scanning":
                sess["status"] = "idle"

            machine_id = sess.get("machine_id", "")
            if machine_id and any(m["id"] == machine_id for m in maquinas_data.get("maquinas", [])):
                inst_m = maquinas_data.setdefault("instalacoes", {}).setdefault(machine_id, {})
                now_str = sess["last_seen"]
                cat_ids = {sw["id"] for sw in catalogo}
                for sw_id in installed_ids:
                    if sw_id in cat_ids:
                        inst_m[sw_id] = {
                            "status": "instalado",
                            "motivo": f"Detectado na bancada ({detected_map.get(sw_id, 'instalado')})"
                            if detected_map.get(sw_id)
                            else "Detectado na bancada",
                            "exit_code": 0,
                            "hostname": sess["hostname"],
                            "atualizado_em": now_str,
                            "origem": "bancada",
                        }
            return self._serialize_session(sess)

    def disconnect_session(self, session_id: str, token: str) -> bool:
        with self.lock:
            sess = self.verify_session(session_id, token)
            if not sess:
                return False
            sess["status"] = "offline"
            sess["last_seen_mono"] = 0.0
            sess["pending_command"] = None
            return True

    def remove_session(self, session_id: str) -> bool:
        with self.lock:
            return self.sessions.pop(session_id, None) is not None

    def bind_machine(self, session_id: str, machine_id: str, maquinas_data: dict[str, Any]) -> dict[str, Any] | None:
        with self.lock:
            sess = self.sessions.get(session_id)
            if not sess:
                return None
            if not machine_id:
                sess["machine_id"] = ""
                sess["machine_name"] = sess["hardware"]
                return self._serialize_session(sess)
            m = next((x for x in maquinas_data.get("maquinas", []) if x["id"] == machine_id), None)
            if not m:
                return None
            sess["machine_id"] = m["id"]
            sess["machine_name"] = m["nome"]
            return self._serialize_session(sess)

    def request_rescan(self, session_id: str) -> tuple[bool, str]:
        with self.lock:
            sess = self.sessions.get(session_id)
            if not sess:
                return False, "Sessão de bancada não encontrada."
            if not self._is_online(sess):
                return False, "O computador não está online na bancada."
            if sess["status"] in ("installing", "waiting_manual"):
                return False, "Já existe uma instalação em andamento nesta máquina."
            sess["pending_command"] = {"type": "rescan"}
            sess["status"] = "scanning"
            return True, ""

    def create_install_job(
        self,
        session_id: str,
        itens: list[dict[str, Any]],
        destino: str,
        file_map: dict[str, str],
        ps1_content: str,
        pular_interativos: bool = False,
        forcar_reinstalacao: bool = False,
        job_id: str | None = None,
    ) -> tuple[dict[str, Any] | None, str]:
        with self.lock:
            sess = self.sessions.get(session_id)
            if not sess:
                return None, "Computador não encontrado na bancada."
            if not self._is_online(sess):
                return None, "O computador parece estar offline. Verifique a janela do LabSync na bancada."
            if sess["status"] in ("installing", "waiting_manual"):
                return None, "Já existe uma instalação em andamento neste computador."
            if not itens:
                return None, "Selecione ao menos um software para instalar."

            jid = job_id or secrets.token_hex(6)
            now_str = time.strftime("%Y-%m-%d %H:%M:%S")
            items_state: dict[str, dict[str, Any]] = {}
            ordered_ids: list[str] = []
            for sw in itens:
                sw_id = sw["id"]
                ordered_ids.append(sw_id)
                items_state[sw_id] = {
                    "software_id": sw_id,
                    "nome": sw["nome"],
                    "fase": sw.get("fase_ps1", "silencioso"),
                    "status": "na_fila",
                    "motivo": "Aguardando início",
                    "exit_code": 0,
                    "atualizado_em": now_str,
                }

            job = {
                "job_id": jid,
                "session_id": session_id,
                "machine_id": sess.get("machine_id", ""),
                "machine_name": sess.get("machine_name", sess["hostname"]),
                "hostname": sess["hostname"],
                "destino": destino,
                "file_map": dict(file_map),
                "pular_interativos": pular_interativos,
                "forcar_reinstalacao": forcar_reinstalacao,
                "software_ids": ordered_ids,
                "items": items_state,
                "status": "pending",
                "waiting_manual_software": None,
                "current_software": None,
                "cancel_requested": False,
                "started_at": now_str,
                "finished_at": "",
                "status_final": "",
                "logs": [f"[{time.strftime('%H:%M:%S')}] Fila criada com {len(ordered_ids)} software(s) para {sess['hostname']}."],
                "ps1_content": ps1_content,
            }
            self.jobs[jid] = job
            sess["current_job_id"] = jid
            sess["status"] = "installing"
            sess["pending_command"] = {
                "type": "install",
                "job_id": jid,
                "pular_interativos": pular_interativos,
                "forcar_reinstalacao": forcar_reinstalacao,
            }
            return self._serialize_job(job), ""

    def cancel_job(self, job_id: str) -> tuple[bool, str]:
        with self.lock:
            job = self.jobs.get(job_id)
            if not job:
                return False, "Job não encontrado."
            job["cancel_requested"] = True
            job["logs"].append(f"[{time.strftime('%H:%M:%S')}] Cancelamento solicitado pelo operador...")
            if job["status"] == "pending":
                job["status"] = "cancelled"
                job["finished_at"] = time.strftime("%Y-%m-%d %H:%M:%S")
                sess = self.sessions.get(job["session_id"])
                if sess:
                    sess["pending_command"] = None
                    sess["status"] = "idle"
            return True, ""

    def record_job_progress(
        self,
        job_id: str,
        token: str,
        payload: dict[str, Any],
        maquinas_data: dict[str, Any],
    ) -> tuple[dict[str, Any] | None, bool]:
        """Atualiza o status de um software em andamento. Retorna (job_snapshot, cancel_requested)."""
        with self.lock:
            job, sess = self.verify_job_token(job_id, token)
            if not job or not sess:
                return None, False

            sess["last_seen"] = time.strftime("%Y-%m-%d %H:%M:%S")
            sess["last_seen_mono"] = time.monotonic()

            sw_id = str(payload.get("software_id") or "").strip()
            nome = str(payload.get("nome") or sw_id).strip()
            estado = str(payload.get("estado") or "").strip().lower()
            motivo = str(payload.get("motivo") or "").strip()
            exit_code = int(payload.get("exit_code") or 0)
            log_line = str(payload.get("log") or "").strip()
            now_str = time.strftime("%Y-%m-%d %H:%M:%S")

            if log_line:
                job["logs"].append(f"[{time.strftime('%H:%M:%S')}] {log_line}")
                if len(job["logs"]) > 300:
                    job["logs"] = job["logs"][-300:]

            if sw_id:
                item = job["items"].setdefault(
                    sw_id,
                    {
                        "software_id": sw_id,
                        "nome": nome,
                        "fase": str(payload.get("fase") or "silencioso"),
                        "status": "na_fila",
                        "motivo": "",
                        "exit_code": 0,
                        "atualizado_em": now_str,
                    },
                )
                if estado:
                    item["status"] = estado
                item["motivo"] = motivo
                item["exit_code"] = exit_code
                item["atualizado_em"] = now_str

                if estado == "aguardando_manual":
                    job["status"] = "waiting_manual"
                    job["waiting_manual_software"] = {"software_id": sw_id, "nome": item["nome"]}
                    job["current_software"] = {"software_id": sw_id, "nome": item["nome"], "estado": estado}
                    sess["status"] = "waiting_manual"
                elif estado in ("baixando", "instalando"):
                    job["status"] = "running"
                    job["waiting_manual_software"] = None
                    job["current_software"] = {"software_id": sw_id, "nome": item["nome"], "estado": estado}
                    sess["status"] = "installing"
                elif estado in ("instalado", "erro", "nao_instalado"):
                    if job.get("waiting_manual_software") and job["waiting_manual_software"].get("software_id") == sw_id:
                        job["waiting_manual_software"] = None
                        job["status"] = "running"
                        sess["status"] = "installing"
                    if estado == "instalado" and sw_id not in sess["installed_ids"]:
                        sess["installed_ids"].append(sw_id)
                        sess["installed_ids"].sort()

                    # Atualiza imediatamente a matriz de Computadores se já houver modelo vinculado
                    mid = job.get("machine_id") or sess.get("machine_id")
                    if mid and any(m["id"] == mid for m in maquinas_data.get("maquinas", [])):
                        inst_m = maquinas_data.setdefault("instalacoes", {}).setdefault(mid, {})
                        inst_m[sw_id] = {
                            "status": estado,
                            "motivo": motivo,
                            "exit_code": exit_code,
                            "hostname": sess["hostname"],
                            "atualizado_em": now_str,
                            "origem": "bancada",
                        }

            return self._serialize_job(job), bool(job["cancel_requested"])

    def finish_job(
        self,
        job_id: str,
        token: str,
        payload: dict[str, Any],
        maquinas_data: dict[str, Any],
        catalogo: list[dict[str, Any]],
    ) -> tuple[dict[str, Any] | None, dict[str, Any] | None]:
        """Finaliza o job e aplica o relatório completo na matriz de Computadores."""
        with self.lock:
            job, sess = self.verify_job_token(job_id, token)
            if not job or not sess:
                return None, None

            now_str = time.strftime("%Y-%m-%d %H:%M:%S")
            sess["last_seen"] = now_str
            sess["last_seen_mono"] = time.monotonic()
            sess["status"] = "idle"

            status_final = str(payload.get("status_final") or "Concluído normalmente").strip()
            job["finished_at"] = now_str
            job["status_final"] = status_final
            job["waiting_manual_software"] = None
            job["current_software"] = None
            if job["cancel_requested"]:
                job["status"] = "cancelled"
            elif status_final.lower().startswith("erro"):
                job["status"] = "failed"
            else:
                job["status"] = "completed"

            job["logs"].append(f"[{time.strftime('%H:%M:%S')}] Execução finalizada: {status_final}")

            # Atualiza os itens do job com o payload final se veio completo
            for r in payload.get("resultados") or []:
                if not isinstance(r, dict):
                    continue
                sw_id = str(r.get("software_id") or "").strip()
                if sw_id and sw_id in job["items"]:
                    st = str(r.get("status") or "erro").strip().lower()
                    job["items"][sw_id]["status"] = st
                    job["items"][sw_id]["motivo"] = str(r.get("motivo") or "").strip()
                    job["items"][sw_id]["exit_code"] = int(r.get("exit_code") or 0)
                    job["items"][sw_id]["atualizado_em"] = now_str
                    if st == "instalado" and sw_id not in sess["installed_ids"]:
                        sess["installed_ids"].append(sw_id)
            sess["installed_ids"].sort()

            resumo = None
            if payload.get("resultados"):
                resumo = aplicar_relatorio_maquina(
                    maquinas_data,
                    catalogo,
                    payload,
                    origem="bancada",
                    machine_id_override=job.get("machine_id") or sess.get("machine_id") or "",
                )
                if resumo and resumo.get("machine_id"):
                    sess["machine_id"] = resumo["machine_id"]
                    sess["machine_name"] = resumo["maquina"]["nome"]
                    job["machine_id"] = resumo["machine_id"]
                    job["machine_name"] = resumo["maquina"]["nome"]

            return self._serialize_job(job), resumo

    def fetch_installer_for_job(
        self,
        job_id: str,
        token: str,
        sw_id: str,
        smb_creds: dict[str, Any] | None,
    ) -> tuple[Path | None, str, bool, str]:
        """
        Prepara o arquivo instalador para entrega HTTP à bancada.
        Retorna (caminho_local, nome_arquivo, remover_apos_envio, erro).
        """
        with self.lock:
            job, sess = self.verify_job_token(job_id, token)
            if not job or not sess:
                return None, "", False, "Sessão ou token inválido."
            filename = job["file_map"].get(sw_id, "")
            destino = job["destino"]

        if not filename:
            return None, "", False, f"Instalador não mapeado para '{sw_id}'."

        smb_info = smb_client.parse_smb_url(destino)
        if not smb_info:
            local_file = Path(destino).expanduser() / filename
            if not local_file.is_file():
                return None, filename, False, f"Arquivo '{filename}' não encontrado na pasta local."
            return local_file, filename, False, ""

        host, share, subpath = smb_info
        tmp_dir = self._ensure_tmp_dir()
        tmp_file = tmp_dir / f"{secrets.token_hex(6)}_{Path(filename).name}"
        ok, err = smb_client.download_file(host, share, subpath, smb_creds, filename, tmp_file)
        if not ok:
            tmp_file.unlink(missing_ok=True)
            return None, filename, False, err or f"Falha ao baixar '{filename}' do Samba."
        return tmp_file, Path(filename).name, True, ""

    def get_job_script(self, job_id: str, token: str) -> str | None:
        with self.lock:
            job, _ = self.verify_job_token(job_id, token)
            if not job:
                return None
            return job.get("ps1_content") or ""

    def _is_online(self, sess: dict[str, Any]) -> bool:
        if sess.get("status") == "offline":
            return False
        # Durante instalação ativa, o agente pode demorar entre chamadas de progresso
        if sess.get("status") in ("installing", "waiting_manual"):
            return (time.monotonic() - float(sess.get("last_seen_mono") or 0.0)) < 3600.0
        return (time.monotonic() - float(sess.get("last_seen_mono") or 0.0)) < SESSION_OFFLINE_SECONDS

    def _serialize_session(self, sess: dict[str, Any], include_token: bool = False) -> dict[str, Any]:
        online = self._is_online(sess)
        out = {
            "session_id": sess["session_id"],
            "hostname": sess["hostname"],
            "ip": sess["ip"],
            "username": sess["username"],
            "manufacturer": sess["manufacturer"],
            "hardware_model": sess["hardware_model"],
            "hardware": sess["hardware"],
            "os_caption": sess["os_caption"],
            "is_admin": sess["is_admin"],
            "machine_id": sess["machine_id"],
            "machine_name": sess["machine_name"],
            "installed_ids": list(sess["installed_ids"]),
            "connected_at": sess["connected_at"],
            "last_seen": sess["last_seen"],
            "online": online,
            "status": sess["status"] if online else "offline",
            "current_job_id": sess["current_job_id"],
        }
        if include_token:
            out["token"] = sess["token"]
        return out

    @staticmethod
    def _serialize_job(job: dict[str, Any]) -> dict[str, Any]:
        items_list = [job["items"][sw_id] for sw_id in job["software_ids"] if sw_id in job["items"]]
        total = len(items_list)
        done = sum(1 for it in items_list if it["status"] in ("instalado", "erro", "nao_instalado"))
        instalados = sum(1 for it in items_list if it["status"] == "instalado")
        erros = sum(1 for it in items_list if it["status"] == "erro")
        nao_inst = sum(1 for it in items_list if it["status"] == "nao_instalado")
        return {
            "job_id": job["job_id"],
            "session_id": job["session_id"],
            "machine_id": job["machine_id"],
            "machine_name": job["machine_name"],
            "hostname": job["hostname"],
            "status": job["status"],
            "cancel_requested": job["cancel_requested"],
            "waiting_manual_software": job["waiting_manual_software"],
            "current_software": job["current_software"],
            "started_at": job["started_at"],
            "finished_at": job["finished_at"],
            "status_final": job["status_final"],
            "total": total,
            "done": done,
            "instalados": instalados,
            "erros": erros,
            "nao_instalados": nao_inst,
            "items": items_list,
            "logs": list(job["logs"][-120:]),
        }

    def snapshot(self) -> dict[str, Any]:
        with self.lock:
            sessions = [self._serialize_session(s) for s in self.sessions.values()]
            sessions.sort(key=lambda s: (not s["online"], s["connected_at"]), reverse=False)
            jobs = [self._serialize_job(j) for j in self.jobs.values()]
            jobs.sort(key=lambda j: j["started_at"], reverse=True)
            online_count = sum(1 for s in sessions if s["online"])
            return {
                "sessions": sessions,
                "jobs": jobs[:15],
                "online_count": online_count,
            }


def gerar_script_bancada_ps1(server_url: str, catalogo: list[dict[str, Any]]) -> str:
    """
    Gera o script PowerShell leve da bancada (executado com irm http://IP:8765/bancada | iex).
    Eleva como Administrador automaticamente se preciso, escaneia os softwares instalados e fica
    aguardando comandos do LabSync na janela visível do PC da bancada.
    """
    base_url = server_url.rstrip("/")
    checks_lines = []
    for idx, sw in enumerate(catalogo):
        sw_id = _ps_single_quote(sw["id"])
        nome = _ps_single_quote(sw["nome"])
        custom_reg = (sw.get("check_registry") or "").strip()
        fallback_reg = re.escape(sw["nome"].strip()) if len(sw["nome"].strip()) >= 4 else ""
        reg = _ps_single_quote(custom_reg or fallback_reg)
        chk_path = _ps_single_quote((sw.get("check_path") or "").strip())
        if not chk_path and sw.get("fase_ps1") == "portatil":
            port = sw.get("portable") or {}
            if port.get("destino"):
                chk_path = _ps_single_quote(str(port["destino"]))
        virgula = "," if idx < len(catalogo) - 1 else ""
        checks_lines.append(f"    @{{ id = '{sw_id}'; nome = '{nome}'; reg = '{reg}'; path = '{chk_path}' }}{virgula}")

    checks_block = "\r\n".join(checks_lines)

    linhas = [
        f'$ServerUrl = "{base_url}"',
        '$ErrorActionPreference = "Continue"',
        'try { [Net.ServicePointManager]::SecurityProtocol = [Net.ServicePointManager]::SecurityProtocol -bor [Net.SecurityProtocolType]::Tls12 } catch {}',
        'try { [Console]::OutputEncoding = [System.Text.Encoding]::UTF8 } catch {}',
        '$Host.UI.RawUI.WindowTitle = "LabSync — Bancada Conectada"',
        "",
        '# Auto-elevação como Administrador caso aberto em PowerShell comum',
        '$EhAdmin = ([Security.Principal.WindowsPrincipal][Security.Principal.WindowsIdentity]::GetCurrent()).IsInRole([Security.Principal.WindowsBuiltInRole]::Administrator)',
        'if (-not $EhAdmin) {',
        '    Write-Host "Solicitando permissao de Administrador para conectar na bancada..." -ForegroundColor Yellow',
        '    $cmdElev = "[Net.ServicePointManager]::SecurityProtocol = [Net.ServicePointManager]::SecurityProtocol -bor [Net.SecurityProtocolType]::Tls12; irm \'$ServerUrl/bancada\' | iex"',
        '    Start-Process -FilePath "powershell.exe" -ArgumentList @("-NoProfile", "-ExecutionPolicy", "Bypass", "-NoExit", "-Command", $cmdElev) -Verb RunAs',
        '    return',
        '}',
        "",
        '$CatalogoChecks = @(',
        checks_block,
        ')',
        "",
        'function Invoke-LabSyncJson {',
        '    param([string]$Method, [string]$Path, [object]$BodyObj = $null, [int]$Timeout = 20)',
        '    $uri = "$ServerUrl$Path"',
        '    if ($null -ne $BodyObj) {',
        '        $json = $BodyObj | ConvertTo-Json -Depth 6',
        '        $bytes = [System.Text.Encoding]::UTF8.GetBytes($json)',
        '        return Invoke-RestMethod -Method $Method -Uri $uri -ContentType "application/json; charset=utf-8" -Body $bytes -TimeoutSec $Timeout',
        '    }',
        '    return Invoke-RestMethod -Method $Method -Uri $uri -TimeoutSec $Timeout',
        '}',
        "",
        'function Get-ProgramasInstaladosBancada {',
        '    $chaves = @(',
        '        "HKLM:\\Software\\Microsoft\\Windows\\CurrentVersion\\Uninstall",',
        '        "HKLM:\\Software\\WOW6432Node\\Microsoft\\Windows\\CurrentVersion\\Uninstall",',
        '        "HKCU:\\Software\\Microsoft\\Windows\\CurrentVersion\\Uninstall",',
        '        "HKCU:\\Software\\WOW6432Node\\Microsoft\\Windows\\CurrentVersion\\Uninstall",',
        '        "Registry::HKEY_USERS\\*\\Software\\Microsoft\\Windows\\CurrentVersion\\Uninstall"',
        '    )',
        '    $nomes = @()',
        '    foreach ($c in $chaves) {',
        '        try {',
        '            $subchaves = Get-ChildItem -Path $c -ErrorAction SilentlyContinue',
        '            foreach ($sk in $subchaves) {',
        '                try {',
        '                    $dn = $sk.GetValue("DisplayName")',
        '                    if ($dn) { $nomes += $dn.ToString() }',
        '                } catch {}',
        '            }',
        '        } catch {}',
        '    }',
        '    try {',
        '        $msiKeys = Get-ChildItem -Path "HKLM:\\Software\\Classes\\Installer\\Products" -ErrorAction SilentlyContinue',
        '        foreach ($mk in $msiKeys) {',
        '            try {',
        '                $pn = $mk.GetValue("ProductName")',
        '                if ($pn) { $nomes += $pn.ToString() }',
        '            } catch {}',
        '        }',
        '    } catch {}',
        '    try {',
        '        $appx = Get-AppxPackage -AllUsers -ErrorAction SilentlyContinue',
        '        if (-not $appx) { $appx = Get-AppxPackage -ErrorAction SilentlyContinue }',
        '        if ($appx) { $nomes += ($appx | ForEach-Object { $_.Name.ToString() }) }',
        '    } catch {}',
        '    try {',
        '        $printers = Get-Printer -ErrorAction SilentlyContinue',
        '        if ($printers) { $nomes += ($printers | ForEach-Object { $_.Name.ToString() }) }',
        '    } catch {}',
        '    return ($nomes | Select-Object -Unique)',
        '}',
        "",
        'function Get-InventarioBancada {',
        '    $progs = Get-ProgramasInstaladosBancada',
        '    $ids = @()',
        '    $det = @{}',
        '    foreach ($sw in $CatalogoChecks) {',
        '        $found = $null',
        '        if ($sw.path) {',
        '            foreach ($p in ($sw.path -split ";")) {',
        '                if (-not $p) { continue }',
        '                $f = Get-Item -Path $p -ErrorAction SilentlyContinue | Select-Object -First 1',
        '                if ($f) { $found = $f.FullName; break }',
        '            }',
        '        }',
        '        if (-not $found -and $sw.reg) {',
        '            try {',
        '                $m = $progs | Where-Object { $_ -match $sw.reg } | Select-Object -First 1',
        '                if ($m) { $found = $m }',
        '            } catch {}',
        '        }',
        '        if ($found) {',
        '            $ids += $sw.id',
        '            $det[$sw.id] = $found',
        '        }',
        '    }',
        '    return @{ installed_ids = $ids; detected = $det }',
        '}',
        "",
        'Write-Host "============================================================================" -ForegroundColor Cyan',
        'Write-Host " LabSync - Modo Bancada" -ForegroundColor Cyan',
        'Write-Host " Servidor: $ServerUrl" -ForegroundColor White',
        'Write-Host "============================================================================" -ForegroundColor Cyan',
        'Write-Host "Identificando hardware e softwares ja instalados..." -ForegroundColor Gray',
        "",
        '$cs = Get-CimInstance Win32_ComputerSystem -ErrorAction SilentlyContinue',
        'if (-not $cs) { $cs = Get-WmiObject Win32_ComputerSystem -ErrorAction SilentlyContinue }',
        '$os = Get-CimInstance Win32_OperatingSystem -ErrorAction SilentlyContinue',
        '$FabricanteHW = if ($cs -and $cs.Manufacturer) { $cs.Manufacturer.ToString().Trim() } else { "" }',
        '$ModeloHW     = if ($cs -and $cs.Model) { $cs.Model.ToString().Trim() } else { "" }',
        '$OsCaption    = if ($os -and $os.Caption) { $os.Caption.ToString().Trim() } else { "Windows" }',
        '$invInicial   = Get-InventarioBancada',
        "",
        '$regBody = @{',
        '    hostname       = $env:COMPUTERNAME',
        '    username       = $env:USERNAME',
        '    manufacturer   = $FabricanteHW',
        '    hardware_model = $ModeloHW',
        '    os_caption     = $OsCaption',
        '    is_admin       = $EhAdmin',
        '    installed_ids  = @($invInicial.installed_ids)',
        '    detected       = $invInicial.detected',
        '}',
        "",
        'try {',
        '    $regResp = Invoke-LabSyncJson -Method Post -Path "/api/workbench/register" -BodyObj $regBody -Timeout 25',
        '} catch {',
        '    Write-Host "ERRO ao conectar no LabSync ($ServerUrl): $_" -ForegroundColor Red',
        '    Write-Host "Verifique se o LabSync esta rodando na rede e se o firewall permite a porta." -ForegroundColor Yellow',
        '    return',
        '}',
        "",
        '$SessionId = $regResp.session.session_id',
        '$Token     = $regResp.session.token',
        '$ModeloLab = $regResp.session.machine_name',
        'Write-Host "Conectado como: $($env:COMPUTERNAME) ($ModeloLab)" -ForegroundColor Green',
        'Write-Host "Softwares ja detectados neste PC: $($invInicial.installed_ids.Count) de $($CatalogoChecks.Count)" -ForegroundColor Cyan',
        'Write-Host "Aguardando comandos do LabSync no navegador... (Ctrl+C para encerrar)" -ForegroundColor Green',
        'Write-Host ""',
        "",
        'try {',
        '    while ($true) {',
        '        try {',
        '            $poll = Invoke-LabSyncJson -Method Get -Path "/api/workbench/poll?session_id=$SessionId&token=$Token" -Timeout 15',
        '        } catch {',
        '            Write-Host "[$(Get-Date -Format \'HH:mm:ss\')] Reconectando ao LabSync..." -ForegroundColor Yellow',
        '            Start-Sleep -Seconds 4',
        '            continue',
        '        }',
        '        $cmd = $poll.command',
        '        if ($cmd -and $cmd.type -eq "rescan") {',
        '            Write-Host "[$(Get-Date -Format \'HH:mm:ss\')] Re-escaneando softwares instalados..." -ForegroundColor Cyan',
        '            $inv = Get-InventarioBancada',
        '            $scanBody = @{ session_id = $SessionId; token = $Token; installed_ids = @($inv.installed_ids); detected = $inv.detected }',
        '            try { Invoke-LabSyncJson -Method Post -Path "/api/workbench/scan-result" -BodyObj $scanBody -Timeout 25 | Out-Null } catch {}',
        '            Write-Host "[$(Get-Date -Format \'HH:mm:ss\')] Scan enviado ($($inv.installed_ids.Count) instalados). Aguardando comandos..." -ForegroundColor Green',
        '        } elseif ($cmd -and $cmd.type -eq "install") {',
        '            $jobId = $cmd.job_id',
        '            Write-Host ""',
        '            Write-Host "[$(Get-Date -Format \'HH:mm:ss\')] === INICIANDO INSTALACAO REMOTA (Job: $jobId) ===" -ForegroundColor Cyan',
        '            $jobScriptPath = Join-Path $env:TEMP "labsync_job_${jobId}.ps1"',
        '            try {',
        '                $scriptUri = "$ServerUrl/api/workbench/job-script/${jobId}?token=${Token}"',
        '                $wc = New-Object System.Net.WebClient',
        '                $wc.Encoding = [System.Text.Encoding]::UTF8',
        '                $scriptTxt = $wc.DownloadString($scriptUri)',
        '                [System.IO.File]::WriteAllText($jobScriptPath, $scriptTxt, (New-Object System.Text.UTF8Encoding($true)))',
        '                $psArgs = @("-NoProfile", "-ExecutionPolicy", "Bypass", "-File", $jobScriptPath, "-ServidorUrl", $ServerUrl, "-JobId", $jobId, "-TokenBancada", $Token)',
        '                if ($cmd.pular_interativos) { $psArgs += "-PularInterativos" }',
        '                if ($cmd.forcar_reinstalacao) { $psArgs += "-ForcarReinstalacao" }',
        '                & powershell.exe @psArgs',
        '            } catch {',
        '                Write-Host "[$(Get-Date -Format \'HH:mm:ss\')] Erro ao executar job ${jobId}: $_" -ForegroundColor Red',
        '                $failBody = @{ status_final = "Erro ao executar job: $($_.Exception.Message)"; resultados = @() }',
        '                try { Invoke-LabSyncJson -Method Post -Path "/api/workbench/job-finish/${jobId}?token=${Token}" -BodyObj $failBody -Timeout 15 | Out-Null } catch {}',
        '            } finally {',
        '                if (Test-Path -LiteralPath $jobScriptPath) { Remove-Item -LiteralPath $jobScriptPath -Force -ErrorAction SilentlyContinue }',
        '            }',
        '            Write-Host "[$(Get-Date -Format \'HH:mm:ss\')] Atualizando inventario pos-instalacao..." -ForegroundColor Cyan',
        '            $invPos = Get-InventarioBancada',
        '            $scanPos = @{ session_id = $SessionId; token = $Token; installed_ids = @($invPos.installed_ids); detected = $invPos.detected }',
        '            try { Invoke-LabSyncJson -Method Post -Path "/api/workbench/scan-result" -BodyObj $scanPos -Timeout 25 | Out-Null } catch {}',
        '            Write-Host "[$(Get-Date -Format \'HH:mm:ss\')] Pronto na bancada! Aguardando proximos comandos..." -ForegroundColor Green',
        '        }',
        '        Start-Sleep -Seconds 2',
        '    }',
        '} finally {',
        '    try { Invoke-LabSyncJson -Method Post -Path "/api/workbench/disconnect" -BodyObj @{ session_id = $SessionId; token = $Token } -Timeout 5 | Out-Null } catch {}',
        '    Write-Host "Desconectado da bancada LabSync." -ForegroundColor Yellow',
        '}',
    ]
    return "\r\n".join(linhas) + "\r\n"


def gerar_conectar_bancada_bat(server_url: str) -> str:
    """Gera o launcher .bat de 1 clique para conectar qualquer PC Windows na bancada do LabSync."""
    base_url = server_url.rstrip("/")
    linhas = [
        "@echo off",
        "setlocal",
        "title LabSync - Conectar na Bancada",
        f'set "LABSYNC_URL={base_url}"',
        "",
        "net session >nul 2>&1",
        "if %errorlevel% neq 0 (",
        "    echo Solicitando permissao de Administrador...",
        '    copy /y "%~f0" "%TEMP%\\_labsync_conectar_bancada.bat" >nul 2>&1',
        '    powershell -NoProfile -ExecutionPolicy Bypass -Command "Start-Process -FilePath \'%TEMP%\\_labsync_conectar_bancada.bat\' -Verb RunAs"',
        "    exit /b",
        ")",
        "",
        "echo Conectando ao LabSync em %LABSYNC_URL% ...",
        'powershell -NoProfile -ExecutionPolicy Bypass -Command "[Net.ServicePointManager]::SecurityProtocol = [Net.ServicePointManager]::SecurityProtocol -bor [Net.SecurityProtocolType]::Tls12; irm \'%LABSYNC_URL%/bancada\' | iex"',
        'if exist "%TEMP%\\_labsync_conectar_bancada.bat" del /f /q "%TEMP%\\_labsync_conectar_bancada.bat" >nul 2>&1',
        "echo.",
        "pause",
    ]
    return "\r\n".join(linhas) + "\r\n"
