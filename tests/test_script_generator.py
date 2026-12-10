#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""Testes do gerador de scripts Windows (.ps1 e .bat)."""

from __future__ import annotations

import unittest

from labsync.inventory import carregar_catalogo
from labsync.script_generator import gerar_launcher_bat, gerar_script_ps1


class TestScriptGenerator(unittest.TestCase):
    def setUp(self) -> None:
        self.catalogo = carregar_catalogo()

    def test_ps1_inclui_deteccao_engine_e_relatorio_json(self) -> None:
        ps1 = gerar_script_ps1(
            self.catalogo,
            "smb://192.168.0.10/Softwares/Instaladores",
            nome_perfil="lab_teste",
        )
        for esperado in (
            "function Detect-InstaladorArgs",
            "BitRock|InstallBuilder",
            "NsisMultiUser|MultiUser|/allusers",
            "Get-AppxPackage -AllUsers",
            "Get-Printer -ErrorAction SilentlyContinue",
            '$sk.GetValue("DisplayName")',
            '$ReportFile = Join-Path $LogDir "${BaseNomeRelatorio}.json"',
            "Remove-Item -LiteralPath 'C:\\Tools\\ArgoUML\\$PLUGINSDIR'",
            "if ($proc.ExitCode -eq 666660",
        ):
            self.assertIn(esperado, ps1)

    def test_ps1_respeita_create_shortcut_e_custom_checks(self) -> None:
        itens = [
            {
                "id": "cli_tool",
                "nome": "CLI Tool",
                "fase_ps1": "silencioso",
                "padrao_arquivo": "*cli*.exe",
                "args_ps1": "AUTO",
                "check_registry": r"CLI\s+Tool",
                "check_path": r"C:\Tools\cli.exe",
                "create_shortcut": False,
            },
            {
                "id": "gui_app",
                "nome": "GUI App",
                "fase_ps1": "silencioso",
                "padrao_arquivo": "*gui*.exe",
                "args_ps1": "AUTO",
                "check_path": r"C:\Program Files\Gui\gui.exe",
                "create_shortcut": True,
            },
        ]
        ps1 = gerar_script_ps1(itens, "smb://192.168.0.10/Softwares/Instaladores", nome_perfil="custom")
        fase4 = ps1.split("FASE 4: GARANTINDO ATALHOS")[1]
        self.assertNotIn('"CLI Tool"', fase4)
        self.assertIn('"GUI App"', fase4)

    def test_ps1_item_unico_usa_hashtable_sem_achatar_array(self) -> None:
        itens = [
            {
                "id": "obs_studio",
                "nome": "OBS Studio",
                "fase_ps1": "silencioso",
                "padrao_arquivo": "*OBS*.exe",
                "args_ps1": "AUTO",
                "check_path": r"C:\Program Files\obs-studio\bin\64bit\obs64.exe",
            }
        ]
        ps1 = gerar_script_ps1(itens, "smb://192.168.0.10/Softwares/Instaladores", nome_perfil="unico")
        self.assertIn('@{ id = "obs_studio"; nome = "OBS Studio"', ps1)
        self.assertIn("-SoftwareId $item.id -Nome $item.nome", ps1)
        self.assertIn('@{ nome = "OBS Studio"; exe =', ps1)
        self.assertNotIn("$item[0]", ps1)

    def test_bat_launcher_uac_e_smb(self) -> None:
        bat = gerar_launcher_bat(
            "instalar_softwares_lab_padrao.ps1",
            "smb://192.168.0.10/Softwares/Instaladores",
            nome_perfil="lab_padrao",
        )
        self.assertIn("setlocal enabledelayedexpansion", bat)
        self.assertIn(r'set "SHARE=\\192.168.0.10\Softwares"', bat)
        self.assertIn('/persistent:no', bat)
        self.assertIn('-Verb RunAs', bat)


if __name__ == "__main__":
    unittest.main()
