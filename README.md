# Gerenciador de Softwares para Laboratórios

Interface web local (sem dependências Python externas) para baixar instaladores Windows x64 diretamente para um compartilhamento Samba (SMB) ou pasta local, gerar scripts de instalação automatizada de 1 clique (`.bat` + `.ps1`) e acompanhar quais softwares estão instalados por modelo de computador.

## Recursos

* **Zero dependências Python:** roda apenas com a biblioteca padrão do Python 3 (`ThreadingHTTPServer`, `zipfile`, `xml.etree`, `urllib`, `hashlib`, `subprocess`).
* **Totalmente customizável por ambiente:** basta criar um arquivo `config.local.json` (ignorado pelo Git) a partir de `config.example.json` para definir o endereço do seu servidor Samba, título, pasta de logs e lista inicial de modelos de computador.
* **Importação de planilhas (`.ods`, `.xlsx`, `.csv`):** arraste a lista de softwares dos professores para detectar automaticamente os itens no catálogo, remover duplicados e filtrar por modelo de máquina.
* **Descoberta automática de fontes:** ao cadastrar um novo software pelo nome, busca automaticamente o pacote oficial no **Winget** (`api.winget.run` + `microsoft/winget-pkgs`) ou **GitHub Releases**, inferindo padrão de arquivo e argumentos silenciosos.
* **Acesso direto ao Samba sem resquícios no PC:** autentica via `smbclient` usando pipe anônimo em memória (`/dev/fd/N`). Usuário e senha ficam **apenas na memória RAM** durante a sessão (sem gravar em disco, `localStorage`, `sessionStorage` ou cookies).
* **Links manuais memorizados:** softwares que exigem login ou não possuem link direto podem receber a URL pela interface; o link é salvo no catálogo e baixado direto para o destino.
* **Instalador Windows de 1 clique (`.bat` + `.ps1`):**
  * Eleva automaticamente como Administrador e conecta ao Samba com `/persistent:no` (desconectando ao final).
  * **Detecção automática de softwares já instalados** (Registro do Windows + caminhos de executáveis em `Program Files` e `AppData`).
  * **Cópia local 1 por 1** para `%TEMP%` com `Unblock-File`, progresso em MB/% e exclusão imediata após instalar (sem pop-ups de aviso de segurança de rede e mais rápido para arquivos grandes).
  * **Suporte a portáteis (`.zip`, `.rar`, `.7z`, `.jar`)** com configuração automática de `PATH`.
  * **Atalhos automáticos na Área de Trabalho Pública** (`C:\Users\Public\Desktop`) para aplicativos gráficos.
  * **Log completo** no diretório configurado em `log_dir_windows` (padrão `C:\Logs_Softwares\`) com resumo final e listagem de erros garantidos mesmo em caso de interrupção (`Ctrl+C`).
* **Tela Computadores:** matriz interativa **Softwares × Modelos de Máquinas** com marcação manual, registro de erros/motivos, geração de `.bat + .ps1` apenas dos faltantes de um modelo e endpoint `POST /api/machines/report` com identificação automática de hardware via WMI (`Win32_ComputerSystem`).

## Pré-requisitos

* **No Linux (servidor da interface web):**
  * Python 3.10+
  * `smbclient` instalado (para acesso direto a destinos `smb://...`)
* **Nas estações Windows (execução da instalação):**
  * Windows 10 ou 11 com PowerShell 5.1+

## Configuração para o seu ambiente

1. Copie o modelo de configuração:
```bash
cp config.example.json config.local.json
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
├── app.py                        # Servidor web HTTP + SSE, gerador .ps1/.bat e APIs
├── baixar_softwares_2027_v2.py   # Motor de resolução Winget/Web, SHA256 e CLI standalone
├── smb_client.py                 # Cliente SMB direto via smbclient com credenciais em memória
├── software_discovery.py         # Descoberta automática de Winget IDs e GitHub Releases
├── spreadsheet_parser.py         # Leitor nativo de planilhas .ods, .xlsx e .csv
├── catalogo_softwares.json       # Catálogo unificado de softwares
├── config.example.json           # Modelo de configuração customizável (copie para config.local.json)
├── instalar_softwares_2027.ps1   # Script PowerShell base
├── guia_de_download_e_instala_o.md
└── static/
    └── index.html                # Interface web minimalista (Flaticon UIcons Solid)
```

## Segurança

* Credenciais SMB nunca são gravadas em disco, logs, variáveis de ambiente ou armazenamento do navegador.
* `config.local.json`, planilhas (`.ods`, `.xlsx`, `.csv`), scripts gerados por perfil, logs e o inventário local (`maquinas_status.json`) estão listados no `.gitignore` para evitar exposição acidental de dados internos no Git.
