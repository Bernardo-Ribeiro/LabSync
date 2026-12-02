#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
Cliente SMB direto via smbclient com credenciais exclusivamente em memória (pipe FD).
Não cria arquivos de credenciais no disco e não expõe senha em argumentos ou variáveis de ambiente.
"""

from __future__ import annotations

import os
import re
import shutil
import subprocess
from pathlib import Path
from urllib.parse import unquote, urlparse

LS_LINE_RE = re.compile(
    r"^\s{2}(.+?)\s+([ADHNRSTW]{1,6})\s+(\d+)\s+"
    r"(?:Mon|Tue|Wed|Thu|Fri|Sat|Sun)\s+\w+\s+\d+\s+\d{2}:\d{2}:\d{2}\s+\d{4}\s*$"
)


def parse_smb_url(destino_arg: str) -> tuple[str, str, str] | None:
    """Se destino_arg for smb://..., //... ou \\\\..., retorna (host, share, subpath)."""
    raw = destino_arg.strip()
    if raw.lower().startswith("smb://"):
        parsed = urlparse(raw)
        host = parsed.hostname or ""
        partes = [p for p in unquote(parsed.path).strip("/").split("/") if p]
    elif raw.startswith("//") or raw.startswith("\\\\"):
        norm = raw.replace("\\", "/").lstrip("/")
        partes = [p for p in norm.split("/") if p]
        host = partes.pop(0) if partes else ""
    else:
        return None

    if not host or not partes:
        return None
    share = partes[0]
    subpath = "/".join(partes[1:])
    return host, share, subpath


def _escape_smb_arg(texto: str) -> str:
    return texto.replace('"', "")


def _sanitizar_cred(texto: str) -> str:
    return texto.replace("\r", "").replace("\n", "")


def run_smb_command(
    host: str,
    share: str,
    command: str,
    creds: dict | None = None,
    timeout: int = 120,
) -> tuple[int, str, str]:
    """
    Executa um comando no smbclient autenticando via pipe em memória (/dev/fd/N).
    Se creds for None, tenta sem senha (-N) apenas para detectar se o servidor exige login.
    """
    if not shutil.which("smbclient"):
        raise RuntimeError("Utilitário 'smbclient' não encontrado no sistema.")

    env = dict(os.environ)
    env["LC_ALL"] = "C"
    service = f"//{host}/{share}"

    if creds and creds.get("username"):
        user = _sanitizar_cred(creds["username"])
        pwd = _sanitizar_cred(creds.get("password", ""))
        dom = _sanitizar_cred(creds.get("domain", ""))
        payload_lines = [f"username={user}", f"password={pwd}"]
        if dom:
            payload_lines.append(f"domain={dom}")
        payload = ("\n".join(payload_lines) + "\n").encode("utf-8")

        r_fd, w_fd = os.pipe()
        try:
            os.write(w_fd, payload)
        finally:
            os.close(w_fd)

        try:
            proc = subprocess.run(
                ["smbclient", service, "-A", f"/dev/fd/{r_fd}", "-c", command],
                pass_fds=(r_fd,),
                capture_output=True,
                text=True,
                env=env,
                timeout=timeout,
            )
        finally:
            os.close(r_fd)
    else:
        proc = subprocess.run(
            ["smbclient", service, "-N", "-c", command],
            capture_output=True,
            text=True,
            env=env,
            timeout=timeout,
        )

    return proc.returncode, proc.stdout or "", proc.stderr or ""


def is_auth_error(output: str) -> bool:
    upper = output.upper()
    return any(
        code in upper
        for code in (
            "NT_STATUS_LOGON_FAILURE",
            "NT_STATUS_ACCESS_DENIED",
            "NT_STATUS_ACCOUNT_LOCKED_OUT",
            "NT_STATUS_PASSWORD_EXPIRED",
            "NT_STATUS_NO_SUCH_USER",
            "NT_STATUS_WRONG_PASSWORD",
            "SESSION SETUP FAILED",
        )
    )


def _cd_prefix(subpath: str) -> str:
    partes = [p for p in subpath.replace("\\", "/").split("/") if p]
    if not partes:
        return ""
    return "; ".join(f'cd "{_escape_smb_arg(p)}"' for p in partes) + "; "


def ensure_remote_dir(host: str, share: str, subpath: str, creds: dict | None) -> tuple[bool, str]:
    partes = [p for p in subpath.replace("\\", "/").split("/") if p]
    if not partes:
        return True, ""
    cmds = []
    for p in partes:
        esc = _escape_smb_arg(p)
        cmds.append(f'mkdir "{esc}"')
        cmds.append(f'cd "{esc}"')
    rc, out, err = run_smb_command(host, share, "; ".join(cmds), creds=creds, timeout=30)
    combined = f"{out}\n{err}"
    if is_auth_error(combined):
        return False, combined.strip()
    # mkdir retorna NT_STATUS_OBJECT_NAME_COLLISION se a pasta já existir (ok)
    if rc != 0 and "NT_STATUS_OBJECT_NAME_COLLISION" not in combined.upper() and "NT_STATUS_OBJECT_NAME_NOT_FOUND" in combined.upper():
        return False, combined.strip()
    return True, ""


def list_files(host: str, share: str, subpath: str, creds: dict | None) -> dict:
    """
    Lista arquivos da pasta SMB.
    Retorna {"ok": bool, "needs_auth": bool, "files": [(name, size_bytes)], "error": str}.
    """
    cmd = _cd_prefix(subpath) + "ls"
    rc, out, err = run_smb_command(host, share, cmd, creds=creds, timeout=30)
    combined = f"{out}\n{err}"

    if is_auth_error(combined):
        return {"ok": False, "needs_auth": True, "files": [], "error": "Autenticação necessária ou credenciais inválidas."}

    if rc != 0:
        if "NT_STATUS_OBJECT_NAME_NOT_FOUND" in combined.upper() or "NT_STATUS_OBJECT_PATH_NOT_FOUND" in combined.upper():
            return {"ok": True, "needs_auth": False, "files": [], "dir_missing": True, "error": ""}
        return {"ok": False, "needs_auth": False, "files": [], "error": combined.strip() or f"Erro SMB (código {rc})."}

    files: list[tuple[str, int]] = []
    for line in out.splitlines():
        m = LS_LINE_RE.match(line)
        if not m:
            continue
        name, attrs, size_str = m.groups()
        if "D" in attrs or name in (".", ".."):
            continue
        files.append((name, int(size_str)))

    return {"ok": True, "needs_auth": False, "files": files, "dir_missing": False, "error": ""}


def verify_auth_and_write(host: str, share: str, subpath: str, creds: dict) -> dict:
    """Valida credenciais no compartilhamento SMB e verifica permissão de escrita sem deixar arquivos."""
    ok_dir, err_dir = ensure_remote_dir(host, share, subpath, creds)
    if not ok_dir:
        return {"ok": False, "needs_auth": is_auth_error(err_dir), "error": "Falha de autenticação ou acesso negado ao diretório SMB."}

    probe_name = f".auth_probe_{os.getpid()}"
    cmd = _cd_prefix(subpath) + f'mkdir "{probe_name}"; rmdir "{probe_name}"'
    rc, out, err = run_smb_command(host, share, cmd, creds=creds, timeout=30)
    combined = f"{out}\n{err}"
    if is_auth_error(combined):
        return {
            "ok": False,
            "needs_auth": True,
            "error": "Login recusado ou usuário sem permissão de escrita na pasta SMB.",
        }
    if rc != 0:
        return {"ok": False, "needs_auth": False, "error": combined.strip() or f"Erro ao validar escrita no SMB (código {rc})."}
    return {"ok": True, "needs_auth": False, "error": ""}


def upload_file(
    host: str,
    share: str,
    subpath: str,
    creds: dict,
    local_path: Path,
    remote_name: str,
    overwrite: bool = False,
) -> tuple[bool, str]:
    ok_dir, err_dir = ensure_remote_dir(host, share, subpath, creds)
    if not ok_dir:
        return False, err_dir or "Falha ao acessar diretório remoto."

    esc_local = _escape_smb_arg(str(local_path))
    esc_remote = _escape_smb_arg(remote_name)
    esc_part = _escape_smb_arg(remote_name + ".part")

    prefix = _cd_prefix(subpath)
    if overwrite:
        run_smb_command(host, share, f'{prefix}del "{esc_remote}"', creds=creds, timeout=30)

    cmd = f'{prefix}put "{esc_local}" "{esc_part}"; rename "{esc_part}" "{esc_remote}"'

    rc, out, err = run_smb_command(host, share, cmd, creds=creds, timeout=600)
    combined = f"{out}\n{err}"
    if is_auth_error(combined):
        return False, "Acesso negado no Samba (sessão expirada ou sem permissão)."
    if rc != 0:
        # Limpa possível .part remoto caso rename falhe
        run_smb_command(host, share, f'{prefix}del "{esc_part}"', creds=creds, timeout=30)
        if "NT_STATUS_OBJECT_NAME_COLLISION" in combined.upper():
            return False, f"O arquivo '{remote_name}' já existe no Samba (marque 'Forçar atualização' para substituir)."
        return False, combined.strip() or f"Falha ao enviar via SMB (código {rc})."
    return True, ""


def download_file(
    host: str,
    share: str,
    subpath: str,
    creds: dict | None,
    remote_name: str,
    local_path: Path,
    timeout: int = 900,
) -> tuple[bool, str]:
    """Baixa um arquivo do compartilhamento SMB para local_path usando escrita atômica (.part)."""
    local_path.parent.mkdir(parents=True, exist_ok=True)
    tmp_path = local_path.with_name(local_path.name + ".part")
    tmp_path.unlink(missing_ok=True)

    esc_remote = _escape_smb_arg(remote_name)
    esc_local = _escape_smb_arg(str(tmp_path))
    cmd = _cd_prefix(subpath) + f'get "{esc_remote}" "{esc_local}"'

    rc, out, err = run_smb_command(host, share, cmd, creds=creds, timeout=timeout)
    combined = f"{out}\n{err}"
    if is_auth_error(combined):
        tmp_path.unlink(missing_ok=True)
        return False, "Acesso negado no Samba (sessão expirada ou sem permissão)."
    if rc != 0 or not tmp_path.exists():
        tmp_path.unlink(missing_ok=True)
        if "NT_STATUS_OBJECT_NAME_NOT_FOUND" in combined.upper():
            return False, f"Arquivo '{remote_name}' não encontrado no Samba."
        return False, combined.strip() or f"Falha ao baixar '{remote_name}' via SMB (código {rc})."

    tmp_path.replace(local_path)
    return True, ""
