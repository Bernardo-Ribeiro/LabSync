#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
Descoberta automática de repositórios, Winget IDs e links diretos de download
para novos softwares, evitando configuração manual (hardcode).
Usa apenas a biblioteca padrão do Python 3.
"""

from __future__ import annotations

import difflib
import json
import re
from pathlib import Path
from urllib.parse import quote, unquote, urlparse

import baixar_softwares_2027_v2 as engine


def _norm(texto: str) -> str:
    return re.sub(r"[^a-z0-9]+", " ", (texto or "").lower()).strip()


def _inferir_padrao_arquivo(filename: str, nome_fallback: str) -> str:
    """Transforma um nome de arquivo com versão em padrão glob estável (ex.: obs-31.0.2-x64.exe -> *obs-*-x64.exe)."""
    if not filename:
        base = re.sub(r"[^a-zA-Z0-9]+", "", nome_fallback.split()[0]) if nome_fallback else "setup"
        return f"*{base}*.exe"
    p = Path(filename)
    ext = p.suffix.lower() if p.suffix.lower() in engine.EXTENSOES else ".exe"
    stem = p.stem
    # Substitui números de versão (ex: 31.0.2, v2.47.0, 2025.3) por wildcard *
    stem_glob = re.sub(r"v?\d+(?:[._-]\d+)+[a-z0-9]*", "*", stem, flags=re.IGNORECASE)
    stem_glob = re.sub(r"\*+", "*", stem_glob).strip("-_ .")
    if not stem_glob or stem_glob == "*":
        base = re.sub(r"[^a-zA-Z0-9]+", "", nome_fallback.split()[0]) if nome_fallback else "setup"
        return f"*{base}*{ext}"
    return f"*{stem_glob}*{ext}".replace("**", "*")


def _limpar_display_name_regex(display_name: str) -> str:
    """Remove sufixos de versão do DisplayName do Winget para gerar um padrão de Registro durável."""
    if not display_name:
        return ""
    limpo = re.sub(r"\s+v?\d+(?:\.\d+)+.*$", "", display_name.strip(), flags=re.IGNORECASE).strip(" -()")
    if len(limpo) < 3:
        limpo = display_name.strip()
    return re.escape(limpo)


def _inferir_fase_e_args(
    filename: str,
    installer_type: str = "",
    silent_switch: str = "",
    scope: str = "",
    nested_type: str = "",
) -> tuple[str, str]:
    ext = Path(filename).suffix.lower() if filename else ".exe"
    itype = (installer_type or "").lower()
    ntype = (nested_type or "").lower()

    if itype == "portable" or (itype == "zip" and ntype == "portable"):
        return "portatil", ""
    if silent_switch:
        return "silencioso", silent_switch
    if itype in ("msi", "wix") or ext == ".msi":
        return "silencioso", "/qn /norestart"
    if itype == "inno":
        return "silencioso", "/VERYSILENT /SUPPRESSMSGBOXES /NORESTART /SP-"
    if itype == "burn":
        return "silencioso", "/quiet /norestart"
    if itype == "installshield":
        return "silencioso", '/s /v"/qn /norestart"'
    if itype == "nullsoft":
        return "silencioso", "/allusers /S" if scope == "machine" else "AUTO"
    if itype in ("msix", "appx") or ext in (".msix", ".appx", ".msixbundle"):
        return "silencioso", "AUTO"
    if ext in (".zip", ".7z", ".rar", ".jar") and ntype not in ("exe", "msi", "inno", "nullsoft"):
        return "portatil", ""
    # Padrão seguro: "AUTO" deixa o script PowerShell detectar a engine do .exe em tempo de execução
    return "silencioso", "AUTO"


def _score_nome(query: str, candidato_nome: str, pkg_id: str = "") -> float:
    qn = _norm(query)
    cn = _norm(candidato_nome)
    pn = _norm(pkg_id.replace(".", " "))
    if not qn or not cn:
        return 0.0
    if qn == cn:
        return 1.0
    if qn in cn or cn in qn:
        return 0.92
    r1 = difflib.SequenceMatcher(None, qn, cn).ratio()
    r2 = difflib.SequenceMatcher(None, qn, pn).ratio() if pn else 0.0
    return round(max(r1, r2), 3)


def buscar_winget(nome: str, limite: int = 5) -> list[dict]:
    """Consulta api.winget.run para localizar Winget IDs oficiais."""
    url = f"https://api.winget.run/v2/packages?query={quote(nome)}&take={max(limite, 6)}"
    try:
        with engine.requisicao(url, extra_headers={"Accept": "application/json"}) as resp:
            data = json.loads(resp.read().decode("utf-8", errors="replace"))
    except Exception:
        return []

    pacotes = data.get("Packages") or []
    ranqueados = []
    for pkg in pacotes:
        pkg_id = (pkg.get("Id") or "").strip()
        latest = pkg.get("Latest") or {}
        pkg_nome = (latest.get("Name") or pkg_id).strip()
        if not pkg_id:
            continue
        score = _score_nome(nome, pkg_nome, pkg_id)
        ranqueados.append((score, pkg_id, pkg_nome, latest))

    ranqueados.sort(key=lambda x: -x[0])
    resultados = []
    for idx, (score, pkg_id, pkg_nome, latest) in enumerate(ranqueados[:limite]):
        download_url = ""
        versao = ""
        filename = ""
        itype = ""
        ntype = ""
        scope = ""
        silent_switch = ""
        display_name = ""
        # Resolve URL e metadados reais do YAML para os 2 melhores candidatos
        if idx < 2:
            try:
                info = engine.resolver_winget_detalhado(pkg_id)
                download_url = info["url"]
                versao = info["version"]
                itype = info.get("installer_type", "")
                ntype = info.get("nested_type", "")
                scope = info.get("scope", "")
                silent_switch = info.get("silent_switch", "")
                display_name = info.get("display_name", "")
                filename = engine.nome_seguro(unquote(Path(urlparse(download_url).path).name))
            except Exception:
                pass

        padrao = _inferir_padrao_arquivo(filename, pkg_nome)
        fase, args = _inferir_fase_e_args(
            filename,
            installer_type=itype,
            silent_switch=silent_switch,
            scope=scope,
            nested_type=ntype,
        )
        check_registry = _limpar_display_name_regex(display_name)
        resultados.append({
            "origem": "Winget",
            "nome": pkg_nome,
            "publisher": (latest.get("Publisher") or "").strip(),
            "descricao": (latest.get("Description") or "").strip()[:180],
            "winget_id": pkg_id,
            "url_fallback": (latest.get("Homepage") or "").strip(),
            "download_url": download_url,
            "versao": versao,
            "filename": filename,
            "installer_type": itype,
            "padrao_arquivo": padrao,
            "fase_ps1": fase,
            "args_ps1": args,
            "check_registry": check_registry,
            "score": score,
        })
    return resultados


def buscar_github_releases(nome: str, limite: int = 3) -> list[dict]:
    """Busca repositórios no GitHub com releases Windows (.exe/.msi/.zip)."""
    url = f"https://api.github.com/search/repositories?q={quote(nome)}&per_page={limite}"
    try:
        with engine.requisicao(url, extra_headers={"Accept": "application/vnd.github+json"}) as resp:
            data = json.loads(resp.read().decode("utf-8", errors="replace"))
    except Exception:
        return []

    resultados = []
    for repo in (data.get("items") or [])[:limite]:
        full_name = repo.get("full_name") or ""
        if not full_name:
            continue
        score = _score_nome(nome, repo.get("name") or full_name, full_name)
        if score < 0.45:
            continue
        releases_url = f"https://github.com/{full_name}/releases/latest"
        try:
            tipo, res_url, _ = engine.resolver_pagina(releases_url, somente_diretos=False)
        except Exception:
            continue
        if tipo not in ("direct", "candidate") or not res_url:
            continue
        filename = engine.nome_seguro(unquote(Path(urlparse(res_url).path).name))
        if Path(filename).suffix.lower() not in engine.EXTENSOES:
            continue
        padrao = _inferir_padrao_arquivo(filename, nome)
        fase, args = _inferir_fase_e_args(filename)
        resultados.append({
            "origem": "GitHub Releases",
            "nome": repo.get("name") or full_name,
            "publisher": (repo.get("owner") or {}).get("login", ""),
            "descricao": (repo.get("description") or "").strip()[:180],
            "winget_id": "",
            "url_fallback": releases_url,
            "download_url": res_url,
            "versao": "",
            "filename": filename,
            "padrao_arquivo": padrao,
            "fase_ps1": fase,
            "args_ps1": args,
            "score": round(min(0.95, score), 3),
        })
    return resultados


def testar_url_direta(nome: str, url_hint: str) -> dict | None:
    if not url_hint or not url_hint.startswith(("http://", "https://")):
        return None
    try:
        tipo, res_url, _ = engine.resolver_pagina(url_hint, somente_diretos=False)
    except Exception:
        return None
    if tipo not in ("direct", "candidate") or not res_url:
        return None
    filename = engine.nome_seguro(unquote(Path(urlparse(res_url).path).name))
    padrao = _inferir_padrao_arquivo(filename, nome)
    fase, args = _inferir_fase_e_args(filename)
    return {
        "origem": "Link direto / Página",
        "nome": nome,
        "publisher": urlparse(url_hint).netloc,
        "descricao": f"Instalador detectado a partir de {url_hint}",
        "winget_id": "",
        "url_fallback": url_hint,
        "download_url": res_url,
        "versao": "",
        "filename": filename,
        "padrao_arquivo": padrao,
        "fase_ps1": fase,
        "args_ps1": args,
        "score": 0.9,
    }


def descobrir_fontes(nome: str, url_hint: str = "") -> dict:
    """
    Descobre automaticamente Winget ID, GitHub Releases ou link direto de instalador
    para um software informado apenas pelo nome (e URL opcional).
    """
    nome = (nome or "").strip()
    url_hint = (url_hint or "").strip()
    if not nome:
        return {"ok": False, "error": "Informe o nome do software.", "candidatos": [], "melhor": None}

    candidatos: list[dict] = []

    # 1. Winget (fonte primária oficial)
    winget_hits = buscar_winget(nome, limite=5)
    candidatos.extend(winget_hits)

    # 2. Link fornecido pelo usuário / planilha
    if url_hint:
        direct_hit = testar_url_direta(nome, url_hint)
        if direct_hit:
            candidatos.append(direct_hit)

    # 3. GitHub Releases (se não houve match perfeito no Winget com download resolvido)
    tem_winget_forte = any(c["origem"] == "Winget" and c["score"] >= 0.9 and c.get("download_url") for c in candidatos)
    if not tem_winget_forte:
        candidatos.extend(buscar_github_releases(nome, limite=3))

    # Ordena priorizando score alto e candidatos com download_url já confirmado
    candidatos.sort(key=lambda c: (-(1 if c.get("download_url") else 0), -c.get("score", 0.0)))
    melhor = candidatos[0] if candidatos else None

    return {
        "ok": True,
        "query": nome,
        "melhor": melhor,
        "candidatos": candidatos[:6],
    }
