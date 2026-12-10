#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""Gestão do catálogo de softwares, modelos de computadores e importação de relatórios."""

from __future__ import annotations

import json
import logging
import re
import time
from typing import Any

from .config import APP_CONFIG, CATALOGO_EXAMPLE_PATH, CATALOGO_PATH, MAQUINAS_PATH, escrever_json_atomico

logger = logging.getLogger("labsync.inventory")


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
    """Carrega o catálogo local (data/catalogo_softwares.json) com fallback para o template de exemplo."""
    origem = CATALOGO_PATH if CATALOGO_PATH.exists() else CATALOGO_EXAMPLE_PATH
    if not origem.exists():
        return []
    data = json.loads(origem.read_text(encoding="utf-8"))
    if not isinstance(data, list):
        return []
    return sorted(data, key=lambda x: (x.get("ordem", 999), x.get("nome", "").lower()))


def salvar_catalogo(catalogo: list[dict]) -> None:
    escrever_json_atomico(CATALOGO_PATH, catalogo)


def salvar_maquinas(dados: dict) -> None:
    escrever_json_atomico(MAQUINAS_PATH, dados)


def carregar_maquinas(catalogo: list[dict] | None = None) -> dict:
    if MAQUINAS_PATH.exists():
        try:
            data = json.loads(MAQUINAS_PATH.read_text(encoding="utf-8"))
            if isinstance(data, dict) and "maquinas" in data and "instalacoes" in data:
                return data
        except (OSError, json.JSONDecodeError) as exc:
            logger.warning("Falha ao ler %s: %s", MAQUINAS_PATH.name, exc)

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
