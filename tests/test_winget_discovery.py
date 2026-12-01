#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""Testes do parser de manifestos Winget YAML e inferência de argumentos."""

from __future__ import annotations

import unittest

from labsync.downloader import parse_winget_installer_yaml
from labsync.software_discovery import _inferir_fase_e_args, _limpar_display_name_regex


class TestWingetDiscovery(unittest.TestCase):
    def test_parse_winget_yaml_switches_e_display_name(self) -> None:
        yaml_sample = """
PackageIdentifier: Demo.Tool
PackageVersion: 4.1.0
InstallerType: nullsoft
Scope: machine
InstallerSwitches:
  Silent: /allusers /S
AppsAndFeaturesEntries:
- DisplayName: Demo Tool 4.1.0
Installers:
- Architecture: x64
  InstallerUrl: https://example.org/DemoTool-4.1.0-x64.exe
  InstallerSha256: 1234ABCD
"""
        entries = parse_winget_installer_yaml(yaml_sample)
        self.assertEqual(len(entries), 1)
        self.assertEqual(entries[0]["Silent"], "/allusers /S")
        self.assertEqual(entries[0]["DisplayName"], "Demo Tool 4.1.0")
        self.assertEqual(_limpar_display_name_regex(entries[0]["DisplayName"]), r"Demo\ Tool")

    def test_inferir_fase_e_args(self) -> None:
        self.assertEqual(
            _inferir_fase_e_args("app.exe", installer_type="inno"),
            ("silencioso", "/VERYSILENT /SUPPRESSMSGBOXES /NORESTART /SP-"),
        )
        self.assertEqual(
            _inferir_fase_e_args("app.exe", silent_switch="--mode unattended"),
            ("silencioso", "--mode unattended"),
        )
        self.assertEqual(
            _inferir_fase_e_args("desconhecido.exe"),
            ("silencioso", "AUTO"),
        )
        self.assertEqual(
            _inferir_fase_e_args("pacote.msi"),
            ("silencioso", "/qn /norestart"),
        )


if __name__ == "__main__":
    unittest.main()
