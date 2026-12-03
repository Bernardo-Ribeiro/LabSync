#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""Camada de segurança da frota: segredo HMAC (0600), assinatura anti-replay e validação anti-SSRF."""

from __future__ import annotations

import hashlib
import hmac
import ipaddress
import os
import re
import secrets
import threading
import time
from pathlib import Path
from typing import Any
from urllib.parse import urlparse

DEFAULT_AGENT_PORT = 8766
MIN_AGENT_PORT = 1024
MAX_AGENT_PORT = 65535
DEFAULT_MAX_SKEW_SECONDS = 60
PBKDF2_ITERATIONS = 200_000
MIN_ADMIN_PASSWORD_LEN = 8

_SLUG_CLEAN_RE = re.compile(r"[^a-z0-9]+")
_NONCE_RE = re.compile(r"^[A-Fa-f0-9_-]{8,128}$")
_MAC_CLEAN_RE = re.compile(r"[^A-Fa-f0-9]")
_SECRET_SAFE_RE = re.compile(r"^[A-Fa-f0-9]{32,128}$")
_RFC1123_HOST_RE = re.compile(
    r"^[A-Za-z0-9](?:[A-Za-z0-9-]{0,61}[A-Za-z0-9])?(?:\.[A-Za-z0-9](?:[A-Za-z0-9-]{0,61}[A-Za-z0-9])?)*$"
)
_RFC1918_NETWORKS = (
    ipaddress.IPv4Network("10.0.0.0/8"),
    ipaddress.IPv4Network("172.16.0.0/12"),
    ipaddress.IPv4Network("192.168.0.0/16"),
)


def slugify_id(texto: str, fallback: str = "item") -> str:
    """Normaliza identificadores seguros (apenas ASCII minúsculo, dígitos e underscore)."""
    import unicodedata

    norm = unicodedata.normalize("NFKD", (texto or "").strip())
    norm = "".join(ch for ch in norm if not unicodedata.combining(ch))
    slug = _SLUG_CLEAN_RE.sub("_", norm.lower()).strip("_")
    return slug[:64] or fallback


def normalize_mac(mac: str) -> str:
    """Normaliza endereço MAC no formato AA:BB:CC:DD:EE:FF ou retorna string vazia."""
    raw = _MAC_CLEAN_RE.sub("", (mac or "").strip()).upper()
    if len(raw) != 12:
        return ""
    return ":".join(raw[i : i + 2] for i in range(0, 12, 2))


def ensure_fleet_secret(secret_path: Path) -> str:
    """Carrega ou cria o segredo HMAC-SHA256 de 256 bits com permissão 0600."""
    secret_path = Path(secret_path)
    secret_path.parent.mkdir(parents=True, exist_ok=True)
    if secret_path.exists():
        val = secret_path.read_text(encoding="utf-8").strip()
        if len(val) >= 32:
            try:
                os.chmod(secret_path, 0o600)
            except OSError:
                pass
            return val

    new_secret = secrets.token_hex(32)
    tmp_path = secret_path.with_name(f".{secret_path.name}.tmp")
    fd = os.open(str(tmp_path), os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            fh.write(new_secret + "\n")
            fh.flush()
            os.fsync(fh.fileno())
        os.chmod(tmp_path, 0o600)
        os.replace(tmp_path, secret_path)
    except OSError:
        tmp_path.unlink(missing_ok=True)
        raise
    return new_secret


def hash_admin_password(password: str, iterations: int = PBKDF2_ITERATIONS) -> str:
    """Gera hash PBKDF2-HMAC-SHA256 com salt aleatório (nunca armazena senha em texto puro)."""
    pw = password or ""
    if len(pw) < MIN_ADMIN_PASSWORD_LEN:
        raise ValueError(f"A senha deve ter pelo menos {MIN_ADMIN_PASSWORD_LEN} caracteres.")
    salt = secrets.token_bytes(16)
    dk = hashlib.pbkdf2_hmac("sha256", pw.encode("utf-8"), salt, int(iterations))
    return f"pbkdf2_sha256${int(iterations)}${salt.hex()}${dk.hex()}"


def verify_admin_password(password: str, stored_hash: str) -> bool:
    """Verifica senha contra hash PBKDF2-HMAC-SHA256 em tempo constante."""
    if not password or not stored_hash:
        return False
    parts = stored_hash.strip().split("$")
    if len(parts) != 4 or parts[0] != "pbkdf2_sha256":
        return False
    try:
        iterations = int(parts[1])
        salt = bytes.fromhex(parts[2])
        expected = bytes.fromhex(parts[3])
    except ValueError:
        return False
    if iterations < 10_000 or not salt or not expected:
        return False
    actual = hashlib.pbkdf2_hmac("sha256", password.encode("utf-8"), salt, iterations)
    return hmac.compare_digest(actual, expected)


def save_admin_password_hash(hash_path: Path, password: str) -> str:
    """Salva somente o hash PBKDF2 da senha administrativa com permissão 0600."""
    hash_path = Path(hash_path)
    hash_path.parent.mkdir(parents=True, exist_ok=True)
    digest = hash_admin_password(password)
    tmp_path = hash_path.with_name(f".{hash_path.name}.tmp")
    fd = os.open(str(tmp_path), os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            fh.write(digest + "\n")
            fh.flush()
            os.fsync(fh.fileno())
        os.chmod(tmp_path, 0o600)
        os.replace(tmp_path, hash_path)
    except OSError:
        tmp_path.unlink(missing_ok=True)
        raise
    return digest


def load_admin_password_hash(hash_path: Path) -> str:
    """Carrega o hash PBKDF2 salvo em disco, se existir."""
    p = Path(hash_path)
    if not p.exists():
        return ""
    try:
        val = p.read_text(encoding="utf-8").strip()
        return val if val.startswith("pbkdf2_sha256$") else ""
    except OSError:
        return ""


class NonceCache:
    """Cache em memória thread-safe para barrar ataques de replay dentro da janela temporal."""

    def __init__(self, ttl_seconds: int = 120, max_entries: int = 10000) -> None:
        self.ttl_seconds = max(10, int(ttl_seconds))
        self.max_entries = max(100, int(max_entries))
        self._lock = threading.Lock()
        self._seen: dict[str, float] = {}

    def check_and_store(self, nonce: str, now: float | None = None) -> bool:
        """Retorna True se o nonce for inédito; False se já tiver sido usado (replay)."""
        ts = time.monotonic() if now is None else now
        with self._lock:
            cutoff = ts - self.ttl_seconds
            if len(self._seen) >= self.max_entries:
                expired = [k for k, v in self._seen.items() if v < cutoff]
                for k in expired:
                    self._seen.pop(k, None)
                if len(self._seen) >= self.max_entries:
                    # Descarta os mais antigos para evitar esgotamento de memória (DoS)
                    oldest = sorted(self._seen.items(), key=lambda kv: kv[1])[: self.max_entries // 4]
                    for k, _ in oldest:
                        self._seen.pop(k, None)

            prev = self._seen.get(nonce)
            if prev is not None and prev >= cutoff:
                return False
            self._seen[nonce] = ts
            return True


def _compute_hmac(secret: str, ts_str: str, nonce: str, body: bytes, context: str = "") -> str:
    mac = hmac.new(secret.encode("utf-8"), digestmod=hashlib.sha256)
    prefix = f"{context}.{ts_str}.{nonce}." if context else f"{ts_str}.{nonce}."
    mac.update(prefix.encode("utf-8"))
    mac.update(body)
    return mac.hexdigest()


def sign_payload(
    secret: str,
    body: bytes,
    timestamp: int | None = None,
    nonce: str | None = None,
    context: str = "",
) -> dict[str, str]:
    """Assina um payload HTTP com HMAC-SHA256 + timestamp + nonce + separação de domínio (context)."""
    ts_str = str(int(time.time()) if timestamp is None else int(timestamp))
    nonce_val = nonce or secrets.token_hex(16)
    sig = _compute_hmac(secret, ts_str, nonce_val, body, context=context)
    return {
        "X-LabSync-Timestamp": ts_str,
        "X-LabSync-Nonce": nonce_val,
        "X-LabSync-Signature": sig,
    }


def verify_payload(
    secret: str,
    body: bytes,
    ts_str: str,
    nonce: str,
    signature: str,
    nonce_cache: NonceCache | None = None,
    max_skew_seconds: int = DEFAULT_MAX_SKEW_SECONDS,
    now_epoch: float | None = None,
    context: str = "",
) -> tuple[bool, str]:
    """Valida timestamp, assinatura HMAC em tempo constante com separação de domínio e proteção anti-replay."""
    if not secret:
        return False, "Segredo da frota não configurado."
    if not ts_str or not nonce or not signature:
        return False, "Cabeçalhos de assinatura ausentes."
    if not _NONCE_RE.match(nonce):
        return False, "Nonce inválido."

    try:
        ts = int(ts_str)
    except ValueError:
        return False, "Timestamp inválido."

    now = time.time() if now_epoch is None else now_epoch
    if abs(now - ts) > max_skew_seconds:
        return False, "Requisição expirada fora da janela temporal permitida."

    expected = _compute_hmac(secret, ts_str, nonce, body, context=context)
    if not hmac.compare_digest(expected, signature.strip().lower()):
        return False, "Assinatura HMAC inválida."

    if nonce_cache is not None and not nonce_cache.check_and_store(nonce):
        return False, "Requisição duplicada (proteção anti-replay)."

    return True, ""


def is_loopback_ip(ip_str: str) -> bool:
    """Retorna True se o endereço remoto for loopback local (127.0.0.1 ou ::1)."""
    raw = (ip_str or "").strip()
    if raw.startswith("::ffff:"):
        raw = raw[7:]
    try:
        return ipaddress.ip_address(raw).is_loopback
    except ValueError:
        return False


class AdminSessionManager:
    """Gerencia sessões autenticadas de operadores TI em memória (cookie HttpOnly + SameSite=Strict)."""

    def __init__(self, ttl_seconds: int = 8 * 3600, max_sessions: int = 128) -> None:
        self.ttl_seconds = max(300, int(ttl_seconds))
        self.max_sessions = max(8, int(max_sessions))
        self._lock = threading.Lock()
        self._sessions: dict[str, float] = {}

    def create_session(self) -> str:
        sid = secrets.token_urlsafe(32)
        now = time.monotonic()
        with self._lock:
            self._prune(now)
            if len(self._sessions) >= self.max_sessions:
                oldest = min(self._sessions.items(), key=lambda kv: kv[1])[0]
                self._sessions.pop(oldest, None)
            self._sessions[sid] = now + self.ttl_seconds
        return sid

    def is_valid(self, sid: str) -> bool:
        if not sid or len(sid) < 20:
            return False
        now = time.monotonic()
        with self._lock:
            exp = self._sessions.get(sid)
            if exp is None:
                return False
            if exp < now:
                self._sessions.pop(sid, None)
                return False
            return True

    def revoke(self, sid: str) -> None:
        with self._lock:
            self._sessions.pop(sid, None)

    def _prune(self, now: float) -> None:
        expired = [k for k, v in self._sessions.items() if v < now]
        for k in expired:
            self._sessions.pop(k, None)


def validate_lan_ipv4(ip_str: str) -> tuple[bool, str]:
    """Permite apenas endereços IPv4 privados de LAN (bloqueia loopback, link-local, multicast e internet pública)."""
    raw = (ip_str or "").strip()
    if not raw:
        return False, "Endereço IP vazio."
    try:
        addr = ipaddress.IPv4Address(raw)
    except ValueError:
        return False, "Endereço IPv4 inválido."

    if addr.is_loopback or addr.is_link_local or addr.is_multicast or addr.is_unspecified or addr.is_reserved:
        return False, f"Endereço IP não permitido para comunicação de frota: {raw}."
    if not any(addr in net for net in _RFC1918_NETWORKS):
        return False, f"Apenas IPs privados de rede interna (RFC1918) são permitidos: {raw}."
    return True, str(addr)


def validate_server_url(server_url: str) -> tuple[bool, str]:
    """Valida URL base do servidor LabSync para embutir com segurança em scripts Windows."""
    raw = (server_url or "").strip().rstrip("/")
    parsed = urlparse(raw)
    if parsed.scheme not in ("http", "https"):
        return False, "URL do servidor deve usar http:// ou https://."
    if parsed.username or parsed.password or parsed.path or parsed.params or parsed.query or parsed.fragment:
        return False, "URL do servidor deve conter apenas esquema, host e porta."
    host = (parsed.hostname or "").strip()
    if not host or len(host) > 253:
        return False, "Host do servidor inválido."
    is_ipv4 = False
    try:
        ipaddress.IPv4Address(host)
        is_ipv4 = True
    except ValueError:
        pass
    if not is_ipv4 and not _RFC1123_HOST_RE.match(host):
        return False, "Host do servidor inválido."
    if any(ch in raw for ch in ("'", '"', "`", "$", ";", "&", "|", "<", ">", "\r", "\n", " ", "%")):
        return False, "URL do servidor contém caracteres não permitidos."
    try:
        port = parsed.port
    except ValueError:
        return False, "Porta do servidor inválida."
    if port is not None and (port < 1 or port > 65535):
        return False, "Porta do servidor inválida."
    rebuilt = f"{parsed.scheme}://{host}" + (f":{port}" if port is not None else "")
    return True, rebuilt


def validate_fleet_secret(secret: str) -> tuple[bool, str]:
    """Valida que o segredo HMAC tem formato hexadecimal seguro (sem risco de injeção em scripts)."""
    clean = (secret or "").strip()
    if not _SECRET_SAFE_RE.match(clean):
        return False, "Segredo HMAC da frota em formato inválido."
    return True, clean


def validate_agent_port(port: Any) -> tuple[bool, int | str]:
    """Valida porta TCP do agente Windows (1024..65535)."""
    try:
        p = int(port)
    except (TypeError, ValueError):
        return False, "Porta do agente inválida."
    if p < MIN_AGENT_PORT or p > MAX_AGENT_PORT:
        return False, f"Porta do agente deve estar entre {MIN_AGENT_PORT} e {MAX_AGENT_PORT}."
    return True, p
