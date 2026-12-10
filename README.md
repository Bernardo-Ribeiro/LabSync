<div align="center">
  <br />
  <picture>
    <source media="(prefers-color-scheme: dark)" srcset="web/assets/labsync-logo-horizontal-dark.svg" />
    <source media="(prefers-color-scheme: light)" srcset="web/assets/labsync-logo-horizontal.svg" />
    <img alt="LabSync" src="web/assets/labsync-logo-horizontal.svg" width="260" />
  </picture>

  <h3>Gerenciador de Softwares para Laboratórios</h3>

  <p>
    Interface web local (sem dependências Python externas) para baixar instaladores Windows x64 diretamente para um compartilhamento Samba (SMB) ou pasta local, gerar scripts de instalação automatizada de 1 clique (<code>.bat</code> + <code>.ps1</code>) com detecção automática de engine e acompanhar quais softwares estão instalados por modelo de computador.
  </p>

  <p>
    <img alt="Python 3.10+" src="https://img.shields.io/badge/Python-3.10%2B-18181b?style=flat-square&labelColor=52525b" />
    <img alt="Zero dependências" src="https://img.shields.io/badge/Deps-Zero%20(stdlib)-18181b?style=flat-square&labelColor=52525b" />
    <img alt="Windows 10 e 11 x64" src="https://img.shields.io/badge/Windows-10%20%7C%2011%20x64-18181b?style=flat-square&labelColor=52525b" />
    <img alt="Samba e Local" src="https://img.shields.io/badge/Destino-SMB%20%7C%20Local-18181b?style=flat-square&labelColor=52525b" />
  </p>

  <p>
    <a href="docs/manual-labsync.html">Manual (HTML)</a> &middot;
    <a href="docs/manual-labsync.pdf">Manual (PDF)</a> &middot;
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

* **Zero dependências Python:** roda apenas com a biblioteca padrão do Python 3 (`ThreadingHTTPServer`, `zipfile`, `xml.etree`, `urllib`, `hashlib`, `subprocess`).
* **100% customizável e editável pela interface:** o repositório traz um catálogo genérico de exemplo em `data/catalogo_softwares.example.json`. Ao adicionar, editar ou excluir softwares pela interface (ou copiar o template), o seu catálogo personalizado é salvo em `data/catalogo_softwares.json` (ignorado pelo Git).
* **Configuração isolada por ambiente:** basta copiar `config.example.json` para `config.local.json` (ignorado pelo Git) para definir o servidor Samba, título, pasta de logs e modelos de computador da sua infraestrutura.
* **Importação de planilhas (`.ods`, `.xlsx`, `.csv`):** arraste a lista de softwares dos professores para detectar automaticamente os itens no catálogo, remover duplicados e filtrar por modelo de máquina.
* **Descoberta automática de fontes e comandos (Winget + GitHub Releases):** lê `InstallerType`, `InstallerSwitches.Silent` e `DisplayName` direto dos manifestos YAML oficiais do Winget.
* **Detecção automática de engine no instalador (modo `AUTO`):** inspeciona o binário (`.msi`, `.msix`, **Inno Setup**, **BitRock InstallBuilder**, **NSIS**, **NSIS Multi-User**, **WiX Burn**, **InstallShield**, **install4j**, **Squirrel**), faz auto-retry para erro NSIS `666660` e cai para modo interativo se a engine for desconhecida.
* **Acesso direto ao Samba sem resquícios no PC:** autentica via `smbclient` usando pipe anônimo em memória (`/dev/fd/N`). Usuário e senha ficam **apenas na memória RAM** durante a sessão.
* **Instalador Windows de 1 clique (`.bat` + `.ps1`):**
  * Eleva automaticamente como Administrador e conecta ao Samba com `/persistent:no` (desconectando ao final).
  * **Detecção automática de softwares já instalados** (Registro do Windows, pacotes MSIX/Appx, impressoras virtuais e caminhos de executáveis).
  * **Cópia local 1 por 1** para `%TEMP%` com `Unblock-File`, progresso em MB/% e exclusão imediata após instalar.
  * **Suporte a portáteis (`.zip`, `.rar`, `.7z`, `.jar`)** com configuração automática de `PATH` e **atalhos na Área de Trabalho Pública** (`C:\Users\Public\Desktop`).
  * **Log `.log` + relatório estruturado `.json`** salvos juntos na pasta de logs (mesmo em caso de `Ctrl+C`), prontos para arrastar na aba **Computadores**.
* **Tela Computadores:** matriz interativa **Softwares × Modelos de Máquinas** com drag-and-drop de relatórios `.json`/`.log`, janela de resumo ao clicar em qualquer modelo (instalados, erros e faltantes), geração de `.bat + .ps1` apenas dos faltantes e endpoint `POST /api/machines/report` com identificação automática de hardware via WMI.

## Pré-requisitos

* **No Linux (servidor da interface web):**
  * Python 3.10+
  * `smbclient` instalado (para acesso direto a destinos `smb://...`)
* **Nas estações Windows (execução da instalação):**
  * Windows 10 ou 11 com PowerShell 5.1+

## Configuração para o seu ambiente

1. Copie os modelos de configuração (opcionalmente também o catálogo de exemplo):
```bash
cp config.example.json config.local.json
cp data/catalogo_softwares.example.json data/catalogo_softwares.json   # opcional; também é criado ao editar pela UI
```
2. Edite `config.local.json` com os dados da sua infraestrutura (este arquivo já está no `.gitignore` e nunca é enviado ao Git):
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
*(Também é possível sobrescrever apenas o destino via variável de ambiente `SMB_DESTINO_PADRAO`.)*

## Como executar

```bash
python3 app.py
```

O navegador abrirá em `http://127.0.0.1:8765`.

Opções úteis:
```bash
python3 app.py --port 8765 --no-browser
python3 app.py --host 0.0.0.0 --port 8765   # permite receber relatórios das estações na rede local
```

## Estrutura do projeto

```text
.
├── app.py                              # Ponto de entrada (python3 app.py)
├── config.example.json                 # Modelo de configuração (copie para config.local.json)
├── pyproject.toml                      # Metadados do projeto e configuração de ruff/pytest
├── README.md
├── data/
│   └── catalogo_softwares.example.json # Template genérico do catálogo (personalizado salvo em catalogo_softwares.json)
├── docs/
│   ├── manual-labsync.html             # Manual completo ilustrado (HTML único offline)
│   ├── manual-labsync.pdf              # Versão PDF para impressão e compartilhamento
│   └── guia-instalacao.md              # Guia rápido de uso CLI e Windows
├── labsync/
│   ├── __init__.py
│   ├── config.py                       # AppConfig (dataclass), caminhos e escrita atômica de JSON
│   ├── downloader.py                   # Motor Winget/Web/SHA256 e CLI standalone
│   ├── inventory.py                    # Catálogo, inventário de máquinas, WMI e parser de logs
│   ├── script_generator.py             # Gerador de scripts .ps1 (detecção AUTO) e launcher .bat
│   ├── server.py                       # Servidor HTTP local + SSE e API REST
│   ├── smb_client.py                   # Cliente SMB em memória via smbclient
│   ├── software_discovery.py           # Descoberta automática de Winget e GitHub Releases
│   ├── spreadsheet_parser.py           # Leitor nativo de planilhas .ods, .xlsx e .csv
│   └── state.py                        # Estado thread-safe, varredura SMB e downloads em lote
├── scripts/
│   └── instalar_softwares_base.ps1     # Script PowerShell base de referência
├── tests/
│   ├── test_inventory.py               # Testes de inventário, WMI, parser de log e JSON atômico
│   ├── test_script_generator.py        # Testes do gerador .ps1/.bat e detecção de engine
│   └── test_winget_discovery.py        # Testes do parser YAML Winget e inferência de flags
└── web/
    ├── favicon.svg                     # Favicon SVG adaptativo (claro/escuro)
    ├── index.html                      # Estrutura HTML da interface web
    ├── styles.css                      # Estilos minimalistas (fundo branco, texto preto)
    ├── app.js                          # Lógica do frontend (SSE, filtros, modais, drag-and-drop)
    └── assets/                         # Variações SVG da marca (ícone, horizontal e vertical)
```

## Testes

```bash
python3 -m unittest discover -s tests -v
```

## Segurança

* Credenciais SMB nunca são gravadas em disco, logs, variáveis de ambiente ou armazenamento do navegador.
* `config.local.json`, `data/catalogo_softwares.json`, `data/fleet.db`, `maquinas_status.json`, `output/`, planilhas (`.ods`, `.xlsx`, `.csv`) e logs estão listados no `.gitignore` para evitar exposição acidental de dados internos no Git.
