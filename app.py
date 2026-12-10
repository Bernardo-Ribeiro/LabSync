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
import getpass
import logging
import sys

from labsync.config import APP_CONFIG, FLEET_ADMIN_HASH_PATH, carregar_app_config, carregar_config
from labsync.fleet_security import MIN_ADMIN_PASSWORD_LEN, save_admin_password_hash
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
        help="Ativa modo proxy reverso confiável (Apache em localhost: lê X-Forwarded-For/Proto e exige token na aba Laboratórios)",
    )
    parser.add_argument(
        "--set-password",
        action="store_true",
        help="Define a senha do operador TI para a aba Laboratórios (salva somente o hash PBKDF2 em data/fleet_admin.hash)",
    )
    parser.add_argument("--debug", action="store_true", help="Ativa logs detalhados no terminal")
    args = parser.parse_args()

    if args.set_password:
        try:
            pw1 = getpass.getpass(f"Nova senha de operador TI (mínimo {MIN_ADMIN_PASSWORD_LEN} caracteres): ")
            if len(pw1) < MIN_ADMIN_PASSWORD_LEN:
                print(f"Erro: a senha deve ter pelo menos {MIN_ADMIN_PASSWORD_LEN} caracteres.", file=sys.stderr)
                raise SystemExit(1)
            pw2 = getpass.getpass("Confirme a senha: ")
            if pw1 != pw2:
                print("Erro: as senhas não coincidem.", file=sys.stderr)
                raise SystemExit(1)
            save_admin_password_hash(FLEET_ADMIN_HASH_PATH, pw1)
            print(f"Senha configurada com sucesso! Hash PBKDF2 salvo em {FLEET_ADMIN_HASH_PATH} (permissão 0600).")
            print("A nova senha já está ativa (não precisa reiniciar o servidor).")
        except (KeyboardInterrupt, EOFError):
            print("\nCancelado.", file=sys.stderr)
            raise SystemExit(1)
        return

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
