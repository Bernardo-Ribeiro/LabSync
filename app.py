#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
Interface Web local para gerenciar downloads e gerar scripts de instalação para laboratórios.
Usa apenas a biblioteca padrão do Python 3 + os módulos locais do projeto.

Execução:
  python3 app.py
  python3 app.py --port 8765
"""

from __future__ import annotations

import argparse
import concurrent.futures
import fnmatch
import hashlib
import json
import os
import queue
import re
import tempfile
import threading
import time
import webbrowser
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.error import HTTPError, URLError
from urllib.parse import unquote, urlparse

import baixar_softwares_2027_v2 as engine
import smb_client
import software_discovery
from spreadsheet_parser import analisar_planilha

BASE_DIR = Path(__file__).resolve().parent
CATALOGO_PATH = BASE_DIR / "catalogo_softwares.json"
MAQUINAS_PATH = BASE_DIR / "maquinas_status.json"
CONFIG_LOCAL_PATH = BASE_DIR / "config.local.json"
CONFIG_EXAMPLE_PATH = BASE_DIR / "config.example.json"
STATIC_DIR = BASE_DIR / "static"

CONFIG_PADRAO = {
    "app_title": "Gerenciador de Softwares para Laboratórios",
    "default_destino": "smb://192.168.0.10/Softwares/Instaladores",
    "scripts_share_subpath": "Scripts",
    "log_dir_windows": r"C:\Logs_Softwares",
    "default_profile": "lab_padrao",
    "default_machines": [],
}


def carregar_config() -> dict:
    cfg = dict(CONFIG_PADRAO)
    for caminho in (CONFIG_EXAMPLE_PATH, CONFIG_LOCAL_PATH):
        if caminho.exists():
            try:
                loaded = json.loads(caminho.read_text(encoding="utf-8"))
                if isinstance(loaded, dict):
                    cfg.update({k: v for k, v in loaded.items() if v is not None})
            except Exception:
                pass
    env_dest = os.environ.get("SMB_DESTINO_PADRAO", "").strip()
    if env_dest:
        cfg["default_destino"] = env_dest
    return cfg


APP_CONFIG = carregar_config()


def _casar_modelo_hardware(
    maquinas: list[dict],
    machine_id: str,
    machine_name: str,
    manufacturer: str,
    hardware_model: str,
) -> dict | None:
    """Identifica o modelo cadastrado correspondente ao hardware detectado pelo WMI no Windows."""
    genericos = {
        "lab_padrao",
        "personalizado",
        "todos",
        "padrao",
        str(APP_CONFIG.get("default_profile", "")).lower(),
    }

    if machine_id and machine_id.lower() not in genericos:
        m = next((x for x in maquinas if x["id"] == machine_id), None)
        if m:
            return m

    if machine_name and machine_name.lower() not in genericos:
        mn_l = machine_name.lower()
        mn_slug = _slug_maquina(machine_name)
        m = next((x for x in maquinas if x["nome"].lower() == mn_l or x["id"] == mn_slug), None)
        if m:
            return m

    # Extrai tokens significativos do hardware (ex: "Dell Inc." + "OptiPlex 7070" -> {"dell", "optiplex", "7070"})
    stop = {"inc", "corp", "corporation", "ltd", "co", "sa", "electronics", "informatica", "master", "computer", "systems"}
    hw_raw = f"{manufacturer} {hardware_model}".lower()
    hw_tokens = [t for t in re.findall(r"[a-z0-9]+", hw_raw) if len(t) >= 2 and t not in stop]
    model_tokens = [t for t in re.findall(r"[a-z0-9]+", hardware_model.lower()) if len(t) >= 3 and t not in stop]
    hw_set = set(hw_tokens)

    melhor = None
    melhor_score = 0.0
    for m in maquinas:
        nome_l = m["nome"].lower()
        m_tokens = [t for t in re.findall(r"[a-z0-9]+", nome_l) if len(t) >= 2 and t not in stop]
        if not m_tokens:
            continue

        # Match forte: código de modelo específico (ex: 7070, 5080, ThinkCentre) aparece no nome
        score = 0.0
        for mt in model_tokens:
            if any(ch.isdigit() for ch in mt) and mt in m_tokens:
                score += 5.0
            elif mt in m_tokens:
                score += 2.0

        # Match de fabricante (Dell, Lenovo, Positivo, Samsung)
        comum = hw_set.intersection(m_tokens)
        score += len(comum) * 1.0

        # Exige compatibilidade: ou bateu código alfanumérico/numérico do modelo, ou bateu fabricante único (ex: Samsung)
        tem_codigo = any(any(ch.isdigit() for ch in mt) and mt in m_tokens for mt in model_tokens)
        if not tem_codigo:
            # Evita confundir "DELL OptiPlex 7070" com "DELL OptiPlex 5080" quando só "dell" bate
            m_tem_numero = any(any(ch.isdigit() for ch in t) for t in m_tokens)
            if m_tem_numero:
                continue
            if not comum:
                continue
            score += 1.0

        if score > melhor_score:
            melhor_score = score
            melhor = m

    return melhor if melhor_score >= 2.0 else None


def _resolver_ou_criar_maquina_report(
    maquinas_data: dict,
    machine_id: str,
    machine_name: str,
    manufacturer: str,
    hardware_model: str,
    hostname: str,
) -> dict:
    agora = time.strftime("%Y-%m-%d %H:%M:%S")
    maq = _casar_modelo_hardware(maquinas_data["maquinas"], machine_id, machine_name, manufacturer, hardware_model)
    if maq:
        return maq

    if hardware_model:
        fab_curto = manufacturer.split()[0] if manufacturer else ""
        if fab_curto and not hardware_model.lower().startswith(fab_curto.lower()):
            nome_final = f"{fab_curto} {hardware_model}".strip()
        else:
            nome_final = hardware_model
    else:
        nome_final = machine_name or machine_id or hostname or "Computador"

    slug = _slug_maquina(nome_final)
    existentes = {m["id"] for m in maquinas_data["maquinas"]}
    base_slug = slug
    n = 2
    while slug in existentes:
        slug = f"{base_slug}_{n}"
        n += 1

    desc_partes = []
    if manufacturer or hardware_model:
        desc_partes.append(f"Hardware: {manufacturer} {hardware_model}".strip())
    if hostname:
        desc_partes.append(f"Host: {hostname}")
    maq = {
        "id": slug,
        "nome": nome_final,
        "descricao": " | ".join(desc_partes) or "Detectado via script",
        "criado_em": agora,
    }
    maquinas_data["maquinas"].append(maq)
    return maq


def _normalizar_nome_sw(texto: str) -> str:
    return re.sub(r"[^a-z0-9]+", "", (texto or "").lower())


def _mapear_software_por_nome(nome: str, catalogo: list[dict]) -> dict | None:
    if not nome:
        return None
    nome_l = nome.strip().lower()
    for sw in catalogo:
        if sw.get("nome", "").strip().lower() == nome_l or sw.get("id", "").strip().lower() == nome_l:
            return sw
    alvo_norm = _normalizar_nome_sw(nome)
    if not alvo_norm:
        return None
    for sw in catalogo:
        if _normalizar_nome_sw(sw.get("nome", "")) == alvo_norm or _normalizar_nome_sw(sw.get("id", "")) == alvo_norm:
            return sw
    for sw in catalogo:
        for al in sw.get("aliases") or []:
            if _normalizar_nome_sw(al) == alvo_norm:
                return sw
    return None


def parsear_log_instalacao(texto: str, catalogo: list[dict]) -> dict:
    """Extrai dados da máquina e status por software de um arquivo .log gerado pelo instalador."""
    hostname = ""
    machine_name = ""
    manufacturer = ""
    hardware_model = ""
    started_at = ""
    generated_at = ""
    duration = ""
    status_final = ""

    itens_por_nome: dict[str, dict] = {}
    ordem_nomes: list[str] = []
    em_fase4 = False
    em_resumo = False

    def registrar(nome_sw: str, status: str, motivo: str = "", exit_code: int = 0) -> None:
        sw = _mapear_software_por_nome(nome_sw, catalogo)
        sw_id = sw["id"] if sw else ""
        chave = sw_id or nome_sw.strip().lower()
        if chave not in itens_por_nome:
            ordem_nomes.append(chave)
        itens_por_nome[chave] = {
            "software_id": sw_id,
            "nome": sw["nome"] if sw else nome_sw.strip(),
            "status": status,
            "motivo": motivo.strip(),
            "exit_code": exit_code,
        }

    for linha_bruta in texto.splitlines():
        linha = linha_bruta.strip()
        if not linha:
            continue
        m_ts = re.match(r"^\[(\d{4}-\d{2}-\d{2}\s+\d{2}:\d{2}:\d{2})\]\s*(.*)$", linha)
        msg = m_ts.group(2).strip() if m_ts else linha

        m_ini = re.search(r"INÍCIO DA INSTALAÇÃO\s*\(Máquina:\s*([^|]+)\|\s*Modelo:\s*([^)]+)\)", msg)
        if m_ini:
            hostname = m_ini.group(1).strip()
            machine_name = m_ini.group(2).strip()
            continue

        m_hw = re.search(r"Hardware detectado:\s*Fabricante='([^']*)'\s*\|\s*Modelo='([^']*)'", msg)
        if m_hw:
            manufacturer = m_hw.group(1).strip()
            hardware_model = m_hw.group(2).strip()
            continue

        if "=== FASE 4:" in msg:
            em_fase4 = True
            continue
        if msg.startswith("RESUMO DA EXECUÇÃO"):
            em_resumo = True
            em_fase4 = False
            continue

        if em_resumo:
            if msg.startswith("Início:"):
                started_at = msg.split(":", 1)[1].strip()
            elif msg.startswith("Término:"):
                resto = msg.split(":", 1)[1].strip()
                m_dur = re.search(r"^(.*?)\s*\(Duração:\s*([^)]+)\)", resto)
                if m_dur:
                    generated_at = m_dur.group(1).strip()
                    duration = m_dur.group(2).strip()
                else:
                    generated_at = resto
            elif msg.startswith("Status final:"):
                status_final = msg.split(":", 1)[1].strip()
            continue

        if em_fase4:
            continue

        m_sw = re.match(r"^\[([^\]]+)\]\s*(.+)$", msg)
        if not m_sw:
            continue
        nome_sw = m_sw.group(1).strip()
        acao = m_sw.group(2).strip()

        if acao.startswith("Já instalado"):
            registrar(nome_sw, "instalado", "Já instalado", 0)
        elif acao.startswith("Concluído"):
            m_cod = re.search(r"Código:\s*(-?\d+)", acao)
            cod = int(m_cod.group(1)) if m_cod else 0
            registrar(nome_sw, "instalado", "Instalado agora", cod)
        elif acao.startswith("Extraído em ") or acao.startswith("Copiado para "):
            registrar(nome_sw, "instalado", acao.rstrip("."), 0)
        elif acao.startswith("Abrindo instalador manual"):
            # Se o instalador manual fechar com código 0, scripts anteriores não imprimiam "Concluído";
            # se falhar logo depois, a linha seguinte sobrescreve para "erro".
            registrar(nome_sw, "instalado", "Instalador manual executado", 0)
        elif "não encontrado" in acao.lower():
            motivo_limpo = re.sub(r"\s*-\s*pulando\.?$", "", acao).strip()
            registrar(nome_sw, "nao_instalado", motivo_limpo, -1)
        elif acao.startswith("Finalizado com alerta/erro") or acao.startswith("Finalizado com código"):
            m_cod = re.search(r"Código:\s*(-?\d+)|código\s+(-?\d+)", acao, re.IGNORECASE)
            cod = int(next(g for g in m_cod.groups() if g is not None)) if m_cod else 1
            registrar(nome_sw, "erro", f"Código de saída {cod}", cod)
        elif acao.startswith("Erro ao "):
            registrar(nome_sw, "erro", acao, 1)

    return {
        "machine_name": machine_name,
        "manufacturer": manufacturer,
        "hardware_model": hardware_model,
        "hostname": hostname,
        "started_at": started_at,
        "generated_at": generated_at,
        "duration": duration,
        "status_final": status_final or "Importado de log",
        "resultados": [itens_por_nome[k] for k in ordem_nomes],
    }


def aplicar_relatorio_maquina(
    maquinas_data: dict,
    catalogo: list[dict],
    data: dict,
    origem: str = "arquivo",
    machine_id_override: str = "",
) -> dict:
    """Aplica um relatório (JSON ou log parseado) na matriz de Computadores e devolve resumo detalhado."""
    mid = (machine_id_override or data.get("machine_id") or "").strip()
    mname = (data.get("machine_name") or "").strip()
    manufacturer = (data.get("manufacturer") or "").strip()
    hardware_model = (data.get("hardware_model") or "").strip()
    hostname = (data.get("hostname") or "").strip()
    resultados = data.get("resultados") or []
    if not mid and not mname and not hardware_model:
        raise ValueError("Relatório sem identificação da máquina (machine_id, machine_name ou hardware_model).")

    maq = _resolver_ou_criar_maquina_report(
        maquinas_data, mid, mname, manufacturer, hardware_model, hostname
    )
    inst_m = maquinas_data["instalacoes"].setdefault(maq["id"], {})
    cat_por_id = {sw["id"]: sw for sw in catalogo}
    agora = time.strftime("%Y-%m-%d %H:%M:%S")

    lista_instalados: list[dict] = []
    lista_erros: list[dict] = []
    lista_nao_instalados: list[dict] = []
    nao_mapeados: list[dict] = []
    qtd_ja_instalados = 0
    qtd_instalados_agora = 0

    for r in resultados:
        if not isinstance(r, dict):
            continue
        sw_id = (r.get("software_id") or "").strip()
        nome_raw = (r.get("nome") or r.get("name") or sw_id).strip()
        if not sw_id or sw_id not in cat_por_id:
            sw_match = _mapear_software_por_nome(nome_raw or sw_id, catalogo)
            if sw_match:
                sw_id = sw_match["id"]
                nome_sw = sw_match["nome"]
            else:
                nao_mapeados.append({"nome": nome_raw or sw_id, "status": r.get("status", ""), "motivo": r.get("motivo", "")})
                continue
        else:
            nome_sw = cat_por_id[sw_id]["nome"]

        st = (r.get("status") or "erro").strip().lower()
        motivo = (r.get("motivo") or r.get("error") or "").strip()
        exit_code = r.get("exit_code", 0)

        # Compatibilidade com logs/JSONs antigos onde "não encontrado" (exit_code -1) vinha como "erro"
        if st == "erro" and (exit_code == -1 or "não encontrado" in motivo.lower()):
            st = "nao_instalado"
        if st not in ("instalado", "erro", "nao_instalado", "pendente"):
            st = "erro"

        reg = {
            "status": st,
            "motivo": motivo,
            "exit_code": exit_code,
            "hostname": hostname,
            "atualizado_em": agora,
            "origem": origem,
        }
        inst_m[sw_id] = reg

        resumo_item = {
            "software_id": sw_id,
            "nome": nome_sw,
            "status": st,
            "motivo": motivo,
            "exit_code": exit_code,
        }
        if st == "instalado":
            lista_instalados.append(resumo_item)
            if motivo.lower() == "já instalado":
                qtd_ja_instalados += 1
            else:
                qtd_instalados_agora += 1
        elif st == "erro":
            lista_erros.append(resumo_item)
        else:
            lista_nao_instalados.append(resumo_item)

    return {
        "ok": True,
        "machine_id": maq["id"],
        "maquina": maq,
        "hostname": hostname,
        "hardware": f"{manufacturer} {hardware_model}".strip() or mname,
        "status_final": data.get("status_final") or "",
        "started_at": data.get("started_at") or "",
        "generated_at": data.get("generated_at") or agora,
        "duration": data.get("duration") or "",
        "instalados": len(lista_instalados),
        "instalados_agora": qtd_instalados_agora,
        "ja_instalados": qtd_ja_instalados,
        "erros": len(lista_erros),
        "nao_instalados": len(lista_nao_instalados),
        "lista_instalados": lista_instalados,
        "lista_erros": lista_erros,
        "lista_nao_instalados": lista_nao_instalados,
        "nao_mapeados": nao_mapeados,
    }


def _slug_maquina(nome: str) -> str:
    return re.sub(r"[^a-z0-9]+", "_", nome.lower()).strip("_") or f"pc_{int(time.time())}"


def carregar_catalogo() -> list[dict]:
    data = json.loads(CATALOGO_PATH.read_text(encoding="utf-8"))
    return sorted(data, key=lambda x: (x.get("ordem", 999), x.get("nome", "").lower()))


def salvar_catalogo(catalogo: list[dict]) -> None:
    CATALOGO_PATH.write_text(json.dumps(catalogo, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")


def salvar_maquinas(dados: dict) -> None:
    MAQUINAS_PATH.write_text(json.dumps(dados, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")


def carregar_maquinas(catalogo: list[dict] | None = None) -> dict:
    if MAQUINAS_PATH.exists():
        try:
            data = json.loads(MAQUINAS_PATH.read_text(encoding="utf-8"))
            if isinstance(data, dict) and "maquinas" in data and "instalacoes" in data:
                return data
        except Exception:
            pass

    agora = time.strftime("%Y-%m-%d %H:%M:%S")
    maquinas = [
        {"id": _slug_maquina(nome), "nome": nome, "descricao": "", "criado_em": agora}
        for nome in APP_CONFIG.get("default_machines", [])
    ]
    dados = {"maquinas": maquinas, "instalacoes": {}}

    salvar_maquinas(dados)
    return dados


def mesclar_planilha_maquinas(dados: dict, analise: dict) -> dict:
    """Adiciona modelos de máquinas e marcações 'instalado' extraídas de uma planilha analisada."""
    agora = time.strftime("%Y-%m-%d %H:%M:%S")
    por_nome = {m["nome"].strip().lower(): m for m in dados["maquinas"]}
    novas_maquinas = 0
    novas_marcacoes = 0

    for col_nome in analise.get("colunas_maquinas", []):
        key = col_nome.strip().lower()
        if key and key not in por_nome:
            slug = _slug_maquina(col_nome)
            existentes = {m["id"] for m in dados["maquinas"]}
            base_slug = slug
            n = 2
            while slug in existentes:
                slug = f"{base_slug}_{n}"
                n += 1
            m = {"id": slug, "nome": col_nome.strip(), "descricao": "Importado da planilha", "criado_em": agora}
            dados["maquinas"].append(m)
            por_nome[key] = m
            novas_maquinas += 1

    for item in analise.get("detectados", []):
        sw_id = item["id"]
        for maq_nome in item.get("maquinas", []):
            m = por_nome.get(maq_nome.strip().lower())
            if not m:
                continue
            inst_m = dados["instalacoes"].setdefault(m["id"], {})
            if inst_m.get(sw_id, {}).get("status") != "instalado":
                inst_m[sw_id] = {
                    "status": "instalado",
                    "motivo": "",
                    "atualizado_em": agora,
                    "origem": "planilha",
                }
                novas_marcacoes += 1

    return {"novas_maquinas": novas_maquinas, "novas_marcacoes": novas_marcacoes}


REGISTRO_DETECCAO = {
    "java_jre_8": r"Java(\(TM\))?\s+8\s+Update|Java\s+Runtime",
    "java_jdk_23": r"Java\(TM\)\s+SE\s+Development\s+Kit\s+23|JDK\s+23",
    "java_jdk_21": r"Java\(TM\)\s+SE\s+Development\s+Kit\s+21|JDK\s+21",
    "dotnet_8": r"Microsoft\s+Windows\s+Desktop\s+Runtime\s*-\s*8\.",
    "python_3": r"Python\s+3\.\d+",
    "nodejs_lts": r"^Node\.js",
    "xampp": r"^XAMPP",
    "composer": r"Composer\s+-\s+PHP\s+Dependency\s+Manager|^Composer\b",
    "git": r"^Git(\s|$)",
    "vscode": r"Microsoft\s+Visual\s+Studio\s+Code",
    "cursor": r"^Cursor(\s|$)",
    "notepadpp": r"Notepad\+\+",
    "arduino_ide": r"Arduino\s+IDE",
    "android_studio": r"Android\s+Studio",
    "netbeans": r"Apache\s+NetBeans",
    "intellij": r"IntelliJ\s+IDEA",
    "pycharm": r"PyCharm",
    "codeblocks": r"Code::Blocks|CodeBlocks",
    "devcpp": r"Dev-C\+\+",
    "r_lang": r"^R\s+for\s+Windows\b|^R\s+\d+\.\d+",
    "rstudio": r"RStudio",
    "mongodb": r"MongoDB\s+\d.*Server",
    "mongodb_compass": r"MongoDB\s+Compass",
    "mysql_workbench": r"MySQL\s*Workbench",
    "postman": r"^Postman",
    "drawio": r"draw\.io",
    "argouml": r"ArgoUML",
    "pencil": r"^Pencil(\s|$)|Evolus\s+Pencil",
    "visual_paradigm": r"Visual\s+Paradigm",
    "ganttproject": r"GanttProject",
    "portugol": r"Portugol\s+Studio",
    "pseint": r"PSeInt",
    "visualg": r"VisuAlg",
    "geogebra": r"GeoGebra",
    "scilab": r"Scilab\s+202\d",
    "qgis": r"QGIS",
    "kicad": r"KiCad",
    "blender": r"^Blender(\s|$)",
    "stellarium": r"Stellarium",
    "docker_desktop": r"Docker\s+Desktop",
    "virtualbox": r"Oracle.*VirtualBox",
    "github_desktop": r"GitHub\s+Desktop",
    "unity_hub": r"Unity\s*Hub",
    "seb": r"Safe\s+Exam\s+Browser",
    "filezilla": r"FileZilla",
    "cutepdf": r"CutePDF\s*Writer",
    "7zip": r"7-Zip",
    "chrome": r"Google\s+Chrome",
    "firefox": r"Mozilla\s+Firefox",
    "foxit_reader": r"Foxit\s+PDF\s+Reader|Foxit\s+Reader",
    "sumatrapdf": r"SumatraPDF",
    "libreoffice": r"LibreOffice",
    "gimp": r"GIMP",
    "inkscape": r"Inkscape",
    "vlc": r"VLC\s+media\s+player",
    "packet_tracer": r"Cisco\s+Packet\s+Tracer",
    "autocad": r"AutoCAD",
    "logo_soft": r"LOGO!\s*Soft\s*Comfort",
    "zelio_soft": r"Zelio\s+Soft",
    "mastertool": r"MasterTool",
    "quartus": r"Quartus",
    "dialux": r"DIALux",
    "aistarter": r"aiStarter|App\s*Inventor|AI2\s*Starter",
    "softlux": r"SoftLux",
}

PORTATIL_CHECK = {
    "php_83": r"C:\php\php.exe",
    "flutter": r"C:\src\flutter\bin\flutter.bat",
    "zoomit": r"C:\Tools\ZoomIt\ZoomIt*.exe",
    "brmodelo": r"C:\Tools\BrModelo\brModelo.jar",
    "eclipse_java": r"C:\Tools\Eclipse\*\eclipse.exe",
    "visualg": r"C:\Tools\Visualg\*\visualg*.exe;C:\Tools\Visualg\visualg*.exe",
    "argouml": r"C:\Tools\ArgoUML\argouml.jar;C:\Tools\ArgoUML\*\argouml.jar;C:\Program Files (x86)\ArgoUML\argouml.jar;C:\Program Files\ArgoUML\argouml.jar",
}

CAMINHO_DETECCAO = {
    "java_jre_8": r"C:\Program Files\Java\jre*\bin\java.exe",
    "java_jdk_23": r"C:\Program Files\Java\jdk-23*\bin\javac.exe",
    "java_jdk_21": r"C:\Program Files\Java\jdk-21*\bin\javac.exe",
    "python_3": r"C:\Program Files\Python3*\python.exe",
    "nodejs_lts": r"C:\Program Files\nodejs\node.exe",
    "git": r"C:\Program Files\Git\cmd\git.exe",
    "xampp": r"C:\xampp\xampp-control.exe",
    "composer": r"C:\ProgramData\ComposerSetup\bin\composer.bat",
    "vscode": r"C:\Program Files\Microsoft VS Code\Code.exe;C:\Users\*\AppData\Local\Programs\Microsoft VS Code\Code.exe",
    "cursor": r"C:\Program Files\cursor\Cursor.exe;C:\Users\*\AppData\Local\Programs\cursor\Cursor.exe",
    "notepadpp": r"C:\Program Files\Notepad++\notepad++.exe",
    "arduino_ide": r"C:\Program Files\Arduino IDE\Arduino IDE.exe;C:\Users\*\AppData\Local\Programs\Arduino IDE\Arduino IDE.exe",
    "android_studio": r"C:\Program Files\Android\Android Studio\bin\studio64.exe",
    "netbeans": r"C:\Program Files\NetBeans-*\netbeans\bin\netbeans64.exe",
    "intellij": r"C:\Program Files\JetBrains\IntelliJ IDEA*\bin\idea64.exe",
    "pycharm": r"C:\Program Files\JetBrains\PyCharm*\bin\pycharm64.exe",
    "codeblocks": r"C:\Program Files\CodeBlocks\codeblocks.exe",
    "devcpp": r"C:\Program Files (x86)\Embarcadero\Dev-Cpp\devcpp.exe;C:\Program Files (x86)\Dev-Cpp\devcpp.exe",
    "r_lang": r"C:\Program Files\R\R-*\bin\R.exe;C:\Program Files\R\R-*\bin\x64\R.exe;C:\Users\*\AppData\Local\Programs\R\R-*\bin\R.exe",
    "rstudio": r"C:\Program Files\RStudio\rstudio.exe;C:\Program Files\RStudio\bin\rstudio.exe;C:\Users\*\AppData\Local\Programs\RStudio\rstudio.exe",
    "mongodb": r"C:\Program Files\MongoDB\Server\*\bin\mongod.exe",
    "mongodb_compass": r"C:\Program Files\MongoDB Compass\MongoDBCompass.exe;C:\Users\*\AppData\Local\MongoDBCompass\MongoDBCompass.exe",
    "mysql_workbench": r"C:\Program Files\MySQL\MySQL Workbench*\MySQLWorkbench.exe;C:\Program Files (x86)\MySQL\MySQL Workbench*\MySQLWorkbench.exe;C:\Program Files\MySQL\*\MySQLWorkbench.exe;C:\Program Files\Oracle\MySQL Workbench*\MySQLWorkbench.exe",
    "postman": r"C:\Program Files\Postman\Postman.exe;C:\Users\*\AppData\Local\Postman\Postman.exe",
    "drawio": r"C:\Program Files\draw.io\draw.io.exe",
    "argouml": r"C:\Program Files (x86)\ArgoUML\argouml.jar;C:\Program Files\ArgoUML\argouml.jar",
    "pencil": r"C:\Program Files\Pencil\Pencil.exe;C:\Program Files (x86)\Evolus\Pencil\pencil.exe",
    "visual_paradigm": r"C:\Program Files\Visual Paradigm*\bin\Visual Paradigm.exe",
    "ganttproject": r"C:\Program Files (x86)\GanttProject*\ganttproject.exe",
    "portugol": r"C:\Program Files (x86)\Portugol Studio\*.exe;C:\Program Files\Portugol Studio\*.exe;C:\Users\*\AppData\Local\Programs\Portugol Studio\*.exe",
    "pseint": r"C:\Program Files (x86)\PSeInt\wxPSeInt.exe;C:\Program Files\PSeInt\wxPSeInt.exe",
    "geogebra": r"C:\Users\*\AppData\Local\GeoGebra_6\GeoGebra.exe;C:\Program Files\GeoGebra*\GeoGebra.exe",
    "scilab": r"C:\Program Files\scilab-202*\bin\WScilex.exe",
    "qgis": r"C:\Program Files\QGIS*\bin\qgis*.exe",
    "kicad": r"C:\Program Files\KiCad\*\bin\kicad.exe;C:\Program Files\KiCad\bin\kicad.exe;C:\Users\*\AppData\Local\Programs\KiCad\*\bin\kicad.exe",
    "blender": r"C:\Program Files\Blender Foundation\Blender*\blender.exe",
    "stellarium": r"C:\Program Files\Stellarium\stellarium.exe",
    "docker_desktop": r"C:\Program Files\Docker\Docker\Docker Desktop.exe",
    "virtualbox": r"C:\Program Files\Oracle\VirtualBox\VirtualBox.exe",
    "github_desktop": r"C:\Users\*\AppData\Local\GitHubDesktop\GitHubDesktop.exe;C:\Program Files\GitHub Desktop\GitHubDesktop.exe",
    "unity_hub": r"C:\Program Files\Unity Hub\Unity Hub.exe;C:\Users\*\AppData\Local\Programs\Unity Hub\Unity Hub.exe",
    "seb": r"C:\Program Files\SafeExamBrowser\Application\SafeExamBrowser.exe",
    "filezilla": r"C:\Program Files\FileZilla FTP Client\filezilla.exe",
    "cutepdf": r"C:\Program Files (x86)\Acro Software\CutePDF Writer\*.exe;C:\Program Files\Acro Software\CutePDF Writer\*.exe",
    "7zip": r"C:\Program Files\7-Zip\7z.exe",
    "chrome": r"C:\Program Files\Google\Chrome\Application\chrome.exe",
    "firefox": r"C:\Program Files\Mozilla Firefox\firefox.exe",
    "foxit_reader": r"C:\Program Files (x86)\Foxit Software\Foxit PDF Reader\FoxitPDFReader.exe",
    "sumatrapdf": r"C:\Program Files\SumatraPDF\SumatraPDF.exe",
    "libreoffice": r"C:\Program Files\LibreOffice\program\soffice.exe",
    "gimp": r"C:\Program Files\GIMP*\bin\gimp*.exe",
    "inkscape": r"C:\Program Files\Inkscape\bin\inkscape.exe",
    "vlc": r"C:\Program Files\VideoLAN\VLC\vlc.exe",
    "packet_tracer": r"C:\Program Files\Cisco Packet Tracer*\bin\PacketTracer.exe",
    "autocad": r"C:\Program Files\Autodesk\AutoCAD*\acad.exe",
    "dialux": r"C:\Program Files\DIAL GmbH\DIALux\DIALux.exe",
    "aistarter": r"C:\Program Files (x86)\AppInventor\aiStarter.exe;C:\Program Files\AppInventor\aiStarter.exe;C:\Program Files (x86)\MIT App Inventor*\*.exe;C:\Program Files\MIT App Inventor*\*.exe;C:\Users\*\AppData\Local\Programs\*AI2*Starter*\*.exe;C:\Users\*\AppData\Local\*AI2*Starter*\*.exe",
}

SEM_ATALHO_DESKTOP = {
    "java_jre_8",
    "java_jdk_23",
    "java_jdk_21",
    "dotnet_8",
    "python_3",
    "nodejs_lts",
    "php_83",
    "git",
    "composer",
    "flutter",
    "r_lang",
    "mongodb",
    "7zip",
    "cutepdf",
    "seb",
}

ATALHO_EXECUTAVEL_EXTRA = {
    "brmodelo": r"C:\Tools\BrModelo\BrModelo.bat",
    "eclipse_java": r"C:\Tools\Eclipse\*\eclipse.exe",
    "zoomit": r"C:\Tools\ZoomIt\ZoomIt*.exe",
    "visualg": r"C:\Tools\Visualg\*\visualg*.exe;C:\Tools\Visualg\visualg*.exe",
    "argouml": r"C:\Tools\ArgoUML\ArgoUML.bat",
}

EXTENSOES_ARQUIVO = engine.EXTENSOES + (".rar", ".msix", ".appx", ".msixbundle")


def _ps_single_quote(texto: str) -> str:
    return (texto or "").replace("'", "''")


def _padrao_registro_software(item: dict) -> str:
    custom = (item.get("check_registry") or "").strip()
    if custom:
        return custom
    if item["id"] in REGISTRO_DETECCAO:
        return REGISTRO_DETECCAO[item["id"]]
    nome = (item.get("nome") or "").strip()
    if len(nome) >= 4:
        return re.escape(nome)
    return ""


def _caminho_deteccao_software(item: dict, portatil: bool = False) -> str:
    custom = (item.get("check_path") or "").strip()
    if custom:
        return custom
    if portatil:
        return PORTATIL_CHECK.get(item["id"], "")
    return CAMINHO_DETECCAO.get(item["id"], "")


def gerar_script_ps1(
    itens: list[dict],
    pasta_padrao: str,
    nome_perfil: str = "Personalizado",
    items_state: dict | None = None,
) -> str:
    """Gera um script PowerShell (.ps1) filtrado apenas para os softwares selecionados."""
    items_state = items_state or {}
    itens_ord = sorted(itens, key=lambda x: (x.get("ordem", 999), x.get("nome", "").lower()))
    portateis = [i for i in itens_ord if i.get("fase_ps1") == "portatil"]
    silenciosos = [i for i in itens_ord if i.get("fase_ps1") == "silencioso"]
    manuais = [i for i in itens_ord if i.get("fase_ps1") == "manual"]

    # Converte smb://host/share/subpath para UNC \\host\share\subpath
    pasta_win = pasta_padrao
    if pasta_win.lower().startswith("smb://"):
        parsed = urlparse(pasta_win)
        host = parsed.hostname or ""
        partes = [p for p in unquote(parsed.path).strip("/").split("/") if p]
        if host and partes:
            pasta_win = "\\\\" + host + "\\" + "\\".join(partes)

    linhas = [
        "#Requires -RunAsAdministrator",
        f"# Script gerado automaticamente pela Interface Web (Perfil: {nome_perfil})",
        f"# Softwares incluídos: {len(itens_ord)}",
        "param(",
        f'    [string]$PastaInstaladores = "{pasta_win}",',
        "    [switch]$PularInterativos,",
        "    [switch]$ForcarReinstalacao,",
        "    [switch]$SemAtalhos,",
        '    [string]$ServidorUrl = "",',
        '    [string]$ModeloMaquina = ""',
        ")",
        "",
        '$ErrorActionPreference = "Continue"',
        '$env:SEE_MASK_NOZONECHECKS = "1"',
        '$InicioExecucao = Get-Date',
        '$script:StatusFinal = "Interrompido pelo usuário (Ctrl+C) ou encerramento forçado"',
        '$script:ItemAtual = "Inicialização"',
        '$RelatorioItens = @()',
        '$StagingDir = Join-Path $env:TEMP "_staging_softwares"',
        'New-Item -ItemType Directory -Path $StagingDir -Force | Out-Null',
        "",
        "$cs = Get-CimInstance Win32_ComputerSystem -ErrorAction SilentlyContinue",
        "if (-not $cs) { $cs = Get-WmiObject Win32_ComputerSystem -ErrorAction SilentlyContinue }",
        '$FabricanteHW = if ($cs -and $cs.Manufacturer) { $cs.Manufacturer.ToString().Trim() } else { "" }',
        '$ModeloHW     = if ($cs -and $cs.Model) { $cs.Model.ToString().Trim() } else { "" }',
        '$ModeloDetectado = if ($ModeloMaquina) { $ModeloMaquina } elseif ($ModeloHW) {',
        '    if ($FabricanteHW -and ($ModeloHW -notlike "$FabricanteHW*")) { "$FabricanteHW $ModeloHW" } else { $ModeloHW }',
        f'}} else {{ "{nome_perfil}" }}',
        "",
        f'$LogDir = "{APP_CONFIG.get("log_dir_windows", r"C:\Logs_Softwares")}"',
        "try {",
        "    New-Item -ItemType Directory -Path $LogDir -Force | Out-Null",
        "} catch {",
        "    $LogDir = $env:TEMP",
        "}",
        '$perfilLimpo = ($ModeloDetectado -replace "[^a-zA-Z0-9_-]", "_")',
        '$TimestampRun = Get-Date -Format "yyyyMMdd_HHmmss"',
        '$BaseNomeRelatorio = "instalacao_${perfilLimpo}_$($env:COMPUTERNAME)_${TimestampRun}"',
        '$LogFile    = Join-Path $LogDir "${BaseNomeRelatorio}.log"',
        '$ReportFile = Join-Path $LogDir "${BaseNomeRelatorio}.json"',
        "",
        "function Add-Relatorio {",
        '    param([string]$SoftwareId, [string]$Nome, [string]$Status, [string]$Motivo = "", [int]$ExitCode = 0, [string]$Comando = "")',
        "    $script:RelatorioItens += [PSCustomObject]@{",
        "        software_id = $SoftwareId",
        "        nome        = $Nome",
        "        status      = $Status",
        "        motivo      = $Motivo",
        "        exit_code   = $ExitCode",
        "        comando     = $Comando",
        "    }",
        "}",
        "",
        "if (-not (Test-Path -LiteralPath $PastaInstaladores) -and $PSScriptRoot) {",
        '    $pastaRelativa = Join-Path (Split-Path -Parent $PSScriptRoot) "2027"',
        "    if (Test-Path -LiteralPath $pastaRelativa) {",
        "        $PastaInstaladores = $pastaRelativa",
        "    }",
        "}",
        "",
        "function Write-Log {",
        '    param([string]$Msg, [string]$Cor = "White")',
        '    $linha = "[$(Get-Date -Format \'yyyy-MM-dd HH:mm:ss\')] $Msg"',
        "    Write-Host $linha -ForegroundColor $Cor",
        "    try { Add-Content -Path $LogFile -Value $linha -Encoding UTF8 } catch {}",
        "}",
        "",
        "function Get-ProgramasInstalados {",
        "    $chaves = @(",
        '        "HKLM:\\Software\\Microsoft\\Windows\\CurrentVersion\\Uninstall",',
        '        "HKLM:\\Software\\WOW6432Node\\Microsoft\\Windows\\CurrentVersion\\Uninstall",',
        '        "HKCU:\\Software\\Microsoft\\Windows\\CurrentVersion\\Uninstall",',
        '        "HKCU:\\Software\\WOW6432Node\\Microsoft\\Windows\\CurrentVersion\\Uninstall",',
        '        "Registry::HKEY_USERS\\*\\Software\\Microsoft\\Windows\\CurrentVersion\\Uninstall"',
        "    )",
        "    $nomes = @()",
        "    foreach ($c in $chaves) {",
        "        try {",
        "            $subchaves = Get-ChildItem -Path $c -ErrorAction SilentlyContinue",
        "            foreach ($sk in $subchaves) {",
        "                try {",
        '                    $dn = $sk.GetValue("DisplayName")',
        '                    if ($dn) { $nomes += $dn.ToString() }',
        "                } catch {}",
        "            }",
        "        } catch {}",
        "    }",
        "    try {",
        '        $msiKeys = Get-ChildItem -Path "HKLM:\\Software\\Classes\\Installer\\Products" -ErrorAction SilentlyContinue',
        "        foreach ($mk in $msiKeys) {",
        "            try {",
        '                $pn = $mk.GetValue("ProductName")',
        '                if ($pn) { $nomes += $pn.ToString() }',
        "            } catch {}",
        "        }",
        "    } catch {}",
        "    try {",
        "        $appx = Get-AppxPackage -AllUsers -ErrorAction SilentlyContinue",
        "        if (-not $appx) { $appx = Get-AppxPackage -ErrorAction SilentlyContinue }",
        "        if ($appx) { $nomes += ($appx | ForEach-Object { $_.Name.ToString() }) }",
        "    } catch {}",
        "    try {",
        "        $printers = Get-Printer -ErrorAction SilentlyContinue",
        "        if ($printers) { $nomes += ($printers | ForEach-Object { $_.Name.ToString() }) }",
        "    } catch {}",
        "    return ($nomes | Select-Object -Unique)",
        "}",
        "",
        "$ProgramasInstalados = Get-ProgramasInstalados",
        "",
        "function Test-SoftwareInstalado {",
        '    param([string]$PadraoRegistro = "", [string]$CaminhoCheck = "")',
        "    if ($ForcarReinstalacao) { return $null }",
        "    if ($CaminhoCheck) {",
        "        foreach ($p in ($CaminhoCheck -split ';')) {",
        "            if (-not $p) { continue }",
        "            $arqFound = Get-Item -Path $p -ErrorAction SilentlyContinue | Select-Object -First 1",
        "            if ($arqFound) { return $arqFound.FullName }",
        "        }",
        "    }",
        "    if ($PadraoRegistro) {",
        "        $match = $script:ProgramasInstalados | Where-Object { $_ -match $PadraoRegistro } | Select-Object -First 1",
        "        if ($match) { return $match }",
        "    }",
        "    return $null",
        "}",
        "",
        "function Add-SystemPath {",
        "    param([string]$NovoCaminho)",
        "    if (-not (Test-Path $NovoCaminho)) { return }",
        '    $atual = [Environment]::GetEnvironmentVariable("Path", "Machine")',
        '    if ($atual -split ";" -notcontains $NovoCaminho) {',
        '        [Environment]::SetEnvironmentVariable("Path", "$atual;$NovoCaminho", "Machine")',
        '        $env:Path = "$env:Path;$NovoCaminho"',
        '        Write-Log "PATH do sistema atualizado: $NovoCaminho" "Cyan"',
        "    }",
        "}",
        "",
        "function Ensure-AtalhoDesktop {",
        "    param([string]$Nome, [string]$CaminhoExecutavel)",
        "    if ($SemAtalhos -or -not $CaminhoExecutavel) { return }",
        '    $publicDesktop = [Environment]::GetFolderPath("CommonDesktopDirectory")',
        '    $userDesktop   = [Environment]::GetFolderPath("Desktop")',
        '    $nomeLimpo = ($Nome -replace \'[<>:"/\\\\|?*]\', "").Trim()',
        '    $lnkPath = Join-Path $publicDesktop "$nomeLimpo.lnk"',
        '    $token = ($nomeLimpo -split "\\s+")[0]',
        "    $jaExiste = @(",
        '        Get-ChildItem -Path $publicDesktop -Filter "*$token*.lnk" -ErrorAction SilentlyContinue',
        '        Get-ChildItem -Path $userDesktop -Filter "*$token*.lnk" -ErrorAction SilentlyContinue',
        "    ) | Select-Object -First 1",
        "    if ($jaExiste) { return }",
        "    $exe = $null",
        "    foreach ($p in ($CaminhoExecutavel -split ';')) {",
        "        if (-not $p) { continue }",
        "        $f = Get-Item -Path $p -ErrorAction SilentlyContinue | Select-Object -First 1",
        "        if ($f) { $exe = $f; break }",
        "    }",
        "    if (-not $exe) { return }",
        "    try {",
        "        $shell = New-Object -ComObject WScript.Shell",
        "        $sc = $shell.CreateShortcut($lnkPath)",
        "        $sc.TargetPath = $exe.FullName",
        "        $sc.WorkingDirectory = $exe.DirectoryName",
        '        if ($exe.Extension -ieq ".exe") { $sc.IconLocation = "$($exe.FullName),0" }',
        "        $sc.Save()",
        '        Write-Log "[$Nome] Atalho criado na Área de Trabalho Pública." "Cyan"',
        "    } catch {",
        '        Write-Log "[$Nome] Aviso ao criar atalho: $_" "Yellow"',
        "    }",
        "}",
        "",
        "function Copy-ParaLocal {",
        '    param([System.IO.FileInfo]$Origem, [string]$Nome = "")',
        '    if ($Origem.FullName -notlike "\\\\*") {',
        "        Unblock-File -LiteralPath $Origem.FullName -ErrorAction SilentlyContinue",
        "        return $Origem.FullName",
        "    }",
        "    $local = Join-Path $StagingDir $Origem.Name",
        "    $total = $Origem.Length",
        "    $totalMB = [math]::Round($total / 1MB, 1)",
        '    $label = if ($Nome) { "[$Nome] Copiando da rede" } else { "Copiando da rede" }',
        '    Write-Log "$label ($($Origem.Name), $totalMB MB)..." "Cyan"',
        '    $frames = @(".  ", ".. ", "...", "   ")',
        "    $i = 0",
        "    $inStream = [System.IO.File]::OpenRead($Origem.FullName)",
        "    $outStream = [System.IO.File]::Create($local)",
        "    try {",
        "        $buf = New-Object byte[] (1024 * 1024)",
        "        [long]$lido = 0",
        "        while (($n = $inStream.Read($buf, 0, $buf.Length)) -gt 0) {",
        "            $outStream.Write($buf, 0, $n)",
        "            $lido += $n",
        "            $pct = if ($total -gt 0) { [math]::Min(100, [int](($lido * 100) / $total)) } else { 0 }",
        "            $mb = [math]::Round($lido / 1MB, 1)",
        '            Write-Host ("`r  $label" + $frames[$i % 4] + " $mb / $totalMB MB ($pct%)   ") -NoNewline -ForegroundColor Cyan',
        "            $i++",
        "        }",
        "    } finally {",
        "        $outStream.Dispose()",
        "        $inStream.Dispose()",
        '        Write-Host ("`r" + (" " * 100) + "`r") -NoNewline',
        "    }",
        "    Unblock-File -LiteralPath $local -ErrorAction SilentlyContinue",
        "    return $local",
        "}",
        "",
        "function Remove-TempLocal {",
        "    param([string]$CaminhoLocal, [string]$CaminhoOrigem)",
        "    if ($CaminhoLocal -and ($CaminhoLocal -ne $CaminhoOrigem) -and (Test-Path -LiteralPath $CaminhoLocal)) {",
        "        Remove-Item -LiteralPath $CaminhoLocal -Force -ErrorAction SilentlyContinue",
        "    }",
        "}",
        "",
        "function Wait-ProcessoAnimado {",
        "    param([System.Diagnostics.Process]$Proc, [string]$Label)",
        "    if (-not $Proc) { return }",
        "    $null = $Proc.Handle",
        '    $frames = @(".  ", ".. ", "...", "   ")',
        "    $i = 0",
        "    $sw = [System.Diagnostics.Stopwatch]::StartNew()",
        "    try {",
        "        while (-not $Proc.HasExited) {",
        '            $tempo = "{0:mm\\:ss}" -f $sw.Elapsed',
        '            Write-Host ("`r  $Label" + $frames[$i % 4] + " ($tempo)   ") -NoNewline -ForegroundColor DarkCyan',
        "            $i++",
        "            Start-Sleep -Milliseconds 350",
        "            $Proc.Refresh()",
        "        }",
        "        $Proc.WaitForExit()",
        "    } finally {",
        '        Write-Host ("`r" + (" " * 100) + "`r") -NoNewline',
        "    }",
        "}",
        "",
        "function Expand-Compactado {",
        "    param([string]$Arquivo, [string]$Destino)",
        '    New-Item -ItemType Directory -Path $Destino -Force | Out-Null',
        '    $ext = [System.IO.Path]::GetExtension($Arquivo).ToLower()',
        '    if ($ext -eq ".zip") {',
        "        Expand-Archive -Path $Arquivo -DestinationPath $Destino -Force",
        "        return",
        "    }",
        '    $sevenZip = "C:\\Program Files\\7-Zip\\7z.exe"',
        "    if (-not (Test-Path -LiteralPath $sevenZip)) {",
        '        $setup7z = Get-ChildItem -Path $PastaInstaladores -Filter "*7z*x64*.exe" -File -ErrorAction SilentlyContinue | Select-Object -First 1',
        "        if ($setup7z) {",
        '            Write-Log "[7-Zip] Instalando extrator previamente para descompactar $ext..." "Cyan"',
        '            $loc7z = Copy-ParaLocal -Origem $setup7z -Nome "7-Zip"',
        '            $p7 = Start-Process -FilePath $loc7z -ArgumentList "/S" -PassThru',
        "            $null = $p7.Handle; $p7.WaitForExit()",
        "            Remove-TempLocal -CaminhoLocal $loc7z -CaminhoOrigem $setup7z.FullName",
        "        }",
        "    }",
        "    if (Test-Path -LiteralPath $sevenZip) {",
        '        $p = Start-Process -FilePath $sevenZip -ArgumentList "x `"$Arquivo`" -o`"$Destino`" -y" -PassThru -NoNewWindow',
        "        $null = $p.Handle; $p.WaitForExit()",
        '        if ($p.ExitCode -ne 0) { throw "7-Zip falhou ao extrair (código $($p.ExitCode))" }',
        "        return",
        "    }",
        '    if ($ext -ne ".exe") {',
        '        $tar = Get-Command "tar.exe" -ErrorAction SilentlyContinue',
        "        if ($tar) {",
        '            $p = Start-Process -FilePath $tar.Source -ArgumentList "-xf `"$Arquivo`" -C `"$Destino`"" -PassThru -NoNewWindow',
        "            $null = $p.Handle; $p.WaitForExit()",
        '            if ($p.ExitCode -ne 0) { throw "tar.exe falhou ao extrair $ext (código $($p.ExitCode)). Instale o 7-Zip primeiro." }',
        "            return",
        "        }",
        "    }",
        '    throw "Nenhum extrator disponível para $ext (instale o 7-Zip)."',
        "}",
        "",
        "function Detect-InstaladorArgs {",
        '    param([string]$CaminhoArquivo, [string]$ArgsConfigurados = "")',
        '    $ext = [System.IO.Path]::GetExtension($CaminhoArquivo).ToLower()',
        '    if ($ext -in ".msix", ".appx", ".msixbundle") {',
        '        return @{ Engine = "MSIX"; Args = ""; Tipo = "msix" }',
        "    }",
        '    if ($ext -eq ".msi") {',
        '        $msiA = if ($ArgsConfigurados -and $ArgsConfigurados -ine "AUTO" -and $ArgsConfigurados -match "/q") { $ArgsConfigurados } else { "/qn /norestart" }',
        '        return @{ Engine = "MSI"; Args = $msiA; Tipo = "msi" }',
        "    }",
        '    if ($ArgsConfigurados -and ($ArgsConfigurados.Trim() -ine "AUTO")) {',
        '        return @{ Engine = "Configurado"; Args = $ArgsConfigurados.Trim(); Tipo = "exe" }',
        "    }",
        '    # Modo AUTO: inspeciona metadados + cabeçalho/rodapé do .exe (zero IA, 100% determinístico)',
        '    $meta = ""',
        "    try {",
        "        $vi = (Get-Item -LiteralPath $CaminhoArquivo).VersionInfo",
        '        $meta = "$($vi.FileDescription) $($vi.ProductName) $($vi.Comments) $($vi.CompanyName) $($vi.InternalName) $($vi.OriginalFilename)"',
        "    } catch {}",
        '    $blob = ""',
        "    try {",
        "        $fs = [System.IO.File]::OpenRead($CaminhoArquivo)",
        "        try {",
        "            $len = $fs.Length",
        "            $headLen = [int][Math]::Min($len, 524288)",
        "            $buf1 = New-Object byte[] $headLen",
        "            $null = $fs.Read($buf1, 0, $headLen)",
        "            $enc = [System.Text.Encoding]::GetEncoding(28591)",
        "            $blob = $enc.GetString($buf1)",
        "            if ($len -gt 524288) {",
        "                $tailLen = [int][Math]::Min($len - 524288, 262144)",
        "                $fs.Seek($len - $tailLen, [System.IO.SeekOrigin]::Begin) | Out-Null",
        "                $buf2 = New-Object byte[] $tailLen",
        "                $null = $fs.Read($buf2, 0, $tailLen)",
        "                $blob += $enc.GetString($buf2)",
        "            }",
        "        } finally { $fs.Dispose() }",
        "    } catch {}",
        '    $tudo = "$meta `n $blob"',
        '    if ($tudo -match "Inno\\s*Setup") { return @{ Engine = "Inno Setup"; Args = "/VERYSILENT /SUPPRESSMSGBOXES /NORESTART /SP-"; Tipo = "exe" } }',
        '    if ($tudo -match "BitRock|InstallBuilder") { return @{ Engine = "BitRock InstallBuilder"; Args = "--mode unattended --unattendedmodeui none"; Tipo = "exe" } }',
        '    if ($tudo -match "Nullsoft|NSIS") {',
        '        if ($tudo -match "NsisMultiUser|MultiUser|/allusers") {',
        '            return @{ Engine = "NSIS Multi-User"; Args = "/allusers /S"; Tipo = "exe" }',
        "        }",
        '        return @{ Engine = "NSIS"; Args = "/S"; Tipo = "exe" }',
        "    }",
        '    if ($tudo -match "\\.wixburn|WiX\\s+Toolset|WixBundle") { return @{ Engine = "WiX Burn"; Args = "/quiet /norestart"; Tipo = "exe" } }',
        '    if ($tudo -match "InstallShield") { return @{ Engine = "InstallShield"; Args = "/s /v`"/qn /norestart`""; Tipo = "exe" } }',
        '    if ($tudo -match "install4j") { return @{ Engine = "install4j"; Args = "-q"; Tipo = "exe" } }',
        '    if ($tudo -match "Squirrel") { return @{ Engine = "Squirrel"; Args = "--silent"; Tipo = "exe" } }',
        '    return @{ Engine = "Desconhecida"; Args = ""; Tipo = "manual_fallback" }',
        "}",
        "",
        "function Find-Instalador {",
        '    param([string]$ArquivoExato = "", [string]$PadraoArquivo = "")',
        "    if ($ArquivoExato) {",
        "        $caminhoExato = Join-Path $PastaInstaladores $ArquivoExato",
        "        if (Test-Path -LiteralPath $caminhoExato) {",
        "            return (Get-Item -LiteralPath $caminhoExato -ErrorAction SilentlyContinue)",
        "        }",
        "    }",
        "    if ($PadraoArquivo) {",
        "        return (Get-ChildItem -Path $PastaInstaladores -Filter $PadraoArquivo -File -ErrorAction SilentlyContinue | Select-Object -First 1)",
        "    }",
        "    return $null",
        "}",
        "",
        "function Install-Pacote {",
        "    param(",
        "        [string]$SoftwareId,",
        "        [string]$Nome,",
        "        [string]$PadraoArquivo,",
        "        [string]$Argumentos,",
        '        [string]$PadraoRegistro = "",',
        '        [string]$CaminhoCheck = "",',
        '        [string]$ArquivoExato = ""',
        "    )",
        "    $jaInstalado = Test-SoftwareInstalado -PadraoRegistro $PadraoRegistro -CaminhoCheck $CaminhoCheck",
        "    if ($jaInstalado) {",
        '        Write-Log "[$Nome] Já instalado ($jaInstalado) - pulando." "DarkGray"',
        '        Add-Relatorio -SoftwareId $SoftwareId -Nome $Nome -Status "instalado" -Motivo "Já instalado"',
        "        return",
        "    }",
        "",
        "    $arquivo = Find-Instalador -ArquivoExato $ArquivoExato -PadraoArquivo $PadraoArquivo",
        "    if (-not $arquivo) {",
        '        $ref = if ($ArquivoExato) { "$ArquivoExato / $PadraoArquivo" } else { $PadraoArquivo }',
        '        Write-Log "[$Nome] Não encontrado ($ref) - pulando." "Yellow"',
        '        Add-Relatorio -SoftwareId $SoftwareId -Nome $Nome -Status "nao_instalado" -Motivo "Instalador não encontrado na pasta ($ref)" -ExitCode -1',
        "        return",
        "    }",
        "",
        '    $script:ItemAtual = $Nome',
        '    $execPath = ""',
        '    $zipExtractDir = ""',
        '    $cmdLog = ""',
        "    try {",
        "        $execPath = Copy-ParaLocal -Origem $arquivo -Nome $Nome",
        '        $alvoExec = $execPath',
        '        $alvoNome = $arquivo.Name',
        '        if ($arquivo.Extension.ToLower() -in ".zip", ".rar", ".7z") {',
        '            $zipExtractDir = Join-Path $StagingDir ("ext_" + ($SoftwareId -replace "[^a-zA-Z0-9]", ""))',
        '            Write-Log "[$Nome] Extraindo pacote ($($arquivo.Name))..." "Green"',
        "            Expand-Compactado -Arquivo $execPath -Destino $zipExtractDir",
        '            $candidatos = Get-ChildItem -Path $zipExtractDir -Recurse -File -ErrorAction SilentlyContinue | Where-Object { $_.Extension.ToLower() -in ".exe", ".msi", ".msix", ".appx" -and $_.Name -notmatch "^unins" }',
        '            $instaladorInterno = $candidatos | Sort-Object @{Expression={ if ($_.Name -match "setup|install|writer") { 0 } elseif ($_.Extension -ieq ".msi") { 1 } else { 2 } }}, Length -Descending | Select-Object -First 1',
        "            if ($instaladorInterno) {",
        '                $alvoExec = $instaladorInterno.FullName',
        '                $alvoNome = $instaladorInterno.Name',
        '                Unblock-File -LiteralPath $alvoExec -ErrorAction SilentlyContinue',
        "            } else {",
        '                $destAuto = Join-Path "C:\\Tools" ($Nome -replace "[^a-zA-Z0-9]", "")',
        '                New-Item -ItemType Directory -Path $destAuto -Force | Out-Null',
        '                Copy-Item -Path (Join-Path $zipExtractDir "*") -Destination $destAuto -Recurse -Force',
        '                Write-Log "[$Nome] Extraído em $destAuto." "Gray"',
        '                Add-Relatorio -SoftwareId $SoftwareId -Nome $Nome -Status "instalado" -ExitCode 0 -Comando "Expand-Compactado $($arquivo.Name)"',
        "                return",
        "            }",
        "        }",
        "        $det = Detect-InstaladorArgs -CaminhoArquivo $alvoExec -ArgsConfigurados $Argumentos",
        '        $argsFinais = $det.Args',
        '        if ($det.Tipo -eq "msix") {',
        '            $cmdLog = "Add-AppxPackage $alvoNome"',
        '            Write-Log "[$Nome] Instalando pacote MSIX ($alvoNome)..." "Green"',
        "            Add-AppxPackage -Path $alvoExec -ErrorAction Stop",
        '            Write-Log "[$Nome] Concluído (MSIX)." "Gray"',
        '            Add-Relatorio -SoftwareId $SoftwareId -Nome $Nome -Status "instalado" -ExitCode 0 -Comando $cmdLog',
        "            return",
        "        }",
        '        if ($det.Tipo -eq "msi") {',
        '            $argsMsi = "/i `"$alvoExec`" $argsFinais"',
        '            $cmdLog = "msiexec.exe /i `"$alvoNome`" $argsFinais"',
        '            Write-Log "[$Nome] Executando instalador [$($det.Engine)] ($cmdLog)..." "Green"',
        '            $proc = Start-Process -FilePath "msiexec.exe" -ArgumentList $argsMsi -PassThru',
        '        } elseif ($det.Tipo -eq "manual_fallback") {',
        '            $cmdLog = "$alvoNome (interativo - engine desconhecida)"',
        '            Write-Log "[$Nome] Engine não identificada automaticamente — abrindo instalador ($alvoNome)..." "Yellow"',
        "            $proc = Start-Process -FilePath $alvoExec -PassThru",
        "        } else {",
        '            $cmdLog = if ($argsFinais) { "$alvoNome $argsFinais" } else { $alvoNome }',
        '            Write-Log "[$Nome] Executando instalador [$($det.Engine)] ($cmdLog)..." "Green"',
        '            if ($argsFinais) {',
        "                $proc = Start-Process -FilePath $alvoExec -ArgumentList $argsFinais -PassThru",
        "            } else {",
        "                $proc = Start-Process -FilePath $alvoExec -PassThru",
        "            }",
        "        }",
        '        Wait-ProcessoAnimado -Proc $proc -Label "[$Nome] Instalando"',
        '        if ($proc.ExitCode -eq 666660 -and $det.Tipo -eq "exe" -and $argsFinais -notmatch "allusers") {',
        '            $argsRetry = "/allusers /S"',
        '            $cmdLog = "$alvoNome $argsRetry"',
        '            Write-Log "[$Nome] Código 666660 (NSIS Multi-User) — tentando automaticamente com $argsRetry..." "Yellow"',
        "            $proc = Start-Process -FilePath $alvoExec -ArgumentList $argsRetry -PassThru",
        '            Wait-ProcessoAnimado -Proc $proc -Label "[$Nome] Reinstalando"',
        "        }",
        "        if ($proc.ExitCode -in 0, 3010) {",
        '            Write-Log "[$Nome] Concluído (Código: $($proc.ExitCode))." "Gray"',
        '            Add-Relatorio -SoftwareId $SoftwareId -Nome $Nome -Status "instalado" -ExitCode $proc.ExitCode -Comando $cmdLog',
        "        } else {",
        '            Write-Log "[$Nome] Finalizado com alerta/erro (Código: $($proc.ExitCode)). Verifique o log." "Red"',
        '            Add-Relatorio -SoftwareId $SoftwareId -Nome $Nome -Status "erro" -Motivo "Código de saída $($proc.ExitCode)" -ExitCode $proc.ExitCode -Comando $cmdLog',
        "        }",
        "    } catch {",
        '        Write-Log "[$Nome] Erro ao executar instalador: $_" "Red"',
        '        Add-Relatorio -SoftwareId $SoftwareId -Nome $Nome -Status "erro" -Motivo "$($_.Exception.Message)" -ExitCode 1 -Comando $cmdLog',
        "    } finally {",
        "        Remove-TempLocal -CaminhoLocal $execPath -CaminhoOrigem $arquivo.FullName",
        '        if ($zipExtractDir -and (Test-Path -LiteralPath $zipExtractDir)) { Remove-Item -LiteralPath $zipExtractDir -Recurse -Force -ErrorAction SilentlyContinue }',
        "    }",
        "}",
        "",
        '$EhAdmin = ([Security.Principal.WindowsPrincipal][Security.Principal.WindowsIdentity]::GetCurrent()).IsInRole([Security.Principal.WindowsBuiltInRole]::Administrator)',
        'Write-Log "=== INÍCIO DA INSTALAÇÃO (Máquina: $($env:COMPUTERNAME) | Modelo: $ModeloDetectado) ===" "Cyan"',
        'Write-Log "Hardware detectado: Fabricante=\'$FabricanteHW\' | Modelo=\'$ModeloHW\' | Admin: $EhAdmin" "Cyan"',
        'Write-Log "Programas detectados no Registro do Windows: $($ProgramasInstalados.Count)" "Cyan"',
        'Write-Log "Arquivo de log: $LogFile" "Cyan"',
        'Write-Log "Arquivo de relatório (.json): $ReportFile" "Cyan"',
        "",
        "try {",
        "    if (-not (Test-Path -LiteralPath $PastaInstaladores)) {",
        '        $script:StatusFinal = "Erro: Pasta de instaladores não encontrada ($PastaInstaladores)"',
        '        Write-Log "ERRO: Pasta de instaladores não encontrada: $PastaInstaladores" "Red"',
        "        throw $script:StatusFinal",
        "    }",
        '    Write-Log "Usando pasta de instaladores: $PastaInstaladores" "Cyan"',
        '    if (-not $ForcarReinstalacao) { Write-Log "Detecção automática ativa: softwares já instalados serão pulados." "Cyan" }',
    ]

    if portateis:
        linhas += ["", 'Write-Log "=== FASE 1: PORTÁTEIS E PATH ===" "Cyan"']
        for idx, item in enumerate(portateis):
            var = f"$arqPortatil{idx}"
            sw_id_ps = item["id"].replace('"', '`"')
            nome_ps = item["nome"].replace('"', '`"')
            padrao = item.get("padrao_arquivo", "")
            port = item.get("portable") or {}
            tipo = port.get("tipo", "zip")
            dest = port.get("destino", f"C:\\Tools\\{re.sub(r'[^a-zA-Z0-9]', '', item['nome'])}")
            add_path = port.get("add_path", "")
            check_path = _caminho_deteccao_software(item, portatil=True) or dest
            arq_exato = _ps_single_quote((items_state.get(item["id"]) or {}).get("filename", ""))
            linhas.append(f'$script:ItemAtual = "{nome_ps}"')
            linhas.append(f'$jaPort{idx} = Test-SoftwareInstalado -CaminhoCheck "{check_path}"')
            linhas.append(f"if ($jaPort{idx}) {{")
            if add_path:
                linhas.append(f'    Add-SystemPath "{add_path}"')
            linhas.append(f'    Write-Log "[{nome_ps}] Já instalado ($jaPort{idx}) - pulando." "DarkGray"')
            linhas.append(f'    Add-Relatorio -SoftwareId "{sw_id_ps}" -Nome "{nome_ps}" -Status "instalado" -Motivo "Já instalado"')
            linhas.append("} else {")
            linhas.append(f"    {var} = Find-Instalador -ArquivoExato '{arq_exato}' -PadraoArquivo \"{padrao}\"")
            linhas.append(f"    if ({var}) {{")
            linhas.append("        try {")
            if tipo == "jar_brmodelo":
                linhas.append(f'            Write-Log "[{nome_ps}] Copiando para {dest}..." "Green"')
                linhas.append(f'            New-Item -ItemType Directory -Path "{dest}" -Force | Out-Null')
                linhas.append(f'            Copy-Item {var}.FullName "{dest}\\brModelo.jar" -Force')
                linhas.append(f'            Unblock-File -LiteralPath "{dest}\\brModelo.jar" -ErrorAction SilentlyContinue')
                linhas.append(f'            Set-Content -Path "{dest}\\BrModelo.bat" -Value \'@echo off`r`nstart "" javaw -jar "{dest}\\brModelo.jar"\'')
                linhas.append(f'            Write-Log "[{nome_ps}] Copiado para {dest}." "Gray"')
            elif tipo == "argouml_extract":
                linhas.append(f'            $argoLocal{idx} = Copy-ParaLocal -Origem {var} -Nome "{nome_ps}"')
                linhas.append(f'            Write-Log "[{nome_ps}] Extraindo $({var}.Name) em {dest} (compatível com Java 64-bit)..." "Green"')
                linhas.append(f'            Expand-Compactado -Arquivo $argoLocal{idx} -Destino "{dest}"')
                linhas.append(f'            Remove-TempLocal -CaminhoLocal $argoLocal{idx} -CaminhoOrigem {var}.FullName')
                linhas.append(f'            Remove-Item -LiteralPath \'{dest}\\$PLUGINSDIR\' -Recurse -Force -ErrorAction SilentlyContinue')
                linhas.append(f'            $argoJar{idx} = Get-ChildItem -Path "{dest}" -Recurse -Filter "argouml.jar" -File -ErrorAction SilentlyContinue | Select-Object -First 1')
                linhas.append(f'            $argoJarPath{idx} = if ($argoJar{idx}) {{ $argoJar{idx}.FullName }} else {{ "{dest}\\argouml.jar" }}')
                linhas.append(f'            $batArgo = "@echo off`r`nsetlocal`r`nset `"JAVA_BIN=javaw`"`r`nfor /d %%D in (`"C:\\Program Files\\Java\\jre*`") do if exist `"%%~D\\bin\\javaw.exe`" set `"JAVA_BIN=%%~D\\bin\\javaw.exe`"`r`nstart `"`" `"%JAVA_BIN%`" -Xmx512m -jar `"$argoJarPath{idx}`""')
                linhas.append(f'            Set-Content -Path "{dest}\\ArgoUML.bat" -Value $batArgo -Encoding ASCII')
                linhas.append(f'            Write-Log "[{nome_ps}] Extraído em {dest} com launcher ArgoUML.bat." "Gray"')
            else:
                linhas.append(f'            $zipLocal{idx} = Copy-ParaLocal -Origem {var} -Nome "{nome_ps}"')
                linhas.append(f'            Write-Log "[{nome_ps}] Extraindo $({var}.Name) em {dest}..." "Green"')
                linhas.append(f'            Expand-Compactado -Arquivo $zipLocal{idx} -Destino "{dest}"')
                linhas.append(f'            Remove-TempLocal -CaminhoLocal $zipLocal{idx} -CaminhoOrigem {var}.FullName')
                if add_path:
                    linhas.append(f'            Add-SystemPath "{add_path}"')
                linhas.append(f'            Write-Log "[{nome_ps}] Extraído em {dest}." "Gray"')
            linhas.append(f'            Add-Relatorio -SoftwareId "{sw_id_ps}" -Nome "{nome_ps}" -Status "instalado"')
            linhas.append("        } catch {")
            linhas.append(f'            Write-Log "[{nome_ps}] Erro ao extrair: $_" "Red"')
            linhas.append(f'            Add-Relatorio -SoftwareId "{sw_id_ps}" -Nome "{nome_ps}" -Status "erro" -Motivo "$_" -ExitCode 1')
            linhas.append("        }")
            linhas.append("    } else {")
            linhas.append(f'        Write-Log "[{nome_ps}] Não encontrado ({padrao}) - pulando." "Yellow"')
            linhas.append(f'        Add-Relatorio -SoftwareId "{sw_id_ps}" -Nome "{nome_ps}" -Status "nao_instalado" -Motivo "Instalador não encontrado ({padrao})" -ExitCode -1')
            linhas.append("    }")
            linhas.append("}")

    if silenciosos:
        linhas += ["", 'Write-Log "=== FASE 2: INSTALADORES SILENCIOSOS ===" "Cyan"', "$filaSilenciosa = @("]
        for idx, item in enumerate(silenciosos):
            virgula = "," if idx < len(silenciosos) - 1 else ""
            sw_id_ps = item["id"].replace('"', '`"')
            nome_ps = item["nome"].replace('"', '`"')
            padrao_ps = item.get("padrao_arquivo", "").replace('"', '`"')
            args_ps = item.get("args_ps1", "").replace('"', '`"')
            reg_ps = _ps_single_quote(_padrao_registro_software(item))
            chk_ps = _ps_single_quote(_caminho_deteccao_software(item))
            exato_ps = _ps_single_quote((items_state.get(item["id"]) or {}).get("filename", ""))
            linhas.append(f'    @("{sw_id_ps}", "{nome_ps}", "{padrao_ps}", "{args_ps}", \'{reg_ps}\', \'{chk_ps}\', \'{exato_ps}\'){virgula}')
        linhas += [
            ")",
            "foreach ($item in $filaSilenciosa) {",
            "    Install-Pacote -SoftwareId $item[0] -Nome $item[1] -PadraoArquivo $item[2] -Argumentos $item[3] -PadraoRegistro $item[4] -CaminhoCheck $item[5] -ArquivoExato $item[6]",
            "}",
        ]

    if manuais:
        linhas += [
            "",
            "if (-not $PularInterativos) {",
            '    Write-Log "=== FASE 3: INSTALADORES INTERATIVOS / MANUAIS ===" "Yellow"',
            "    $manuais = @(",
        ]
        for idx, item in enumerate(manuais):
            virgula = "," if idx < len(manuais) - 1 else ""
            sw_id_ps = item["id"].replace('"', '`"')
            nome_ps = item["nome"].replace('"', '`"')
            padrao_ps = item.get("padrao_arquivo", "").replace('"', '`"')
            reg_ps = _ps_single_quote(_padrao_registro_software(item))
            chk_ps = _ps_single_quote(_caminho_deteccao_software(item))
            exato_ps = _ps_single_quote((items_state.get(item["id"]) or {}).get("filename", ""))
            linhas.append(f'        @("{sw_id_ps}", "{nome_ps}", "{padrao_ps}", \'{reg_ps}\', \'{chk_ps}\', \'{exato_ps}\'){virgula}')
        linhas += [
            "    )",
            "    foreach ($m in $manuais) {",
            "        $jaMan = Test-SoftwareInstalado -PadraoRegistro $m[3] -CaminhoCheck $m[4]",
            "        if ($jaMan) {",
            '            Write-Log "[$($m[1])] Já instalado ($jaMan) - pulando." "DarkGray"',
            '            Add-Relatorio -SoftwareId $m[0] -Nome $m[1] -Status "instalado" -Motivo "Já instalado"',
            "            continue",
            "        }",
            "        $arq = Find-Instalador -ArquivoExato $m[5] -PadraoArquivo $m[2]",
            "        if ($arq) {",
            '            $script:ItemAtual = $m[1]',
            '            $manLocal = ""',
            "            try {",
            "                $manLocal = Copy-ParaLocal -Origem $arq -Nome $m[1]",
            '                Write-Log "[$($m[1])] Abrindo instalador manual ($($arq.Name))..." "Yellow"',
            "                $proc = Start-Process -FilePath $manLocal -PassThru",
            '                Wait-ProcessoAnimado -Proc $proc -Label "[$($m[1])] Aguardando instalador"',
            "                if ($proc.ExitCode -in 0, 3010) {",
            '                    Write-Log "[$($m[1])] Concluído (Código: $($proc.ExitCode))." "Gray"',
            '                    Add-Relatorio -SoftwareId $m[0] -Nome $m[1] -Status "instalado" -ExitCode $proc.ExitCode',
            "                } else {",
            '                    Write-Log "[$($m[1])] Finalizado com código $($proc.ExitCode)." "Red"',
            '                    Add-Relatorio -SoftwareId $m[0] -Nome $m[1] -Status "erro" -Motivo "Instalador manual retornou código $($proc.ExitCode)" -ExitCode $proc.ExitCode',
            "                }",
            "            } catch {",
            '                Write-Log "[$($m[1])] Erro ao abrir instalador manual: $_" "Red"',
            '                Add-Relatorio -SoftwareId $m[0] -Nome $m[1] -Status "erro" -Motivo "$($_.Exception.Message)" -ExitCode 1',
            "            } finally {",
            "                Remove-TempLocal -CaminhoLocal $manLocal -CaminhoOrigem $arq.FullName",
            "            }",
            "        } else {",
            '            Write-Log "[$($m[1])] Instalador manual não encontrado ($($m[2])) - pulando." "Yellow"',
            '            Add-Relatorio -SoftwareId $m[0] -Nome $m[1] -Status "nao_instalado" -Motivo "Instalador manual não encontrado ($($m[2]))" -ExitCode -1',
            "        }",
            "    }",
            "}",
        ]

    atalhos_gui = []
    for item in itens_ord:
        if item["id"] in SEM_ATALHO_DESKTOP:
            continue
        exe_chk = ATALHO_EXECUTAVEL_EXTRA.get(item["id"]) or _caminho_deteccao_software(item)
        if exe_chk:
            atalhos_gui.append((item["nome"], exe_chk))

    if atalhos_gui:
        linhas += [
            "",
            "if (-not $SemAtalhos) {",
            '    Write-Log "=== FASE 4: GARANTINDO ATALHOS NA ÁREA DE TRABALHO PÚBLICA ===" "Cyan"',
            "    $atalhos = @(",
        ]
        for idx, (nome_at, exe_chk) in enumerate(atalhos_gui):
            virgula = "," if idx < len(atalhos_gui) - 1 else ""
            nome_ps = nome_at.replace('"', '`"')
            chk_ps = _ps_single_quote(exe_chk)
            linhas.append(f'        @("{nome_ps}", \'{chk_ps}\'){virgula}')
        linhas += [
            "    )",
            "    foreach ($at in $atalhos) {",
            "        Ensure-AtalhoDesktop -Nome $at[0] -CaminhoExecutavel $at[1]",
            "    }",
            "}",
        ]

    linhas += [
        "",
        '    $script:StatusFinal = "Concluído normalmente"',
        "} catch {",
        '    if ($script:StatusFinal -like "Interrompido*") {',
        '        $script:StatusFinal = "Erro fatal durante [$($script:ItemAtual)]: $($_.Exception.Message)"',
        "    }",
        '    Write-Log "ERRO FATAL: $_" "Red"',
        "} finally {",
        '    if (Test-Path -LiteralPath $StagingDir) { Remove-Item -LiteralPath $StagingDir -Recurse -Force -ErrorAction SilentlyContinue }',
        "    $termino = Get-Date",
        "    $duracao = $termino - $InicioExecucao",
        '    $duracaoFmt = "{0:hh\\:mm\\:ss}" -f $duracao',
        '    $qtdInstalados     = @($script:RelatorioItens | Where-Object { $_.status -eq "instalado" -and $_.motivo -ne "Já instalado" }).Count',
        '    $qtdPulados        = @($script:RelatorioItens | Where-Object { $_.status -eq "instalado" -and $_.motivo -eq "Já instalado" }).Count',
        '    $listaErros        = @($script:RelatorioItens | Where-Object { $_.status -eq "erro" })',
        '    $listaNaoInst      = @($script:RelatorioItens | Where-Object { $_.status -eq "nao_instalado" })',
        "",
        '    Write-Log "============================================================================" "Cyan"',
        '    Write-Log "RESUMO DA EXECUÇÃO" "Cyan"',
        '    Write-Log "Máquina:          $($env:COMPUTERNAME) | Modelo detectado: $ModeloDetectado" "White"',
        '    Write-Log "Início:           $($InicioExecucao.ToString(\'yyyy-MM-dd HH:mm:ss\'))" "White"',
        '    Write-Log "Término:          $($termino.ToString(\'yyyy-MM-dd HH:mm:ss\')) (Duração: $duracaoFmt)" "White"',
        '    Write-Log "Status final:     $($script:StatusFinal)" $(if ($script:StatusFinal -eq "Concluído normalmente") { "Green" } else { "Yellow" })',
        '    Write-Log "Último item:      $($script:ItemAtual)" "White"',
        '    Write-Log "Instalados agora: $qtdInstalados | Já instalados (pulados): $qtdPulados | Erros: $($listaErros.Count) | Não instalados: $($listaNaoInst.Count)" "White"',
        "    if ($listaErros.Count -gt 0) {",
        '        Write-Log "--- ERROS REGISTRADOS ---" "Red"',
        "        foreach ($errItem in $listaErros) {",
        '            Write-Log "  - [$($errItem.nome)] $($errItem.motivo) (Código: $($errItem.exit_code))" "Red"',
        "        }",
        "    } else {",
        '        Write-Log "Nenhum erro de instalação registrado." "Green"',
        "    }",
        "    if ($listaNaoInst.Count -gt 0) {",
        '        Write-Log "--- NÃO INSTALADOS (INSTALADOR NÃO ENCONTRADO) ---" "Yellow"',
        "        foreach ($naoItem in $listaNaoInst) {",
        '            Write-Log "  - [$($naoItem.nome)] $($naoItem.motivo)" "Yellow"',
        "        }",
        "    }",
        "",
        "    $payloadObj = [ordered]@{",
        "        schema_version = 1",
        "        generated_at   = $termino.ToString('yyyy-MM-dd HH:mm:ss')",
        "        started_at     = $InicioExecucao.ToString('yyyy-MM-dd HH:mm:ss')",
        "        duration       = $duracaoFmt",
        "        machine_name   = $ModeloDetectado",
        "        manufacturer   = $FabricanteHW",
        "        hardware_model = $ModeloHW",
        "        hostname       = $env:COMPUTERNAME",
        "        status_final   = $script:StatusFinal",
        "        log_file       = $LogFile",
        "        resumo         = [ordered]@{",
        "            instalados_agora = $qtdInstalados",
        "            ja_instalados    = $qtdPulados",
        "            erros            = $listaErros.Count",
        "            nao_instalados   = $listaNaoInst.Count",
        "        }",
        "        resultados     = @($script:RelatorioItens)",
        "    }",
        "    $payloadJson = $payloadObj | ConvertTo-Json -Depth 6",
        "    try {",
        "        [System.IO.File]::WriteAllText($ReportFile, $payloadJson, (New-Object System.Text.UTF8Encoding($false)))",
        '        Write-Log "Relatório para importação salvo em: $ReportFile" "Cyan"',
        "    } catch {",
        '        Write-Log "Aviso: não foi possível salvar JSON de importação: $_" "Yellow"',
        "    }",
        '    Write-Log "Log salvo em: $LogFile" "Cyan"',
        '    Write-Log "============================================================================" "Cyan"',
        "",
        "    if ($ServidorUrl) {",
        "        try {",
        '            $endpoint = ($ServidorUrl.TrimEnd("/")) + "/api/machines/report"',
        '            Invoke-RestMethod -Method Post -Uri $endpoint -ContentType "application/json; charset=utf-8" -Body ([System.Text.Encoding]::UTF8.GetBytes($payloadJson)) -TimeoutSec 15 | Out-Null',
        '            Write-Log "Relatório enviado ao servidor ($endpoint)." "Cyan"',
        "        } catch {",
        '            Write-Log "Aviso: não foi possível enviar relatório ao servidor: $_" "Yellow"',
        "        }",
        "    }",
        "}",
    ]
    return "\r\n".join(linhas) + "\r\n"


def gerar_launcher_bat(nome_ps1: str, pasta_padrao: str, nome_perfil: str = "Personalizado") -> str:
    """Gera um launcher .bat de 1 clique que eleva como Admin, autentica no Samba se preciso e roda o .ps1."""
    pasta_win = pasta_padrao
    share_root = ""
    smb_host = ""
    if pasta_win.lower().startswith("smb://"):
        parsed = urlparse(pasta_win)
        host = parsed.hostname or ""
        partes = [p for p in unquote(parsed.path).strip("/").split("/") if p]
        if host and partes:
            smb_host = host
            share_root = f"\\\\{host}\\{partes[0]}"
            pasta_win = "\\\\" + host + "\\" + "\\".join(partes)
    elif pasta_win.startswith("\\\\"):
        partes = [p for p in pasta_win.lstrip("\\").split("\\") if p]
        if len(partes) >= 2:
            smb_host = partes[0]
            share_root = f"\\\\{partes[0]}\\{partes[1]}"

    linhas = [
        "@echo off",
        "setlocal enabledelayedexpansion",
        f"title Instalador Automatico - {nome_perfil}",
        f'set "PS1=%~dp0{nome_ps1}"',
        f'set "PASTA={pasta_win}"',
        f'set "SHARE={share_root}"',
        f'set "SMB_HOST={smb_host}"',
        "",
        "net session >nul 2>&1",
        "if %errorlevel% neq 0 (",
        "    echo Solicitando permissao de Administrador...",
        '    copy /y "%~f0" "%TEMP%\\_run_instalador.bat" >nul 2>&1',
        '    powershell -NoProfile -ExecutionPolicy Bypass -Command "Start-Process -FilePath \'%TEMP%\\_run_instalador.bat\' -ArgumentList \'\"\"%PS1%\"\" \"\"%PASTA%\"\"\' -Verb RunAs"',
        "    exit /b",
        ")",
        "",
        'if not "%~1"=="" set "PS1=%~1"',
        'if not "%~2"=="" set "PASTA=%~2"',
        "",
        'set "CONECTOU_SMB=0"',
        'if not "%SHARE%"=="" if not exist "%PASTA%" (',
        "    echo Conectando ao compartilhamento de rede como Administrador...",
        '    net use "\\\\%SMB_HOST%\\IPC$" /delete /y >nul 2>&1',
        '    set /p "SMB_USER=Usuario da TI: "',
        '    echo !SMB_USER! | findstr /c:"\\" >nul || set "SMB_USER=%SMB_HOST%\\!SMB_USER!"',
        '    net use "%SHARE%" * /user:!SMB_USER! /persistent:no',
        "    if %errorlevel% neq 0 (",
        "        echo ERRO: Nao foi possivel conectar em %SHARE%.",
        "        pause",
        "        exit /b 1",
        "    )",
        '    set "CONECTOU_SMB=1"',
        ")",
        "",
        'if not exist "%PS1%" (',
        "    echo ERRO: Script nao encontrado: %PS1%",
        "    pause",
        "    exit /b 1",
        ")",
        "",
        "echo ============================================================================",
        f"echo  Instalador Automatico - ({nome_perfil})",
        "echo  Script: %PS1%",
        "echo  Pasta:  %PASTA%",
        "echo ============================================================================",
        "echo.",
        'powershell -NoProfile -ExecutionPolicy Bypass -File "%PS1%" -PastaInstaladores "%PASTA%"',
        "",
        'if "%CONECTOU_SMB%"=="1" (',
        '    net use "%SHARE%" /delete /y >nul 2>&1',
        ")",
        'if exist "%TEMP%\\_run_instalador.bat" del /f /q "%TEMP%\\_run_instalador.bat" >nul 2>&1',
        "echo.",
        "pause",
    ]
    return "\r\n".join(linhas) + "\r\n"


class AppState:
    def __init__(self) -> None:
        self.lock = threading.RLock()
        self.catalogo = carregar_catalogo()
        self.maquinas_data = carregar_maquinas(self.catalogo)
        self.destino_config = APP_CONFIG.get("default_destino", engine.DESTINO_PADRAO)
        self.destino_resolvido = ""
        self.destino_erro = ""
        self.is_running = False
        self.cancel_requested = False
        self.logs: list[str] = []
        self.items: dict[str, dict] = {}
        self.subscribers: list[queue.Queue] = []
        self.smb_auth: dict | None = None
        self._init_items()

    def clear_smb_auth(self) -> None:
        with self.lock:
            if self.smb_auth:
                self.smb_auth["password"] = ""
                self.smb_auth["username"] = ""
                self.smb_auth = None
        self.emit("status", {"smb_authenticated": False, "smb_username": ""})

    def get_smb_auth(self) -> dict | None:
        with self.lock:
            return dict(self.smb_auth) if self.smb_auth else None

    def _init_items(self) -> None:
        for sw in self.catalogo:
            self.items.setdefault(sw["id"], self._default_item_state(sw))

    @staticmethod
    def _default_item_state(sw: dict) -> dict:
        eh_manual_puro = not sw.get("winget_id") and not sw.get("url_fallback")
        return {
            "id": sw["id"],
            "status": "manual" if eh_manual_puro else "pendente",
            "message": sw.get("nota", "") if eh_manual_puro else "Aguardando verificação.",
            "progress_pct": 0,
            "downloaded_mb": 0.0,
            "total_mb": 0.0,
            "filename": "",
            "file_size_mb": 0.0,
            "resolved_url": sw.get("url_fallback", ""),
            "origin": "",
            "sha256_ok": False,
        }

    def subscribe(self) -> queue.Queue:
        q: queue.Queue = queue.Queue(maxsize=200)
        with self.lock:
            self.subscribers.append(q)
        return q

    def unsubscribe(self, q: queue.Queue) -> None:
        with self.lock:
            if q in self.subscribers:
                self.subscribers.remove(q)

    def emit(self, event_type: str, payload: dict) -> None:
        msg = f"event: {event_type}\ndata: {json.dumps(payload, ensure_ascii=False)}\n\n"
        with self.lock:
            mortos = []
            for q in self.subscribers:
                try:
                    q.put_nowait(msg)
                except queue.Full:
                    mortos.append(q)
            for q in mortos:
                self.subscribers.remove(q)

    def log(self, texto: str) -> None:
        linha = f"[{time.strftime('%H:%M:%S')}] {texto}"
        with self.lock:
            self.logs.append(linha)
            if len(self.logs) > 350:
                self.logs = self.logs[-350:]
        self.emit("log", {"line": linha})

    def update_item(self, sw_id: str, **kwargs) -> None:
        with self.lock:
            st = self.items.setdefault(sw_id, {"id": sw_id})
            st.update(kwargs)
            snapshot = dict(st)
        self.emit("item", snapshot)

    def snapshot(self) -> dict:
        with self.lock:
            counts = {"existente": 0, "ok": 0, "baixando": 0, "manual": 0, "falha": 0, "pendente": 0}
            for st in self.items.values():
                s = st.get("status", "pendente")
                if s in ("existente",):
                    counts["existente"] += 1
                elif s in ("ok",):
                    counts["ok"] += 1
                elif s in ("baixando", "resolvendo"):
                    counts["baixando"] += 1
                elif s == "manual":
                    counts["manual"] += 1
                elif s == "falha":
                    counts["falha"] += 1
                else:
                    counts["pendente"] += 1
            return {
                "catalogo": self.catalogo,
                "items": self.items,
                "app_title": APP_CONFIG.get("app_title", CONFIG_PADRAO["app_title"]),
                "default_profile": APP_CONFIG.get("default_profile", CONFIG_PADRAO["default_profile"]),
                "scripts_share_subpath": APP_CONFIG.get("scripts_share_subpath", "Scripts"),
                "destino_config": self.destino_config,
                "destino_resolvido": self.destino_resolvido,
                "destino_erro": self.destino_erro,
                "is_running": self.is_running,
                "smb_authenticated": bool(self.smb_auth),
                "smb_username": self.smb_auth.get("username", "") if self.smb_auth else "",
                "logs": self.logs[-120:],
                "counts": counts,
            }


STATE = AppState()


def encontrar_instalador_em_lista(arquivos: list[tuple[str, int]], sw: dict) -> tuple[str, int] | None:
    """Verifica por nome preferido, arquivos já memorizados, prefixo/token ou padrão glob em [(nome, tamanho)]."""
    nome_software = sw["nome"]
    nome_preferido = sw.get("nome_preferido", "")
    padrao = (sw.get("padrao_arquivo") or "").strip().lower()
    conhecidos = {n.lower() for n in sw.get("arquivos_conhecidos", []) if n}
    if nome_preferido:
        conhecidos.add(nome_preferido.lower())

    if conhecidos:
        for fname, fsize in arquivos:
            if fsize <= 1024:
                continue
            sem_prefixo_nome = re.sub(r"^\d+(?:\.\d+)*[\s._-]*", "", fname)
            if fname.lower() in conhecidos or sem_prefixo_nome.lower() in conhecidos:
                return fname, fsize

    tokens = [re.sub(r"[^a-z0-9]", "", nome_software.lower())]
    for al in sw.get("aliases", []):
        t = re.sub(r"[^a-z0-9]", "", al.lower())
        if len(t) >= 5 and t not in tokens:
            tokens.append(t)

    for fname, fsize in arquivos:
        if fsize <= 1024:
            continue
        p = Path(fname)
        if p.suffix.lower() not in EXTENSOES_ARQUIVO:
            continue
        sem_prefixo_stem = re.sub(r"^\d+(?:\.\d+)*[\s._-]*", "", p.stem)
        arq_token = re.sub(r"[^a-z0-9]", "", sem_prefixo_stem.lower())
        for tk in tokens:
            if len(tk) >= 4 and arq_token.startswith(tk):
                return fname, fsize
        if padrao and fnmatch.fnmatch(fname.lower(), padrao):
            return fname, fsize
    return None


def memorizar_arquivo_software(sw_id: str, filename: str) -> None:
    """Memoriza no catálogo o nome real do instalador baixado/detectado para reconhecê-lo em futuras verificações."""
    if not filename or Path(filename).suffix.lower() not in EXTENSOES_ARQUIVO:
        return
    with STATE.lock:
        sw = next((x for x in STATE.catalogo if x["id"] == sw_id), None)
        if not sw:
            return
        if encontrar_instalador_em_lista([(filename, 100_000)], sw):
            return
        lista = sw.setdefault("arquivos_conhecidos", [])
        if filename.lower() not in {n.lower() for n in lista}:
            lista.append(filename)
            salvar_catalogo(STATE.catalogo)


def listar_arquivos_locais(destino: Path) -> list[tuple[str, int]]:
    if not destino.is_dir():
        return []
    return [(e.name, e.stat().st_size) for e in destino.iterdir() if e.is_file()]


def _verificar_fonte_web_item(sw: dict, arquivos: list[tuple[str, int]]) -> dict:
    url = sw.get("url_fallback", "")
    filtro = sw.get("filtro", "")
    nota = sw.get("nota", "")
    try:
        tipo, res, _ = engine.resolver_pagina(url, False, filtro)
        if tipo in ("direct", "candidate") and res:
            remote_name = engine.nome_seguro(unquote(Path(urlparse(res).path).name))
            ja_remoto = next(
                ((fn, sz) for fn, sz in arquivos if fn.lower() == remote_name.lower() and sz > 1024),
                None,
            )
            if ja_remoto:
                ex_nome, ex_size = ja_remoto
                memorizar_arquivo_software(sw["id"], ex_nome)
                size_mb = round(ex_size / 1048576, 2)
                return {
                    "status": "existente",
                    "message": f"Presente na pasta ({ex_nome}, {size_mb:.2f} MB)",
                    "filename": ex_nome,
                    "file_size_mb": size_mb,
                    "progress_pct": 100,
                    "resolved_url": res,
                }
            return {
                "status": "pendente",
                "message": "Não encontrado na pasta (link direto verificado).",
                "resolved_url": res,
            }
        return {
            "status": "manual",
            "message": f"Manual: página sem link direto ({url}). {nota}".strip(),
            "resolved_url": url,
        }
    except Exception as exc:
        return {
            "status": "manual",
            "message": f"Manual: não foi possível extrair link de {url} ({exc}). {nota}".strip(),
            "resolved_url": url,
        }


def _atualizar_estado_scan(arquivos: list[tuple[str, int]]) -> int:
    existentes = 0
    verificar_web: list[dict] = []
    for sw in STATE.catalogo:
        arq = encontrar_instalador_em_lista(arquivos, sw)
        if arq:
            existentes += 1
            fname, fsize = arq
            size_mb = round(fsize / 1048576, 2)
            STATE.update_item(
                sw["id"],
                status="existente",
                message=f"Presente na pasta ({fname}, {size_mb:.2f} MB)",
                filename=fname,
                file_size_mb=size_mb,
                progress_pct=100,
            )
        else:
            d = STATE._default_item_state(sw)
            if d["status"] != "manual":
                d["message"] = "Não encontrado na pasta (pronto para baixar)."
            STATE.update_item(sw["id"], **d)
            if sw.get("url_fallback") and (not sw.get("winget_id") or sw.get("preferir_url_fallback")):
                verificar_web.append(sw)

    if verificar_web:
        STATE.log(f"Verificando disponibilidade de link direto para {len(verificar_web)} item(ns) web...")
        with concurrent.futures.ThreadPoolExecutor(max_workers=6) as ex:
            futuros = {ex.submit(_verificar_fonte_web_item, sw, arquivos): sw for sw in verificar_web}
            for fut in concurrent.futures.as_completed(futuros):
                sw = futuros[fut]
                update = fut.result()
                if update.get("status") == "existente":
                    existentes += 1
                STATE.update_item(sw["id"], **update)
    return existentes


def escanear_destino(destino_arg: str) -> dict:
    STATE.log(f"Verificando pasta de destino: {destino_arg}")
    with STATE.lock:
        if not STATE.is_running:
            STATE.catalogo = carregar_catalogo()
            STATE._init_items()
        STATE.destino_config = destino_arg
        STATE.destino_erro = ""

    smb_info = smb_client.parse_smb_url(destino_arg)
    if smb_info:
        host, share, subpath = smb_info
        creds = STATE.get_smb_auth()
        if not creds:
            # Verifica sem senha apenas para confirmar necessidade de login
            probe = smb_client.list_files(host, share, subpath, creds=None)
            msg = probe.get("error") or "Autenticação da TI necessária para acessar e gravar no Samba."
            if not probe.get("needs_auth") and not probe.get("ok"):
                with STATE.lock:
                    STATE.destino_resolvido = ""
                    STATE.destino_erro = msg
                STATE.log(f"Erro SMB: {msg}")
                STATE.emit("status", {"is_running": STATE.is_running, "destino_resolvido": "", "destino_erro": msg})
                return {"ok": False, "needs_auth": False, "error": msg}

            with STATE.lock:
                STATE.destino_resolvido = ""
                STATE.destino_erro = "Autenticação SMB necessária."
            STATE.log("Servidor Samba requer autenticação da TI.")
            STATE.emit("status", {"is_running": STATE.is_running, "destino_resolvido": "", "destino_erro": "Autenticação SMB necessária."})
            return {"ok": False, "needs_auth": True, "error": "Informe o login e senha da TI para acessar o compartilhamento Samba."}

        res = smb_client.list_files(host, share, subpath, creds=creds)
        if res.get("needs_auth"):
            STATE.clear_smb_auth()
            err = res.get("error") or "Credenciais SMB inválidas ou expiradas."
            with STATE.lock:
                STATE.destino_resolvido = ""
                STATE.destino_erro = err
            STATE.log(f"Falha de autenticação SMB: {err}")
            STATE.emit("status", {"is_running": STATE.is_running, "destino_resolvido": "", "destino_erro": err})
            return {"ok": False, "needs_auth": True, "error": err}

        if not res.get("ok"):
            err = res.get("error") or "Falha ao listar compartilhamento SMB."
            with STATE.lock:
                STATE.destino_resolvido = ""
                STATE.destino_erro = err
            STATE.log(f"Erro SMB: {err}")
            STATE.emit("status", {"is_running": STATE.is_running, "destino_resolvido": "", "destino_erro": err})
            return {"ok": False, "needs_auth": False, "error": err}

        smb_label = f"smb://{host}/{share}/{subpath}".rstrip("/")
        with STATE.lock:
            STATE.destino_resolvido = smb_label
            STATE.destino_erro = ""
        existentes = _atualizar_estado_scan(res["files"])
        STATE.log(f"Verificação SMB concluída: {existentes} instalador(es) encontrados em {smb_label}")
        STATE.emit("status", {"is_running": STATE.is_running, "destino_resolvido": smb_label, "destino_erro": ""})
        return {"ok": True, "destino_resolvido": smb_label, "existentes": existentes}

    destino = Path(destino_arg).expanduser()
    with STATE.lock:
        STATE.destino_resolvido = str(destino)
        STATE.destino_erro = ""

    if not destino.exists():
        STATE.log(f"Pasta local ainda não existe (será criada ao baixar): {destino}")
        _atualizar_estado_scan([])
        STATE.emit("status", {"is_running": STATE.is_running, "destino_resolvido": str(destino), "destino_erro": ""})
        return {"ok": True, "destino_resolvido": str(destino), "existentes": 0}

    existentes = _atualizar_estado_scan(listar_arquivos_locais(destino))
    STATE.log(f"Verificação concluída: {existentes} instalador(es) encontrados em {destino}")
    STATE.emit("status", {"is_running": STATE.is_running, "destino_resolvido": str(destino), "destino_erro": ""})
    return {"ok": True, "destino_resolvido": str(destino), "existentes": existentes}


def baixar_com_progresso(sw_id: str, url: str, destino: Path, sha256_esperado: str, nome_fallback: str) -> tuple[bool, str, Path]:
    destino.parent.mkdir(parents=True, exist_ok=True)
    if destino.exists() and destino.stat().st_size > 1024:
        mb = round(destino.stat().st_size / 1048576, 2)
        return True, f"Já existe ({destino.name}, {mb:.2f} MB); preservado.", destino

    parsed = urlparse(url)
    referer = f"{parsed.scheme}://{parsed.netloc}/"
    tmp = None
    try:
        with engine.requisicao(url, extra_headers={"Referer": referer}) as resp:
            ctype = resp.headers.get_content_type().lower()
            if ctype == "text/html":
                return False, "O endereço retornou HTML, não um instalador.", destino

            final_url = resp.geturl()
            if destino.suffix.lower() not in EXTENSOES_ARQUIVO:
                destino = destino.parent / engine.extrair_nome_arquivo(resp.headers, final_url, nome_fallback)
                if destino.exists() and destino.stat().st_size > 1024:
                    mb = round(destino.stat().st_size / 1048576, 2)
                    return True, f"Já existe ({destino.name}, {mb:.2f} MB); preservado.", destino

            tmp = destino.with_suffix(destino.suffix + ".part")
            content_len = resp.headers.get("Content-Length")
            total_esperado = int(content_len) if content_len and content_len.isdigit() else 0
            total_mb = round(total_esperado / 1048576, 2) if total_esperado else 0.0
            hasher = hashlib.sha256()
            total = 0
            ultimo_emit = 0.0

            STATE.update_item(
                sw_id,
                status="baixando",
                filename=destino.name,
                total_mb=total_mb,
                downloaded_mb=0.0,
                progress_pct=0,
                message=f"Baixando {destino.name}...",
            )

            with open(tmp, "wb") as f:
                while True:
                    if STATE.cancel_requested:
                        tmp.unlink(missing_ok=True)
                        return False, "Cancelado pelo usuário.", destino
                    bloco = resp.read(512 * 1024)
                    if not bloco:
                        break
                    f.write(bloco)
                    hasher.update(bloco)
                    total += len(bloco)
                    agora = time.monotonic()
                    if agora - ultimo_emit >= 0.25:
                        ultimo_emit = agora
                        dl_mb = round(total / 1048576, 2)
                        pct = min(99, int(total * 100 / total_esperado)) if total_esperado > 0 else 0
                        STATE.update_item(
                            sw_id,
                            status="baixando",
                            filename=destino.name,
                            downloaded_mb=dl_mb,
                            total_mb=total_mb,
                            progress_pct=pct,
                            message=f"Baixando {destino.name} ({dl_mb:.1f} MB" + (f" / {total_mb:.1f} MB)" if total_mb else ")"),
                        )

        if total < 1024:
            tmp.unlink(missing_ok=True)
            return False, f"Arquivo muito pequeno ({total} bytes); descartado.", destino

        if sha256_esperado:
            sha_obtido = hasher.hexdigest().lower()
            if sha_obtido != sha256_esperado.lower():
                tmp.unlink(missing_ok=True)
                return False, f"SHA256 divergente (esperado {sha256_esperado[:12]}..., obtido {sha_obtido[:12]}...).", destino

        tmp.replace(destino)
        final_mb = round(total / 1048576, 2)
        extra_sha = " [SHA256 OK]" if sha256_esperado else ""
        return True, f"Baixado: {destino.name} ({final_mb:.2f} MB){extra_sha}", destino
    except Exception as exc:
        if tmp is not None:
            tmp.unlink(missing_ok=True)
        return False, f"Falha no download: {exc}", destino


def executar_lote_downloads(
    ids: list[str],
    destino_arg: str,
    forcar_atualizacao: bool,
    somente_diretos: bool,
    github_token: str,
) -> None:
    temp_dir_ctx = None
    try:
        if github_token.strip():
            os.environ["GITHUB_TOKEN"] = github_token.strip()

        with STATE.lock:
            STATE.destino_config = destino_arg
            STATE.destino_erro = ""
        STATE.emit("status", {"is_running": True})

        smb_info = smb_client.parse_smb_url(destino_arg)
        creds = STATE.get_smb_auth() if smb_info else None
        remote_files: list[tuple[str, int]] = []

        if smb_info:
            host, share, subpath = smb_info
            if not creds:
                STATE.log("Autenticação SMB necessária antes de iniciar downloads.")
                STATE.emit("auth_required", {"destino": destino_arg})
                return
            res_list = smb_client.list_files(host, share, subpath, creds=creds)
            if res_list.get("needs_auth"):
                STATE.clear_smb_auth()
                STATE.emit("auth_required", {"destino": destino_arg, "error": res_list.get("error", "")})
                return
            if not res_list.get("ok"):
                err = res_list.get("error") or "Erro ao acessar destino SMB."
                with STATE.lock:
                    STATE.destino_erro = err
                STATE.log(f"ERRO SMB: {err}")
                STATE.emit("status", {"destino_erro": err})
                return
            remote_files = res_list["files"]
            temp_dir_ctx = tempfile.TemporaryDirectory(prefix="sw2027_smb_")
            destino_local = Path(temp_dir_ctx.name)
            destino_exibicao = f"smb://{host}/{share}/{subpath}".rstrip("/")
            with STATE.lock:
                STATE.destino_resolvido = destino_exibicao
        else:
            destino_local = Path(destino_arg).expanduser()
            destino_local.mkdir(parents=True, exist_ok=True)
            destino_exibicao = str(destino_local)
            remote_files = listar_arquivos_locais(destino_local)
            with STATE.lock:
                STATE.destino_resolvido = destino_exibicao

        mapa = {sw["id"]: sw for sw in STATE.catalogo}
        selecionados = [mapa[i] for i in ids if i in mapa]
        STATE.log(f"Iniciando lote de {len(selecionados)} software(s) -> {destino_exibicao}")

        linhas_relatorio = [
            "RELATÓRIO DE DOWNLOADS - INTERFACE WEB 2027",
            f"Destino: {destino_exibicao}",
            f"Data/hora: {time.strftime('%Y-%m-%d %H:%M:%S')}",
            "=" * 78,
        ]
        resumo = {"baixados": 0, "existentes": 0, "manual": 0, "falhas": 0}

        for sw in selecionados:
            if STATE.cancel_requested:
                STATE.log("Execução cancelada pelo usuário.")
                break

            sw_id = sw["id"]
            nome = sw["nome"]
            winget_id = sw.get("winget_id", "")
            url_fallback = sw.get("url_fallback", "")
            nome_preferido = sw.get("nome_preferido", "")
            filtro = sw.get("filtro", "")
            nota = sw.get("nota", "")

            if not forcar_atualizacao:
                existente = encontrar_instalador_em_lista(remote_files, sw)
                if existente:
                    ex_nome, ex_size = existente
                    mb = round(ex_size / 1048576, 2)
                    msg = f"Já existe na pasta ({ex_nome}, {mb:.2f} MB); preservado."
                    STATE.update_item(
                        sw_id,
                        status="existente",
                        message=msg,
                        filename=ex_nome,
                        file_size_mb=mb,
                        progress_pct=100,
                    )
                    STATE.log(f"[{nome}] {msg}")
                    linhas_relatorio.append(f"{nome}: EXISTENTE - {msg}")
                    resumo["existentes"] += 1
                    continue

            STATE.update_item(sw_id, status="resolvendo", message="Consultando fonte oficial...", progress_pct=0)
            resolved_url = ""
            sha256_esperado = ""
            origem = ""

            preferir_url = bool(sw.get("preferir_url_fallback"))
            if not preferir_url and winget_id == "Google.Flutter" and url_fallback.endswith("releases_windows.json"):
                try:
                    resolved_url, sha256_esperado, ver_fl = engine.resolver_flutter_json(url_fallback)
                    origem = f"Flutter JSON (v{ver_fl})"
                except Exception as exc:
                    STATE.log(f"[{nome}] Aviso Flutter JSON: {exc}")
            elif not preferir_url and winget_id:
                try:
                    resolved_url, sha256_esperado, ver_wg = engine.resolver_winget(winget_id, filtro)
                    origem = f"Winget ({winget_id} v{ver_wg})"
                except Exception as exc:
                    STATE.log(f"[{nome}] Aviso Winget ({winget_id}): {exc}")

            if not resolved_url and url_fallback:
                try:
                    tipo, res, _ = engine.resolver_pagina(url_fallback, somente_diretos, filtro)
                    if tipo in ("direct", "candidate"):
                        resolved_url = res
                        origem = f"Web ({url_fallback})"
                    else:
                        msg = f"Manual: página sem link direto ({url_fallback}). {nota}"
                        STATE.update_item(sw_id, status="manual", message=msg, resolved_url=url_fallback)
                        STATE.log(f"[{nome}] {msg}")
                        linhas_relatorio.append(f"{nome}: {msg}")
                        resumo["manual"] += 1
                        continue
                except (HTTPError, URLError, TimeoutError, OSError) as exc:
                    msg = f"Falha ao consultar {url_fallback}: {exc}"
                    STATE.update_item(sw_id, status="falha", message=msg, resolved_url=url_fallback)
                    STATE.log(f"[{nome}] {msg}")
                    linhas_relatorio.append(f"{nome}: FALHA - {msg}")
                    resumo["falhas"] += 1
                    continue

            if not resolved_url:
                if winget_id:
                    msg = f"Falha ao resolver {winget_id}. {nota}"
                    STATE.update_item(sw_id, status="falha", message=msg)
                    STATE.log(f"[{nome}] {msg}")
                    linhas_relatorio.append(f"{nome}: FALHA - {msg}")
                    resumo["falhas"] += 1
                else:
                    msg = f"Manual/sem link direto. {nota}"
                    STATE.update_item(sw_id, status="manual", message=msg)
                    STATE.log(f"[{nome}] {msg}")
                    linhas_relatorio.append(f"{nome}: {msg}")
                    resumo["manual"] += 1
                continue

            STATE.update_item(sw_id, resolved_url=resolved_url, origin=origem)
            remote_name = engine.nome_seguro(unquote(Path(urlparse(resolved_url).path).name))
            filename = nome_preferido or (
                remote_name if Path(remote_name).suffix.lower() in EXTENSOES_ARQUIVO else engine.nome_seguro(nome) + ".download"
            )
            if not forcar_atualizacao:
                ja_remoto = next(
                    ((fn, sz) for fn, sz in remote_files if fn.lower() == filename.lower() and sz > 1024),
                    None,
                )
                if ja_remoto:
                    ex_nome, ex_size = ja_remoto
                    memorizar_arquivo_software(sw_id, ex_nome)
                    mb = round(ex_size / 1048576, 2)
                    msg = f"Já existe na pasta ({ex_nome}, {mb:.2f} MB); preservado."
                    STATE.update_item(
                        sw_id,
                        status="existente",
                        message=msg,
                        filename=ex_nome,
                        file_size_mb=mb,
                        progress_pct=100,
                    )
                    STATE.log(f"[{nome}] {msg}")
                    linhas_relatorio.append(f"{nome}: EXISTENTE - {msg}")
                    resumo["existentes"] += 1
                    continue

            target = destino_local / filename
            ok, status_msg, final_path = baixar_com_progresso(sw_id, resolved_url, target, sha256_esperado, nome)

            if ok and smb_info:
                host, share, subpath = smb_info
                try:
                    file_size_bytes = final_path.stat().st_size if final_path.exists() else 0
                    mb = round(file_size_bytes / 1048576, 2)
                    STATE.update_item(
                        sw_id,
                        status="baixando",
                        message=f"Enviando {final_path.name} ({mb:.2f} MB) para o Samba...",
                        filename=final_path.name,
                        progress_pct=99,
                    )
                    up_ok, up_err = smb_client.upload_file(
                        host, share, subpath, creds, final_path, final_path.name, overwrite=forcar_atualizacao
                    )
                    if not up_ok:
                        ok = False
                        status_msg = f"Falha ao enviar para o Samba: {up_err}"
                    else:
                        remote_files.append((final_path.name, file_size_bytes))
                        extra_sha = " [SHA256 OK]" if sha256_esperado else ""
                        status_msg = f"Salvo no Samba: {final_path.name} ({mb:.2f} MB){extra_sha}"
                finally:
                    # Remove imediatamente o arquivo temporário local após envio
                    final_path.unlink(missing_ok=True)
            elif ok:
                file_size_bytes = final_path.stat().st_size if final_path.exists() else 0
                mb = round(file_size_bytes / 1048576, 2)
                remote_files.append((final_path.name, file_size_bytes))

            if ok:
                memorizar_arquivo_software(sw_id, final_path.name)
                status_final = "existente" if "Já existe" in status_msg else "ok"
                STATE.update_item(
                    sw_id,
                    status=status_final,
                    message=status_msg,
                    filename=final_path.name,
                    file_size_mb=mb,
                    progress_pct=100,
                    sha256_ok=bool(sha256_esperado),
                )
                if status_final == "existente":
                    resumo["existentes"] += 1
                else:
                    resumo["baixados"] += 1
                linhas_relatorio.append(f"{nome}: OK - {status_msg} | {origem} | {resolved_url}")
            else:
                STATE.update_item(sw_id, status="falha", message=status_msg, progress_pct=0)
                resumo["falhas"] += 1
                linhas_relatorio.append(f"{nome}: FALHA - {status_msg} | {origem} | {resolved_url}")
            STATE.log(f"[{nome}] {status_msg}")

        linhas_relatorio += ["", "=" * 78, f"Resumo: {resumo}"]
        relatorio_texto = "\n".join(linhas_relatorio)
        relatorio_local = destino_local / "relatorio_downloads_2027.txt"
        relatorio_local.write_text(relatorio_texto, encoding="utf-8")
        if smb_info and creds:
            host, share, subpath = smb_info
            up_ok, up_err = smb_client.upload_file(
                host, share, subpath, creds, relatorio_local, "relatorio_downloads_2027.txt", overwrite=True
            )
            relatorio_local.unlink(missing_ok=True)
            if up_ok:
                STATE.log(f"Lote finalizado! Relatório salvo em {destino_exibicao}/relatorio_downloads_2027.txt -> {resumo}")
            else:
                STATE.log(f"Lote finalizado, mas houve aviso ao salvar relatório no Samba: {up_err}")
        else:
            STATE.log(f"Lote finalizado! Relatório salvo em {relatorio_local} -> {resumo}")
    finally:
        if temp_dir_ctx is not None:
            temp_dir_ctx.cleanup()
        with STATE.lock:
            STATE.is_running = False
            STATE.cancel_requested = False
        STATE.emit("status", {"is_running": False})


class RequestHandler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"

    def log_message(self, format: str, *args) -> None:
        return

    def _send_json(self, data: dict | list, status: int = HTTPStatus.OK) -> None:
        body = json.dumps(data, ensure_ascii=False).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.wfile.write(body)

    def _read_body(self) -> bytes:
        length = int(self.headers.get("Content-Length", "0"))
        return self.rfile.read(length) if length > 0 else b""

    def _read_json(self) -> dict:
        raw = self._read_body()
        return json.loads(raw.decode("utf-8")) if raw else {}

    def do_GET(self) -> None:
        parsed = urlparse(self.path)
        if parsed.path == "/":
            index_file = STATIC_DIR / "index.html"
            if not index_file.exists():
                self.send_error(HTTPStatus.NOT_FOUND, "index.html não encontrado")
                return
            body = index_file.read_bytes()
            self.send_response(HTTPStatus.OK)
            self.send_header("Content-Type", "text/html; charset=utf-8")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)
            return

        if parsed.path == "/api/state":
            self._send_json(STATE.snapshot())
            return

        if parsed.path == "/api/machines":
            with STATE.lock:
                self._send_json({
                    "maquinas": STATE.maquinas_data.get("maquinas", []),
                    "instalacoes": STATE.maquinas_data.get("instalacoes", {}),
                })
            return

        if parsed.path == "/api/events":
            self.send_response(HTTPStatus.OK)
            self.send_header("Content-Type", "text/event-stream; charset=utf-8")
            self.send_header("Cache-Control", "no-cache")
            self.send_header("Connection", "keep-alive")
            self.end_headers()
            q = STATE.subscribe()
            try:
                self.wfile.write(f"event: ping\ndata: {json.dumps({'ok': True})}\n\n".encode("utf-8"))
                self.wfile.flush()
                while True:
                    try:
                        msg = q.get(timeout=15)
                        self.wfile.write(msg.encode("utf-8"))
                        self.wfile.flush()
                    except queue.Empty:
                        self.wfile.write(b": keepalive\n\n")
                        self.wfile.flush()
            except (BrokenPipeError, ConnectionResetError, OSError):
                pass
            finally:
                STATE.unsubscribe(q)
            return

        self.send_error(HTTPStatus.NOT_FOUND)

    def do_POST(self) -> None:
        parsed = urlparse(self.path)

        if parsed.path == "/api/scan":
            data = self._read_json()
            destino = data.get("destino") or STATE.destino_config
            res = escanear_destino(destino)
            if res.get("ok"):
                status = HTTPStatus.OK
            elif res.get("needs_auth"):
                status = HTTPStatus.UNAUTHORIZED
            else:
                status = HTTPStatus.BAD_REQUEST
            self._send_json(res, status)
            return

        if parsed.path == "/api/smb/auth":
            data = self._read_json()
            destino = data.get("destino") or STATE.destino_config
            smb_info = smb_client.parse_smb_url(destino)
            if not smb_info:
                self._send_json({"ok": False, "error": "O destino informado não é um caminho SMB."}, HTTPStatus.BAD_REQUEST)
                return

            username = (data.get("username") or "").strip()
            password = data.get("password") or ""
            domain = (data.get("domain") or "").strip()
            if not username or not password:
                self._send_json({"ok": False, "error": "Informe usuário e senha da TI."}, HTTPStatus.BAD_REQUEST)
                return

            creds = {"username": username, "password": password, "domain": domain}
            host, share, subpath = smb_info
            res = smb_client.verify_auth_and_write(host, share, subpath, creds)
            if not res.get("ok"):
                STATE.log(f"Falha na autenticação SMB para '{username}': {res.get('error')}")
                self._send_json({"ok": False, "error": res.get("error") or "Credenciais inválidas."}, HTTPStatus.UNAUTHORIZED)
                return

            with STATE.lock:
                STATE.smb_auth = creds
                STATE.destino_config = destino
            STATE.log(f"Sessão SMB autenticada para '{username}' (credenciais mantidas apenas em memória).")
            STATE.emit("status", {"smb_authenticated": True, "smb_username": username})
            self._send_json({"ok": True, "smb_username": username})
            return

        if parsed.path == "/api/smb/logout":
            STATE.clear_smb_auth()
            STATE.log("Sessão SMB encerrada e credenciais removidas da memória.")
            self._send_json({"ok": True})
            return

        if parsed.path == "/api/upload-sheet":
            filename = unquote(self.headers.get("X-Filename", "planilha.ods"))
            conteudo = self._read_body()
            if not conteudo:
                self._send_json({"error": "Arquivo vazio."}, HTTPStatus.BAD_REQUEST)
                return
            try:
                res = analisar_planilha(filename, conteudo, STATE.catalogo)
                STATE.log(
                    f"Planilha '{filename}' analisada: {len(res['detectados'])} softwares detectados, "
                    f"{len(res['duvidas'])} dúvidas, {len(res['nao_catalogados'])} não catalogados."
                )
                self._send_json(res)
            except Exception as exc:
                self._send_json({"error": str(exc)}, HTTPStatus.BAD_REQUEST)
            return

        if parsed.path == "/api/download":
            data = self._read_json()
            destino = data.get("destino") or STATE.destino_config
            if smb_client.parse_smb_url(destino) and not STATE.get_smb_auth():
                self._send_json(
                    {"ok": False, "needs_auth": True, "error": "Autenticação TI necessária para gravar no Samba."},
                    HTTPStatus.UNAUTHORIZED,
                )
                return

            with STATE.lock:
                if STATE.is_running:
                    self._send_json({"error": "Já existe um lote de downloads em andamento."}, HTTPStatus.CONFLICT)
                    return
                STATE.is_running = True
                STATE.cancel_requested = False

            ids = data.get("ids") or [sw["id"] for sw in STATE.catalogo]
            forcar = bool(data.get("forcar_atualizacao", False))
            somente_diretos = bool(data.get("somente_diretos", False))
            github_token = str(data.get("github_token", ""))

            t = threading.Thread(
                target=executar_lote_downloads,
                args=(ids, destino, forcar, somente_diretos, github_token),
                daemon=True,
            )
            t.start()
            self._send_json({"ok": True, "count": len(ids)})
            return

        if parsed.path == "/api/cancel":
            with STATE.lock:
                STATE.cancel_requested = True
            STATE.log("Cancelamento solicitado...")
            self._send_json({"ok": True})
            return

        if parsed.path == "/api/generate-ps1":
            data = self._read_json()
            ids = set(data.get("ids") or [])
            destino = data.get("destino") or STATE.destino_config
            perfil = re.sub(r"[^a-zA-Z0-9_-]+", "_", data.get("perfil") or "personalizado").strip("_") or "personalizado"
            salvar_em_pasta = bool(data.get("salvar_em_pasta", False))

            itens = [sw for sw in STATE.catalogo if not ids or sw["id"] in ids]
            ps1_texto = gerar_script_ps1(itens, destino, nome_perfil=perfil, items_state=STATE.items)
            nome_arquivo = f"instalar_softwares_{perfil.lower()}.ps1"
            bat_filename = f"instalar_softwares_{perfil.lower()}.bat"
            bat_texto = gerar_launcher_bat(nome_arquivo, destino, nome_perfil=perfil)

            saved_path = ""
            saved_smb = ""
            if salvar_em_pasta:
                try:
                    alvo_ps1 = BASE_DIR / nome_arquivo
                    alvo_bat = BASE_DIR / bat_filename
                    alvo_ps1.write_text(ps1_texto, encoding="utf-8-sig")
                    alvo_bat.write_text(bat_texto, encoding="ascii", errors="ignore")
                    saved_path = str(alvo_bat)
                    STATE.log(f"Scripts salvos localmente: {alvo_ps1.name} e {alvo_bat.name}")

                    smb_info = smb_client.parse_smb_url(destino)
                    creds = STATE.get_smb_auth() if smb_info else None
                    if smb_info and creds:
                        host, share, _ = smb_info
                        scripts_sub = str(APP_CONFIG.get("scripts_share_subpath", "Scripts")).strip("/\\") or "Scripts"
                        ok1, err1 = smb_client.upload_file(host, share, scripts_sub, creds, alvo_ps1, nome_arquivo, overwrite=True)
                        ok2, err2 = smb_client.upload_file(host, share, scripts_sub, creds, alvo_bat, bat_filename, overwrite=True)
                        if ok1 and ok2:
                            scripts_win = scripts_sub.replace("/", "\\")
                            saved_smb = f"\\\\{host}\\{share}\\{scripts_win}\\{bat_filename}"
                            STATE.log(f"Scripts enviados para o Samba: {saved_smb}")
                        else:
                            STATE.log(f"Aviso ao enviar scripts para o Samba: {err1 or err2}")
                except Exception as exc:
                    self._send_json({"error": f"Erro ao salvar arquivos: {exc}"}, HTTPStatus.INTERNAL_SERVER_ERROR)
                    return

            self._send_json({
                "ok": True,
                "filename": nome_arquivo,
                "content": ps1_texto,
                "bat_filename": bat_filename,
                "bat_content": bat_texto,
                "saved_path": saved_path,
                "saved_smb": saved_smb,
            })
            return

        if parsed.path == "/api/discover":
            data = self._read_json()
            nome = (data.get("nome") or "").strip()
            url_hint = (data.get("url_fallback") or "").strip()
            if not nome:
                self._send_json({"ok": False, "error": "Informe o nome do software."}, HTTPStatus.BAD_REQUEST)
                return
            STATE.log(f"Buscando repositórios e links para '{nome}'...")
            res = software_discovery.descobrir_fontes(nome, url_hint=url_hint)
            encontrados = len(res.get("candidatos") or [])
            melhor = res.get("melhor")
            if melhor:
                fonte_desc = melhor.get("winget_id") or melhor.get("url_fallback") or melhor.get("origem")
                STATE.log(f"Descoberta para '{nome}': {encontrados} opção(ões), melhor: {melhor['origem']} ({fonte_desc}).")
            else:
                STATE.log(f"Nenhuma fonte automática encontrada para '{nome}'.")
            self._send_json(res)
            return

        if parsed.path == "/api/catalog/add":
            data = self._read_json()
            nome = (data.get("nome") or "").strip()
            if not nome:
                self._send_json({"error": "Informe o nome do software."}, HTTPStatus.BAD_REQUEST)
                return

            winget_id = (data.get("winget_id") or "").strip()
            url_fallback = (data.get("url_fallback") or "").strip()
            padrao_arquivo = (data.get("padrao_arquivo") or "").strip()
            fase_ps1 = (data.get("fase_ps1") or "").strip()
            args_ps1 = (data.get("args_ps1") or "").strip()
            check_registry = (data.get("check_registry") or "").strip()
            check_path = (data.get("check_path") or "").strip()
            nota = (data.get("nota") or "").strip()
            auto_discover = data.get("auto_discover", True)
            descoberto = None

            # Se o usuário não informou Winget ID nem URL, detecta automaticamente!
            if auto_discover and not winget_id and not url_fallback:
                STATE.log(f"Detectando automaticamente repositório/link para '{nome}'...")
                disc = software_discovery.descobrir_fontes(nome)
                melhor = disc.get("melhor")
                if melhor:
                    descoberto = melhor
                    winget_id = melhor.get("winget_id", "")
                    url_fallback = melhor.get("url_fallback", "")
                    if not padrao_arquivo:
                        padrao_arquivo = melhor.get("padrao_arquivo", "")
                    if not fase_ps1:
                        fase_ps1 = melhor.get("fase_ps1", "silencioso")
                    if not args_ps1:
                        args_ps1 = melhor.get("args_ps1", "")
                    if not check_registry:
                        check_registry = melhor.get("check_registry", "")
                    if not nota:
                        nota = f"Detectado automaticamente via {melhor['origem']}" + (
                            f" ({melhor['publisher']})" if melhor.get("publisher") else ""
                        ) + "."

            fase_final = fase_ps1 or "silencioso"
            args_final = args_ps1 if args_ps1 else ("" if fase_final in ("portatil", "manual") else "AUTO")

            slug = re.sub(r"[^a-z0-9]+", "_", nome.lower()).strip("_") or f"sw_{int(time.time())}"
            with STATE.lock:
                existentes_ids = {sw["id"] for sw in STATE.catalogo}
                base_slug = slug
                n = 2
                while slug in existentes_ids:
                    slug = f"{base_slug}_{n}"
                    n += 1
                novo = {
                    "id": slug,
                    "nome": nome,
                    "aliases": [nome.lower()],
                    "categoria": data.get("categoria") or "Personalizados",
                    "winget_id": winget_id,
                    "url_fallback": url_fallback,
                    "nome_preferido": "",
                    "filtro": "",
                    "nota": nota or "Adicionado via interface web.",
                    "fase_ps1": fase_final,
                    "padrao_arquivo": padrao_arquivo or f"*{nome.split()[0]}*.exe",
                    "args_ps1": args_final,
                    "ordem": 99,
                }
                if check_registry:
                    novo["check_registry"] = check_registry
                if check_path:
                    novo["check_path"] = check_path
                STATE.catalogo.append(novo)
                salvar_catalogo(STATE.catalogo)
                STATE.items[slug] = STATE._default_item_state(novo)
            STATE.log(
                f"Software '{nome}' adicionado ao catálogo"
                + (f" (fonte: {winget_id or url_fallback} | args: {args_final or 'nenhum'})." if (winget_id or url_fallback) else " (manual).")
            )
            self._send_json({"ok": True, "item": novo, "descoberto": descoberto, "catalogo": STATE.catalogo})
            return

        if parsed.path == "/api/catalog/update":
            data = self._read_json()
            sw_id = (data.get("id") or "").strip()
            if not sw_id:
                self._send_json({"ok": False, "error": "ID do software não informado."}, HTTPStatus.BAD_REQUEST)
                return
            alvo = None
            with STATE.lock:
                for sw in STATE.catalogo:
                    if sw["id"] == sw_id:
                        if (data.get("nome") or "").strip():
                            sw["nome"] = data["nome"].strip()
                        sw["winget_id"] = (data.get("winget_id") or "").strip()
                        sw["url_fallback"] = (data.get("url_fallback") or "").strip()
                        sw["fase_ps1"] = (data.get("fase_ps1") or sw.get("fase_ps1") or "silencioso").strip()
                        sw["padrao_arquivo"] = (data.get("padrao_arquivo") or sw.get("padrao_arquivo") or "").strip()
                        args_in = (data.get("args_ps1") or "").strip()
                        sw["args_ps1"] = args_in if args_in else ("" if sw["fase_ps1"] in ("portatil", "manual") else "AUTO")
                        sw["nota"] = (data.get("nota") or "").strip()
                        chk_reg = (data.get("check_registry") or "").strip()
                        chk_path = (data.get("check_path") or "").strip()
                        if chk_reg:
                            sw["check_registry"] = chk_reg
                        else:
                            sw.pop("check_registry", None)
                        if chk_path:
                            sw["check_path"] = chk_path
                        else:
                            sw.pop("check_path", None)
                        alvo = sw
                        break
                if not alvo:
                    self._send_json({"ok": False, "error": "Software não encontrado no catálogo."}, HTTPStatus.NOT_FOUND)
                    return
                salvar_catalogo(STATE.catalogo)
            STATE.log(f"[{alvo['nome']}] Configurações atualizadas no catálogo (fase: {alvo['fase_ps1']}, args: {alvo['args_ps1'] or 'nenhum'}).")
            self._send_json({"ok": True, "item": alvo, "catalogo": STATE.catalogo})
            return

        if parsed.path == "/api/catalog/set-url":
            data = self._read_json()
            sw_id = (data.get("id") or "").strip()
            url = (data.get("url") or "").strip()
            if not sw_id:
                self._send_json({"ok": False, "error": "Software não informado."}, HTTPStatus.BAD_REQUEST)
                return
            if not url.startswith(("http://", "https://")):
                self._send_json({"ok": False, "error": "Informe uma URL válida começando com http:// ou https://."}, HTTPStatus.BAD_REQUEST)
                return

            alvo = None
            with STATE.lock:
                for sw in STATE.catalogo:
                    if sw["id"] == sw_id:
                        sw["url_fallback"] = url
                        sw["preferir_url_fallback"] = True
                        alvo = sw
                        break
                if not alvo:
                    self._send_json({"ok": False, "error": "Software não encontrado no catálogo."}, HTTPStatus.NOT_FOUND)
                    return
                salvar_catalogo(STATE.catalogo)

            STATE.update_item(
                sw_id,
                status="pendente",
                resolved_url=url,
                message="Link de download salvo (pronto para baixar).",
                progress_pct=0,
            )
            STATE.log(f"[{alvo['nome']}] Link de download salvo no catálogo: {url}")
            self._send_json({"ok": True, "item": alvo, "catalogo": STATE.catalogo})
            return

        if parsed.path == "/api/machines/add":
            data = self._read_json()
            nome = (data.get("nome") or "").strip()
            descricao = (data.get("descricao") or "").strip()
            if not nome:
                self._send_json({"ok": False, "error": "Informe o modelo/nome do computador."}, HTTPStatus.BAD_REQUEST)
                return
            with STATE.lock:
                existentes_nomes = {m["nome"].strip().lower() for m in STATE.maquinas_data["maquinas"]}
                if nome.lower() in existentes_nomes:
                    self._send_json({"ok": False, "error": "Já existe uma máquina cadastrada com esse nome."}, HTTPStatus.CONFLICT)
                    return
                slug = _slug_maquina(nome)
                existentes_ids = {m["id"] for m in STATE.maquinas_data["maquinas"]}
                base_slug = slug
                n = 2
                while slug in existentes_ids:
                    slug = f"{base_slug}_{n}"
                    n += 1
                nova = {
                    "id": slug,
                    "nome": nome,
                    "descricao": descricao,
                    "criado_em": time.strftime("%Y-%m-%d %H:%M:%S"),
                }
                STATE.maquinas_data["maquinas"].append(nova)
                salvar_maquinas(STATE.maquinas_data)
                payload = {
                    "ok": True,
                    "maquina": nova,
                    "maquinas": STATE.maquinas_data["maquinas"],
                    "instalacoes": STATE.maquinas_data["instalacoes"],
                }
            STATE.log(f"Modelo de computador adicionado: {nome}")
            STATE.emit("machine_update", {"maquinas": payload["maquinas"], "instalacoes": payload["instalacoes"]})
            self._send_json(payload)
            return

        if parsed.path == "/api/machines/delete":
            data = self._read_json()
            mid = (data.get("id") or "").strip()
            if not mid:
                self._send_json({"ok": False, "error": "ID da máquina não informado."}, HTTPStatus.BAD_REQUEST)
                return
            with STATE.lock:
                antes = len(STATE.maquinas_data["maquinas"])
                STATE.maquinas_data["maquinas"] = [m for m in STATE.maquinas_data["maquinas"] if m["id"] != mid]
                if len(STATE.maquinas_data["maquinas"]) == antes:
                    self._send_json({"ok": False, "error": "Máquina não encontrada."}, HTTPStatus.NOT_FOUND)
                    return
                STATE.maquinas_data["instalacoes"].pop(mid, None)
                salvar_maquinas(STATE.maquinas_data)
                payload = {
                    "ok": True,
                    "maquinas": STATE.maquinas_data["maquinas"],
                    "instalacoes": STATE.maquinas_data["instalacoes"],
                }
            STATE.log(f"Modelo de computador removido: {mid}")
            STATE.emit("machine_update", {"maquinas": payload["maquinas"], "instalacoes": payload["instalacoes"]})
            self._send_json(payload)
            return

        if parsed.path == "/api/machines/toggle":
            data = self._read_json()
            mid = (data.get("machine_id") or "").strip()
            sw_id = (data.get("software_id") or "").strip()
            status = (data.get("status") or "pendente").strip().lower()
            motivo = (data.get("motivo") or "").strip()
            if status not in ("instalado", "pendente", "erro", "nao_instalado"):
                self._send_json({"ok": False, "error": "Status inválido."}, HTTPStatus.BAD_REQUEST)
                return
            with STATE.lock:
                if not any(m["id"] == mid for m in STATE.maquinas_data["maquinas"]):
                    self._send_json({"ok": False, "error": "Máquina não encontrada."}, HTTPStatus.NOT_FOUND)
                    return
                inst_m = STATE.maquinas_data["instalacoes"].setdefault(mid, {})
                if status == "pendente" and not motivo:
                    inst_m.pop(sw_id, None)
                else:
                    inst_m[sw_id] = {
                        "status": status,
                        "motivo": motivo,
                        "atualizado_em": time.strftime("%Y-%m-%d %H:%M:%S"),
                        "origem": "manual",
                    }
                salvar_maquinas(STATE.maquinas_data)
                payload = {
                    "ok": True,
                    "maquinas": STATE.maquinas_data["maquinas"],
                    "instalacoes": STATE.maquinas_data["instalacoes"],
                }
            STATE.emit("machine_update", {"maquinas": payload["maquinas"], "instalacoes": payload["instalacoes"]})
            self._send_json(payload)
            return

        if parsed.path == "/api/machines/import-sheet":
            filename = unquote(self.headers.get("X-Filename", "planilha.ods"))
            conteudo = self._read_body()
            if not conteudo:
                self._send_json({"ok": False, "error": "Arquivo vazio."}, HTTPStatus.BAD_REQUEST)
                return
            try:
                analise = analisar_planilha(filename, conteudo, STATE.catalogo)
                with STATE.lock:
                    res_merge = mesclar_planilha_maquinas(STATE.maquinas_data, analise)
                    salvar_maquinas(STATE.maquinas_data)
                    payload = {
                        "ok": True,
                        **res_merge,
                        "maquinas": STATE.maquinas_data["maquinas"],
                        "instalacoes": STATE.maquinas_data["instalacoes"],
                    }
                STATE.log(
                    f"Planilha '{filename}' sincronizada em Computadores: "
                    f"+{res_merge['novas_maquinas']} modelo(s), +{res_merge['novas_marcacoes']} marcação(ões)."
                )
                STATE.emit("machine_update", {"maquinas": payload["maquinas"], "instalacoes": payload["instalacoes"]})
                self._send_json(payload)
            except Exception as exc:
                self._send_json({"ok": False, "error": str(exc)}, HTTPStatus.BAD_REQUEST)
            return

        if parsed.path == "/api/machines/import-report":
            filename = unquote(self.headers.get("X-Filename", "relatorio.json"))
            machine_id_override = unquote(self.headers.get("X-Machine-Id", "")).strip()
            conteudo = self._read_body()
            if not conteudo:
                self._send_json({"ok": False, "error": "Arquivo vazio."}, HTTPStatus.BAD_REQUEST)
                return
            try:
                try:
                    texto = conteudo.decode("utf-8-sig")
                except UnicodeDecodeError:
                    texto = conteudo.decode("latin-1")
                texto_strip = texto.lstrip()
                eh_json = filename.lower().endswith(".json") or texto_strip.startswith("{")
                if eh_json:
                    try:
                        dados_rel = json.loads(texto)
                    except json.JSONDecodeError as exc:
                        raise ValueError(f"Arquivo JSON inválido: {exc}") from exc
                    if not isinstance(dados_rel, dict) or "resultados" not in dados_rel:
                        raise ValueError("JSON inválido: campo 'resultados' não encontrado.")
                else:
                    dados_rel = parsear_log_instalacao(texto, STATE.catalogo)
                    if not dados_rel.get("resultados"):
                        raise ValueError("Nenhum software reconhecido no arquivo de log enviado.")

                with STATE.lock:
                    resumo = aplicar_relatorio_maquina(
                        STATE.maquinas_data,
                        STATE.catalogo,
                        dados_rel,
                        origem=f"importação ({Path(filename).name})",
                        machine_id_override=machine_id_override,
                    )
                    salvar_maquinas(STATE.maquinas_data)
                    payload = {
                        **resumo,
                        "filename": filename,
                        "maquinas": STATE.maquinas_data["maquinas"],
                        "instalacoes": STATE.maquinas_data["instalacoes"],
                    }
                STATE.log(
                    f"Relatório '{filename}' importado para '{resumo['maquina']['nome']}' "
                    f"({resumo['hostname'] or 'sem hostname'}): {resumo['instalados']} instalado(s), "
                    f"{resumo['erros']} erro(s), {resumo['nao_instalados']} não instalado(s)."
                )
                STATE.emit("machine_update", {"maquinas": payload["maquinas"], "instalacoes": payload["instalacoes"]})
                self._send_json(payload)
            except Exception as exc:
                self._send_json({"ok": False, "error": str(exc)}, HTTPStatus.BAD_REQUEST)
            return

        if parsed.path == "/api/machines/report":
            # Endpoint para o script .ps1/.bat enviar relatório automático das instalações da máquina
            data = self._read_json()
            try:
                with STATE.lock:
                    resumo = aplicar_relatorio_maquina(
                        STATE.maquinas_data,
                        STATE.catalogo,
                        data,
                        origem="script",
                    )
                    salvar_maquinas(STATE.maquinas_data)
                    payload = {
                        **resumo,
                        "maquinas": STATE.maquinas_data["maquinas"],
                        "instalacoes": STATE.maquinas_data["instalacoes"],
                    }
                STATE.log(
                    f"Relatório recebido de '{resumo['maquina']['nome']}' ({resumo['hostname'] or 'sem hostname'}): "
                    f"{resumo['instalados']} instalado(s), {resumo['erros']} erro(s), {resumo['nao_instalados']} não instalado(s)."
                )
                STATE.emit("machine_update", {"maquinas": payload["maquinas"], "instalacoes": payload["instalacoes"]})
                self._send_json(payload)
            except ValueError as exc:
                self._send_json({"ok": False, "error": str(exc)}, HTTPStatus.BAD_REQUEST)
            return

        self.send_error(HTTPStatus.NOT_FOUND)


def main() -> None:
    parser = argparse.ArgumentParser(description="Servidor Web para Automação de Softwares 2027")
    parser.add_argument("--host", default="127.0.0.1", help="Endereço de escuta (padrão: 127.0.0.1)")
    parser.add_argument("--port", type=int, default=8765, help="Porta HTTP (padrão: 8765)")
    parser.add_argument("--no-browser", action="store_true", help="Não abrir navegador automaticamente")
    args = parser.parse_args()

    STATIC_DIR.mkdir(parents=True, exist_ok=True)
    server = ThreadingHTTPServer((args.host, args.port), RequestHandler)
    url = f"http://{args.host}:{args.port}"
    print(f"Interface Web iniciada em {url}")
    print("Pressione Ctrl+C para encerrar.")
    if not args.no_browser:
        threading.Timer(0.6, lambda: webbrowser.open(url)).start()
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        print("\nEncerrando servidor...")
    finally:
        STATE.clear_smb_auth()
        server.server_close()


if __name__ == "__main__":
    main()
