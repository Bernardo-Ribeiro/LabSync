#Requires -RunAsAdministrator
param(
    [string]$PastaInstaladores = "\\SERVIDOR\Softwares\Instaladores",
    [switch]$PularInterativos
)

$ErrorActionPreference = "Continue"
$LogFile = Join-Path $env:TEMP "instalacao_lab_2027_$(Get-Date -Format 'yyyyMMdd_HHmmss').log"

if (-not (Test-Path -LiteralPath $PastaInstaladores) -and $PSScriptRoot) {
    $pastaRelativa = Join-Path (Split-Path -Parent $PSScriptRoot) "2027"
    if (Test-Path -LiteralPath $pastaRelativa) {
        $PastaInstaladores = $pastaRelativa
    }
}

function Write-Log {
    param([string]$Msg, [string]$Cor = "White")
    $linha = "[$(Get-Date -Format 'HH:mm:ss')] $Msg"
    Write-Host $linha -ForegroundColor $Cor
    Add-Content -Path $LogFile -Value $linha
}

function Add-SystemPath {
    param([string]$NovoCaminho)
    if (-not (Test-Path $NovoCaminho)) { return }
    $atual = [Environment]::GetEnvironmentVariable("Path", "Machine")
    if ($atual -split ";" -notcontains $NovoCaminho) {
        [Environment]::SetEnvironmentVariable("Path", "$atual;$NovoCaminho", "Machine")
        $env:Path = "$env:Path;$NovoCaminho"
        Write-Log "PATH do sistema atualizado: $NovoCaminho" "Cyan"
    }
}

function Install-Pacote {
    param(
        [string]$Nome,
        [string]$PadraoArquivo,
        [string]$Argumentos
    )
    $arquivo = Get-ChildItem -Path $PastaInstaladores -Filter $PadraoArquivo -File -ErrorAction SilentlyContinue | Select-Object -First 1
    if (-not $arquivo) {
        Write-Log "[$Nome] Não encontrado ($PadraoArquivo) - pulando." "Yellow"
        return
    }

    Write-Log "[$Nome] Instalando $($arquivo.Name)..." "Green"
    if ($arquivo.Extension -ieq ".msi") {
        $argsMsi = "/i `"$($arquivo.FullName)`" $Argumentos"
        $proc = Start-Process -FilePath "msiexec.exe" -ArgumentList $argsMsi -Wait -PassThru
    } else {
        $proc = Start-Process -FilePath $arquivo.FullName -ArgumentList $Argumentos -Wait -PassThru
    }

    if ($proc.ExitCode -in 0, 3010) {
        Write-Log "[$Nome] Concluído (Código: $($proc.ExitCode))." "Gray"
    } else {
        Write-Log "[$Nome] Finalizado com alerta/erro (Código: $($proc.ExitCode)). Verifique o log." "Red"
    }
}

# ==============================================================================
# 1. PORTÁTEIS (ZIP / JAR) E CONFIGURAÇÃO DE PATH
# ==============================================================================
if (-not (Test-Path -LiteralPath $PastaInstaladores)) {
    Write-Log "ERRO: Pasta de instaladores não encontrada: $PastaInstaladores" "Red"
    exit 1
}
Write-Log "Usando pasta de instaladores: $PastaInstaladores" "Cyan"
Write-Log "=== FASE 1: EXTRAINDO PORTÁTEIS E CONFIGURANDO PATH ===" "Cyan"

$phpZip = Get-ChildItem -Path $PastaInstaladores -Filter "*php*x64*.zip" -File | Select-Object -First 1
if ($phpZip) {
    Expand-Archive -Path $phpZip.FullName -DestinationPath "C:\php" -Force
    Add-SystemPath "C:\php"
    Write-Log "[PHP] Extraído em C:\php." "Gray"
}

$flutterZip = Get-ChildItem -Path $PastaInstaladores -Filter "*flutter*windows*.zip" -File | Select-Object -First 1
if ($flutterZip) {
    New-Item -ItemType Directory -Path "C:\src" -Force | Out-Null
    Expand-Archive -Path $flutterZip.FullName -DestinationPath "C:\src" -Force
    Add-SystemPath "C:\src\flutter\bin"
    Write-Log "[Flutter] Extraído em C:\src\flutter." "Gray"
}

$zoomitZip = Get-ChildItem -Path $PastaInstaladores -Filter "*ZoomIt*.zip" -File | Select-Object -First 1
if ($zoomitZip) {
    Expand-Archive -Path $zoomitZip.FullName -DestinationPath "C:\Tools\ZoomIt" -Force
    Add-SystemPath "C:\Tools\ZoomIt"
    Write-Log "[ZoomIt] Extraído em C:\Tools\ZoomIt." "Gray"
}

$brModelo = Get-ChildItem -Path $PastaInstaladores -Filter "*brModelo*.jar" -File | Select-Object -First 1
if ($brModelo) {
    New-Item -ItemType Directory -Path "C:\Tools\BrModelo" -Force | Out-Null
    Copy-Item $brModelo.FullName "C:\Tools\BrModelo\brModelo.jar" -Force
    Set-Content -Path "C:\Tools\BrModelo\BrModelo.bat" -Value '@echo off`r`nstart "" javaw -jar "C:\Tools\BrModelo\brModelo.jar"'
    Write-Log "[BrModelo] Copiado para C:\Tools\BrModelo." "Gray"
}

# ==============================================================================
# 2. INSTALAÇÃO SILENCIOSA EM ORDEM DE DEPENDÊNCIA
# ==============================================================================
Write-Log "=== FASE 2: INSTALADORES SILENCIOSOS (NEXT-NEXT AUTOMÁTICO) ===" "Cyan"

$filaSilenciosa = @(
    # Runtimes e Base (instalar primeiro)
    @("Java Runtime 8",          "*jre*windows*x64*.exe",          "/s"),
    @("Java JDK 23",             "*jdk-23*windows*x64*.msi",       "/qn /norestart"),
    @("Node.js LTS",             "*node-v*-x64.msi",               "/qn /norestart"),
    @("Git",                     "*Git-*-64-bit.exe",              "/VERYSILENT /NORESTART /NOCANCEL /SP-"),
    @("XAMPP",                   "*xampp-windows-x64-*.exe",       "--mode unattended --unattendedmodeui none"),
    @("Composer",                "*Composer-Setup*.exe",           "/VERYSILENT /SUPPRESSMSGBOXES /ALLUSERS"),

    # Editores e IDEs
    @("Visual Studio Code",      "*VSCode*Setup-x64-*.exe",        "/VERYSILENT /MERGETASKS=!runcode,addcontextmenufiles,addcontextmenufolders,addtopath"),
    @("Cursor",                  "*Cursor*Setup*.exe",             "/verysilent"),
    @("Arduino IDE",             "*arduino-ide*Windows_64bit.exe", "/S"),
    @("Android Studio",          "*android-studio*windows.exe",    "/S"),
    @("Apache NetBeans 23",      "*Apache-NetBeans-23*.exe",       "--silent"),
    @("IntelliJ IDEA Community", "*idea*.exe",                     "/S"),
    @("PyCharm Community",       "*pycharm-community-*.exe",       "/S"),
    @("Code::Blocks",            "*codeblocks-*setup.exe",         "/S"),
    @("Dev-C++",                 "*Dev-Cpp*Setup.exe",             "/S"),
    @("R",                       "*R-4.*-win.exe",                 "/VERYSILENT /NORESTART"),
    @("RStudio",                 "*RStudio-*.exe",                 "/S"),

    # Banco de Dados e APIs
    @("MongoDB Server",          "*mongodb-windows-x86_64-*.msi",  "/qn /norestart ADDLOCAL=`"ServerService`""),
    @("MongoDB Compass",         "*mongodb-compass*win32-x64*.msi","/qn /norestart"),
    @("MySQL Workbench",         "*mysql-workbench*.msi",          "/qn /norestart"),
    @("Postman",                 "*Postman*.exe",                  "-s"),

    # Modelagem, Diagramação e Engenharia
    @("draw.io Desktop",         "*draw.io*windows-installer.exe", "/S"),
    @("ArgoUML 0.34",            "*ArgoUML-0.34*setup.exe",        "/S"),
    @("Pencil",                  "*Pencil-*.exe",                  "/S"),
    @("Visual Paradigm",         "*Visual_Paradigm*Win64.exe",     "-q"),
    @("GanttProject",            "*ganttproject-*.exe",            "/S"),
    @("Portugol Studio",         "*portugol-studio-*.exe",         "/S"),
    @("PSeInt",                  "*pseint-w64-*.exe",              "/S"),
    @("Visualg",                 "*visualg*.exe",                  "/VERYSILENT /SUPPRESSMSGBOXES"),
    @("GeoGebra",                "*GeoGebra*Windows-Installer*.exe","/S"),
    @("Scilab",                  "*scilab-*64.exe",                "/VERYSILENT /NORESTART"),
    @("QGIS LTR",                "*QGIS-OSGeo4W-*.msi",            "/qn /norestart"),
    @("KiCad",                   "*kicad-*-x86_64.exe",            "/S"),
    @("Blender",                 "*blender-*-windows-x64.msi",     "/qn /norestart"),
    @("Stellarium",              "*stellarium-*-win64.exe",        "/VERYSILENT /NORESTART"),

    # Infraestrutura e Utilitários
    @("Docker Desktop",          "*Docker Desktop Installer*.exe", "install --quiet --accept-license"),
    @("VirtualBox",              "*VirtualBox-*-Win.exe",          "--silent --ignore-reboot"),
    @("GitHub Desktop",          "*GitHubDesktopSetup-x64.exe",    "-s"),
    @("Unity Hub",               "*UnityHubSetup*.exe",            "/S"),
    @("Safe Exam Browser",       "*SEB_*SetupBundle.exe",          "/quiet /norestart"),
    @("FileZilla Client",        "*FileZilla_*win64-setup.exe",    "/S"),
    @("CutePDF Writer",          "*CuteWriter*.exe",               "/verysilent /no3d")
)

foreach ($item in $filaSilenciosa) {
    Install-Pacote -Nome $item[0] -PadraoArquivo $item[1] -Argumentos $item[2]
}

$cuteZip = Get-ChildItem -Path $PastaInstaladores -Filter "*CuteWriter*.zip" -File -ErrorAction SilentlyContinue | Select-Object -First 1
if ($cuteZip -and -not (Get-ChildItem -Path $PastaInstaladores -Filter "*CuteWriter*.exe" -File -ErrorAction SilentlyContinue)) {
    $cuteTmp = Join-Path $env:TEMP "CutePDF_Extract"
    Expand-Archive -Path $cuteZip.FullName -DestinationPath $cuteTmp -Force
    $cuteExe = Get-ChildItem -Path $cuteTmp -Filter "CuteWriter.exe" -File -ErrorAction SilentlyContinue | Select-Object -First 1
    if ($cuteExe) {
        Write-Log "[CutePDF Writer] Instalando $($cuteExe.Name) (extraído de $($cuteZip.Name))..." "Green"
        $proc = Start-Process -FilePath $cuteExe.FullName -ArgumentList "/verysilent /no3d" -Wait -PassThru
        Write-Log "[CutePDF Writer] Concluído (Código: $($proc.ExitCode))." "Gray"
    }
}

# ==============================================================================
# 3. INSTALADORES INTERATIVOS (REQUEREM CONFIGURAÇÃO / LICENÇA MANUAL)
# ==============================================================================
if (-not $PularInterativos) {
    Write-Log "=== FASE 3: ABRINDO INSTALADORES QUE EXIGEM CONFIGURAÇÃO MANUAL ===" "Yellow"
    $manuais = @(
        "*PacketTracer*.exe",
        "*AutoCAD*.exe",
        "*LOGO*Soft*.exe",
        "*Zelio*.exe",
        "*MasterTool*.exe",
        "*Quartus*.exe",
        "*DIALux*.exe",
        "*AI*Starter*.exe"
    )
    foreach ($padrao in $manuais) {
        $arq = Get-ChildItem -Path $PastaInstaladores -Filter $padrao -File -ErrorAction SilentlyContinue | Select-Object -First 1
        if ($arq) {
            Write-Log "Abrindo instalador manual: $($arq.Name) (conclua o assistente para continuar)..." "Yellow"
            Start-Process -FilePath $arq.FullName -Wait
        }
    }
}

Write-Log "=== PROCESSO FINALIZADO. Log completo em: $LogFile ===" "Cyan"