#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
Baixador automatizado de instaladores homologados para Windows x64.
Execute no Linux com acesso à internet e à pasta de destino (local ou Samba).

Melhorias desta versão:
  - Resolve URLs diretas e SHA256 oficiais via manifestos do microsoft/winget-pkgs
    (contorna páginas com JavaScript, bloqueios 403 e links vazios).
  - Usa raw.githubusercontent.com para ler os manifestos (economiza cota da API do GitHub).
  - Mantém fallback HTML/direto com headers completos de navegador e desempate automático.
  - Verifica arquivos já existentes na pasta (por nome exato ou prefixo) para evitar duplicatas.
  - Valida SHA256 quando disponível e grava em .part antes de finalizar.

Uso:
  python3 -m labsync.downloader
  python3 -m labsync.downloader --destino "smb://SERVIDOR/Softwares/Instaladores" --somente-diretos
"""

from __future__ import annotations

import argparse
import hashlib
import html
import json
import os
import re
import shutil
import subprocess
import time
from html.parser import HTMLParser
from pathlib import Path
from urllib.error import HTTPError, URLError
from urllib.parse import unquote, urljoin, urlparse
from urllib.request import Request, urlopen

def _carregar_destino_padrao() -> str:
    env_dest = os.environ.get("SMB_DESTINO_PADRAO", "").strip()
    if env_dest:
        return env_dest
    root_dir = Path(__file__).resolve().parent.parent
    for nome in ("config.local.json", "config.example.json"):
        cfg_path = root_dir / nome
        if cfg_path.exists():
            try:
                data = json.loads(cfg_path.read_text(encoding="utf-8"))
                val = str(data.get("default_destino", "")).strip()
                if val:
                    return val
            except Exception:
                pass
    return "smb://192.168.0.10/Softwares/Instaladores"


DESTINO_PADRAO = _carregar_destino_padrao()
EXTENSOES = (".exe", ".msi", ".zip", ".7z", ".jar")
MAX_HTML = 8 * 1024 * 1024
TIMEOUT = 60

HEADERS_NAVEGADOR = {
    "User-Agent": (
        "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
        "AppleWebKit/537.36 (KHTML, like Gecko) "
        "Chrome/131.0.0.0 Safari/537.36"
    ),
    "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
    "Accept-Language": "pt-BR,pt;q=0.9,en-US;q=0.8,en;q=0.7",
    "Connection": "keep-alive",
}

# Estrutura de cada item:
# (nome, winget_id, url_fallback, arquivo_existente_ou_preferido, filtro_versao_ou_regex, observacao)
SOFTWARES = [
    ("AiStarter", "", "", "AI2 Starter 4.6.exe", "", "Sem link oficial direto; preserva instalador MIT App Inventor se já estiver na pasta."),
    ("Android Studio", "Google.AndroidStudio", "https://developer.android.com/studio", "android-studio-rabbit2-patch2-windows.exe", "", "Preserva o instalador homologado se já estiver na pasta."),
    ("Apache NetBeans 23", "Apache.NetBeans", "https://netbeans.apache.org/front/main/", "", "23", "Busca versão 23; conferir build."),
    ("Arduino IDE", "ArduinoSA.IDE.2", "", "arduino-ide_2.3.11_Windows_64bit.exe", "", "Preserva o instalador 2.3.11 se já estiver na pasta."),
    ("ArgoUML 0.34", "", "https://argouml-tigris-org.github.io/tigris/argouml/", "ArgoUML-0.34-setup.exe", r"ArgoUML-0\.34.*setup\.exe", "Preferir exatamente a versão 0.34."),
    ("AutoCAD", "", "", "", "", "Requer conta/licença educacional Autodesk."),
    ("BrModelo", "", "https://sourceforge.net/projects/brmodelo/files/latest/download", "brModelo.jar", "", "Fornecido em JAR; requer Java Runtime instalado."),
    ("Cisco Packet Tracer", "", "https://www.netacad.com/pt-br", "CiscoPacketTracer_901_win_64bit.exe", "", "Exige login Cisco Networking Academy; preserva 9.0.1 se existir."),
    ("draw.io Desktop", "JGraph.Draw", "", "draw.io-32.7.4-windows-installer.exe", "", "Preserva 32.7.4 se já estiver na pasta."),
    ("Docker Desktop", "Docker.DockerDesktop", "", "", "", "Instalador oficial Windows x64 via Winget."),
    ("Flutter", "Google.Flutter", "https://storage.googleapis.com/flutter_infra_release/releases/releases_windows.json", "", "", "SDK oficial Windows x64 (stable); requer extração e configuração do PATH."),
    ("GanttProject", "GanttProject.GanttProject", "", "", "", "Instalador oficial Windows."),
    ("Git", "Git.Git", "", "", "", "Instalador oficial Windows x64."),
    ("GitHub Desktop", "GitHub.GitHubDesktop", "", "", "", "Instalador oficial Windows x64."),
    ("GeoGebra", "GeoGebra.Classic", "", "", "", "GeoGebra Classic 6 para Windows."),
    ("IntelliJ IDEA", "JetBrains.IntelliJIDEA.Community", "", "", "", "Edição Community gratuita."),
    ("Java JDK 23", "Oracle.JDK.23", "", "", "23", "Oracle JDK 23 x64."),
    ("Java Runtime", "Oracle.JavaRuntimeEnvironment", "", "", "", "JRE 8 x64 (necessário para BrModelo/ArgoUML)."),
    ("LOGO! Soft Comfort", "", "", "", "", "Exige conta Siemens e mídia/licença específica."),
    ("Master Tool IEC", "", "", "", "", "Link anterior da Altus retornou 404; baixar manualmente do portal Altus."),
    ("MongoDB", "MongoDB.Server", "", "", "", "MongoDB Community Server x64."),
    ("MongoDB Compass", "MongoDB.Compass.Full", "", "", "", "Cliente gráfico oficial do MongoDB."),
    ("MySQL Workbench", "Oracle.MySQLWorkbench", "", "", "", "Instalador oficial Windows x64."),
    ("Pencil", "Evolus.Pencil", "", "", "", "Evolus Pencil para prototipação de interfaces."),
    ("Portugol Studio", "", "https://univali-lite.github.io/Portugol-Studio/", "", "", "Instalador Windows."),
    ("Postman", "Postman.Postman", "", "", "", "Instalador oficial Windows x64."),
    ("PyCharm", "JetBrains.PyCharm.Community", "", "", "", "Edição Community gratuita."),
    ("R", "RProject.R", "", "", "", "R para Windows x64."),
    ("RStudio", "Posit.RStudio", "", "", "", "RStudio Desktop gratuito."),
    ("SoftLux", "", "", "", "", "Software proprietário/legado; validar procedência antes de instalar."),
    ("VirtualBox", "Oracle.VirtualBox", "", "", "", "Oracle VirtualBox para Windows hosts."),
    ("Visual Paradigm Community", "", "https://www.visual-paradigm.com/downloads/vpce/Visual_Paradigm_CE_Win64.exe", "", "", "Edição Community Windows x64 (link oficial sempre atualizado)."),
    ("XAMPP", "ApacheFriends.Xampp.8.2", "", "", "", "XAMPP com PHP 8.2 Windows x64."),
    ("Zelio Soft 2", "", "", "", "", "Site Schneider bloqueia automação; confirmar versão 5.4.3 manualmente."),
    ("ZoomIt", "Microsoft.Sysinternals.ZoomIt", "", "ZoomIt.zip", "", "Utilitário oficial Microsoft Sysinternals."),
    ("Visual Studio Code", "Microsoft.VisualStudioCode", "", "", "", "Instalador System/User Windows x64."),
    ("Code::Blocks", "CodeBlocks.CodeBlocks", "", "", "", "Inclui compilador MinGW na versão padrão."),
    ("Unity Hub", "Unity.UnityHub", "", "", "", "Gerenciador Unity; o Editor deve ser instalado via Hub."),
    ("Safe Exam Browser", "", "https://github.com/SafeExamBrowser/seb-win-refactoring/releases/latest", "", r"SEB_.*SetupBundle\.exe", "Instalador Windows x64 via GitHub Releases oficial."),
    ("Stellarium", "Stellarium.Stellarium", "", "", "", "Instalador Windows x64."),
    ("Composer", "", "https://getcomposer.org/Composer-Setup.exe", "Composer-Setup.exe", "", "Instalador oficial Windows; requer PHP instalado antes."),
    ("Node.js", "OpenJS.NodeJS.LTS", "", "", "", "Versão LTS oficial Windows x64."),
    ("PHP", "PHP.PHP.8.3", "", "", "", "Build oficial Windows x64 (ZIP)."),
    ("Quartus II Web Edition 13.0sp1", "", "", "", "", "Versão legada Intel; exige login Intel e componentes adicionais."),
    ("Scilab 2026.0.0", "", "https://www.scilab.org/download", "", r"scilab-2026\.0\.0.*64\.exe", "Selecionar 2026.0.0 Windows x64."),
    ("QGIS", "OSGeo.QGIS_LTR", "", "", "", "Versão Long Term Release (LTR) recomendada para laboratórios."),
    ("KiCad", "KiCad.KiCad", "", "", "", "Instalador oficial Windows x64."),
    ("DIALux evo", "", "https://www.dialux.com/en-GB/download/dialux-evo", "", "", "Instalador oficial Windows."),
    ("Blender", "BlenderFoundation.Blender", "", "", "", "Instalador oficial Windows x64."),
    ("CutePDF", "AcroSoftware.CutePDFWriter", "", "", "", "CutePDF Writer para Windows."),
    ("FileZilla Client", "", "", "", "", "Baixar manualmente pelo navegador em https://filezilla-project.org/download.php?platform=win64 (apenas Client)."),
    ("Cursor", "Anysphere.Cursor", "", "", "", "Editor Cursor Windows x64."),
    ("Dev-C++", "Embarcadero.Dev-C++", "", "", "", "Embarcadero Dev-C++ para Windows."),
    ("Visualg", "", "http://visualg.com.br/baixar-visualg/", "", "", "Site usa HTTP; validar procedência antes de executar."),
    ("PSeInt", "", "https://sourceforge.net/projects/pseint/files/latest/download", "", "", "Instalador Windows via SourceForge oficial."),
]


class LinksParser(HTMLParser):
    def __init__(self):
        super().__init__()
        self.links = []

    def handle_starttag(self, tag, attrs):
        if tag.lower() != "a":
            return
        attrs = dict(attrs)
        href = attrs.get("href")
        if href:
            self.links.append((href, attrs.get("title", "")))


def nome_seguro(texto: str) -> str:
    texto = re.sub(r'[<>:"/\\|?*]', "_", texto)
    texto = re.sub(r"\s+", " ", texto).strip(" .")
    return texto[:120] or "instalador"


def requisicao(url: str, extra_headers: dict | None = None):
    headers = dict(HEADERS_NAVEGADOR)
    parsed = urlparse(url)
    if "api.github.com" in parsed.netloc:
        headers["Accept"] = "application/vnd.github+json"
        token = os.environ.get("GITHUB_TOKEN", "").strip()
        if token:
            headers["Authorization"] = f"Bearer {token}"
    elif "sourceforge.net" in parsed.netloc and ("/files/" in parsed.path or "/download" in parsed.path):
        headers = {"User-Agent": "curl/8.5.0", "Accept": "*/*"}
        extra_headers = None
    if extra_headers:
        headers.update(extra_headers)
    req = Request(url, headers=headers, method="GET")
    return urlopen(req, timeout=TIMEOUT)


def chave_versao(v: str):
    return [int(x) if x.isdigit() else x.lower() for x in re.split(r"(\d+)", v)]


def parse_winget_installer_yaml(yaml_text: str) -> list[dict]:
    """Extrai entradas de instaladores de um manifesto .installer.yaml sem dependências externas."""
    defaults = {}
    installers = []
    current = None
    in_installers = False
    item_indent = None
    root_sub = ""
    item_sub = ""

    for raw_line in yaml_text.splitlines():
        line = raw_line.rstrip()
        stripped = line.lstrip()
        if not stripped or stripped.startswith("#"):
            continue
        indent = len(line) - len(stripped)

        if indent == 0 and not stripped.startswith("- "):
            root_sub = ""
            item_sub = ""
            if stripped.startswith("Installers:"):
                in_installers = True
                item_indent = None
                continue
            in_installers = False
            if ":" in stripped:
                k, v = stripped.split(":", 1)
                key = k.strip()
                val = v.strip().strip("'\"")
                if not val and key in ("InstallerSwitches", "AppsAndFeaturesEntries"):
                    root_sub = key
                elif val:
                    defaults[key] = val
            continue

        if not in_installers:
            if root_sub == "InstallerSwitches" and ":" in stripped:
                k, v = stripped.split(":", 1)
                key = k.strip()
                val = v.strip().strip("'\"")
                if key in ("Silent", "SilentWithProgress") and val:
                    defaults[key] = val
            elif root_sub == "AppsAndFeaturesEntries" and ":" in stripped:
                rest = stripped[2:].strip() if stripped.startswith("- ") else stripped
                if ":" in rest:
                    k, v = rest.split(":", 1)
                    if k.strip() == "DisplayName":
                        val = v.strip().strip("'\"")
                        if val and "DisplayName" not in defaults:
                            defaults["DisplayName"] = val
            continue

        if stripped.startswith("- ") and (item_indent is None or indent == item_indent):
            item_indent = indent
            item_sub = ""
            if current:
                installers.append(current)
            current = dict(defaults)
            rest = stripped[2:].strip()
            if ":" in rest:
                k, v = rest.split(":", 1)
                key = k.strip()
                val = v.strip().strip("'\"")
                if not val and key in ("InstallerSwitches", "AppsAndFeaturesEntries"):
                    item_sub = key
                elif val:
                    current[key] = val
        elif current is not None and item_indent is not None:
            if indent == item_indent + 2 and ":" in stripped:
                item_sub = ""
                k, v = stripped.split(":", 1)
                key = k.strip()
                val = v.strip().strip("'\"")
                if not val and key in ("InstallerSwitches", "AppsAndFeaturesEntries"):
                    item_sub = key
                elif val:
                    current[key] = val
            elif indent > item_indent + 2 and item_sub and ":" in stripped:
                rest = stripped[2:].strip() if stripped.startswith("- ") else stripped
                if ":" in rest:
                    k, v = rest.split(":", 1)
                    key = k.strip()
                    val = v.strip().strip("'\"")
                    if item_sub == "InstallerSwitches" and key in ("Silent", "SilentWithProgress") and val:
                        current[key] = val
                    elif item_sub == "AppsAndFeaturesEntries" and key == "DisplayName" and val:
                        current["DisplayName"] = val

    if current:
        installers.append(current)
    return installers


def _listar_versoes_winget(base_path: str) -> list[str]:
    """Lista pastas de versão no microsoft/winget-pkgs evitando o limite de 60 req/h da API."""
    if os.environ.get("GITHUB_TOKEN", "").strip():
        api_url = f"https://api.github.com/repos/microsoft/winget-pkgs/contents/{base_path}"
        try:
            with requisicao(api_url) as resp:
                items = json.loads(resp.read().decode("utf-8"))
            dirs = [item["name"] for item in items if item.get("type") == "dir"]
            if dirs:
                return dirs
        except HTTPError as e:
            if e.code != 403:
                raise

    tree_url = f"https://github.com/microsoft/winget-pkgs/tree/master/{base_path}"
    with requisicao(tree_url) as resp:
        page_html = resp.read().decode("utf-8", errors="replace")
    padrao = re.escape(base_path) + r"/([^/\"'\\?#]+)"
    return sorted(set(unquote(v) for v in re.findall(padrao, page_html)))


def resolver_flutter_json(url: str) -> tuple[str, str, str]:
    """Resolve o ZIP estável mais recente do Flutter SDK para Windows x64."""
    with requisicao(url) as resp:
        data = json.loads(resp.read().decode("utf-8"))
    stable_hash = data["current_release"]["stable"]
    rel = next(r for r in data["releases"] if r["hash"] == stable_hash)
    download_url = f"{data['base_url'].rstrip('/')}/{rel['archive'].lstrip('/')}"
    return download_url, rel.get("sha256", "").lower(), rel.get("version", "stable")


def resolver_winget_detalhado(winget_id: str, versao_filtro: str = "") -> dict:
    """
    Consulta microsoft/winget-pkgs e retorna metadados completos do melhor instalador x64:
    url, sha256, version, installer_type, scope, silent_switch, display_name.
    """
    parts = winget_id.split(".")
    first_char = parts[0][0].lower()
    base_path = f"manifests/{first_char}/{'/'.join(parts)}"

    dirs = _listar_versoes_winget(base_path)
    ver_dirs = [d for d in dirs if re.match(r"^v?\d", d, re.IGNORECASE)]
    if ver_dirs:
        dirs = ver_dirs
    if not dirs:
        raise RuntimeError(f"Nenhuma versão encontrada em {base_path}")

    if versao_filtro:
        filtradas = [d for d in dirs if d.startswith(versao_filtro)]
        if filtradas:
            dirs = filtradas

    versao = sorted(dirs, key=chave_versao)[-1]
    raw_base = f"https://raw.githubusercontent.com/microsoft/winget-pkgs/master/{base_path}/{versao}"

    yaml_text = ""
    for suffix in (f"{winget_id}.installer.yaml", f"{winget_id}.yaml"):
        try:
            with requisicao(f"{raw_base}/{suffix}") as resp:
                yaml_text = resp.read().decode("utf-8", errors="replace")
                break
        except HTTPError as e:
            if e.code != 404:
                raise

    if not yaml_text:
        raise RuntimeError(f"Manifesto YAML não encontrado para {winget_id} {versao}")

    entries = parse_winget_installer_yaml(yaml_text)
    candidatos = []
    for entry in entries:
        arch = entry.get("Architecture", "").lower()
        url = entry.get("InstallerUrl", "")
        if not url or arch not in ("x64", "neutral", "x86"):
            continue
        itype = entry.get("InstallerType", "").lower()
        scope = entry.get("Scope", "").lower()
        score = 0
        if arch == "x64":
            score += 20
        elif arch == "neutral":
            score += 10
        elif arch == "x86":
            score += 2
        if scope == "machine":
            score += 6
        elif scope == "user":
            score += 2
        if itype in ("exe", "msi", "inno", "nullsoft", "burn", "wix"):
            score += 8
        elif itype == "zip":
            score += 3
        elif itype in ("msix", "appx"):
            score -= 15
        candidatos.append((score, entry))

    if not candidatos:
        raise RuntimeError(f"Nenhum instalador x64 encontrado no manifesto {winget_id} {versao}")

    candidatos.sort(key=lambda x: -x[0])
    _, best = candidatos[0]
    silent = (best.get("Silent") or best.get("SilentWithProgress") or "").strip()
    return {
        "url": best["InstallerUrl"],
        "sha256": (best.get("InstallerSha256") or "").lower(),
        "version": versao,
        "installer_type": (best.get("InstallerType") or "").lower(),
        "nested_type": (best.get("NestedInstallerType") or "").lower(),
        "scope": (best.get("Scope") or "").lower(),
        "silent_switch": silent,
        "display_name": (best.get("DisplayName") or "").strip(),
    }


def resolver_winget(winget_id: str, versao_filtro: str = "") -> tuple[str, str, str]:
    """
    Consulta microsoft/winget-pkgs e retorna (url_instalador, sha256, versao_encontrada).
    """
    info = resolver_winget_detalhado(winget_id, versao_filtro=versao_filtro)
    return info["url"], info["sha256"], info["version"]


def parece_arquivo(headers, url: str) -> bool:
    ctype = headers.get_content_type().lower()
    path = urlparse(url).path.lower()
    return (
        any(path.endswith(ext) for ext in EXTENSOES)
        or ctype in (
            "application/octet-stream",
            "application/x-msdownload",
            "application/zip",
            "application/x-zip-compressed",
            "application/x-7z-compressed",
            "application/x-msi",
            "application/java-archive",
        )
        or "attachment" in headers.get("Content-Disposition", "").lower()
    )


def pontuacao(url: str, titulo: str, regex_filtro: str = "") -> int:
    u = (url + " " + titulo).lower()
    path = urlparse(url).path.lower()
    if not path.endswith(EXTENSOES):
        return -100
    score = 10
    if regex_filtro and re.search(regex_filtro, url, re.IGNORECASE):
        score += 30
    for termo, pontos in [
        ("windows", 8), ("win64", 10), ("win-x64", 10), ("x64", 8),
        ("64-bit", 7), ("x86_64", 7), ("setup", 3), ("installer", 3),
        (".exe", 2), (".msi", 2),
        ("portable", -4), ("prerequirements", -40), ("arm64", -20), ("linux", -30), ("mac", -30),
        ("darwin", -30), ("source", -15), ("sha256", -20), ("checksum", -20),
    ]:
        if termo in u:
            score += pontos
    return score


def resolver_pagina(url: str, somente_diretos: bool, regex_filtro: str = ""):
    parsed = urlparse(url)
    referer = f"{parsed.scheme}://{parsed.netloc}/"
    with requisicao(url, extra_headers={"Referer": referer}) as resp:
        final_url = resp.geturl()
        headers = resp.headers
        if parece_arquivo(headers, final_url):
            return ("direct", final_url, [])
        ctype = headers.get_content_type().lower()
        if ctype != "text/html":
            return ("unknown", final_url, [])
        if somente_diretos:
            return ("page", final_url, [])
        # GitHub Releases carrega assets via /releases/expanded_assets/<tag>
        gh_tag = re.match(r"^(https://github\.com/[^/]+/[^/]+/releases)/tag/([^/?#]+)", final_url)
        if gh_tag:
            expanded_url = f"{gh_tag.group(1)}/expanded_assets/{gh_tag.group(2)}"
            with requisicao(expanded_url, extra_headers={"Referer": final_url}) as exp_resp:
                raw = exp_resp.read(MAX_HTML + 1)
                charset = exp_resp.headers.get_content_charset() or "utf-8"
        else:
            raw = resp.read(MAX_HTML + 1)
            charset = resp.headers.get_content_charset() or "utf-8"
        if len(raw) > MAX_HTML:
            raw = raw[:MAX_HTML]
        text = raw.decode(charset, errors="replace")

    parser = LinksParser()
    parser.feed(text)
    candidates = []
    for href, title in parser.links:
        absolute = urljoin(final_url, html.unescape(href))
        if urlparse(absolute).scheme not in ("http", "https"):
            continue
        score = pontuacao(absolute, title, regex_filtro)
        if score >= 10:
            candidates.append((score, absolute, title))

    unique = {}
    for item in candidates:
        unique[item[1]] = item
    candidates = sorted(unique.values(), key=lambda x: (-x[0], len(x[1]), x[1]))
    if not candidates:
        return ("page", final_url, [])
    return ("candidate", candidates[0][1], candidates[:6])


def extrair_nome_arquivo(headers, url: str, fallback_nome: str) -> str:
    cd = headers.get("Content-Disposition", "")
    m = re.search(r'filename\*?=(?:UTF-8\'\')?"?([^";\r\n]+)"?', cd, re.IGNORECASE)
    if m:
        name = nome_seguro(unquote(m.group(1)))
        if Path(name).suffix:
            return name
    remote_name = nome_seguro(unquote(Path(urlparse(url).path).name))
    if Path(remote_name).suffix:
        return remote_name
    return nome_seguro(fallback_nome) + ".exe"


def ja_existe_similar(destino: Path, nome_software: str, nome_preferido: str) -> Path | None:
    """Verifica se o arquivo preferido ou outro instalador do mesmo software já existe na pasta."""
    if nome_preferido:
        exato = destino / nome_preferido
        if exato.exists() and exato.stat().st_size > 1024:
            return exato

    nome_pref_norm = nome_preferido.lower() if nome_preferido else ""
    token = re.sub(r"[^a-z0-9]", "", nome_software.lower())
    for arq in destino.iterdir():
        if not arq.is_file() or arq.suffix.lower() not in EXTENSOES:
            continue
        if arq.stat().st_size <= 1024:
            continue
        sem_prefixo_nome = re.sub(r"^\d+(?:\.\d+)*[\s._-]*", "", arq.name)
        if nome_pref_norm and sem_prefixo_nome.lower() == nome_pref_norm:
            return arq
        if len(token) < 4:
            continue
        sem_prefixo_stem = re.sub(r"^\d+(?:\.\d+)*[\s._-]*", "", arq.stem)
        arq_token = re.sub(r"[^a-z0-9]", "", sem_prefixo_stem.lower())
        if arq_token.startswith(token):
            return arq
    return None


def baixar(url: str, destino: Path, sha256_esperado: str = "", nome_fallback: str = "") -> tuple[bool, str, Path]:
    destino.parent.mkdir(parents=True, exist_ok=True)
    if destino.exists() and destino.stat().st_size > 1024:
        return True, f"Já existe ({destino.name}, {destino.stat().st_size:,} bytes); preservado.", destino

    parsed = urlparse(url)
    referer = f"{parsed.scheme}://{parsed.netloc}/"
    try:
        with requisicao(url, extra_headers={"Referer": referer}) as resp:
            ctype = resp.headers.get_content_type().lower()
            if ctype == "text/html":
                return False, "O endereço retornou HTML, não um instalador.", destino

            final_url = resp.geturl()
            if destino.suffix.lower() not in EXTENSOES:
                destino = destino.parent / extrair_nome_arquivo(resp.headers, final_url, nome_fallback)
                if destino.exists() and destino.stat().st_size > 1024:
                    return True, f"Já existe ({destino.name}, {destino.stat().st_size:,} bytes); preservado.", destino

            tmp = destino.with_suffix(destino.suffix + ".part")
            content_len = resp.headers.get("Content-Length")
            total_esperado = int(content_len) if content_len and content_len.isdigit() else 0
            hasher = hashlib.sha256()
            total = 0

            with open(tmp, "wb") as f:
                while True:
                    bloco = resp.read(1024 * 1024)
                    if not bloco:
                        break
                    f.write(bloco)
                    hasher.update(bloco)
                    total += len(bloco)
                    if total_esperado > 0:
                        pct = min(100, int(total * 100 / total_esperado))
                        print(f"\r  Baixando {destino.name}: {total / 1048576:.1f} / {total_esperado / 1048576:.1f} MB ({pct}%)", end="", flush=True)
                    else:
                        print(f"\r  Baixando {destino.name}: {total / 1048576:.1f} MB", end="", flush=True)
            print()

        if total < 1024:
            tmp.unlink(missing_ok=True)
            return False, f"Arquivo muito pequeno ({total} bytes); descartado.", destino

        if sha256_esperado:
            sha_obtido = hasher.hexdigest().lower()
            if sha_obtido != sha256_esperado.lower():
                tmp.unlink(missing_ok=True)
                return False, f"SHA256 divergente (esperado {sha256_esperado[:12]}..., obtido {sha_obtido[:12]}...).", destino

        tmp.replace(destino)
        extra_sha = " [SHA256 OK]" if sha256_esperado else ""
        return True, f"Baixado: {destino.name} ({total / 1048576:.2f} MB){extra_sha}.", destino

    except Exception as exc:
        print()
        if "tmp" in locals():
            tmp.unlink(missing_ok=True)
        return False, f"Falha no download: {exc}", destino


def _unescape_mount(texto: str) -> str:
    return re.sub(r"\\([0-7]{3})", lambda m: chr(int(m.group(1), 8)), texto)


def _extrair_smb(destino_arg: str) -> tuple[str, str, str] | None:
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


def _encontrar_montagem_smb(host: str, share: str) -> Path | None:
    host_l = host.lower()
    share_l = share.lower()

    # 1. Montagens CIFS/SMB ativas no kernel (/proc/mounts)
    proc_mounts = Path("/proc/mounts")
    if proc_mounts.exists():
        for linha in proc_mounts.read_text(encoding="utf-8", errors="replace").splitlines():
            campos = linha.split()
            if len(campos) < 3:
                continue
            src = _unescape_mount(campos[0]).replace("\\", "/").rstrip("/")
            alvo = _unescape_mount(campos[1])
            if src.lower() == f"//{host_l}/{share_l}":
                return Path(alvo)

    # 2. Montagens GVFS (gerenciador de arquivos / gio mount)
    uids = {str(os.getuid())}
    sudo_uid = os.environ.get("SUDO_UID")
    if sudo_uid:
        uids.add(sudo_uid)
    for uid in uids:
        gvfs_dir = Path(f"/run/user/{uid}/gvfs")
        if not gvfs_dir.is_dir():
            continue
        for entry in gvfs_dir.iterdir():
            nome = entry.name
            if not nome.startswith("smb-share:"):
                continue
            kv = dict(
                item.split("=", 1)
                for item in nome[len("smb-share:"):].split(",")
                if "=" in item
            )
            if (
                unquote(kv.get("server", "")).lower() == host_l
                and unquote(kv.get("share", "")).lower() == share_l
            ):
                return entry

    return None


def resolver_destino(destino_arg: str) -> Path:
    """Resolve caminhos locais ou SMB/UNC (smb://IP/Share/Pasta) para um Path utilizável."""
    smb = _extrair_smb(destino_arg)
    if not smb:
        return Path(destino_arg).expanduser()

    host, share, subpath = smb
    if os.name == "nt":
        base = Path(f"\\\\{host}\\{share}")
        return base / Path(subpath) if subpath else base

    montagem = _encontrar_montagem_smb(host, share)
    if not montagem and shutil.which("gio"):
        print(f"Compartilhamento smb://{host}/{share} não montado; tentando montar via gio...")
        subprocess.run(["gio", "mount", f"smb://{host}/{share}"], check=False)
        montagem = _encontrar_montagem_smb(host, share)

    if not montagem:
        raise SystemExit(
            f"ERRO: Compartilhamento 'smb://{host}/{share}' não encontrado montado no sistema.\n"
            f"Monte o compartilhamento antes de executar:\n"
            f"  gio mount \"smb://{host}/{share}\"\n"
            f"ou via CIFS:\n"
            f"  sudo mount -t cifs \"//{host}/{share}\" /mnt/softwares -o username=<usuario>,uid=$(id -u),gid=$(id -g)"
        )

    return montagem / Path(subpath) if subpath else montagem


def main():
    parser = argparse.ArgumentParser(description="Baixa instaladores Windows x64 para o diretório Samba.")
    parser.add_argument("--destino", default=DESTINO_PADRAO,
                        help="Diretório de destino (local ou SMB, ex.: smb://SERVIDOR/Softwares/Instaladores).")
    parser.add_argument("--somente-diretos", action="store_true",
                        help="Não analisa páginas HTML (usa apenas Winget e links diretos).")
    parser.add_argument("--forcar-atualizacao", action="store_true",
                        help="Ignora verificação por prefixo de versão antiga na pasta.")
    args = parser.parse_args()

    destino = resolver_destino(args.destino)
    print(f"Destino configurado: {args.destino}")
    if str(destino) != args.destino:
        print(f"Caminho montado resolvido: {destino}")
    destino.mkdir(parents=True, exist_ok=True)
    relatorio = destino / "relatorio_downloads_2027.txt"
    linhas = [
        "RELATÓRIO DE DOWNLOADS - SOFTWARES LABORATÓRIOS 2027",
        f"Destino: {destino}",
        f"Data/hora: {time.strftime('%Y-%m-%d %H:%M:%S')}",
        "=" * 78,
    ]

    total = {"baixados": 0, "existentes": 0, "manual": 0, "falhas": 0}

    for nome, winget_id, url_fallback, nome_preferido, filtro, nota in SOFTWARES:
        print(f"\n[{nome}]")

        # 1. Verifica se já existe na pasta antes de qualquer consulta de rede
        if not args.forcar_atualizacao:
            existente = ja_existe_similar(destino, nome, nome_preferido)
            if existente:
                msg = f"Já existe na pasta ({existente.name}, {existente.stat().st_size / 1048576:.2f} MB); preservado."
                print(f"  {msg}")
                linhas.append(f"{nome}: EXISTENTE - {msg}")
                total["existentes"] += 1
                continue

        resolved_url = ""
        sha256_esperado = ""
        origem = ""

        # 2. Tenta resolver via feed oficial Flutter JSON ou repositório microsoft/winget-pkgs
        if winget_id == "Google.Flutter" and url_fallback.endswith("releases_windows.json"):
            try:
                resolved_url, sha256_esperado, ver_fl = resolver_flutter_json(url_fallback)
                origem = f"Flutter JSON (v{ver_fl})"
                print(f"  Resolvido via {origem}")
            except Exception as exc:
                print(f"  Aviso Flutter JSON: {exc}")
        elif winget_id:
            try:
                resolved_url, sha256_esperado, ver_winget = resolver_winget(winget_id, filtro)
                origem = f"Winget ({winget_id} v{ver_winget})"
                print(f"  Resolvido via {origem}")
            except Exception as exc:
                print(f"  Aviso Winget ({winget_id}): {exc}")

        # 3. Fallback para URL direta ou análise HTML
        if not resolved_url and url_fallback:
            try:
                tipo, res, candidates = resolver_pagina(url_fallback, args.somente_diretos, filtro)
                if tipo in ("direct", "candidate"):
                    resolved_url = res
                    origem = f"Web ({url_fallback})"
                    if len(candidates) > 1:
                        linhas.append(f"  Alternativas encontradas para {nome}:")
                        for sc, cand, _ in candidates[1:4]:
                            linhas.append(f"    [{sc}] {cand}")
                else:
                    msg = f"MANUAL: página consultada sem link direto identificável ({url_fallback}). {nota}"
                    print(f"  {msg}")
                    linhas.append(f"{nome}: {msg}")
                    total["manual"] += 1
                    continue
            except (HTTPError, URLError, TimeoutError, OSError) as exc:
                msg = f"FALHA ao consultar {url_fallback}: {exc}. {nota}"
                print(f"  {msg}")
                linhas.append(f"{nome}: {msg}")
                total["falhas"] += 1
                continue

        if not resolved_url:
            if winget_id:
                msg = f"FALHA: não foi possível resolver {winget_id} e não há URL fallback. {nota}"
                print(f"  {msg}")
                linhas.append(f"{nome}: {msg}")
                total["falhas"] += 1
            else:
                msg = f"MANUAL/SEM LINK. {nota}"
                print(f"  {msg}")
                linhas.append(f"{nome}: {msg}")
                total["manual"] += 1
            continue

        # 4. Executa o download
        remote_name = nome_seguro(unquote(Path(urlparse(resolved_url).path).name))
        filename = nome_preferido or (remote_name if Path(remote_name).suffix.lower() in EXTENSOES else nome_seguro(nome) + ".download")
        target = destino / filename

        ok, status, _ = baixar(resolved_url, target, sha256_esperado, nome)
        print(f"  {status}")
        linhas.append(f"{nome}: {'OK' if ok else 'FALHA'} - {status} | {origem} | {resolved_url}")
        if nota:
            linhas.append(f"  Observação: {nota}")

        if ok:
            if "Já existe" in status:
                total["existentes"] += 1
            else:
                total["baixados"] += 1
        else:
            total["falhas"] += 1

    linhas += [
        "",
        "=" * 78,
        "RESUMO",
        f"Baixados agora: {total['baixados']}",
        f"Já existentes/preservados: {total['existentes']}",
        f"Precisam de ação manual: {total['manual']}",
        f"Falhas: {total['falhas']}",
        "",
        "IMPORTANTE: revise versões, arquitetura, licenças e assinaturas digitais antes de instalar.",
    ]
    relatorio.write_text("\n".join(linhas), encoding="utf-8")
    print("\n" + "=" * 60)
    print(f"Concluído. Relatório: {relatorio}")
    print(total)


if __name__ == "__main__":
    main()
