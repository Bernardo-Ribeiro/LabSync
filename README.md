<div align="center">
  <br />
  <picture>
    <source media="(prefers-color-scheme: dark)" srcset="web/assets/labsync-logo-horizontal-dark.svg" />
    <source media="(prefers-color-scheme: light)" srcset="web/assets/labsync-logo-horizontal.svg" />
    <img alt="LabSync" src="web/assets/labsync-logo-horizontal.svg" width="260" />
  </picture>

  <h3>Gerenciador de Softwares e Laboratórios</h3>

  <p>
    Interface web local (sem dependências Python externas) para baixar instaladores Windows x64 diretamente para um compartilhamento Samba (SMB) ou pasta local, gerar scripts de instalação automatizada de 1 clique (<code>.bat</code> + <code>.ps1</code>), operar instalações ao vivo na bancada e administrar todos os laboratórios com serviço Windows residente autenticado via HMAC-SHA256.
  </p>

  <p>
    <img alt="Python 3.11+" src="https://img.shields.io/badge/Python-3.11%2B-18181b?style=flat-square&labelColor=52525b" />
    <img alt="Zero dependências" src="https://img.shields.io/badge/Deps-Zero%20(stdlib)-18181b?style=flat-square&labelColor=52525b" />
    <img alt="Windows 10 e 11 x64" src="https://img.shields.io/badge/Windows-10%20%7C%2011%20x64-18181b?style=flat-square&labelColor=52525b" />
    <img alt="Samba e Local" src="https://img.shields.io/badge/Destino-SMB%20%7C%20Local-c81e1e?style=flat-square&labelColor=52525b" />
  </p>

  <p>
    <a href="docs/manual-labsync.html">Manual Interativo (HTML)</a> &middot;
    <a href="docs/deploy-apache.md">Deploy Apache HTTPS</a> &middot;
    <a href="#recursos">Recursos</a> &middot;
    <a href="#pré-requisitos">Pré-requisitos</a> &middot;
    <a href="#configuração-para-o-seu-ambiente">Configuração</a> &middot;
    <a href="#como-executar">Como executar</a> &middot;
    <a href="#estrutura-do-projeto">Estrutura</a> &middot;
    <a href="#testes">Testes</a>
  </p>
  <br />
</div>

---

## Recursos

* **Zero dependências Python:** roda apenas com a biblioteca padrão do Python 3 (`ThreadingHTTPServer`, `sqlite3`, `hmac`, `zipfile`, `xml.etree`, `urllib`, `hashlib`, `subprocess`).
* **Rotas próprias por módulo e Manual Interativo:** `/downloads`, `/computadores`, `/bancada`, `/laboratorios` e `/manual` (acessível pelo botão **Manual** no cabeçalho, com busca, cópia de comandos e impressão/PDF).
* **Catálogo 100% editável pela interface:** o repositório traz um catálogo genérico em `data/catalogo_softwares.example.json`. Ao editar pela UI, o catálogo personalizado é salvo em `data/catalogo_softwares.json` (ignorado pelo Git).
* **Importação de planilhas (`.ods`, `.xlsx`, `.csv`):** arraste a lista de softwares dos professores para casar automaticamente com o catálogo e filtrar por modelo de máquina.
* **Descoberta automática (Winget + GitHub Releases):** lê `InstallerType`, `InstallerSwitches.Silent` e `DisplayName` direto dos manifestos YAML oficiais do Winget.
* **Detecção automática de engine (`AUTO`):** inspeciona o binário (`.msi`, `.msix`, **Inno Setup**, **BitRock InstallBuilder**, **NSIS**, **NSIS Multi-User**, **WiX Burn**, **InstallShield**, **install4j**, **Squirrel**), faz auto-retry para erro NSIS `666660` e cai para modo interativo se desconhecida.
* **Acesso seguro ao Samba:** autentica via `smbclient` usando descritor anônimo em memória (`/dev/fd/N`). Credenciais nunca são gravadas em disco.
* **Tela Computadores (`/computadores`):** matriz interativa **Softwares × Modelos de Máquinas** com drag-and-drop de relatórios `.json`/`.log`, identificação de hardware via WMI e geração de `.bat + .ps1` apenas dos faltantes.
* **Tela Bancada (`/bancada`):** conexão ao vivo via `irm https://SEU-SERVIDOR/bancada | iex` ou atalho `Conectar_LabSync.bat` para comandar instalações em tempo real e sincronizar automaticamente o inventário com **Laboratórios**.
* **Tela Laboratórios (`/laboratorios`):**
  * **Hierarquia multi-nível:** `Global (Base do Campus) → Bloco → Andar → Sala` com herança de perfis de software e exceções individuais por máquina.
  * **Escalável (SQLite WAL):** busca, filtragem, ordenação e paginação 100% server-side, visão **Tabela** e **Por Sala**, drawer de perfil da máquina e importação CSV do **OCS Inventory**.
  * **Detecção Online / Offline:** heartbeat com jitter (`10 min ±15%`), expiração automática em `22m30s` (metade de uma aula de 45 min), aviso no desligamento do Windows e sonda ativa TCP sob demanda (**Verificar online**).
  * **Varredura remota e implantação seletiva em lote:** controle de concorrência configurável e histórico automático das 50 execuções mais recentes.
* **Serviço Windows Residente (`LabSyncAgent.ps1`), Clonezilla e Auto-Atualização:**
  * Roda como `NT AUTHORITY\SYSTEM`, trava ACLs NTFS de `C:\ProgramData\LabSync` com SIDs universais e restringe a porta `8766` no Firewall do Windows somente ao IP do servidor.
  * **Pronto para clonagem por imagem (Clonezilla):** identifica cada máquina dinamicamente por `smbios_uuid`, MAC, IP e hostname no boot.
  * **Auto-atualização remota assinada com HMAC-SHA256:** via `GET /api/fleet/agent/script` (automática no boot/heartbeat para máquinas que estavam desligadas ou imediata via **Atualizar agente**).

## Pré-requisitos

* **No Linux (servidor da interface web):**
  * Python 3.11+
  * `smbclient` instalado (para acesso direto a destinos `smb://...`)
* **Nas estações Windows:**
  * Windows 10 ou 11 x64 com PowerShell 5.1+

## Configuração para o seu ambiente

1. Copie o modelo de configuração (opcionalmente também o catálogo de exemplo):
```bash
cp config.example.json config.local.json
cp data/catalogo_softwares.example.json data/catalogo_softwares.json   # opcional; criado ao editar pela UI
```
2. Edite `config.local.json` com os dados da sua infraestrutura (ignorado pelo Git):
```json
{
  "app_title": "Gerenciador de Softwares — TI",
  "default_destino": "smb://SEU-SERVIDOR/Softwares/Instaladores",
  "scripts_share_subpath": "Scripts",
  "log_dir_windows": "C:\\Logs_Softwares",
  "default_profile": "lab_padrao",
  "default_machines": [
    "Dell OptiPlex 7070",
    "Lenovo ThinkCentre M70q"
  ]
}
```
*(Também suporta sobrescrita via variáveis de ambiente: `SMB_DESTINO_PADRAO`, `LABSYNC_SERVER_URL`, `LABSYNC_SERVER_IP` e `LABSYNC_TRUST_PROXY`.)*

3. *(Recomendado para acesso pela rede / proxy reverso)* Defina a senha de operador TI para a aba **Laboratórios** (armazenada com hash PBKDF2 em `data/fleet_admin.hash`):
```bash
python3 app.py --set-password
```

## Como executar

### Uso local / rede interna
```bash
python3 app.py --host 0.0.0.0 --port 8765 --no-browser
```

Acesse no navegador: `http://127.0.0.1:8765` (ou `http://IP-DO-SERVIDOR:8765`).

### Produção atrás de Apache HTTPS + systemd
Consulte o guia completo em [docs/deploy-apache.md](docs/deploy-apache.md) e os modelos em `deploy/apache/labsync-ssl.conf` e `deploy/systemd/labsync.service`:
```bash
LABSYNC_SERVER_URL="https://SEU-SERVIDOR" LABSYNC_SERVER_IP="192.168.20.11" \
  python3 app.py --host 127.0.0.1 --port 8765 --no-browser --trust-proxy
```

## Estrutura do projeto

```text
.
├── app.py                              # Ponto de entrada (python3 app.py / --set-password)
├── config.example.json                 # Modelo de configuração (copie para config.local.json)
├── pyproject.toml                      # Metadados do projeto e configuração de ruff/pytest
├── README.md
├── data/
│   └── catalogo_softwares.example.json # Template genérico do catálogo
├── deploy/
│   ├── apache/labsync-ssl.conf         # VirtualHost Apache HTTPS + proxy reverso SSE/HMAC
│   └── systemd/labsync.service         # Unit systemd para produção
├── docs/
│   ├── manual-labsync.html             # Manual interativo servido em /manual
│   ├── deploy-apache.md                # Guia de publicação com Apache HTTPS + systemd
│   └── guia-instalacao.md              # Guia rápido de uso CLI e Windows
├── labsync/
│   ├── config.py                       # AppConfig (dataclass), caminhos e escrita atômica de JSON
│   ├── downloader.py                   # Motor Winget/Web/SHA256 e CLI standalone
│   ├── fleet_api.py                    # Endpoints REST /api/fleet/* (auth TI, anti-CSRF, HMAC)
│   ├── fleet_db.py                     # SQLite WAL: hierarquia, herança, paginação, OCS CSV e expiração
│   ├── fleet_dispatcher.py             # Wake/rescan/update HMAC, sonda TCP e proteção anti-SSRF
│   ├── fleet_security.py               # Segredo 0600, PBKDF2, HMAC com domínio e anti-replay
│   ├── fleet_windows_service.py        # Gerador LabSyncAgent.ps1 (jitter + auto-update) e instalador .bat
│   ├── inventory.py                    # Catálogo, inventário de máquinas, WMI e parser de logs
│   ├── script_generator.py             # Gerador de scripts .ps1 (detecção AUTO) e launcher .bat
│   ├── server.py                       # Servidor HTTP + SSE, rotas SPA, partials HTML e /manual
│   ├── smb_client.py                   # Cliente SMB em memória via smbclient
│   ├── software_discovery.py           # Descoberta automática de Winget e GitHub Releases
│   ├── spreadsheet_parser.py           # Leitor nativo de planilhas .ods, .xlsx e .csv
│   ├── state.py                        # Estado thread-safe, varredura SMB e downloads em lote
│   └── workbench.py                    # Sessões ao vivo da Bancada e geração do script /bancada
├── scripts/
│   └── instalar_softwares_base.ps1     # Script PowerShell base de referência
├── tests/
│   ├── test_fleet_db.py                # Testes de hierarquia, herança, OCS, expiração e histórico
│   ├── test_fleet_security.py          # Testes de HMAC, anti-replay, PBKDF2 e anti-SSRF
│   ├── test_fleet_service_and_api.py   # Testes E2E HTTP, agente Windows, sonda TCP, auto-update e rotas
│   ├── test_inventory.py               # Testes de inventário, WMI, parser de log e JSON atômico
│   ├── test_script_generator.py        # Testes do gerador .ps1/.bat e detecção de engine
│   ├── test_winget_discovery.py        # Testes do parser YAML Winget e inferência de flags
│   └── test_workbench.py               # Testes da Bancada ao vivo e fluxo HTTP E2E
└── web/
    ├── index.html                      # Shell semântico + diretivas @include para partials
    ├── partials/                       # Partials HTML modulares (downloads, maquinas, bancada, frota e modais)
    ├── styles.css                      # Paleta preto/branco/vermelho (#c81e1e) e responsividade
    ├── app.js                          # Frontend principal (rotas SPA, SSE, catálogo, matriz e bancada)
    ├── fleet.js                        # Frontend da aba Laboratórios (árvore, tabela, drawer e modais)
    └── assets/                         # Variações SVG da marca
```

## Testes

```bash
python3 -m unittest discover -s tests -v
```

## Segurança

* Credenciais SMB nunca são gravadas em disco, logs, variáveis de ambiente ou armazenamento do navegador.
* Comunicação servidor ↔ agente Windows autenticada com **HMAC-SHA256**, separação de domínio por endpoint e janela anti-replay de ±60s.
* `config.local.json`, `data/catalogo_softwares.json`, `data/fleet.db`, `data/fleet.secret`, `data/fleet_admin.hash`, `data/fleet_admin.token`, `maquinas_status.json`, `output/`, planilhas e logs estão no `.gitignore`.
