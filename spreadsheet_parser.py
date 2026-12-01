#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
Leitor e detector de softwares a partir de planilhas (.ods, .xlsx, .csv)
usando apenas a biblioteca padrão do Python 3.
"""

from __future__ import annotations

import csv
import difflib
import io
import re
import unicodedata
import xml.etree.ElementTree as ET
import zipfile
from pathlib import Path


def normalizar_texto(texto: str) -> str:
    """Remove acentos, parênteses explicativos, símbolos e normaliza espaços."""
    if not texto:
        return ""
    s = unicodedata.normalize("NFKD", texto)
    s = "".join(ch for ch in s if not unicodedata.combining(ch))
    s = s.replace("®", " ").replace("™", " ")
    s = s.lower().strip()
    return re.sub(r"\s+", " ", s)


def limpar_nome_software(texto: str) -> str:
    """Remove notas entre parênteses e sufixos comuns de versão para facilitar o match."""
    s = normalizar_texto(texto)
    s_sem_par = re.sub(r"\([^)]*\)", " ", s)
    s_sem_par = re.sub(r"\b(adicionado ao path|instalado.*|x64|win64|lts|linguagem c|community|web edition|design software)\b", " ", s_sem_par)
    s_sem_par = re.sub(r"\bv?\d+(?:\.\d+){0,3}[a-z0-9]*\b", " ", s_sem_par)
    s_sem_par = re.sub(r"[^a-z0-9+#.]+", " ", s_sem_par)
    return re.sub(r"\s+", " ", s_sem_par).strip()


def token_compacto(texto: str) -> str:
    return re.sub(r"[^a-z0-9+#]", "", normalizar_texto(texto))


def _ler_ods(conteudo: bytes) -> list[tuple[str, list[list[str]]]]:
    ns = {
        "table": "urn:oasis:names:tc:opendocument:xmlns:table:1.0",
        "text": "urn:oasis:names:tc:opendocument:xmlns:text:1.0",
    }
    t_attr = f"{{{ns['table']}}}"
    with zipfile.ZipFile(io.BytesIO(conteudo)) as z:
        root = ET.fromstring(z.read("content.xml"))

    abas: list[tuple[str, list[list[str]]]] = []
    for table in root.findall(".//table:table", ns):
        nome_aba = table.attrib.get(f"{t_attr}name", "Planilha")
        linhas: list[list[str]] = []
        for row in table.findall("table:table-row", ns):
            row_rep = int(row.attrib.get(f"{t_attr}number-rows-repeated", "1"))
            cells: list[str] = []
            for cell in row.findall("table:table-cell", ns):
                rep = int(cell.attrib.get(f"{t_attr}number-columns-repeated", "1"))
                txt = " ".join("".join(p.itertext()) for p in cell.findall("text:p", ns)).strip()
                if rep > 30 and not txt:
                    continue
                for _ in range(min(rep, 40)):
                    cells.append(txt)
                    if len(cells) >= 40:
                        break
                if len(cells) >= 40:
                    break
            while cells and cells[-1] == "":
                cells.pop()
            if not any(cells):
                if row_rep > 10:
                    continue
                continue
            for _ in range(min(row_rep, 5)):
                linhas.append(cells)
        abas.append((nome_aba, linhas))
    return abas


def _col_idx_xlsx(ref: str) -> int:
    letras = "".join(c for c in ref if c.isalpha()).upper()
    idx = 0
    for ch in letras:
        idx = idx * 26 + (ord(ch) - ord("A") + 1)
    return max(0, idx - 1)


def _ler_xlsx(conteudo: bytes) -> list[tuple[str, list[list[str]]]]:
    with zipfile.ZipFile(io.BytesIO(conteudo)) as z:
        shared: list[str] = []
        if "xl/sharedStrings.xml" in z.namelist():
            sroot = ET.fromstring(z.read("xl/sharedStrings.xml"))
            for si in sroot:
                shared.append("".join(si.itertext()).strip())

        sheet_names: dict[str, str] = {}
        if "xl/workbook.xml" in z.namelist() and "xl/_rels/workbook.xml.rels" in z.namelist():
            wb = ET.fromstring(z.read("xl/workbook.xml"))
            rels = ET.fromstring(z.read("xl/_rels/workbook.xml.rels"))
            rid_to_target = {
                r.attrib.get("Id", ""): r.attrib.get("Target", "").lstrip("/")
                for r in rels
            }
            for s in wb.iter():
                if s.tag.endswith("}sheet"):
                    name = s.attrib.get("name", "Planilha")
                    rid = next((v for k, v in s.attrib.items() if k.endswith("}id") or k == "r:id"), "")
                    target = rid_to_target.get(rid, "")
                    if target and not target.startswith("xl/"):
                        target = "xl/" + target
                    if target:
                        sheet_names[target] = name

        worksheet_files = sorted(
            n for n in z.namelist() if n.startswith("xl/worksheets/sheet") and n.endswith(".xml")
        )
        abas: list[tuple[str, list[list[str]]]] = []
        for ws_path in worksheet_files:
            ws_root = ET.fromstring(z.read(ws_path))
            linhas: list[list[str]] = []
            for row in ws_root.iter():
                if not row.tag.endswith("}row"):
                    continue
                row_dict: dict[int, str] = {}
                max_col = -1
                for c in row:
                    if not c.tag.endswith("}c"):
                        continue
                    ref = c.attrib.get("r", "")
                    col_idx = _col_idx_xlsx(ref) if ref else (max_col + 1)
                    ctype = c.attrib.get("t", "")
                    val = ""
                    if ctype == "s":
                        v_el = next((x for x in c if x.tag.endswith("}v")), None)
                        if v_el is not None and v_el.text and v_el.text.isdigit():
                            si_idx = int(v_el.text)
                            if 0 <= si_idx < len(shared):
                                val = shared[si_idx]
                    elif ctype == "inlineStr":
                        val = "".join(c.itertext()).strip()
                    else:
                        v_el = next((x for x in c if x.tag.endswith("}v")), None)
                        if v_el is not None and v_el.text:
                            val = v_el.text.strip()
                    if val:
                        row_dict[col_idx] = val
                        if col_idx > max_col:
                            max_col = col_idx
                if row_dict:
                    linhas.append([row_dict.get(i, "") for i in range(max_col + 1)])
            abas.append((sheet_names.get(ws_path, Path(ws_path).stem), linhas))
    return abas


def _ler_csv(conteudo: bytes) -> list[tuple[str, list[list[str]]]]:
    texto = ""
    for enc in ("utf-8-sig", "utf-8", "latin-1"):
        try:
            texto = conteudo.decode(enc)
            break
        except UnicodeDecodeError:
            continue
    try:
        dialect = csv.Sniffer().sniff(texto[:4096], delimiters=",;\t|")
    except csv.Error:
        dialect = csv.excel
    linhas = [[c.strip() for c in row] for row in csv.reader(io.StringIO(texto), dialect) if any(c.strip() for c in row)]
    return [("CSV", linhas)]


def ler_planilha(nome_arquivo: str, conteudo: bytes) -> list[tuple[str, list[list[str]]]]:
    ext = Path(nome_arquivo).suffix.lower()
    if ext == ".ods":
        return _ler_ods(conteudo)
    if ext == ".xlsx":
        return _ler_xlsx(conteudo)
    if ext in (".csv", ".tsv", ".txt"):
        return _ler_csv(conteudo)
    raise ValueError(f"Formato '{ext}' não suportado. Use .ods, .xlsx ou .csv.")


def _encontrar_cabecalho(linhas: list[list[str]]) -> tuple[int, int, int, int, int, list[tuple[int, str]]]:
    """
    Identifica linha de cabeçalho e índices de colunas relevantes:
    (idx_header, col_software, col_link, col_solicitante, col_status, [(idx, nome_lab/maquina)])
    """
    for idx, row in enumerate(linhas[:15]):
        norm_cells = [normalizar_texto(c) for c in row]
        col_sw = -1
        col_link = -1
        col_sol = -1
        col_status = -1
        labs: list[tuple[int, str]] = []

        for ci, c in enumerate(norm_cells):
            if not c:
                continue
            if col_sw == -1 and any(k in c for k in ("software", "programa", "aplicativo", "ferramenta")):
                col_sw = ci
            elif col_link == -1 and ("link" in c or "url" in c or "site" in c):
                col_link = ci
            elif col_sol == -1 and any(k in c for k in ("solicitante", "professor", "responsavel")):
                col_sol = ci
            elif col_status == -1 and "status" in c:
                col_status = ci
            elif any(k in c for k in ("e-mail", "email", "observa", "versao", "item", "#")):
                continue
            elif col_sw != -1 and ci > col_sw:
                # Colunas após Software/Link/Solicitante/Status costumam ser modelos de máquinas ou laboratórios
                raw_label = row[ci].strip()
                if raw_label and not raw_label.isdigit():
                    labs.append((ci, raw_label))

        if col_sw != -1:
            return idx, col_sw, col_link, col_sol, col_status, labs

    # Fallback se não houver cabeçalho explícito
    return -1, 0, -1, -1, -1, []


def _match_catalogo(texto_software: str, catalogo: list[dict]) -> tuple[dict | None, float, str]:
    """Retorna (item_catalogo, score_0_a_1, tipo_match)."""
    raw_norm = normalizar_texto(texto_software)
    clean_norm = limpar_nome_software(texto_software)
    raw_tok = token_compacto(texto_software)
    clean_tok = token_compacto(clean_norm)

    if not raw_norm:
        return None, 0.0, "vazio"

    melhor_item = None
    melhor_score = 0.0
    melhor_tipo = "nenhum"

    for item in catalogo:
        termos = [item["nome"]] + item.get("aliases", [])
        for termo in termos:
            t_norm = normalizar_texto(termo)
            t_clean = limpar_nome_software(termo)
            t_tok = token_compacto(termo)

            if raw_norm == t_norm or (clean_norm and clean_norm == t_clean) or (clean_tok and clean_tok == t_tok):
                return item, 1.0, "exato"

            # Match por prefixo forte ou palavra inteira (ex: "Apache Netbeans 23" -> "Apache NetBeans 23")
            if t_tok and len(t_tok) >= 4 and (clean_tok.startswith(t_tok) or t_tok.startswith(clean_tok)):
                score = 0.94
                if score > melhor_score:
                    melhor_item, melhor_score, melhor_tipo = item, score, "alias"

            # Match por substring de palavra inteira
            if t_clean and len(t_clean) >= 4 and re.search(rf"(?:^|\b){re.escape(t_clean)}(?:\b|$)", clean_norm):
                score = 0.91
                if score > melhor_score:
                    melhor_item, melhor_score, melhor_tipo = item, score, "alias"

            ratio = max(
                difflib.SequenceMatcher(None, clean_norm, t_clean).ratio() if clean_norm and t_clean else 0.0,
                difflib.SequenceMatcher(None, clean_tok, t_tok).ratio() if clean_tok and t_tok else 0.0,
            )
            if ratio > melhor_score:
                melhor_item, melhor_score, melhor_tipo = item, ratio, "aproximado"

    if melhor_score >= 0.72:
        return melhor_item, round(melhor_score, 3), melhor_tipo
    return None, round(melhor_score, 3), "nao_encontrado"


def analisar_planilha(nome_arquivo: str, conteudo: bytes, catalogo: list[dict]) -> dict:
    """Analisa uma planilha e retorna detecção de softwares, colunas/máquinas e itens não catalogados."""
    abas = ler_planilha(nome_arquivo, conteudo)
    if not abas:
        raise ValueError("A planilha não possui abas legíveis.")

    # Escolhe a aba com mais linhas preenchidas
    nome_aba, linhas = max(abas, key=lambda x: len(x[1]))
    idx_hdr, col_sw, col_link, col_sol, col_status, labs = _encontrar_cabecalho(linhas)

    inicio = idx_hdr + 1 if idx_hdr >= 0 else 0
    itens_detectados: dict[str, dict] = {}
    duvidas: list[dict] = []
    nao_catalogados: list[dict] = []
    registros_brutos: list[dict] = []

    for row_idx, row in enumerate(linhas[inicio:], start=inicio + 1):
        if col_sw >= len(row):
            continue
        nome_raw = row[col_sw].strip()
        if not nome_raw or nome_raw.isdigit():
            continue

        link_planilha = row[col_link].strip() if (0 <= col_link < len(row)) else ""
        solicitante = row[col_sol].strip() if (0 <= col_sol < len(row)) else ""
        status_planilha = row[col_status].strip() if (0 <= col_status < len(row)) else ""

        maquinas_marcadas = []
        for ci, lab_nome in labs:
            if ci < len(row) and row[ci].strip():
                maquinas_marcadas.append(lab_nome)

        match, score, tipo = _match_catalogo(nome_raw, catalogo)
        reg = {
            "linha": row_idx,
            "nome_planilha": nome_raw,
            "link_planilha": link_planilha,
            "solicitante": solicitante,
            "status_planilha": status_planilha,
            "maquinas": maquinas_marcadas,
            "match_id": match["id"] if match else None,
            "match_nome": match["nome"] if match else None,
            "score": score,
            "tipo_match": tipo,
        }
        registros_brutos.append(reg)

        if match and score >= 0.85:
            entry = itens_detectados.setdefault(
                match["id"],
                {
                    "id": match["id"],
                    "nome": match["nome"],
                    "score": score,
                    "tipo_match": tipo,
                    "ocorrencias": [],
                    "maquinas": set(),
                    "links_planilha": [],
                },
            )
            entry["ocorrencias"].append({"linha": row_idx, "texto": nome_raw, "solicitante": solicitante})
            entry["maquinas"].update(maquinas_marcadas)
            if link_planilha and link_planilha.startswith("http") and link_planilha not in entry["links_planilha"]:
                entry["links_planilha"].append(link_planilha)
        elif match and score >= 0.72:
            duvidas.append(reg)
        else:
            nao_catalogados.append(reg)

    detectados_lista = []
    for v in itens_detectados.values():
        v["maquinas"] = sorted(v["maquinas"])
        detectados_lista.append(v)

    return {
        "arquivo": nome_arquivo,
        "aba": nome_aba,
        "total_linhas_lidas": len(registros_brutos),
        "colunas_maquinas": [lab for _, lab in labs],
        "detectados": detectados_lista,
        "duvidas": duvidas,
        "nao_catalogados": nao_catalogados,
    }
