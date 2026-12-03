#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
LabSync — Ponto de entrada da interface web local.
Usa apenas a biblioteca padrão do Python 3 + os módulos internos do pacote `labsync`.

Execução:
  python3 app.py
  python3 app.py --host 0.0.0.0 --port 8765 --no-browser
"""

from __future__ import annotations

import argparse
import logging

from labsync.config import APP_CONFIG, carregar_app_config, carregar_config
from labsync.inventory import (
    aplicar_relatorio_maquina,
    carregar_catalogo,
    carregar_maquinas,
    mesclar_planilha_maquinas,
    parsear_log_instalacao,
    salvar_catalogo,
    salvar_maquinas,
)
from labsync.script_generator import gerar_launcher_bat, gerar_script_ps1
from labsync.server import RequestHandler, run_server
from labsync.state import STATE

__all__ = [
    "APP_CONFIG",
    "STATE",
    "RequestHandler",
    "aplicar_relatorio_maquina",
    "carregar_app_config",
    "carregar_catalogo",
    "carregar_config",
    "carregar_maquinas",
    "gerar_launcher_bat",
    "gerar_script_ps1",
    "mesclar_planilha_maquinas",
    "parsear_log_instalacao",
    "run_server",
    "salvar_catalogo",
    "salvar_maquinas",
]


def main() -> None:
    parser = argparse.ArgumentParser(description="LabSync — Servidor Web para Automação de Softwares")
    parser.add_argument("--host", default="0.0.0.0", help="Endereço de escuta (padrão: 0.0.0.0 para aceitar PCs da bancada na rede)")
    parser.add_argument("--port", type=int, default=8765, help="Porta HTTP (padrão: 8765)")
    parser.add_argument("--no-browser", action="store_true", help="Não abrir navegador automaticamente")
    parser.add_argument(
        "--trust-proxy",
        action="store_true",
        default=None,
        help="Ativa modo proxy reverso confiável (Apache em localhost: lê X-Forwarded-For/Proto e exige token na aba Frota)",
    )
    parser.add_argument("--debug", action="store_true", help="Ativa logs detalhados no terminal")
    args = parser.parse_args()

    logging.basicConfig(
        level=logging.DEBUG if args.debug else logging.WARNING,
        format="%(asctime)s [%(levelname)s] %(name)s: %(message)s",
    )
    run_server(
        host=args.host,
        port=args.port,
        open_browser=not args.no_browser,
        trust_proxy=args.trust_proxy,
    )


if __name__ == "__main__":
    main()
