# Deploy do LabSync atrás do Apache (HTTPS)

O LabSync mantém estado em memória em um único processo (sessões de bancada, filas SSE em `/api/events`, sessões administrativas e cache anti-replay de nonces). Por isso, o modelo suportado com Apache é:

- **LabSync (Python)** rodando como serviço `systemd` escutando somente em `127.0.0.1:8765` com `--trust-proxy`.
- **Apache** na mesma máquina como **Proxy Reverso HTTPS** na raiz (`/`) de um VirtualHost dedicado.

> **Importante:** não publique o LabSync em subpasta (ex.: `https://servidor/labsync/`). As rotas da API, cookies e scripts do agente Windows esperam o serviço na raiz (`/`) de um VirtualHost ou IP.

---

## 1. Preparar diretório e usuário de serviço

```bash
sudo useradd --system --home-dir /opt/labsync --shell /usr/sbin/nologin labsync
sudo mkdir -p /opt/labsync
# Copie o repositório para /opt/labsync (ou faça git clone)
sudo chown -R labsync:labsync /opt/labsync
```

---

## 2. Configurar `config.local.json` e catálogo de softwares

Crie `/opt/labsync/config.local.json` a partir de `config.example.json` (e, se desejar personalizar os softwares antes de subir, copie `data/catalogo_softwares.example.json` para `data/catalogo_softwares.json`; caso contrário, o LabSync carrega o template automaticamente e cria `data/catalogo_softwares.json` na primeira edição pela interface):

```json
{
  "app_title": "LabSync — Laboratórios",
  "default_destino": "smb://192.168.0.10/Softwares/Instaladores",
  "scripts_share_subpath": "Scripts",
  "log_dir_windows": "C:\\Logs_Softwares",
  "default_profile": "lab_padrao",
  "default_machines": [],
  "server_url": "https://labsync.sua-rede.local",
  "server_ip": "192.168.0.50",
  "trust_proxy": true
}
```

- **`server_url`**: URL HTTPS exata usada pelo Apache (embutida nos scripts do agente e na Bancada).
- **`server_ip`** *(recomendado quando `server_url` usa domínio DNS)*: IPv4 privado deste servidor usado na regra de Firewall do Windows (`New-NetFirewallRule -RemoteAddress`) ao instalar o serviço `LabSyncAgent`. Se ficar vazio e `server_url` usar domínio, o instalador `.bat` resolve o IPv4 via DNS na hora da instalação.
- **`trust_proxy: true`**:
  - Desativa o bypass automático de autenticação para `127.0.0.1` (obrigatório quando o Apache está na mesma máquina).
  - Lê o IP real do cliente a partir do último salto de `X-Forwarded-For` enviado pelo Apache local (imune a cabeçalho forjado).
  - Respeita `X-Forwarded-Proto: https` (ativa `Secure` no cookie de sessão e valida esquema no anti-CSRF).

---

## 3. Instalar e iniciar o serviço `systemd`

```bash
sudo cp /opt/labsync/deploy/systemd/labsync.service /etc/systemd/system/labsync.service
sudo systemctl daemon-reload
sudo systemctl enable --now labsync
sudo systemctl status labsync
```

Para definir a **senha do operador TI** da aba **Frota** (salva somente o hash PBKDF2 em `data/fleet_admin.hash` com permissão `0600`, sem guardar texto puro nem persistir sessões):

```bash
sudo -u labsync python3 /opt/labsync/app.py --set-password
```

*(Caso não defina uma senha, o fallback continua sendo o token automático em `/opt/labsync/data/fleet_admin.token`.)*

---

## 4. Configurar o Apache com HTTPS

### Debian / Ubuntu

```bash
sudo a2enmod ssl proxy proxy_http headers rewrite
# Recomendado: garanta MPM event (em vez de prefork) para conexões SSE longas
sudo apache2ctl -M | grep mpm

sudo cp /opt/labsync/deploy/apache/labsync-ssl.conf /etc/apache2/sites-available/labsync-ssl.conf
# Edite ServerName, SSLCertificateFile e SSLCertificateKeyFile (e a restrição por VLAN, se desejar)
sudo nano /etc/apache2/sites-available/labsync-ssl.conf

sudo a2ensite labsync-ssl.conf
sudo apache2ctl configtest
sudo systemctl reload apache2
```

### RHEL / Rocky / AlmaLinux

- Copie `deploy/apache/labsync-ssl.conf` para `/etc/httpd/conf.d/labsync-ssl.conf`.
- Substitua `${APACHE_LOG_DIR}` por `/var/log/httpd`.
- Se o SELinux estiver ativo, libere conexões do Apache para o backend local:
  ```bash
  sudo setsebool -P httpd_can_network_connect 1
  ```
- Valide e recarregue:
  ```bash
  sudo httpd -t && sudo systemctl reload httpd
  ```

---

## 5. Certificado TLS nos PCs Windows (Agente e Bancada)

Como o Apache serve **HTTPS**:

- Se o certificado for emitido por uma **CA interna da instituição** (AD CS / OpenSSL) ou autoassinado, os PCs Windows precisam ter o certificado raiz da CA instalado em **Autoridades de Certificação Raiz Confiáveis** (`LocalMachine\Root`), via GPO ou na imagem base.
- Sem a CA confiável no Windows, `LabSyncAgent.ps1` e `irm https://.../bancada | iex` falharão na validação TLS.
- Os scripts PowerShell gerados pelo LabSync já ativam TLS 1.2 automaticamente para compatibilidade com Windows PowerShell 5.1.

---

## 6. Checklist rápido pós-deploy

1. Acesse `https://labsync.sua-rede.local/` no navegador.
2. Abra a aba **Frota** — o modal de autenticação deve exigir o token de `/opt/labsync/data/fleet_admin.token` (mesmo acessando do próprio servidor).
3. Verifique no DevTools (`Network`) se `/api/events` permanece aberto recebendo `event: ping` sem atraso e se o cookie `labsync_fleet_session` tem `HttpOnly; SameSite=Strict; Secure`.
4. Gere novamente o **Kit de Serviço Windows** na aba Frota para que `LabSyncAgent.ps1` e `Instalar_Servico_LabSync.bat` apontem para `https://...` e para o `server_ip` correto.
