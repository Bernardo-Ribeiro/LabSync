#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""Gerador de scripts Windows (.ps1 e launcher .bat de 1 clique) do LabSync."""

from __future__ import annotations

import re
from typing import Any
from urllib.parse import unquote, urlparse

from . import smb_client
from .config import APP_CONFIG


def _ps_single_quote(texto: str) -> str:
    return (texto or "").replace("'", "''")


def _padrao_registro_software(item: dict) -> str:
    custom = (item.get("check_registry") or "").strip()
    if custom:
        return custom
    nome = (item.get("nome") or "").strip()
    if len(nome) >= 4:
        return re.escape(nome)
    return ""


def _caminho_deteccao_software(item: dict, portatil: bool = False) -> str:
    return (item.get("check_path") or "").strip()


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
        '    [string]$ModeloMaquina = "",',
        '    [string]$JobId = "",',
        '    [string]$TokenBancada = ""',
        ")",
        "",
        '$ErrorActionPreference = "Continue"',
        'try { [Net.ServicePointManager]::SecurityProtocol = [Net.ServicePointManager]::SecurityProtocol -bor [Net.SecurityProtocolType]::Tls12 } catch {}',
        '$env:SEE_MASK_NOZONECHECKS = "1"',
        '$InicioExecucao = Get-Date',
        '$script:StatusFinal = "Interrompido pelo usuário (Ctrl+C) ou encerramento forçado"',
        '$script:ItemAtual = "Inicialização"',
        '$script:ModoBancada = [bool]($ServidorUrl -and $JobId -and $TokenBancada)',
        '$script:BancadaCancelada = $false',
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
        "function Send-ProgressoBancada {",
        '    param([string]$SoftwareId, [string]$Nome, [string]$Estado, [string]$Motivo = "", [int]$ExitCode = 0, [string]$LogLine = "")',
        "    if (-not $script:ModoBancada) { return }",
        "    try {",
        '        $uri = ($ServidorUrl.TrimEnd("/")) + "/api/workbench/job-progress/${JobId}?token=${TokenBancada}"',
        "        $bodyObj = @{",
        "            software_id = $SoftwareId",
        "            nome        = $Nome",
        "            estado      = $Estado",
        "            motivo      = $Motivo",
        "            exit_code   = $ExitCode",
        "            log         = $LogLine",
        "        }",
        "        $json = $bodyObj | ConvertTo-Json -Depth 4",
        '        $resp = Invoke-RestMethod -Method Post -Uri $uri -ContentType "application/json; charset=utf-8" -Body ([System.Text.Encoding]::UTF8.GetBytes($json)) -TimeoutSec 12',
        "        if ($resp -and $resp.cancel) {",
        "            $script:BancadaCancelada = $true",
        "        }",
        "    } catch {}",
        "}",
        "",
        "function Download-InstaladorBancada {",
        '    param([string]$SoftwareId, [string]$Nome, [string]$NomeSugerido = "")',
        "    if (-not $script:ModoBancada) { return $null }",
        '    $uri = ($ServidorUrl.TrimEnd("/")) + "/api/workbench/installer/$JobId/${SoftwareId}?token=$TokenBancada"',
        '    Send-ProgressoBancada -SoftwareId $SoftwareId -Nome $Nome -Estado "baixando" -Motivo "Baixando instalador do LabSync..." -LogLine "[$Nome] Baixando instalador do LabSync..."',
        '    Write-Log "[$Nome] Baixando instalador do LabSync..." "Cyan"',
        "    $req = [System.Net.HttpWebRequest]::Create($uri)",
        "    $req.Timeout = 600000",
        "    $req.ReadWriteTimeout = 600000",
        "    $resp = $null",
        "    try {",
        "        $resp = $req.GetResponse()",
        "    } catch [System.Net.WebException] {",
        "        $httpResp = $_.Exception.Response",
        "        if ($httpResp -and [int]$httpResp.StatusCode -eq 404) {",
        "            return $null",
        "        }",
        "        throw",
        "    }",
        "    try {",
        '        $fname = $NomeSugerido',
        '        $cd = $resp.Headers["Content-Disposition"]',
        '        if ($cd -and $cd -match \'filename="([^"]+)"\') { $fname = $Matches[1] }',
        '        if (-not $fname) { $fname = "$SoftwareId.exe" }',
        '        $fname = [System.IO.Path]::GetFileName($fname)',
        "        $local = Join-Path $StagingDir $fname",
        "        $total = $resp.ContentLength",
        "        $totalMB = if ($total -gt 0) { [math]::Round($total / 1MB, 1) } else { 0 }",
        '        $frames = @(".  ", ".. ", "...", "   ")',
        "        $i = 0",
        "        $inStream = $resp.GetResponseStream()",
        "        $outStream = [System.IO.File]::Create($local)",
        "        try {",
        "            $buf = New-Object byte[] (512 * 1024)",
        "            [long]$lido = 0",
        "            while (($n = $inStream.Read($buf, 0, $buf.Length)) -gt 0) {",
        "                $outStream.Write($buf, 0, $n)",
        "                $lido += $n",
        "                $mb = [math]::Round($lido / 1MB, 1)",
        '                if ($total -gt 0) {',
        '                    $pct = [math]::Min(100, [int](($lido * 100) / $total))',
        '                    Write-Host ("`r  [$Nome] Baixando" + $frames[$i % 4] + " $mb / $totalMB MB ($pct%)   ") -NoNewline -ForegroundColor Cyan',
        "                } else {",
        '                    Write-Host ("`r  [$Nome] Baixando" + $frames[$i % 4] + " $mb MB   ") -NoNewline -ForegroundColor Cyan',
        "                }",
        "                $i++",
        "            }",
        "        } finally {",
        "            $outStream.Dispose()",
        "            $inStream.Dispose()",
        '            Write-Host ("`r" + (" " * 100) + "`r") -NoNewline',
        "        }",
        "        Unblock-File -LiteralPath $local -ErrorAction SilentlyContinue",
        "        return (Get-Item -LiteralPath $local)",
        "    } finally {",
        "        if ($resp) { $resp.Close() }",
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
        "    if (-not $PastaInstaladores -or -not (Test-Path -LiteralPath $PastaInstaladores)) { return $null }",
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
        "    if ($script:BancadaCancelada) { return }",
        "    $jaInstalado = Test-SoftwareInstalado -PadraoRegistro $PadraoRegistro -CaminhoCheck $CaminhoCheck",
        "    if ($jaInstalado) {",
        '        Write-Log "[$Nome] Já instalado ($jaInstalado) - pulando." "DarkGray"',
        '        Add-Relatorio -SoftwareId $SoftwareId -Nome $Nome -Status "instalado" -Motivo "Já instalado"',
        '        Send-ProgressoBancada -SoftwareId $SoftwareId -Nome $Nome -Estado "instalado" -Motivo "Já instalado" -LogLine "[$Nome] Já instalado - pulando."',
        "        return",
        "    }",
        "",
        "    $arquivo = Find-Instalador -ArquivoExato $ArquivoExato -PadraoArquivo $PadraoArquivo",
        "    $baixadoBancada = $false",
        "    if (-not $arquivo -and $script:ModoBancada) {",
        "        try {",
        "            $arquivo = Download-InstaladorBancada -SoftwareId $SoftwareId -Nome $Nome -NomeSugerido $ArquivoExato",
        "            if ($arquivo) { $baixadoBancada = $true }",
        "        } catch {",
        '            Write-Log "[$Nome] Erro ao baixar instalador do LabSync: $_" "Red"',
        '            Add-Relatorio -SoftwareId $SoftwareId -Nome $Nome -Status "erro" -Motivo "Erro ao baixar do LabSync: $($_.Exception.Message)" -ExitCode 1',
        '            Send-ProgressoBancada -SoftwareId $SoftwareId -Nome $Nome -Estado "erro" -Motivo "Erro ao baixar do LabSync: $($_.Exception.Message)" -ExitCode 1 -LogLine "[$Nome] Erro ao baixar: $($_.Exception.Message)"',
        "            return",
        "        }",
        "    }",
        "    if (-not $arquivo) {",
        '        $ref = if ($ArquivoExato) { "$ArquivoExato / $PadraoArquivo" } else { $PadraoArquivo }',
        '        Write-Log "[$Nome] Não encontrado ($ref) - pulando." "Yellow"',
        '        Add-Relatorio -SoftwareId $SoftwareId -Nome $Nome -Status "nao_instalado" -Motivo "Instalador não encontrado na pasta ($ref)" -ExitCode -1',
        '        Send-ProgressoBancada -SoftwareId $SoftwareId -Nome $Nome -Estado "nao_instalado" -Motivo "Instalador não encontrado ($ref)" -ExitCode -1 -LogLine "[$Nome] Não encontrado ($ref) - pulando."',
        "        return",
        "    }",
        "",
        '    $script:ItemAtual = $Nome',
        '    $execPath = ""',
        '    $zipExtractDir = ""',
        '    $cmdLog = ""',
        "    try {",
        "        if ($baixadoBancada) {",
        "            $execPath = $arquivo.FullName",
        "        } else {",
        '            Send-ProgressoBancada -SoftwareId $SoftwareId -Nome $Nome -Estado "baixando" -Motivo "Copiando da rede ($($arquivo.Name))..." -LogLine "[$Nome] Copiando da rede..."',
        "            $execPath = Copy-ParaLocal -Origem $arquivo -Nome $Nome",
        "        }",
        '        $alvoExec = $execPath',
        '        $alvoNome = $arquivo.Name',
        '        if ($arquivo.Extension.ToLower() -in ".zip", ".rar", ".7z") {',
        '            $zipExtractDir = Join-Path $StagingDir ("ext_" + ($SoftwareId -replace "[^a-zA-Z0-9]", ""))',
        '            Write-Log "[$Nome] Extraindo pacote ($($arquivo.Name))..." "Green"',
        '            Send-ProgressoBancada -SoftwareId $SoftwareId -Nome $Nome -Estado "instalando" -Motivo "Extraindo $($arquivo.Name)..." -LogLine "[$Nome] Extraindo $($arquivo.Name)..."',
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
        '                Send-ProgressoBancada -SoftwareId $SoftwareId -Nome $Nome -Estado "instalado" -Motivo "Extraído em $destAuto" -ExitCode 0 -LogLine "[$Nome] Extraído em $destAuto."',
        "                return",
        "            }",
        "        }",
        "        $det = Detect-InstaladorArgs -CaminhoArquivo $alvoExec -ArgsConfigurados $Argumentos",
        '        $argsFinais = $det.Args',
        '        if ($det.Tipo -eq "msix") {',
        '            $cmdLog = "Add-AppxPackage $alvoNome"',
        '            Write-Log "[$Nome] Instalando pacote MSIX ($alvoNome)..." "Green"',
        '            Send-ProgressoBancada -SoftwareId $SoftwareId -Nome $Nome -Estado "instalando" -Motivo "Instalando MSIX ($alvoNome)..." -LogLine "[$Nome] Instalando MSIX..."',
        "            Add-AppxPackage -Path $alvoExec -ErrorAction Stop",
        '            Write-Log "[$Nome] Concluído (MSIX)." "Gray"',
        '            Add-Relatorio -SoftwareId $SoftwareId -Nome $Nome -Status "instalado" -ExitCode 0 -Comando $cmdLog',
        '            Send-ProgressoBancada -SoftwareId $SoftwareId -Nome $Nome -Estado "instalado" -Motivo "Instalado (MSIX)" -ExitCode 0 -LogLine "[$Nome] Concluído (MSIX)."',
        "            return",
        "        }",
        '        if ($det.Tipo -eq "msi") {',
        '            $argsMsi = "/i `"$alvoExec`" $argsFinais"',
        '            $cmdLog = "msiexec.exe /i `"$alvoNome`" $argsFinais"',
        '            Write-Log "[$Nome] Executando instalador [$($det.Engine)] ($cmdLog)..." "Green"',
        '            Send-ProgressoBancada -SoftwareId $SoftwareId -Nome $Nome -Estado "instalando" -Motivo "Instalando [$($det.Engine)]..." -LogLine "[$Nome] Executando [$($det.Engine)]..."',
        '            $proc = Start-Process -FilePath "msiexec.exe" -ArgumentList $argsMsi -PassThru',
        '        } elseif ($det.Tipo -eq "manual_fallback") {',
        '            $cmdLog = "$alvoNome (interativo - engine desconhecida)"',
        '            Write-Log "[$Nome] Engine não identificada automaticamente — abrindo instalador ($alvoNome)..." "Yellow"',
        '            Send-ProgressoBancada -SoftwareId $SoftwareId -Nome $Nome -Estado "aguardando_manual" -Motivo "Confirme a instalação na tela do PC da bancada ($alvoNome)" -LogLine "[$Nome] Aguardando confirmação manual na tela ($alvoNome)..."',
        "            $proc = Start-Process -FilePath $alvoExec -PassThru",
        "        } else {",
        '            $cmdLog = if ($argsFinais) { "$alvoNome $argsFinais" } else { $alvoNome }',
        '            Write-Log "[$Nome] Executando instalador [$($det.Engine)] ($cmdLog)..." "Green"',
        '            Send-ProgressoBancada -SoftwareId $SoftwareId -Nome $Nome -Estado "instalando" -Motivo "Instalando [$($det.Engine)]..." -LogLine "[$Nome] Executando [$($det.Engine)]..."',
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
        '            Send-ProgressoBancada -SoftwareId $SoftwareId -Nome $Nome -Estado "instalando" -Motivo "Tentando NSIS Multi-User (/allusers /S)..." -LogLine "[$Nome] Retry NSIS Multi-User..."',
        "            $proc = Start-Process -FilePath $alvoExec -ArgumentList $argsRetry -PassThru",
        '            Wait-ProcessoAnimado -Proc $proc -Label "[$Nome] Reinstalando"',
        "        }",
        "        if ($proc.ExitCode -in 0, 3010) {",
        '            Write-Log "[$Nome] Concluído (Código: $($proc.ExitCode))." "Gray"',
        '            Add-Relatorio -SoftwareId $SoftwareId -Nome $Nome -Status "instalado" -ExitCode $proc.ExitCode -Comando $cmdLog',
        '            Send-ProgressoBancada -SoftwareId $SoftwareId -Nome $Nome -Estado "instalado" -Motivo "Instalado agora" -ExitCode $proc.ExitCode -LogLine "[$Nome] Concluído (Código: $($proc.ExitCode))."',
        "        } else {",
        '            Write-Log "[$Nome] Finalizado com alerta/erro (Código: $($proc.ExitCode)). Verifique o log." "Red"',
        '            Add-Relatorio -SoftwareId $SoftwareId -Nome $Nome -Status "erro" -Motivo "Código de saída $($proc.ExitCode)" -ExitCode $proc.ExitCode -Comando $cmdLog',
        '            Send-ProgressoBancada -SoftwareId $SoftwareId -Nome $Nome -Estado "erro" -Motivo "Código de saída $($proc.ExitCode)" -ExitCode $proc.ExitCode -LogLine "[$Nome] Erro (Código: $($proc.ExitCode))."',
        "        }",
        "    } catch {",
        '        Write-Log "[$Nome] Erro ao executar instalador: $_" "Red"',
        '        Add-Relatorio -SoftwareId $SoftwareId -Nome $Nome -Status "erro" -Motivo "$($_.Exception.Message)" -ExitCode 1 -Comando $cmdLog',
        '        Send-ProgressoBancada -SoftwareId $SoftwareId -Nome $Nome -Estado "erro" -Motivo "$($_.Exception.Message)" -ExitCode 1 -LogLine "[$Nome] Erro: $($_.Exception.Message)"',
        "    } finally {",
        "        if ($baixadoBancada) {",
        '            if ($execPath -and (Test-Path -LiteralPath $execPath)) { Remove-Item -LiteralPath $execPath -Force -ErrorAction SilentlyContinue }',
        "        } else {",
        "            Remove-TempLocal -CaminhoLocal $execPath -CaminhoOrigem $arquivo.FullName",
        "        }",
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
        "    if (-not $script:ModoBancada -and -not (Test-Path -LiteralPath $PastaInstaladores)) {",
        '        $script:StatusFinal = "Erro: Pasta de instaladores não encontrada ($PastaInstaladores)"',
        '        Write-Log "ERRO: Pasta de instaladores não encontrada: $PastaInstaladores" "Red"',
        "        throw $script:StatusFinal",
        "    }",
        "    if ($script:ModoBancada) {",
        '        Write-Log "Modo Bancada ativo: recebendo instaladores via HTTP do LabSync ($ServidorUrl)." "Cyan"',
        "    } else {",
        '        Write-Log "Usando pasta de instaladores: $PastaInstaladores" "Cyan"',
        "    }",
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
            linhas.append(f"if (-not $script:BancadaCancelada) {{")
            linhas.append(f'$script:ItemAtual = "{nome_ps}"')
            linhas.append(f'$jaPort{idx} = Test-SoftwareInstalado -CaminhoCheck "{check_path}"')
            linhas.append(f"if ($jaPort{idx}) {{")
            if add_path:
                linhas.append(f'    Add-SystemPath "{add_path}"')
            linhas.append(f'    Write-Log "[{nome_ps}] Já instalado ($jaPort{idx}) - pulando." "DarkGray"')
            linhas.append(f'    Add-Relatorio -SoftwareId "{sw_id_ps}" -Nome "{nome_ps}" -Status "instalado" -Motivo "Já instalado"')
            linhas.append(f'    Send-ProgressoBancada -SoftwareId "{sw_id_ps}" -Nome "{nome_ps}" -Estado "instalado" -Motivo "Já instalado" -LogLine "[{nome_ps}] Já instalado - pulando."')
            linhas.append("} else {")
            linhas.append(f"    {var} = Find-Instalador -ArquivoExato '{arq_exato}' -PadraoArquivo \"{padrao}\"")
            linhas.append(f"    $portBancada{idx} = $false")
            linhas.append(f"    if (-not {var} -and $script:ModoBancada) {{")
            linhas.append(f'        try {{ {var} = Download-InstaladorBancada -SoftwareId "{sw_id_ps}" -Nome "{nome_ps}" -NomeSugerido \'{arq_exato}\'; if ({var}) {{ $portBancada{idx} = $true }} }} catch {{ Write-Log "[{nome_ps}] Erro ao baixar: $_" "Red" }}')
            linhas.append("    }")
            linhas.append(f"    if ({var}) {{")
            linhas.append("        try {")
            linhas.append(f'            Send-ProgressoBancada -SoftwareId "{sw_id_ps}" -Nome "{nome_ps}" -Estado "instalando" -Motivo "Extraindo portátil em {dest}..." -LogLine "[{nome_ps}] Instalando portátil..."')
            if tipo == "jar_brmodelo":
                linhas.append(f'            Write-Log "[{nome_ps}] Copiando para {dest}..." "Green"')
                linhas.append(f'            New-Item -ItemType Directory -Path "{dest}" -Force | Out-Null')
                linhas.append(f'            Copy-Item {var}.FullName "{dest}\\brModelo.jar" -Force')
                linhas.append(f'            Unblock-File -LiteralPath "{dest}\\brModelo.jar" -ErrorAction SilentlyContinue')
                linhas.append(f'            Set-Content -Path "{dest}\\BrModelo.bat" -Value \'@echo off`r`nstart "" javaw -jar "{dest}\\brModelo.jar"\'')
                linhas.append(f'            Write-Log "[{nome_ps}] Copiado para {dest}." "Gray"')
            elif tipo == "argouml_extract":
                linhas.append(f'            $argoLocal{idx} = if ($portBancada{idx}) {{ {var}.FullName }} else {{ Copy-ParaLocal -Origem {var} -Nome "{nome_ps}" }}')
                linhas.append(f'            Write-Log "[{nome_ps}] Extraindo $({var}.Name) em {dest} (compatível com Java 64-bit)..." "Green"')
                linhas.append(f'            Expand-Compactado -Arquivo $argoLocal{idx} -Destino "{dest}"')
                linhas.append(f'            if ($portBancada{idx}) {{ Remove-Item -LiteralPath $argoLocal{idx} -Force -ErrorAction SilentlyContinue }} else {{ Remove-TempLocal -CaminhoLocal $argoLocal{idx} -CaminhoOrigem {var}.FullName }}')
                linhas.append(f'            Remove-Item -LiteralPath \'{dest}\\$PLUGINSDIR\' -Recurse -Force -ErrorAction SilentlyContinue')
                linhas.append(f'            $argoJar{idx} = Get-ChildItem -Path "{dest}" -Recurse -Filter "argouml.jar" -File -ErrorAction SilentlyContinue | Select-Object -First 1')
                linhas.append(f'            $argoJarPath{idx} = if ($argoJar{idx}) {{ $argoJar{idx}.FullName }} else {{ "{dest}\\argouml.jar" }}')
                linhas.append(f'            $batArgo = "@echo off`r`nsetlocal`r`nset `"JAVA_BIN=javaw`"`r`nfor /d %%D in (`"C:\\Program Files\\Java\\jre*`") do if exist `"%%~D\\bin\\javaw.exe`" set `"JAVA_BIN=%%~D\\bin\\javaw.exe`"`r`nstart `"`" `"%JAVA_BIN%`" -Xmx512m -jar `"$argoJarPath{idx}`""')
                linhas.append(f'            Set-Content -Path "{dest}\\ArgoUML.bat" -Value $batArgo -Encoding ASCII')
                linhas.append(f'            Write-Log "[{nome_ps}] Extraído em {dest} com launcher ArgoUML.bat." "Gray"')
            else:
                linhas.append(f'            $zipLocal{idx} = if ($portBancada{idx}) {{ {var}.FullName }} else {{ Copy-ParaLocal -Origem {var} -Nome "{nome_ps}" }}')
                linhas.append(f'            Write-Log "[{nome_ps}] Extraindo $({var}.Name) em {dest}..." "Green"')
                linhas.append(f'            Expand-Compactado -Arquivo $zipLocal{idx} -Destino "{dest}"')
                linhas.append(f'            if ($portBancada{idx}) {{ Remove-Item -LiteralPath $zipLocal{idx} -Force -ErrorAction SilentlyContinue }} else {{ Remove-TempLocal -CaminhoLocal $zipLocal{idx} -CaminhoOrigem {var}.FullName }}')
                if add_path:
                    linhas.append(f'            Add-SystemPath "{add_path}"')
                linhas.append(f'            Write-Log "[{nome_ps}] Extraído em {dest}." "Gray"')
            linhas.append(f'            Add-Relatorio -SoftwareId "{sw_id_ps}" -Nome "{nome_ps}" -Status "instalado"')
            linhas.append(f'            Send-ProgressoBancada -SoftwareId "{sw_id_ps}" -Nome "{nome_ps}" -Estado "instalado" -Motivo "Instalado em {dest}" -LogLine "[{nome_ps}] Concluído em {dest}."')
            linhas.append("        } catch {")
            linhas.append(f'            Write-Log "[{nome_ps}] Erro ao extrair: $_" "Red"')
            linhas.append(f'            Add-Relatorio -SoftwareId "{sw_id_ps}" -Nome "{nome_ps}" -Status "erro" -Motivo "$_" -ExitCode 1')
            linhas.append(f'            Send-ProgressoBancada -SoftwareId "{sw_id_ps}" -Nome "{nome_ps}" -Estado "erro" -Motivo "$($_.Exception.Message)" -ExitCode 1 -LogLine "[{nome_ps}] Erro: $($_.Exception.Message)"')
            linhas.append("        } finally {")
            linhas.append(f'            if ($portBancada{idx} -and {var} -and (Test-Path -LiteralPath {var}.FullName)) {{ Remove-Item -LiteralPath {var}.FullName -Force -ErrorAction SilentlyContinue }}')
            linhas.append("        }")
            linhas.append("    } else {")
            linhas.append(f'        Write-Log "[{nome_ps}] Não encontrado ({padrao}) - pulando." "Yellow"')
            linhas.append(f'        Add-Relatorio -SoftwareId "{sw_id_ps}" -Nome "{nome_ps}" -Status "nao_instalado" -Motivo "Instalador não encontrado ({padrao})" -ExitCode -1')
            linhas.append(f'        Send-ProgressoBancada -SoftwareId "{sw_id_ps}" -Nome "{nome_ps}" -Estado "nao_instalado" -Motivo "Instalador não encontrado ({padrao})" -ExitCode -1 -LogLine "[{nome_ps}] Não encontrado."')
            linhas.append("    }")
            linhas.append("}")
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
            linhas.append(
                f'    @{{ id = "{sw_id_ps}"; nome = "{nome_ps}"; padrao = "{padrao_ps}"; args = "{args_ps}"; '
                f"reg = '{reg_ps}'; chk = '{chk_ps}'; exato = '{exato_ps}' }}{virgula}"
            )
        linhas += [
            ")",
            "foreach ($item in $filaSilenciosa) {",
            "    Install-Pacote -SoftwareId $item.id -Nome $item.nome -PadraoArquivo $item.padrao -Argumentos $item.args -PadraoRegistro $item.reg -CaminhoCheck $item.chk -ArquivoExato $item.exato",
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
            linhas.append(
                f'        @{{ id = "{sw_id_ps}"; nome = "{nome_ps}"; padrao = "{padrao_ps}"; '
                f"reg = '{reg_ps}'; chk = '{chk_ps}'; exato = '{exato_ps}' }}{virgula}"
            )
        linhas += [
            "    )",
            "    foreach ($m in $manuais) {",
            "        if ($script:BancadaCancelada) { break }",
            "        $jaMan = Test-SoftwareInstalado -PadraoRegistro $m.reg -CaminhoCheck $m.chk",
            "        if ($jaMan) {",
            '            Write-Log "[$($m.nome)] Já instalado ($jaMan) - pulando." "DarkGray"',
            '            Add-Relatorio -SoftwareId $m.id -Nome $m.nome -Status "instalado" -Motivo "Já instalado"',
            '            Send-ProgressoBancada -SoftwareId $m.id -Nome $m.nome -Estado "instalado" -Motivo "Já instalado" -LogLine "[$($m.nome)] Já instalado - pulando."',
            "            continue",
            "        }",
            "        $arq = Find-Instalador -ArquivoExato $m.exato -PadraoArquivo $m.padrao",
            "        $manBancada = $false",
            "        if (-not $arq -and $script:ModoBancada) {",
            "            try {",
            "                $arq = Download-InstaladorBancada -SoftwareId $m.id -Nome $m.nome -NomeSugerido $m.exato",
            "                if ($arq) { $manBancada = $true }",
            "            } catch {",
            '                Write-Log "[$($m.nome)] Erro ao baixar instalador manual do LabSync: $_" "Red"',
            '                Add-Relatorio -SoftwareId $m.id -Nome $m.nome -Status "erro" -Motivo "Erro ao baixar do LabSync: $($_.Exception.Message)" -ExitCode 1',
            '                Send-ProgressoBancada -SoftwareId $m.id -Nome $m.nome -Estado "erro" -Motivo "Erro ao baixar do LabSync: $($_.Exception.Message)" -ExitCode 1 -LogLine "[$($m.nome)] Erro ao baixar."',
            "                continue",
            "            }",
            "        }",
            "        if ($arq) {",
            '            $script:ItemAtual = $m.nome',
            '            $manLocal = ""',
            "            try {",
            "                if ($manBancada) {",
            "                    $manLocal = $arq.FullName",
            "                } else {",
            '                    Send-ProgressoBancada -SoftwareId $m.id -Nome $m.nome -Estado "baixando" -Motivo "Copiando da rede ($($arq.Name))..." -LogLine "[$($m.nome)] Copiando da rede..."',
            "                    $manLocal = Copy-ParaLocal -Origem $arq -Nome $m.nome",
            "                }",
            '                Write-Log "[$($m.nome)] Abrindo instalador manual ($($arq.Name))..." "Yellow"',
            '                Send-ProgressoBancada -SoftwareId $m.id -Nome $m.nome -Estado "aguardando_manual" -Motivo "Confirme a instalação na tela do PC da bancada ($($arq.Name))" -LogLine "[$($m.nome)] Aguardando confirmação manual na tela ($($arq.Name))..."',
            "                $proc = Start-Process -FilePath $manLocal -PassThru",
            '                Wait-ProcessoAnimado -Proc $proc -Label "[$($m.nome)] Aguardando instalador"',
            "                if ($proc.ExitCode -in 0, 3010) {",
            '                    Write-Log "[$($m.nome)] Concluído (Código: $($proc.ExitCode))." "Gray"',
            '                    Add-Relatorio -SoftwareId $m.id -Nome $m.nome -Status "instalado" -ExitCode $proc.ExitCode',
            '                    Send-ProgressoBancada -SoftwareId $m.id -Nome $m.nome -Estado "instalado" -Motivo "Confirmado manualmente" -ExitCode $proc.ExitCode -LogLine "[$($m.nome)] Confirmado e concluído."',
            "                } else {",
            '                    Write-Log "[$($m.nome)] Finalizado com código $($proc.ExitCode)." "Red"',
            '                    Add-Relatorio -SoftwareId $m.id -Nome $m.nome -Status "erro" -Motivo "Instalador manual retornou código $($proc.ExitCode)" -ExitCode $proc.ExitCode',
            '                    Send-ProgressoBancada -SoftwareId $m.id -Nome $m.nome -Estado "erro" -Motivo "Instalador manual retornou código $($proc.ExitCode)" -ExitCode $proc.ExitCode -LogLine "[$($m.nome)] Erro (Código: $($proc.ExitCode))."',
            "                }",
            "            } catch {",
            '                Write-Log "[$($m.nome)] Erro ao abrir instalador manual: $_" "Red"',
            '                Add-Relatorio -SoftwareId $m.id -Nome $m.nome -Status "erro" -Motivo "$($_.Exception.Message)" -ExitCode 1',
            '                Send-ProgressoBancada -SoftwareId $m.id -Nome $m.nome -Estado "erro" -Motivo "$($_.Exception.Message)" -ExitCode 1 -LogLine "[$($m.nome)] Erro: $($_.Exception.Message)"',
            "            } finally {",
            "                if ($manBancada) {",
            '                    if ($manLocal -and (Test-Path -LiteralPath $manLocal)) { Remove-Item -LiteralPath $manLocal -Force -ErrorAction SilentlyContinue }',
            "                } else {",
            "                    Remove-TempLocal -CaminhoLocal $manLocal -CaminhoOrigem $arq.FullName",
            "                }",
            "            }",
            "        } else {",
            '            Write-Log "[$($m.nome)] Instalador manual não encontrado ($($m.padrao)) - pulando." "Yellow"',
            '            Add-Relatorio -SoftwareId $m.id -Nome $m.nome -Status "nao_instalado" -Motivo "Instalador manual não encontrado ($($m.padrao))" -ExitCode -1',
            '            Send-ProgressoBancada -SoftwareId $m.id -Nome $m.nome -Estado "nao_instalado" -Motivo "Instalador manual não encontrado ($($m.padrao))" -ExitCode -1 -LogLine "[$($m.nome)] Não encontrado."',
            "        }",
            "    }",
            "}",
        ]

    atalhos_gui = []
    for item in itens_ord:
        if item.get("create_shortcut") is False:
            continue
        exe_chk = (item.get("shortcut_path") or "").strip() or _caminho_deteccao_software(item)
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
            linhas.append(f'        @{{ nome = "{nome_ps}"; exe = \'{chk_ps}\' }}{virgula}')
        linhas += [
            "    )",
            "    foreach ($at in $atalhos) {",
            "        Ensure-AtalhoDesktop -Nome $at.nome -CaminhoExecutavel $at.exe",
            "    }",
            "}",
        ]

    linhas += [
        "",
        '    if ($script:BancadaCancelada) {',
        '        $script:StatusFinal = "Cancelado pelo operador no LabSync"',
        '    } else {',
        '        $script:StatusFinal = "Concluído normalmente"',
        '    }',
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
        "    if ($script:ModoBancada) {",
        "        try {",
        '            $endpoint = ($ServidorUrl.TrimEnd("/")) + "/api/workbench/job-finish/${JobId}?token=${TokenBancada}"',
        '            Invoke-RestMethod -Method Post -Uri $endpoint -ContentType "application/json; charset=utf-8" -Body ([System.Text.Encoding]::UTF8.GetBytes($payloadJson)) -TimeoutSec 20 | Out-Null',
        '            Write-Log "Relatório final enviado à bancada do LabSync." "Cyan"',
        "        } catch {",
        '            Write-Log "Aviso: não foi possível enviar relatório final ao LabSync: $_" "Yellow"',
        "        }",
        "    } elseif ($ServidorUrl) {",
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
