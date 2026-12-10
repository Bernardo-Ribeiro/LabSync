#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""Gerador do agente Windows (serviço SYSTEM para imagens): boot check-in + jitter + listener HMAC /wake."""

from __future__ import annotations

import base64
import hashlib
import ipaddress
import json
import re
from typing import Any
from urllib.parse import urlparse

from .fleet_security import (
    DEFAULT_AGENT_PORT,
    validate_agent_port,
    validate_fleet_secret,
    validate_lan_ipv4,
    validate_server_url,
)

_UNICODE_SINGLE_QUOTES = ("\u2018", "\u2019", "\u201a", "\u201b")
AGENT_SCRIPT_HMAC_CONTEXT = "server->agent:GET:/api/fleet/agent/script"


def calcular_hash_agente(ps1_text: str) -> str:
    """Retorna o SHA-256 hex (minúsculo) dos bytes UTF-8 do script LabSyncAgent.ps1."""
    return hashlib.sha256(ps1_text.encode("utf-8")).hexdigest()


def _ps_sq(texto: str) -> str:
    """Escapa aspas simples ASCII e Unicode reconhecidas pelo lexer do PowerShell e remove caracteres de controle."""
    clean = (texto or "").replace("\x00", "").replace("\r", " ").replace("\n", " ")
    for uq in _UNICODE_SINGLE_QUOTES:
        clean = clean.replace(uq, "'")
    return clean.replace("'", "''")


def gerar_agente_servico_ps1(
    server_url: str,
    catalogo: list[dict[str, Any]],
    agent_port: int = DEFAULT_AGENT_PORT,
    heartbeat_seconds: int = 600,
) -> str:
    """
    Gera o script PowerShell residente (C:\\ProgramData\\LabSync\\LabSyncAgent.ps1) para rodar como SYSTEM.
    - No boot: aguarda jitter aleatório (15-90s), identifica SMBIOS UUID, calcula hash SHA256 do inventário
      e envia check-in assinado com HMAC-SHA256 com separação de domínio (só envia a lista completa se o servidor pedir).
    - Em repouso: zero polling agressivo; abre HttpListener em /wake/ aceitando somente POST assinado
      com HMAC-SHA256 (contexto server->agent:POST:/wake/) + janela anti-replay (±60s) + nonce inédito +
      validação de action/machine_id + limite de corpo 64 KB.
    - Ao acordar: baixa /bancada e verifica assinatura HMAC-SHA256 (contexto server->agent:GET:/bancada)
      antes de executar em arquivo temporário dentro da pasta protegida C:\\ProgramData\\LabSync.
    """
    ok_url, base_url = validate_server_url(server_url)
    if not ok_url:
        raise ValueError(base_url)
    ok_port, port_v = validate_agent_port(agent_port or DEFAULT_AGENT_PORT)
    if not ok_port:
        raise ValueError(str(port_v))
    hb_sec = max(300, min(7200, int(heartbeat_seconds or 600)))
    port = int(port_v)

    # Serializa catálogo como Base64-JSON puro (imune a injeção de aspas ASCII/Unicode no PowerShell)
    checks_payload: list[dict[str, str]] = []
    for sw in catalogo:
        sw_id = str(sw.get("id") or "").strip()
        nome_raw = str(sw.get("nome") or "").strip()
        custom_reg = str(sw.get("check_registry") or "").strip()
        fallback_reg = re.escape(nome_raw) if len(nome_raw) >= 4 else ""
        chk_path = str(sw.get("check_path") or "").strip()
        if not chk_path and sw.get("fase_ps1") == "portatil":
            port_cfg = sw.get("portable") or {}
            if port_cfg.get("destino"):
                chk_path = str(port_cfg["destino"]).strip()
        checks_payload.append(
            {
                "id": sw_id,
                "nome": nome_raw,
                "reg": custom_reg or fallback_reg,
                "path": chk_path,
            }
        )

    checks_b64 = base64.b64encode(
        json.dumps(checks_payload, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
    ).decode("ascii")

    linhas = [
        "# LabSync Fleet Agent — Serviço Windows Residente (Modo Híbrido: Boot Check-in + Wake HMAC)",
        f"$ServerUrl = '{_ps_sq(base_url)}'",
        f"$AgentPort = {port}",
        f"$HeartbeatSeconds = {hb_sec}",
        '$InstallDir = "C:\\ProgramData\\LabSync"',
        '$AgentScriptPath = Join-Path $InstallDir "LabSyncAgent.ps1"',
        '$SecretPath = "C:\\ProgramData\\LabSync\\fleet.secret"',
        '$LogPath = "C:\\ProgramData\\LabSync\\agent.log"',
        '$ErrorActionPreference = "Continue"',
        '$script:ExitForUpdate = $false',
        '$script:UpdateAttempted = $false',
        '$AgentHash = ""',
        "try {",
        "    if (Test-Path -LiteralPath $AgentScriptPath) {",
        "        $shaSelf = [System.Security.Cryptography.SHA256]::Create()",
        "        $selfBytes = [System.IO.File]::ReadAllBytes($AgentScriptPath)",
        '        $AgentHash = ([System.BitConverter]::ToString($shaSelf.ComputeHash($selfBytes)) -replace "-", "").ToLowerInvariant()',
        "        $shaSelf.Dispose()",
        "    }",
        "} catch {}",
        'try { [Net.ServicePointManager]::SecurityProtocol = [Net.ServicePointManager]::SecurityProtocol -bor [Net.SecurityProtocolType]::Tls12 } catch {}',
        "",
        "function Write-AgentLog {",
        "    param([string]$Msg)",
        '    $ts = Get-Date -Format "yyyy-MM-dd HH:mm:ss"',
        '    try { Add-Content -LiteralPath $LogPath -Value "[$ts] $Msg" -Encoding UTF8 } catch {}',
        "}",
        "",
        "if (-not (Test-Path -LiteralPath $SecretPath)) {",
        '    Write-AgentLog "ERRO: Segredo HMAC nao encontrado em $SecretPath."',
        "    exit 1",
        "}",
        "$FleetSecret = (Get-Content -LiteralPath $SecretPath -Raw -Encoding UTF8).Trim()",
        "$SeenNonces = @{}",
        "",
        "function Get-HmacHex {",
        "    param([string]$Secret, [string]$Context, [string]$Ts, [string]$Nonce, [byte[]]$BodyBytes)",
        "    $hmac = New-Object System.Security.Cryptography.HMACSHA256",
        "    $hmac.Key = [System.Text.Encoding]::UTF8.GetBytes($Secret)",
        '    $prefixStr = if ($Context) { "$Context.$Ts.$Nonce." } else { "$Ts.$Nonce." }',
        "    $prefix = [System.Text.Encoding]::UTF8.GetBytes($prefixStr)",
        "    $buf = New-Object byte[] ($prefix.Length + $BodyBytes.Length)",
        "    [System.Buffer]::BlockCopy($prefix, 0, $buf, 0, $prefix.Length)",
        "    [System.Buffer]::BlockCopy($BodyBytes, 0, $buf, $prefix.Length, $BodyBytes.Length)",
        "    $hash = $hmac.ComputeHash($buf)",
        "    $hmac.Dispose()",
        '    return ([System.BitConverter]::ToString($hash) -replace "-", "").ToLowerInvariant()',
        "}",
        "",
        "function Test-ConstantTimeEqual {",
        "    param([string]$A, [string]$B)",
        "    if ($null -eq $A -or $null -eq $B -or $A.Length -ne $B.Length) { return $false }",
        "    $diff = 0",
        "    for ($i = 0; $i -lt $A.Length; $i++) { $diff = $diff -bor ([int][char]$A[$i] -bxor [int][char]$B[$i]) }",
        "    return ($diff -eq 0)",
        "}",
        "",
        "function Test-SignedHeaders {",
        "    param([string]$Context, [string]$TsHdr, [string]$NonceHdr, [string]$SigHdr, [byte[]]$BodyBytes)",
        "    $nowEpoch = [int64]([DateTimeOffset]::UtcNow.ToUnixTimeSeconds())",
        "    if ($script:SeenNonces.Count -gt 200) {",
        "        $expiredKeys = @($script:SeenNonces.Keys | Where-Object { ($nowEpoch - [int64]$script:SeenNonces[$_]) -gt 180 })",
        "        foreach ($ek in $expiredKeys) { $script:SeenNonces.Remove($ek) }",
        "    }",
        "    if (-not ($TsHdr -and $NonceHdr -and $SigHdr)) { return $false }",
        "    if ($NonceHdr -notmatch '^[A-Fa-f0-9_-]{8,128}$') { return $false }",
        "    $tsNum = 0L",
        "    if (-not ([int64]::TryParse($TsHdr, [ref]$tsNum) -and [Math]::Abs($nowEpoch - $tsNum) -le 60)) { return $false }",
        "    if ($script:SeenNonces.ContainsKey($NonceHdr)) { return $false }",
        "    $expected = Get-HmacHex -Secret $FleetSecret -Context $Context -Ts $TsHdr -Nonce $NonceHdr -BodyBytes $BodyBytes",
        "    if (-not (Test-ConstantTimeEqual -A $expected -B $SigHdr.ToLowerInvariant())) { return $false }",
        "    $script:SeenNonces[$NonceHdr] = $nowEpoch",
        "    return $true",
        "}",
        "",
        "function Invoke-SignedPost {",
        "    param([string]$Path, [hashtable]$Payload, [int]$Timeout = 20)",
        "    $json = $Payload | ConvertTo-Json -Depth 6 -Compress",
        "    $bodyBytes = [System.Text.Encoding]::UTF8.GetBytes($json)",
        "    $ts = [int64]([DateTimeOffset]::UtcNow.ToUnixTimeSeconds())",
        '    $nonce = [Guid]::NewGuid().ToString("N")',
        '    $ctx = "agent->server:POST:$Path"',
        '    $sig = Get-HmacHex -Secret $FleetSecret -Context $ctx -Ts "$ts" -Nonce $nonce -BodyBytes $bodyBytes',
        "    $headers = @{",
        '        "X-LabSync-Timestamp" = "$ts"',
        '        "X-LabSync-Nonce"     = $nonce',
        '        "X-LabSync-Signature" = $sig',
        "    }",
        '    return Invoke-RestMethod -Method Post -Uri "$ServerUrl$Path" -Headers $headers -ContentType "application/json; charset=utf-8" -Body $bodyBytes -TimeoutSec $Timeout',
        "}",
        "",
        f"$CatalogoChecksB64 = '{checks_b64}'",
        "$parsedCatalog = ([System.Text.Encoding]::UTF8.GetString([System.Convert]::FromBase64String($CatalogoChecksB64)) | ConvertFrom-Json)",
        "$CatalogoChecks = @()",
        "foreach ($el in $parsedCatalog) {",
        "    if ($el -is [System.Array]) { foreach ($sub in $el) { $CatalogoChecks += $sub } } else { $CatalogoChecks += $el }",
        "}",
        "",
        "function Get-HardwareInfo {",
        "    $csp = Get-CimInstance Win32_ComputerSystemProduct -ErrorAction SilentlyContinue",
        "    $cs  = Get-CimInstance Win32_ComputerSystem -ErrorAction SilentlyContinue",
        "    $os  = Get-CimInstance Win32_OperatingSystem -ErrorAction SilentlyContinue",
        '    $nic = Get-CimInstance Win32_NetworkAdapterConfiguration -Filter "IPEnabled=True" -ErrorAction SilentlyContinue | Select-Object -First 1',
        '    $ip  = ""',
        '    if ($nic -and $nic.IPAddress) { $ip = ($nic.IPAddress | Where-Object { $_ -match "^\\d+\\.\\d+\\.\\d+\\.\\d+$" } | Select-Object -First 1) }',
        '    $mac = if ($nic -and $nic.MACAddress) { $nic.MACAddress.ToString().Trim() } else { "" }',
        '    $uuid = if ($csp -and $csp.UUID) { $csp.UUID.ToString().Trim() } else { "$env:COMPUTERNAME-$mac" }',
        "    return @{",
        "        smbios_uuid    = $uuid",
        "        hostname       = $env:COMPUTERNAME",
        "        ip_address     = $ip",
        "        mac_address    = $mac",
        "        agent_port     = $AgentPort",
        '        manufacturer   = if ($cs -and $cs.Manufacturer) { $cs.Manufacturer.ToString().Trim() } else { "" }',
        '        hardware_model = if ($cs -and $cs.Model) { $cs.Model.ToString().Trim() } else { "" }',
        '        os_caption     = if ($os -and $os.Caption) { $os.Caption.ToString().Trim() } else { "Windows" }',
        "    }",
        "}",
        "",
        "function Get-InventorySnapshot {",
        "    $chaves = @(",
        '        "HKLM:\\Software\\Microsoft\\Windows\\CurrentVersion\\Uninstall",',
        '        "HKLM:\\Software\\WOW6432Node\\Microsoft\\Windows\\CurrentVersion\\Uninstall",',
        '        "Registry::HKEY_USERS\\*\\Software\\Microsoft\\Windows\\CurrentVersion\\Uninstall",',
        '        "Registry::HKEY_USERS\\*\\Software\\WOW6432Node\\Microsoft\\Windows\\CurrentVersion\\Uninstall"',
        "    )",
        "    $nomes = @()",
        "    foreach ($c in $chaves) {",
        "        try {",
        "            Get-ChildItem -Path $c -ErrorAction SilentlyContinue | ForEach-Object {",
        '                $dn = $_.GetValue("DisplayName"); if ($dn) { $nomes += $dn.ToString() }',
        "            }",
        "        } catch {}",
        "    }",
        "    try {",
        '        Get-ChildItem -Path "HKLM:\\Software\\Classes\\Installer\\Products" -ErrorAction SilentlyContinue | ForEach-Object {',
        '            $pn = $_.GetValue("ProductName"); if ($pn) { $nomes += $pn.ToString() }',
        "        }",
        "    } catch {}",
        "    try {",
        "        $appx = Get-AppxPackage -AllUsers -ErrorAction SilentlyContinue",
        "        if ($appx) { $nomes += ($appx | ForEach-Object { $_.Name.ToString() }) }",
        "    } catch {}",
        "    try {",
        "        $printers = Get-Printer -ErrorAction SilentlyContinue",
        "        if ($printers) { $nomes += ($printers | ForEach-Object { $_.Name.ToString() }) }",
        "    } catch {}",
        "    $nomes = @($nomes | Select-Object -Unique)",
        "    $items = @()",
        "    foreach ($sw in $CatalogoChecks) {",
        "        if (-not $sw -or -not $sw.id) { continue }",
        "        $found = $null",
        "        if ($sw.path) {",
        '            foreach ($p in ($sw.path -split ";")) {',
        "                if (-not $p) { continue }",
        "                $f = Get-Item -Path $p -ErrorAction SilentlyContinue | Select-Object -First 1",
        "                if ($f) { $found = $f.FullName; break }",
        "            }",
        "        }",
        "        if (-not $found -and $sw.reg) {",
        '            try { $m = $nomes | Where-Object { $_ -match $sw.reg } | Select-Object -First 1; if ($m) { $found = $m } } catch {}',
        "        }",
        "        if ($found) {",
        '            $items += @{ software_id = [string]$sw.id; status = "instalado"; detail = [string]$found }',
        "        }",
        "    }",
        '    $canon = ($items | Sort-Object { $_.software_id } | ForEach-Object { "$($_.software_id):$($_.status)" }) -join "|"',
        "    $sha = [System.Security.Cryptography.SHA256]::Create()",
        "    $hbytes = $sha.ComputeHash([System.Text.Encoding]::UTF8.GetBytes($canon))",
        "    $sha.Dispose()",
        '    $invHash = ([System.BitConverter]::ToString($hbytes) -replace "-", "").ToLowerInvariant()',
        "    return @{ hash = $invHash; items = @($items) }",
        "}",
        "",
        "# 1. Jitter no boot para evitar pico simultaneo de 200 maquinas apos queda de energia",
        "$jitter = Get-Random -Minimum 15 -Maximum 90",
        'Write-AgentLog "Iniciando agente LabSync. Aguardando jitter de $jitter s antes do check-in..."',
        "Start-Sleep -Seconds $jitter",
        "",
        "$MachineId = ''",
        "$Hw = $null",
        "$Inv = $null",
        "",
        "function Send-BootCheckin {",
        "    param([switch]$ForceFull)",
        "    $script:Hw = Get-HardwareInfo",
        "    $script:Inv = Get-InventorySnapshot",
        "    $payload = $script:Hw.Clone()",
        '    $payload["inventory_hash"] = $script:Inv.hash',
        '    if ($AgentHash) { $payload["agent_hash"] = $AgentHash }',
        "    if ($ForceFull) {",
        '        $payload["installed"] = @($script:Inv.items)',
        "    }",
        "    try {",
        '        $resp = Invoke-SignedPost -Path "/api/fleet/agent/checkin" -Payload $payload',
        '        if ($resp.machine_id) { $script:MachineId = $resp.machine_id }',
        "        if ($ForceFull) {",
        '            Write-AgentLog "Varredura sob demanda enviada ($($script:Inv.items.Count) softwares instalados)."',
        "        } elseif ($resp.needs_full_inventory) {",
        '            $payload["installed"] = @($script:Inv.items)',
        '            Invoke-SignedPost -Path "/api/fleet/agent/checkin" -Payload $payload | Out-Null',
        '            Write-AgentLog "Check-in completo enviado ($($script:Inv.items.Count) softwares)."',
        "        } else {",
        '            Write-AgentLog "Check-in leve aceito (inventario inalterado)."',
        "        }",
        "        return $resp",
        "    } catch {",
        '        Write-AgentLog "Falha no check-in: $_"',
        "        return $null",
        "    }",
        "}",
        "",
        "function Start-LiveWorkbenchBurst {",
        '    Write-AgentLog "Acordado pelo servidor! Baixando e verificando assinatura HMAC de /bancada..."',
        '    $tmpScript = Join-Path $InstallDir "live_burst.ps1"',
        "    try {",
        '        $httpReq = [System.Net.HttpWebRequest]::Create("$ServerUrl/bancada")',
        '        $httpReq.Method = "GET"',
        "        $httpReq.Timeout = 20000",
        "        $httpResp = $httpReq.GetResponse()",
        "        try {",
        '            $tsHdr = [string]($httpResp.Headers["X-LabSync-Timestamp"])',
        '            $nonceHdr = [string]($httpResp.Headers["X-LabSync-Nonce"])',
        '            $sigHdr = [string]($httpResp.Headers["X-LabSync-Signature"])',
        "            $respStream = $httpResp.GetResponseStream()",
        "            $msResp = New-Object System.IO.MemoryStream",
        "            $respStream.CopyTo($msResp)",
        "            $scriptBytes = $msResp.ToArray()",
        "            $msResp.Dispose()",
        "            $respStream.Dispose()",
        "        } finally {",
        "            $httpResp.Close()",
        "        }",
        '        if (-not (Test-SignedHeaders -Context "server->agent:GET:/bancada" -TsHdr $tsHdr -NonceHdr $nonceHdr -SigHdr $sigHdr -BodyBytes $scriptBytes)) {',
        '            Write-AgentLog "ALERTA DE SEGURANCA: assinatura HMAC de /bancada invalida ou ausente. Execucao bloqueada."',
        "            return",
        "        }",
        "        [System.IO.File]::WriteAllBytes($tmpScript, $scriptBytes)",
        '        & powershell.exe -NoProfile -ExecutionPolicy Bypass -File $tmpScript',
        "    } catch {",
        '        Write-AgentLog "Erro no modo ao vivo: $_"',
        "    } finally {",
        "        if (Test-Path -LiteralPath $tmpScript) { Remove-Item -LiteralPath $tmpScript -Force -ErrorAction SilentlyContinue }",
        "    }",
        "    Send-BootCheckin | Out-Null",
        "}",
        "",
        "function Invoke-AgentSelfUpdate {",
        "    param([switch]$Force)",
        "    if (-not $Force -and $script:UpdateAttempted) { return $false }",
        "    $script:UpdateAttempted = $true",
        '    Write-AgentLog "Baixando atualizacao do agente em /api/fleet/agent/script..."',
        '    $tmpNew = Join-Path $InstallDir "LabSyncAgent.ps1.new"',
        "    try {",
        '        $httpReq = [System.Net.HttpWebRequest]::Create("$ServerUrl/api/fleet/agent/script?port=$AgentPort")',
        '        $httpReq.Method = "GET"',
        "        $httpReq.Timeout = 20000",
        "        $httpResp = $httpReq.GetResponse()",
        "        try {",
        '            $tsHdr = [string]($httpResp.Headers["X-LabSync-Timestamp"])',
        '            $nonceHdr = [string]($httpResp.Headers["X-LabSync-Nonce"])',
        '            $sigHdr = [string]($httpResp.Headers["X-LabSync-Signature"])',
        "            $respStream = $httpResp.GetResponseStream()",
        "            $msResp = New-Object System.IO.MemoryStream",
        "            $respStream.CopyTo($msResp)",
        "            $scriptBytes = $msResp.ToArray()",
        "            $msResp.Dispose()",
        "            $respStream.Dispose()",
        "        } finally {",
        "            $httpResp.Close()",
        "        }",
        '        if (-not (Test-SignedHeaders -Context "server->agent:GET:/api/fleet/agent/script" -TsHdr $tsHdr -NonceHdr $nonceHdr -SigHdr $sigHdr -BodyBytes $scriptBytes)) {',
        '            Write-AgentLog "ALERTA DE SEGURANCA: assinatura HMAC de /api/fleet/agent/script invalida. Atualizacao abortada."',
        "            return $false",
        "        }",
        "        $scriptText = [System.Text.Encoding]::UTF8.GetString($scriptBytes)",
        '        if ($scriptBytes.Length -lt 500 -or -not $scriptText.StartsWith("# LabSync Fleet Agent")) {',
        '            Write-AgentLog "Script recebido invalido ou incompleto. Atualizacao abortada."',
        "            return $false",
        "        }",
        "        $shaNew = [System.Security.Cryptography.SHA256]::Create()",
        '        $newHash = ([System.BitConverter]::ToString($shaNew.ComputeHash($scriptBytes)) -replace "-", "").ToLowerInvariant()',
        "        $shaNew.Dispose()",
        "        if ($AgentHash -and ($newHash -eq $AgentHash)) {",
        '            Write-AgentLog "Agente ja esta na versao mais recente ($newHash)."',
        "            return $false",
        "        }",
        "        [System.IO.File]::WriteAllBytes($tmpNew, $scriptBytes)",
        "        Move-Item -LiteralPath $tmpNew -Destination $AgentScriptPath -Force",
        '        Write-AgentLog "Agente atualizado para $newHash. Reiniciando tarefa LabSyncAgent..."',
        "        $script:ExitForUpdate = $true",
        "        if ($Listener -and $Listener.IsListening) { try { $Listener.Stop() } catch {} }",
        '        Start-Process -FilePath "powershell.exe" -WindowStyle Hidden -ArgumentList @("-NoProfile", "-ExecutionPolicy", "Bypass", "-Command", "Start-Sleep -Seconds 2; Start-ScheduledTask -TaskName \'LabSyncAgent\'")',
        "        return $true",
        "    } catch {",
        '        Write-AgentLog "Erro ao atualizar agente: $_"',
        "        if (Test-Path -LiteralPath $tmpNew) { Remove-Item -LiteralPath $tmpNew -Force -ErrorAction SilentlyContinue }",
        "        return $false",
        "    }",
        "}",
        "",
        "$Listener = $null",
        "$bootResp = Send-BootCheckin",
        "if ($bootResp -and $bootResp.update_agent) { if (Invoke-AgentSelfUpdate) { exit 0 } }",
        "if ($bootResp -and $bootResp.pending_deployment) { Start-LiveWorkbenchBurst }",
        "",
        "# 2. Listener dormente de baixo consumo em /wake/ (POST + HMAC com contexto + anti-replay + checagem de payload)",
        "$Listener = New-Object System.Net.HttpListener",
        '$Listener.Prefixes.Add("http://+:$AgentPort/wake/")',
        "$Listener.Start()",
        'Write-AgentLog "Escutando /wake/ na porta $AgentPort (modo dormente)."',
        "",
        "$LastHb = [DateTime]::UtcNow",
        "$HbJitterMax = [Math]::Max(15, [int]($HeartbeatSeconds * 0.15))",
        "$NextHbSeconds = $HeartbeatSeconds + (Get-Random -Minimum (-$HbJitterMax) -Maximum ($HbJitterMax + 1))",
        "try {",
        "    while ($Listener.IsListening) {",
        "        $ctxTask = $Listener.GetContextAsync()",
        "        while (-not $ctxTask.Wait(2000)) {",
        "            if (([DateTime]::UtcNow - $LastHb).TotalSeconds -ge $NextHbSeconds) {",
        "                $LastHb = [DateTime]::UtcNow",
        "                $NextHbSeconds = $HeartbeatSeconds + (Get-Random -Minimum (-$HbJitterMax) -Maximum ($HbJitterMax + 1))",
        "                $script:Hw = Get-HardwareInfo",
        "                try {",
        '                    $hb = Invoke-SignedPost -Path "/api/fleet/agent/heartbeat" -Payload @{ machine_id = $MachineId; smbios_uuid = $Hw.smbios_uuid; ip_address = $Hw.ip_address; status = "sleeping"; agent_hash = $AgentHash }',
        "                    if ($hb.update_agent) { if (Invoke-AgentSelfUpdate) { break } }",
        "                    elseif ($hb.needs_checkin) { Send-BootCheckin | Out-Null }",
        "                    elseif ($hb.wake_now) { Start-LiveWorkbenchBurst }",
        "                } catch {}",
        "            }",
        "        }",
        "        $ctx = $ctxTask.Result",
        "        $req = $ctx.Request",
        "        $res = $ctx.Response",
        '        if ($req.HttpMethod -ne "POST") {',
        "            $res.StatusCode = 405",
        "            $res.Close()",
        "            continue",
        "        }",
        "        $maxBodyBytes = 65536",
        "        $ms = New-Object System.IO.MemoryStream",
        "        $chunk = New-Object byte[] 4096",
        "        $tooLarge = $false",
        "        while (($read = $req.InputStream.Read($chunk, 0, $chunk.Length)) -gt 0) {",
        "            if (($ms.Length + $read) -gt $maxBodyBytes) { $tooLarge = $true; break }",
        "            $ms.Write($chunk, 0, $read)",
        "        }",
        "        if ($tooLarge) {",
        "            $ms.Dispose()",
        "            $res.StatusCode = 413",
        "            $res.Close()",
        "            continue",
        "        }",
        "        $bodyBytes = $ms.ToArray()",
        "        $ms.Dispose()",
        '        $tsHdr = [string]($req.Headers["X-LabSync-Timestamp"])',
        '        $nonceHdr = [string]($req.Headers["X-LabSync-Nonce"])',
        '        $sigHdr = [string]($req.Headers["X-LabSync-Signature"])',
        '        $authorized = Test-SignedHeaders -Context "server->agent:POST:/wake/" -TsHdr $tsHdr -NonceHdr $nonceHdr -SigHdr $sigHdr -BodyBytes $bodyBytes',
        "        if (-not $authorized) {",
        "            $res.StatusCode = 401",
        '            $out = [System.Text.Encoding]::UTF8.GetBytes(\'{"ok":false,"error":"unauthorized"}\')',
        "            $res.OutputStream.Write($out, 0, $out.Length)",
        "            $res.Close()",
        "            continue",
        "        }",
        "        $wakeValid = $false",
        "        $wakeAction = ''",
        "        try {",
        "            $wakeObj = [System.Text.Encoding]::UTF8.GetString($bodyBytes) | ConvertFrom-Json",
        '            if ($wakeObj -and ($wakeObj.action -in @("wake", "rescan", "update_agent"))) {',
        "                if (-not $MachineId -or -not $wakeObj.machine_id -or ($wakeObj.machine_id -eq $MachineId)) {",
        "                    $wakeValid = $true",
        "                    $wakeAction = [string]$wakeObj.action",
        "                }",
        "            }",
        "        } catch {}",
        "        if (-not $wakeValid) {",
        "            $res.StatusCode = 400",
        '            $out = [System.Text.Encoding]::UTF8.GetBytes(\'{"ok":false,"error":"invalid_wake_payload"}\')',
        "            $res.OutputStream.Write($out, 0, $out.Length)",
        "            $res.Close()",
        "            continue",
        "        }",
        "        $res.StatusCode = 200",
        '        $respStatus = if ($wakeAction -eq "rescan") { "rescanning" } elseif ($wakeAction -eq "update_agent") { "updating" } else { "waking" }',
        '        $out = [System.Text.Encoding]::UTF8.GetBytes("{`"ok`":true,`"status`":`"$respStatus`"}")',
        "        $res.OutputStream.Write($out, 0, $out.Length)",
        "        $res.Close()",
        '        if ($wakeAction -eq "rescan") {',
        "            Send-BootCheckin -ForceFull | Out-Null",
        '        } elseif ($wakeAction -eq "update_agent") {',
        "            if (Invoke-AgentSelfUpdate -Force) { break }",
        "        } else {",
        "            Start-LiveWorkbenchBurst",
        "        }",
        "    }",
        "} finally {",
        "    if (-not $script:ExitForUpdate) {",
        "        try {",
        '            Invoke-SignedPost -Path "/api/fleet/agent/heartbeat" -Payload @{ machine_id = $MachineId; smbios_uuid = $Hw.smbios_uuid; ip_address = $Hw.ip_address; status = "offline" } | Out-Null',
        "        } catch {}",
        "    }",
        "    if ($Listener -and $Listener.IsListening) { try { $Listener.Stop() } catch {} }",
        "}",
    ]
    return "\r\n".join(linhas) + "\r\n"


def gerar_instalador_servico_bat(
    server_url: str,
    fleet_secret: str,
    agent_port: int = DEFAULT_AGENT_PORT,
    firewall_ip: str = "",
) -> str:
    """
    Gera o instalador .bat para rodar 1 vez na imagem Windows (ou em máquinas já existentes):
    - Trava as ACLs NTFS de C:\\ProgramData\\LabSync com SIDs universais (SYSTEM e Administradores) ANTES de gravar segredos.
    - Grava o segredo HMAC via variável de ambiente temporária (sem vazar na linha de comando do PowerShell).
    - Abre a porta TCP do agente no Firewall do Windows SOMENTE para o IP do servidor LabSync
      (usando `firewall_ip`, o próprio IPv4 da URL ou resolução DNS em tempo de instalação quando a URL usa domínio).
    - Registra tarefa residente NT AUTHORITY\\SYSTEM iniciada automaticamente no boot.
    """
    ok_url, base_url = validate_server_url(server_url)
    if not ok_url:
        raise ValueError(base_url)
    ok_sec, clean_secret = validate_fleet_secret(fleet_secret)
    if not ok_sec:
        raise ValueError(clean_secret)
    ok_port, port_v = validate_agent_port(agent_port or DEFAULT_AGENT_PORT)
    if not ok_port:
        raise ValueError(str(port_v))

    parsed = urlparse(base_url)
    server_host = parsed.hostname or "127.0.0.1"
    port = int(port_v)

    explicit_ip = (firewall_ip or "").strip()
    resolved_literal_ip = ""
    if explicit_ip:
        ok_fw, fw_res = validate_lan_ipv4(explicit_ip)
        if not ok_fw:
            raise ValueError(fw_res)
        resolved_literal_ip = fw_res
    else:
        try:
            ipaddress.IPv4Address(server_host)
            resolved_literal_ip = server_host
        except ValueError:
            resolved_literal_ip = ""

    if resolved_literal_ip:
        fw_label = resolved_literal_ip
        fw_cmd = (
            f'powershell -NoProfile -ExecutionPolicy Bypass -Command "'
            f"Remove-NetFirewallRule -DisplayName 'LabSync Agent Wake' -ErrorAction SilentlyContinue; "
            f"New-NetFirewallRule -DisplayName 'LabSync Agent Wake' -Direction Inbound -Action Allow "
            f"-Protocol TCP -LocalPort {port} -RemoteAddress '{resolved_literal_ip}' | Out-Null\""
        )
    else:
        fw_label = f"IP resolvido de {server_host}"
        fw_cmd = (
            f'powershell -NoProfile -ExecutionPolicy Bypass -Command "'
            f"$ips = @([System.Net.Dns]::GetHostAddresses('{server_host}') | "
            f"Where-Object {{ $_.AddressFamily -eq [System.Net.Sockets.AddressFamily]::InterNetwork }} | "
            f"ForEach-Object {{ $_.IPAddressToString }} | Select-Object -Unique); "
            f"if (-not $ips) {{ Write-Error 'Nao foi possivel resolver o IPv4 de {server_host} para o Firewall.'; exit 1 }}; "
            f"Remove-NetFirewallRule -DisplayName 'LabSync Agent Wake' -ErrorAction SilentlyContinue; "
            f"New-NetFirewallRule -DisplayName 'LabSync Agent Wake' -Direction Inbound -Action Allow "
            f"-Protocol TCP -LocalPort {port} -RemoteAddress $ips | Out-Null\""
        )

    linhas = [
        "@echo off",
        "setlocal",
        "title Instalador do Servico LabSync (Imagem Windows)",
        "net session >nul 2>&1",
        "if %errorlevel% neq 0 (",
        "    echo Solicitando permissao de Administrador...",
        '    powershell -NoProfile -ExecutionPolicy Bypass -Command "Start-Process -FilePath \'%~f0\' -Verb RunAs"',
        "    exit /b",
        ")",
        "",
        'set "INSTALL_DIR=C:\\ProgramData\\LabSync"',
        'if not exist "%INSTALL_DIR%" mkdir "%INSTALL_DIR%"',
        "",
        "echo [1/4] Restringindo permissoes NTFS da pasta (SIDs universais: SYSTEM e Administradores)...",
        'icacls "%INSTALL_DIR%" /inheritance:r /grant:r "*S-1-5-18:(OI)(CI)(F)" "*S-1-5-32-544:(OI)(CI)(F)" >nul',
        "",
        "echo [2/4] Instalando agente LabSyncAgent.ps1 e segredo HMAC...",
        'if not exist "%~dp0LabSyncAgent.ps1" (',
        "    echo ERRO: coloque o arquivo LabSyncAgent.ps1 na mesma pasta deste .bat antes de executar.",
        "    pause",
        "    exit /b 1",
        ")",
        'copy /y "%~dp0LabSyncAgent.ps1" "%INSTALL_DIR%\\LabSyncAgent.ps1" >nul',
        f'set "LABSYNC_SECRET={clean_secret}"',
        'powershell -NoProfile -ExecutionPolicy Bypass -Command "[System.IO.File]::WriteAllText(\'%INSTALL_DIR%\\fleet.secret\', $env:LABSYNC_SECRET, (New-Object System.Text.UTF8Encoding($false)))"',
        'set "LABSYNC_SECRET="',
        'icacls "%INSTALL_DIR%\\LabSyncAgent.ps1" /inheritance:r /grant:r "*S-1-5-18:(F)" "*S-1-5-32-544:(F)" >nul',
        'icacls "%INSTALL_DIR%\\fleet.secret" /inheritance:r /grant:r "*S-1-5-18:(F)" "*S-1-5-32-544:(F)" >nul',
        "",
        f"echo [3/4] Configurando Firewall do Windows (TCP {port} restrita a {fw_label})...",
        fw_cmd,
        "if %errorlevel% neq 0 (",
        "    echo ERRO ao configurar regra de Firewall do Windows. Verifique a resolucao DNS ou informe server_ip no config.local.json.",
        "    pause",
        "    exit /b 1",
        ")",
        "",
        "echo [4/4] Registrando e reiniciando servico de inicializacao (NT AUTHORITY\\SYSTEM)...",
        'powershell -NoProfile -ExecutionPolicy Bypass -Command "'
        "Stop-ScheduledTask -TaskName 'LabSyncAgent' -ErrorAction SilentlyContinue; "
        "Get-CimInstance Win32_Process -ErrorAction SilentlyContinue | "
        "Where-Object { $_.ProcessId -ne $PID -and $_.Name -eq 'powershell.exe' -and $_.CommandLine -like '*-File*LabSyncAgent.ps1*' } | "
        "ForEach-Object { Stop-Process -Id $_.ProcessId -Force -ErrorAction SilentlyContinue }; "
        "$ErrorActionPreference = 'Stop'; "
        "$action = New-ScheduledTaskAction -Execute 'powershell.exe' -Argument '-NoProfile -WindowStyle Hidden -ExecutionPolicy Bypass -File C:\\ProgramData\\LabSync\\LabSyncAgent.ps1'; "
        "$trigger = New-ScheduledTaskTrigger -AtStartup; "
        "$principal = New-ScheduledTaskPrincipal -UserId 'NT AUTHORITY\\SYSTEM' -LogonType ServiceAccount -RunLevel Highest; "
        "$settings = New-ScheduledTaskSettingsSet -AllowStartIfOnBatteries -DontStopIfGoingOnBatteries -MultipleInstances IgnoreNew -RestartCount 999 -RestartInterval (New-TimeSpan -Minutes 1) -ExecutionTimeLimit ([TimeSpan]::Zero); "
        "Register-ScheduledTask -TaskName 'LabSyncAgent' -Action $action -Trigger $trigger -Principal $principal -Settings $settings -Force | Out-Null; "
        'Start-ScheduledTask -TaskName \'LabSyncAgent\'"',
        "if %errorlevel% neq 0 (",
        "    echo ERRO ao registrar/iniciar a tarefa LabSyncAgent.",
        "    pause",
        "    exit /b 1",
        ")",
        "",
        "echo.",
        "echo Servico LabSyncAgent instalado e iniciado com sucesso!",
        "echo Pronto para capturar a imagem ou operar na rede.",
        "pause",
    ]
    return "\r\n".join(linhas) + "\r\n"


def gerar_desinstalador_servico_bat() -> str:
    """Remove a tarefa SYSTEM, a regra de firewall e a pasta C:\\ProgramData\\LabSync."""
    linhas = [
        "@echo off",
        "setlocal",
        "net session >nul 2>&1",
        "if %errorlevel% neq 0 (",
        '    powershell -NoProfile -ExecutionPolicy Bypass -Command "Start-Process -FilePath \'%~f0\' -Verb RunAs"',
        "    exit /b",
        ")",
        'powershell -NoProfile -ExecutionPolicy Bypass -Command "Stop-ScheduledTask -TaskName \'LabSyncAgent\' -ErrorAction SilentlyContinue; Unregister-ScheduledTask -TaskName \'LabSyncAgent\' -Confirm:$false -ErrorAction SilentlyContinue; Remove-NetFirewallRule -DisplayName \'LabSync Agent Wake\' -ErrorAction SilentlyContinue"',
        'rmdir /s /q "C:\\ProgramData\\LabSync" 2>nul',
        "echo Servico LabSyncAgent removido.",
        "pause",
    ]
    return "\r\n".join(linhas) + "\r\n"
