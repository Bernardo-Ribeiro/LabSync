# Automação de Softwares — Laboratórios

Este repositório organiza os scripts para **baixar** os instaladores homologados (no Linux) e **instalar** tudo nas estações Windows de forma automatizada, evitando clicar em dezenas de assistentes *Next → Next → Finish* em cada máquina.

## Estrutura de Pastas

Mantenha os arquivos organizados no compartilhamento de rede (Samba) seguindo este padrão:

```text
\\SERVIDOR\Softwares\   (smb://SERVIDOR/Softwares/)
├── Scripts/
│   ├── baixar_softwares_2027_v2.py       # Script Linux para download
│   ├── instalar_softwares_2027.ps1       # Script Windows para instalação
│   └── guia_de_download_e_instala_o.md   # Guia de uso
└── Instaladores/                         # Pasta onde os .exe/.msi/.zip/.jar ficam salvos
```

## Passo 1: Baixar os Instaladores (no Linux)

O script em Python consulta os repositórios oficiais (via manifestos do *Winget* e páginas dos fabricantes), valida a integridade (`SHA256`) e salva tudo diretamente no compartilhamento configurado em `config.local.json` (ex.: `smb://SERVIDOR/Softwares/Instaladores`), resolvendo automaticamente a montagem CIFS ou GVFS ativa no sistema.

### Como executar

No terminal do Linux, rode o script (ele lê automaticamente `default_destino` de `config.local.json` ou `SMB_DESTINO_PADRAO`):

```bash
python3 baixar_softwares_2027_v2.py
```

*(Caso o compartilhamento ainda não esteja montado no Linux, o script tenta montar via `gio mount "smb://SERVIDOR/Softwares"`. Se preferir informar outro destino, use `--destino "smb://SERVIDOR/Softwares/Instaladores"` ou um caminho local.)*

### O que você precisa saber

* **Não duplica arquivos:** Antes de baixar qualquer programa, o script verifica se já existe um instalador dele na pasta (inclusive arquivos com prefixo numérico como `2.android-studio-...`). Se existir, ele preserva o arquivo atual e pula o download.
* **Forçar atualização:** Caso queira baixar versões novas ignorando arquivos antigos na pasta, adicione `--forcar-atualizacao` ao comando.
* **Itens manuais:** Softwares que exigem login ou licença (como *AutoCAD*, *Cisco Packet Tracer*, *LOGO! Soft Comfort*, *Zelio Soft 2*, *Master Tool IEC* e *Quartus II*) não podem ser baixados automaticamente. Ao final, abra o arquivo `relatorio_downloads_2027.txt` gerado dentro da pasta de destino para ver exatamente quais itens precisam ser baixados pelo navegador.
* **Limite da API do GitHub:** O script faz cerca de 35 consultas por execução (dentro do limite gratuito de 60/hora). Se precisar rodar várias vezes seguidas na mesma hora, defina um token antes:

```bash
export GITHUB_TOKEN="seu_token_aqui"
```

## Passo 2: Instalar nas Estações (no Windows)

Com a pasta de instaladores preenchida na rede, vá até a máquina Windows que será configurada.

### Como executar

1. Clique no **Menu Iniciar**, digite `PowerShell`, clique com o botão direito e escolha **Executar como administrador**.
2. Execute os comandos abaixo (substituindo `\\SERVIDOR\Softwares` pelo endereço do seu Samba):

```powershell
Set-ExecutionPolicy -Scope Process -ExecutionPolicy Bypass -Force
& "\\SERVIDOR\Softwares\Scripts\instalar_softwares_2027.ps1" -PastaInstaladores "\\SERVIDOR\Softwares\Instaladores"
```

### O que o script faz automaticamente

A instalação acontece em **3 fases**, respeitando a ordem de dependência entre os programas:

1. **Fase 1 — Portáteis e Variáveis de Ambiente (`PATH`):**
   Extrai os pacotes sem instalador (`PHP`, `Flutter`, `ZoomIt` e `BrModelo`) para `C:\` e os adiciona automaticamente ao `PATH` do Windows.
2. **Fase 2 — Instalação Silenciosa (~38 programas):**
   Instala um por um em segundo plano, sem abrir janelas. Runtimes como *Java* e *PHP* são instalados primeiro para que ferramentas dependentes (*NetBeans*, *ArgoUML*, *Composer*) funcionem sem erro.
3. **Fase 3 — Instaladores com Configuração Manual:**
   Somente no final, o script abre um por um os instaladores que exigem tela de configuração, drivers específicos ou chave de licença (*Packet Tracer*, *AutoCAD*, *DIALux*, CLPs, etc.).
   *(Se quiser rodar apenas a parte automática e deixar os manuais para depois, adicione `-PularInterativos` ao comando).*

### Dica: Salvando opções personalizadas de um instalador

Se algum instalador baseado em *Inno Setup* (como **Git**, **VS Code** ou **Composer**) precisar de caixas específicas marcadas durante a instalação:

1. Em uma máquina modelo, instale-o manualmente gravando suas escolhas:

```powershell
.\Git-2.47.0-64-bit.exe /SAVEINF="C:\git_config.inf"
```

2. Copie o arquivo `.inf` para a pasta `Scripts` e altere a linha correspondente no `instalar_softwares_2027.ps1` para usar `/LOADINF="\\SERVIDOR\Softwares\Scripts\git_config.inf"`. Nas próximas máquinas, ele repetirá suas escolhas silenciosamente.

## Passo 3: Conferência Final

1. **Reinicie o computador** ao término do script para aplicar todas as variáveis de ambiente (`PATH`), serviços de banco de dados e drivers (*VirtualBox* / *Docker*).
2. Abra um novo terminal (`cmd` ou `PowerShell`) e valide se as ferramentas de linha de comando respondem:

```powershell
java -version; node -v; git --version; php -v; composer --version; flutter --version
```

3. Caso algum programa não tenha sido instalado, consulte o arquivo de log gerado automaticamente em:

```text
%TEMP%\instalacao_lab_2027_AAAAMMDD_HHMMSS.log
```