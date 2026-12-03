#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""Testes de inventário de computadores, casamento WMI, parse de logs e escrita atômica."""

from __future__ import annotations

import json
import tempfile
import unittest
from pathlib import Path

from labsync.config import AppConfig, escrever_json_atomico
from labsync.inventory import (
    _casar_modelo_hardware,
    aplicar_relatorio_maquina,
    carregar_catalogo,
    parsear_log_instalacao,
)


class TestInventory(unittest.TestCase):
    def setUp(self) -> None:
        self.catalogo = carregar_catalogo()
        self.maquinas = [
            {"id": "lenovo_m70q_tiny", "nome": "LENOVO M70Q (Compacto)", "descricao": ""},
            {"id": "dell_optiplex_7070", "nome": "DELL OptiPlex 7070", "descricao": ""},
            {"id": "dell_optiplex_5080", "nome": "DELL OptiPlex 5080", "descricao": ""},
            {"id": "notebook_samsung", "nome": "Notebook Samsung", "descricao": ""},
        ]

    def test_wmi_match_codigo_exato(self) -> None:
        m = _casar_modelo_hardware(self.maquinas, "", "LENOVO M70Q", "LENOVO", "M70Q")
        self.assertIsNotNone(m)
        self.assertEqual(m["id"], "lenovo_m70q_tiny")

    def test_wmi_nao_confunde_modelos_numericos_mesma_marca(self) -> None:
        m = _casar_modelo_hardware(self.maquinas, "", "Dell OptiPlex 7090", "Dell Inc.", "OptiPlex 7090")
        self.assertIsNone(m)

    def test_wmi_casa_marca_generica_sem_numero(self) -> None:
        m = _casar_modelo_hardware(self.maquinas, "", "SAMSUNG 550XDA", "SAMSUNG ELECTRONICS", "550XDA")
        self.assertIsNotNone(m)
        self.assertEqual(m["id"], "notebook_samsung")

    def test_parsear_log_e_aplicar_relatorio(self) -> None:
        sample_log = """
[2026-12-01 11:28:03] === INÍCIO DA INSTALAÇÃO (Máquina: PC-LAB01 | Modelo: LENOVO M70Q) ===
[2026-12-01 11:28:03] Hardware detectado: Fabricante='LENOVO' | Modelo='M70Q' | Admin: True
[2026-12-01 11:28:04] [Git] Já instalado (C:\\Program Files\\Git\\cmd\\git.exe) - pulando.
[2026-12-01 11:28:05] [RStudio] Concluído (Código: 0).
[2026-12-01 11:28:06] [KiCad] Finalizado com alerta/erro (Código: 666660). Verifique o log.
[2026-12-01 11:28:07] [AutoCAD] Instalador manual não encontrado (*AutoCAD*.exe) - pulando.
[2026-12-01 11:28:08] === FASE 4: GARANTINDO ATALHOS NA ÁREA DE TRABALHO PÚBLICA ===
[2026-12-01 11:28:08] [RStudio] Atalho criado na Área de Trabalho Pública.
[2026-12-01 11:28:08] RESUMO DA EXECUÇÃO
[2026-12-01 11:28:08] Início: 2026-12-01 11:28:03
[2026-12-01 11:28:08] Término: 2026-12-01 11:28:08 (Duração: 00:00:05)
[2026-12-01 11:28:08] Status final: Concluído normalmente
"""
        parsed = parsear_log_instalacao(sample_log, self.catalogo)
        dados = {"maquinas": [dict(m) for m in self.maquinas], "instalacoes": {}}
        res = aplicar_relatorio_maquina(dados, self.catalogo, parsed, origem="teste")

        self.assertEqual(res["machine_id"], "lenovo_m70q_tiny")
        self.assertEqual(res["instalados"], 2)
        self.assertEqual(res["ja_instalados"], 1)
        self.assertEqual(res["instalados_agora"], 1)
        self.assertEqual(res["erros"], 1)
        self.assertEqual(res["nao_instalados"], 1)
        self.assertEqual(res["lista_erros"][0]["software_id"], "kicad")
        self.assertEqual(res["lista_nao_instalados"][0]["software_id"], "autocad")

    def test_escrever_json_atomico_e_app_config(self) -> None:
        cfg = AppConfig()
        self.assertEqual(cfg.default_profile, "lab_padrao")
        with tempfile.TemporaryDirectory() as tmp:
            alvo = Path(tmp) / "teste.json"
            escrever_json_atomico(alvo, {"ok": True, "itens": [1, 2, 3]})
            carregado = json.loads(alvo.read_text(encoding="utf-8"))
            self.assertEqual(carregado, {"ok": True, "itens": [1, 2, 3]})

    def test_carregar_catalogo_fallback_para_example(self) -> None:
        from unittest.mock import patch

        with tempfile.TemporaryDirectory() as tmp:
            ausente = Path(tmp) / "catalogo_inexistente.json"
            with patch("labsync.inventory.CATALOGO_PATH", ausente):
                cat = carregar_catalogo()
            ids = {sw["id"] for sw in cat}
            self.assertTrue({"git", "7zip", "kicad", "rstudio", "autocad", "argouml"}.issubset(ids))


if __name__ == "__main__":
    unittest.main()
