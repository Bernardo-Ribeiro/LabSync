#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""Despachante de acordar (POST /wake) com assinatura HMAC-SHA256, anti-SSRF e fila controlada de concorrência."""

from __future__ import annotations

import json
import logging
import socket
import threading
from typing import Any, Callable
from urllib.error import HTTPError, URLError
from urllib.request import HTTPRedirectHandler, ProxyHandler, Request, build_opener

from .fleet_db import FleetDB
from .fleet_security import (
    DEFAULT_AGENT_PORT,
    sign_payload,
    validate_agent_port,
    validate_lan_ipv4,
)

logger = logging.getLogger("labsync.fleet_dispatcher")

HttpSender = Callable[[str, dict[str, str], bytes, float], tuple[bool, str]]
TcpProber = Callable[[str, int, float], tuple[bool, str]]
WAKE_HMAC_CONTEXT = "server->agent:POST:/wake/"


def _default_tcp_prober(ip_address: str, port: int, timeout: float) -> tuple[bool, str]:
    try:
        with socket.create_connection((ip_address, port), timeout=timeout):
            return True, "online"
    except OSError as exc:
        return False, f"Inacessível: {exc}"


class _NoRedirectHandler(HTTPRedirectHandler):
    """Bloqueia redirecionamentos HTTP 3xx para evitar bypass de proteção anti-SSRF."""

    def redirect_request(self, req: Any, fp: Any, code: int, msg: str, headers: Any, newurl: str) -> None:
        raise HTTPError(req.full_url, code, "Redirecionamento bloqueado por política anti-SSRF", headers, fp)


_NO_REDIRECT_OPENER = build_opener(ProxyHandler({}), _NoRedirectHandler())


def _default_http_sender(url: str, headers: dict[str, str], body: bytes, timeout: float) -> tuple[bool, str]:
    req = Request(url, data=body, headers=headers, method="POST")
    try:
        with _NO_REDIRECT_OPENER.open(req, timeout=timeout) as resp:
            raw = resp.read(4096).decode("utf-8", errors="replace")
            if 200 <= resp.status < 300:
                return True, raw
            return False, f"HTTP {resp.status}: {raw[:160]}"
    except HTTPError as exc:
        return False, f"HTTP {exc.code}: {exc.reason}"
    except (URLError, TimeoutError, OSError) as exc:
        return False, f"Falha de conexão ao agente: {exc}"


class FleetWakeDispatcher:
    """Acorda PCs da frota sob demanda com assinatura HMAC e controle de concorrência por lote."""

    def __init__(
        self,
        fleet_db: FleetDB,
        secret: str,
        http_sender: HttpSender | None = None,
        wake_timeout: float = 8.0,
        tcp_prober: TcpProber | None = None,
        probe_timeout: float = 1.5,
    ) -> None:
        self.db = fleet_db
        self.secret = secret
        self._sender: HttpSender = http_sender or _default_http_sender
        self.wake_timeout = wake_timeout
        self._prober: TcpProber = tcp_prober or _default_tcp_prober
        self.probe_timeout = probe_timeout

    def probe_machine(self, ip_address: str, agent_port: int = DEFAULT_AGENT_PORT) -> tuple[bool, str]:
        """Valida IP privado de LAN (anti-SSRF) e testa conexão TCP na porta do agente."""
        ok_ip, ip_res = validate_lan_ipv4(ip_address)
        if not ok_ip:
            return False, ip_res
        ok_port, port_res = validate_agent_port(agent_port or DEFAULT_AGENT_PORT)
        if not ok_port:
            return False, str(port_res)
        return self._prober(ip_res, int(port_res), self.probe_timeout)

    def probe_machines(
        self,
        machines: list[dict[str, Any]],
        max_concurrent: int = 10,
    ) -> list[dict[str, Any]]:
        """Sonda conectividade TCP em lote com semáforo de concorrência e atualiza o banco."""
        conc = max(1, min(30, int(max_concurrent or 10)))
        sem = threading.Semaphore(conc)
        results: list[dict[str, Any]] = []
        res_lock = threading.Lock()
        threads: list[threading.Thread] = []

        def _probe_one(m: dict[str, Any]) -> None:
            with sem:
                mid = str(m.get("id") or "")
                ip = str(m.get("ip_address") or "")
                port = int(m.get("agent_port") or DEFAULT_AGENT_PORT)
                ok, detail = self.probe_machine(ip, port)
                updated = self.db.update_machine_reachability(mid, ok)
                with res_lock:
                    results.append(
                        {
                            "machine_id": mid,
                            "hostname": m.get("hostname", ""),
                            "ip_address": ip,
                            "reachable": ok,
                            "status": updated["status"] if updated else ("sleeping" if ok else "offline"),
                            "detail": detail,
                        }
                    )

        for m in machines:
            th = threading.Thread(target=_probe_one, args=(m,), daemon=True)
            threads.append(th)
            th.start()

        for th in threads:
            th.join()

        return results

    def send_wake(
        self,
        ip_address: str,
        agent_port: int,
        payload: dict[str, Any],
    ) -> tuple[bool, str]:
        """Valida IP privado de LAN (anti-SSRF), assina com HMAC-SHA256 e envia POST /wake/."""
        ok_ip, ip_res = validate_lan_ipv4(ip_address)
        if not ok_ip:
            return False, ip_res
        ok_port, port_res = validate_agent_port(agent_port or DEFAULT_AGENT_PORT)
        if not ok_port:
            return False, str(port_res)

        body = json.dumps(payload, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
        headers = sign_payload(self.secret, body, context=WAKE_HMAC_CONTEXT)
        headers["Content-Type"] = "application/json; charset=utf-8"
        url = f"http://{ip_res}:{port_res}/wake/"
        return self._sender(url, headers, body, self.wake_timeout)

    def send_rescan(
        self,
        ip_address: str,
        agent_port: int,
        machine_id: str,
        server_url: str,
    ) -> tuple[bool, str]:
        """Envia comando assinado action='rescan' para o agente re-escanear softwares instalados."""
        return self.send_wake(
            ip_address,
            agent_port,
            {
                "action": "rescan",
                "machine_id": machine_id,
                "server_url": server_url,
            },
        )

    def dispatch_rescan_async(
        self,
        machines: list[dict[str, Any]],
        server_url: str,
        max_concurrent: int = 5,
        on_result: Callable[[dict[str, Any], bool, str], None] | None = None,
    ) -> None:
        """Dispara varreduras de inventário em lote com semáforo de concorrência."""
        conc = max(1, min(20, int(max_concurrent or 5)))

        def _run() -> None:
            sem = threading.Semaphore(conc)
            threads: list[threading.Thread] = []

            def _scan_one(m: dict[str, Any]) -> None:
                with sem:
                    ok, msg = self.send_rescan(
                        str(m.get("ip_address") or ""),
                        int(m.get("agent_port") or DEFAULT_AGENT_PORT),
                        str(m.get("id") or ""),
                        server_url,
                    )
                    if on_result:
                        on_result(m, ok, msg)

            for m in machines:
                th = threading.Thread(target=_scan_one, args=(m,), daemon=True)
                threads.append(th)
                th.start()
            for th in threads:
                th.join()

        threading.Thread(target=_run, daemon=True).start()

    def send_update_agent(
        self,
        ip_address: str,
        agent_port: int,
        machine_id: str,
        server_url: str,
    ) -> tuple[bool, str]:
        """Envia comando assinado action='update_agent' para o agente se auto-atualizar."""
        return self.send_wake(
            ip_address,
            agent_port,
            {
                "action": "update_agent",
                "machine_id": machine_id,
                "server_url": server_url,
            },
        )

    def dispatch_update_agent_async(
        self,
        machines: list[dict[str, Any]],
        server_url: str,
        max_concurrent: int = 5,
        on_result: Callable[[dict[str, Any], bool, str], None] | None = None,
    ) -> None:
        """Dispara atualizações de agente em lote com semáforo de concorrência."""
        conc = max(1, min(20, int(max_concurrent or 5)))

        def _run() -> None:
            sem = threading.Semaphore(conc)
            threads: list[threading.Thread] = []

            def _update_one(m: dict[str, Any]) -> None:
                with sem:
                    ok, msg = self.send_update_agent(
                        str(m.get("ip_address") or ""),
                        int(m.get("agent_port") or DEFAULT_AGENT_PORT),
                        str(m.get("id") or ""),
                        server_url,
                    )
                    if on_result:
                        on_result(m, ok, msg)

            for m in machines:
                th = threading.Thread(target=_update_one, args=(m,), daemon=True)
                threads.append(th)
                th.start()
            for th in threads:
                th.join()

        threading.Thread(target=_run, daemon=True).start()

    def dispatch_deployment_async(
        self,
        deployment_id: str,
        server_url: str,
        on_update: Callable[[dict[str, Any]], None] | None = None,
        on_log: Callable[[str], None] | None = None,
    ) -> None:
        """Dispara sinais /wake respeitando max_concurrent do deployment em thread em segundo plano."""
        t = threading.Thread(
            target=self._run_deployment,
            args=(deployment_id, server_url, on_update, on_log),
            daemon=True,
        )
        t.start()

    def _run_deployment(
        self,
        deployment_id: str,
        server_url: str,
        on_update: Callable[[dict[str, Any]], None] | None = None,
        on_log: Callable[[str], None] | None = None,
    ) -> None:
        dep = self.db.get_deployment(deployment_id)
        if not dep:
            return

        max_conc = max(1, min(20, int(dep.get("max_concurrent") or 5)))
        sem = threading.Semaphore(max_conc)
        threads: list[threading.Thread] = []

        def _wake_one(target: dict[str, Any]) -> None:
            mid = target["machine_id"]
            host_lbl = target.get("hostname") or mid
            with sem:
                self.db.update_deployment_target(deployment_id, mid, "waking")
                if on_log:
                    on_log(f"[Wake] Acordando {host_lbl} ({target.get('ip_address')}:{target.get('agent_port') or DEFAULT_AGENT_PORT})...")
                ok, msg = self.send_wake(
                    target.get("ip_address", ""),
                    int(target.get("agent_port") or DEFAULT_AGENT_PORT),
                    {
                        "action": "wake",
                        "deployment_id": deployment_id,
                        "machine_id": mid,
                        "software_ids": target.get("software_ids", []),
                        "server_url": server_url,
                    },
                )
                if ok:
                    self.db.update_deployment_target(deployment_id, mid, "running")
                    if on_log:
                        on_log(f"[Wake] {host_lbl} acordado com sucesso (entrando na Bancada ao vivo).")
                else:
                    self.db.update_deployment_target(deployment_id, mid, "unreachable", error=msg)
                    if on_log:
                        on_log(f"[Wake] {host_lbl} inacessível: {msg}")
                if on_update:
                    updated = self.db.get_deployment(deployment_id)
                    if updated:
                        on_update(updated)

        for target in dep.get("targets", []):
            if target.get("status") != "queued":
                continue
            th = threading.Thread(target=_wake_one, args=(target,), daemon=True)
            threads.append(th)
            th.start()

        for th in threads:
            th.join()
