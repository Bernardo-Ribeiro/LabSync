#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""Configurações, caminhos de projeto e escrita atômica de JSON do LabSync."""

from __future__ import annotations

import json
import logging
import os
import tempfile
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from . import downloader as engine

logger = logging.getLogger("labsync.config")

BASE_DIR = Path(__file__).resolve().parent.parent
DATA_DIR = BASE_DIR / "data"
CATALOGO_PATH = DATA_DIR / "catalogo_softwares.json"
CATALOGO_EXAMPLE_PATH = DATA_DIR / "catalogo_softwares.example.json"
FLEET_DB_PATH = DATA_DIR / "fleet.db"
FLEET_SECRET_PATH = DATA_DIR / "fleet.secret"
FLEET_ADMIN_TOKEN_PATH = DATA_DIR / "fleet_admin.token"
FLEET_ADMIN_HASH_PATH = DATA_DIR / "fleet_admin.hash"
MAQUINAS_PATH = BASE_DIR / "maquinas_status.json"
CONFIG_LOCAL_PATH = BASE_DIR / "config.local.json"
CONFIG_EXAMPLE_PATH = BASE_DIR / "config.example.json"
STATIC_DIR = BASE_DIR / "web"
OUTPUT_DIR = BASE_DIR / "output"

EXTENSOES_ARQUIVO = engine.EXTENSOES + (".rar", ".msix", ".appx", ".msixbundle")
MAX_UPLOAD_BYTES = 25 * 1024 * 1024  # 25 MB para planilhas/relatórios


@dataclass(slots=True, frozen=True)
class AppConfig:
    """Configuração tipada carregada de config.example.json + config.local.json."""

    app_title: str = "Gerenciador de Softwares para Laboratórios"
    default_destino: str = "smb://192.168.0.10/Softwares/Instaladores"
    scripts_share_subpath: str = "Scripts"
    log_dir_windows: str = r"C:\Logs_Softwares"
    default_profile: str = "lab_padrao"
    default_machines: tuple[str, ...] = field(default_factory=tuple)
    server_url: str = ""
    server_ip: str = ""
    trust_proxy: bool = False

    def to_dict(self) -> dict[str, Any]:
        return {
            "app_title": self.app_title,
            "default_destino": self.default_destino,
            "scripts_share_subpath": self.scripts_share_subpath,
            "log_dir_windows": self.log_dir_windows,
            "default_profile": self.default_profile,
            "default_machines": list(self.default_machines),
            "server_url": self.server_url,
            "server_ip": self.server_ip,
            "trust_proxy": self.trust_proxy,
        }


CONFIG_PADRAO: dict[str, Any] = AppConfig().to_dict()


def carregar_config() -> dict[str, Any]:
    """Carrega configuração mesclando padrões, config.example.json, config.local.json e env."""
    cfg = dict(CONFIG_PADRAO)
    for caminho in (CONFIG_EXAMPLE_PATH, CONFIG_LOCAL_PATH):
        if not caminho.exists():
            continue
        try:
            loaded = json.loads(caminho.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError) as exc:
            logger.warning("Ignorando arquivo de configuração inválido %s: %s", caminho.name, exc)
            continue
        if isinstance(loaded, dict):
            cfg.update({k: v for k, v in loaded.items() if v is not None})

    env_dest = os.environ.get("SMB_DESTINO_PADRAO", "").strip()
    if env_dest:
        cfg["default_destino"] = env_dest

    env_url = os.environ.get("LABSYNC_SERVER_URL", "").strip()
    if env_url:
        cfg["server_url"] = env_url

    env_ip = os.environ.get("LABSYNC_SERVER_IP", "").strip()
    if env_ip:
        cfg["server_ip"] = env_ip

    env_proxy = os.environ.get("LABSYNC_TRUST_PROXY", "").strip().lower()
    if env_proxy in ("1", "true", "yes", "on"):
        cfg["trust_proxy"] = True
    elif env_proxy in ("0", "false", "no", "off"):
        cfg["trust_proxy"] = False
    return cfg


def carregar_app_config() -> AppConfig:
    """Retorna a configuração atual como dataclass imutável."""
    raw = carregar_config()
    maquinas_raw = raw.get("default_machines") or []
    maquinas = tuple(str(m).strip() for m in maquinas_raw if str(m).strip())
    return AppConfig(
        app_title=str(raw.get("app_title") or CONFIG_PADRAO["app_title"]),
        default_destino=str(raw.get("default_destino") or CONFIG_PADRAO["default_destino"]),
        scripts_share_subpath=str(raw.get("scripts_share_subpath") or CONFIG_PADRAO["scripts_share_subpath"]),
        log_dir_windows=str(raw.get("log_dir_windows") or CONFIG_PADRAO["log_dir_windows"]),
        default_profile=str(raw.get("default_profile") or CONFIG_PADRAO["default_profile"]),
        default_machines=maquinas,
        server_url=str(raw.get("server_url") or "").strip(),
        server_ip=str(raw.get("server_ip") or "").strip(),
        trust_proxy=bool(raw.get("trust_proxy", False)),
    )


def escrever_json_atomico(path: Path, data: Any) -> None:
    """Grava JSON de forma atômica (arquivo temporário no mesmo diretório + os.replace)."""
    path.parent.mkdir(parents=True, exist_ok=True)
    conteudo = json.dumps(data, ensure_ascii=False, indent=2) + "\n"
    fd, tmp_name = tempfile.mkstemp(prefix=f".{path.name}.", suffix=".tmp", dir=str(path.parent))
    tmp_path = Path(tmp_name)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            fh.write(conteudo)
            fh.flush()
            os.fsync(fh.fileno())
        os.replace(tmp_path, path)
    except OSError:
        tmp_path.unlink(missing_ok=True)
        raise


APP_CONFIG: dict[str, Any] = carregar_config()
