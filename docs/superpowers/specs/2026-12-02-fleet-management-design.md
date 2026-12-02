# LabSync Fleet Management — Arquitetura, Segurança (STRIDE) e Plano Técnico

**Data:** 2026-12-02  
**Escopo:** Gerenciamento de frota (~200+ PCs Windows no campus), hierarquia de salas/setores com herança de softwares, filtragem e paginação server-side (SQLite nativo), protocolo híbrido de baixo tráfego (Boot Check-in + `WAKE` assinado via HMAC-SHA256) e gerador de serviço Windows para imagens.

## 1. Restrições Globais
- **Zero dependências Python externas:** apenas biblioteca padrão do Python 3.10+ (`sqlite3`, `hmac`, `hashlib`, `ipaddress`, `csv`, `secrets`, `urllib`, `threading`).
- **Zero sobrecarga na rede em repouso:** sem polling contínuo de 2s para 200 PCs; comunicação em duas marchas (dormente → ao vivo somente durante instalação).
- **Segurança por projeto (STRIDE):** nenhum segredo no Git, SQL 100% parametrizado, verificação HMAC-SHA256 com janela anti-replay (`±60s`) + nonce, firewall Windows restrito ao IP do servidor LabSync, validação anti-SSRF nos endereços de wake e log de auditoria.
- **Compatibilidade total:** mantém intactas todas as rotas, catálogo JSON (`data/catalogo_softwares.json`), aba *Downloads e Scripts*, *Computadores* e *Bancada*.

## 2. Modelagem de Ameaças (STRIDE)

| Ameaça | Superfície / Cenário | Mitigação implementada |
|---|---|---|
| **Spoofing** | Aluno envia `POST /wake` para um PC do laboratório ou forja check-in de outro computador | Assinatura obrigatória `HMAC-SHA256(secret, ts.nonce.body)` nos dois sentidos (`X-LabSync-Timestamp`, `X-LabSync-Nonce`, `X-LabSync-Signature`) + `hmac.compare_digest` + regra de Firewall Windows aceitando entrada apenas do IP do servidor LabSync |
| **Tampering** | SQL injection em filtros de busca/sala ou corrupção em escritas concorrentes | Consultas SQLite 100% parametrizadas (`?`), modo `WAL` + `busy_timeout`, validação de schemas/enums na borda HTTP |
| **Repudiation** | Disparo de instalação em massa sem rastro | Tabela `audit_log` gravando timestamp, ação, alvo, origem e detalhes |
| **Information Disclosure** | Vazamento do segredo HMAC ou inventário institucional no Git / respostas da API | `data/fleet.secret` (`chmod 0600`) e `data/fleet.db*` no `.gitignore`; segredo nunca aparece em logs nem em endpoints de leitura de estado; respostas de erro genéricas sem stack traces |
| **Denial of Service** | 200 PCs ligando juntos após queda de energia ou baixando instaladores ao mesmo tempo | Jitter aleatório no boot (15–90s), envio de inventário condicional por hash SHA256, limite de paginação (`page_size <= 100`) e fila de concorrência configurável (`max_concurrent`, padrão 5) |
| **Elevation of Privilege / SSRF** | Operador ou payload malicioso tentando disparar `POST /wake` para `127.0.0.1`, metadata `169.254.169.254` ou hosts externos | Validação estrita com `ipaddress`: aceita apenas IPv4 privado/LAN (`is_private` e não `is_loopback`/`is_link_local`/`is_multicast`) + porta `1024..65535` |

## 3. Modelo de Dados (`data/fleet.db` — SQLite WAL)
- `locations(id, parent_id, name, kind, description, created_at, updated_at)` — árvore `global → category → room`.
- `location_softwares(location_id, software_id, mode)` — `mode ∈ ('include', 'exclude')`.
- `fleet_machines(id, smbios_uuid, hostname, mac_address, ip_address, agent_port, location_id, manufacturer, hardware_model, os_caption, status, inventory_hash, last_boot_at, last_seen_at, notes, created_at, updated_at)`.
- `machine_software_overrides(machine_id, software_id, mode)` — exceções por máquina.
- `machine_installed(machine_id, software_id, status, detail, updated_at)` — estado real reportado.
- `fleet_deployments(id, name, scope_type, scope_id, max_concurrent, status, created_at, finished_at)` e `fleet_deployment_targets(deployment_id, machine_id, software_ids_json, status, workbench_job_id, error, updated_at)`.
- `audit_log(id, ts, actor, action, target_type, target_id, details, source_ip)`.

## 4. Herança de Softwares
Para qualquer máquina `M` localizada em `Global → Categoria C → Sala R`:
1. Inicia com conjunto vazio `S = set()`.
2. Aplica regras de `Global` (`include` adiciona, `exclude` remove).
3. Aplica regras de `C` (se existir).
4. Aplica regras de `R` (se existir).
5. Aplica `machine_software_overrides` de `M`.

Retorna o conjunto efetivo, a origem de cada software e o diagnóstico de conformidade (`compliant`, `missing`, `errors`).

## 5. Estrutura de Módulos
- `labsync/fleet_security.py`: gestão do segredo HMAC (`0600`), assinatura/verificação com anti-replay e cache de nonces, validação anti-SSRF de IP/porta, sanitização de entrada.
- `labsync/fleet_db.py`: camada SQLite WAL, árvore hierárquica, herança de softwares, consultas filtradas/paginadas server-side, importador CSV do OCS Inventory e auditoria.
- `labsync/fleet_dispatcher.py`: fila controlada de concorrência + disparo `POST /wake` assinado + integração com `WORKBENCH` ao vivo.
- `labsync/fleet_windows_service.py`: gerador do pacote de serviço Windows (`LabSyncAgent.ps1`, `Instalar_Servico_LabSync.bat`, `Desinstalar_Servico_LabSync.bat`) pronto para embarcar em imagens Sysprep/Clonezilla (identidade por SMBIOS UUID + jitter + hash de inventário + firewall restrito ao IP do servidor).
- `labsync/server.py`: endpoints `/api/fleet/*` + headers de segurança HTTP.
- `web/index.html`, `web/styles.css`, `web/app.js`: aba **Frota** com navegação hierárquica, filtros server-side paginados, edição de perfis herdados, disparo em lote por sala, importação CSV do OCS e download do kit de serviço Windows.
