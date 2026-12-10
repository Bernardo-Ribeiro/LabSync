let CATALOGO = [];
let ITEMS = {};
let SELECTED = new Set();
let LAST_SHEET = null;
let ACTIVE_MACHINE = "TODAS";
let IS_RUNNING = false;
let PENDING_SMB_ACTION = null;
let MAQUINAS = [];
let INSTALACOES = {};
let TELA_ATUAL = "downloads";
let APP_TITLE = "Gerenciador de Softwares";
let DEFAULT_PROFILE = "lab_padrao";
let SCRIPTS_SUBPATH = "Scripts";
let SMB_AUTHENTICATED = false;
let WORKBENCH = { sessions: [], jobs: [], online_count: 0, server_url: "", is_network_exposed: true };
let WB_ACTIVE_JOB_ID = "";
let WB_MODAL_SESSION_ID = "";
let WB_MODAL_SELECTED = new Set();
let WB_LAST_MANUAL_KEY = "";

function toast(msg, icon = "fi-sr-check") {
  const stack = document.getElementById("toast-stack");
  const el = document.createElement("div");
  el.className = "toast";
  el.innerHTML = `<i class="fi ${icon}"></i><span>${escapeHtml(msg)}</span>`;
  stack.appendChild(el);
  setTimeout(() => {
    el.classList.add("leaving");
    setTimeout(() => el.remove(), 200);
  }, 2800);
}

async function carregarEstadoInicial() {
  const resp = await fetch("/api/state");
  const data = await resp.json();
  CATALOGO = data.catalogo || [];
  ITEMS = data.items || {};
  IS_RUNNING = !!data.is_running;
  if (data.app_title) {
    APP_TITLE = data.app_title;
    document.title = APP_TITLE;
    const h1Title = document.getElementById("app-title");
    if (h1Title) h1Title.textContent = APP_TITLE;
  }
  if (data.default_profile) {
    DEFAULT_PROFILE = data.default_profile;
    const pInput = document.getElementById("ps1-perfil");
    if (pInput) pInput.value = DEFAULT_PROFILE;
    const batHint = document.getElementById("bat-name-hint");
    if (batHint) batHint.textContent = `instalar_softwares_${DEFAULT_PROFILE}.bat`;
  }
  if (data.scripts_share_subpath) {
    SCRIPTS_SUBPATH = data.scripts_share_subpath;
    const sHint = document.getElementById("scripts-dir-hint");
    if (sHint) sHint.textContent = SCRIPTS_SUBPATH;
  }
  document.getElementById("destino-input").value = data.destino_config || "";
  atualizarStatusSmb(!!data.smb_authenticated, data.smb_username || "");
  atualizarStatusDestino(data.destino_resolvido, data.destino_erro);
  popularCategorias();

  if (SELECTED.size === 0) {
    CATALOGO.forEach(sw => SELECTED.add(sw.id));
  }

  const logBox = document.getElementById("log-box");
  logBox.textContent = (data.logs || []).join("\n");
  logBox.scrollTop = logBox.scrollHeight;

  atualizarBotoesExecucao();
  renderTabela();
  carregarMaquinas();
  carregarBancada();
  conectarSSE();

  if (!IS_RUNNING) {
    verificarDestino();
  }
}

function popularCategorias() {
  const cats = [...new Set(CATALOGO.map(c => c.categoria))];
  const opts = '<option value="todas">Todas as categorias</option>' +
    cats.map(c => `<option value="${escapeHtml(c)}">${escapeHtml(c)}</option>`).join("");
  document.getElementById("filter-cat").innerHTML = opts;
  const mqCat = document.getElementById("mq-filter-cat");
  if (mqCat) mqCat.innerHTML = opts;
}

function conectarSSE() {
  const evt = new EventSource("/api/events");
  evt.addEventListener("item", (e) => {
    const st = JSON.parse(e.data);
    ITEMS[st.id] = st;
    atualizarLinha(st.id);
    atualizarResumo();
  });
  evt.addEventListener("log", (e) => {
    const { line } = JSON.parse(e.data);
    const box = document.getElementById("log-box");
    box.textContent += (box.textContent ? "\n" : "") + line;
    box.scrollTop = box.scrollHeight;
  });
  evt.addEventListener("status", (e) => {
    const d = JSON.parse(e.data);
    if (typeof d.is_running === "boolean") {
      IS_RUNNING = d.is_running;
      atualizarBotoesExecucao();
    }
    if ("smb_authenticated" in d) {
      atualizarStatusSmb(!!d.smb_authenticated, d.smb_username || "");
    }
    if ("destino_resolvido" in d || "destino_erro" in d) {
      atualizarStatusDestino(d.destino_resolvido, d.destino_erro);
    }
  });
  evt.addEventListener("auth_required", (e) => {
    const d = JSON.parse(e.data || "{}");
    abrirModalSmbAuth({ type: "scan" }, d.error || "");
  });
  evt.addEventListener("machine_update", (e) => {
    const d = JSON.parse(e.data || "{}");
    if (d.maquinas) MAQUINAS = d.maquinas;
    if (d.instalacoes) INSTALACOES = d.instalacoes;
    popularFiltroMaquinas();
    renderMatrizMaquinas();
    if (TELA_ATUAL === "bancada") renderBancada();
  });
  evt.addEventListener("workbench_update", (e) => {
    const d = JSON.parse(e.data || "{}");
    aplicarEstadoBancada(d);
  });
  evt.addEventListener("fleet_update", () => {
    if (TELA_ATUAL === "frota" && typeof carregarFrota === "function") {
      carregarFrota(false);
    }
    if (typeof atualizarPerfilMaquinaAberto === "function") {
      atualizarPerfilMaquinaAberto();
    }
  });
  evt.addEventListener("fleet_log", (e) => {
    const d = JSON.parse(e.data || "{}");
    if (d.line && typeof appendFleetLog === "function") {
      appendFleetLog(d.line);
    }
  });
}

function atualizarStatusDestino(resolvido, erro) {
  const el = document.getElementById("destino-status");
  if (erro) {
    el.innerHTML = `<span style="color:var(--red)"><i class="fi fi-sr-exclamation"></i> ${escapeHtml(erro.split("\n")[0])}</span>`;
  } else if (resolvido) {
    el.innerHTML = `<span style="color:var(--green)"><i class="fi fi-sr-check"></i> Caminho resolvido: <code>${escapeHtml(resolvido)}</code></span>`;
  } else {
    el.textContent = "Clique em Verificar para checar quais instaladores já existem no destino.";
  }
}

function atualizarBotoesExecucao() {
  document.getElementById("btn-dl-sel").disabled = IS_RUNNING;
  document.getElementById("btn-dl-miss").disabled = IS_RUNNING;
  document.getElementById("btn-scan").disabled = IS_RUNNING;
  document.getElementById("btn-refresh").disabled = IS_RUNNING;
  document.getElementById("btn-cancel").disabled = !IS_RUNNING;
}

function statusMeta(st) {
  const map = {
    existente: ["Na pasta", "b-existente", "fi-sr-check"],
    ok: ["Baixado", "b-ok", "fi-sr-check"],
    baixando: ["Baixando", "b-baixando", "fi-sr-arrow-small-down"],
    resolvendo: ["Consultando", "b-resolvendo", "fi-sr-refresh"],
    manual: ["Manual", "b-manual", "fi-sr-exclamation"],
    falha: ["Falha", "b-falha", "fi-sr-cross-small"],
    pendente: ["Faltante", "b-pendente", ""],
  };
  return map[st] || ["Faltante", "b-pendente", ""];
}

function filtrarLista() {
  const q = document.getElementById("search-input").value.trim().toLowerCase();
  const fst = document.getElementById("filter-status").value;
  const fcat = document.getElementById("filter-cat").value;

  return CATALOGO.filter(sw => {
    const st = ITEMS[sw.id] || { status: "pendente" };
    if (q && !sw.nome.toLowerCase().includes(q) && !(sw.aliases || []).some(a => a.includes(q))) {
      return false;
    }
    if (fcat !== "todas" && sw.categoria !== fcat) return false;
    if (fst === "selecionados" && !SELECTED.has(sw.id)) return false;
    if (fst === "faltantes" && ["existente", "ok"].includes(st.status)) return false;
    if (fst === "andamento" && !["baixando", "resolvendo"].includes(st.status)) return false;
    if (!["todos", "selecionados", "faltantes", "andamento"].includes(fst) && st.status !== fst) return false;
    return true;
  });
}

function toggleFiltroStatDownload(filtro) {
  const sel = document.getElementById("filter-status");
  if (!sel) return;
  sel.value = (filtro === "todos" || sel.value === filtro) ? "todos" : filtro;
  renderTabela();
}

function sincronizarStatsDownload() {
  const atual = document.getElementById("filter-status")?.value || "todos";
  document.querySelectorAll("[data-dl-filter]").forEach(el => {
    const ativo = el.dataset.dlFilter === atual;
    el.classList.toggle("active", ativo);
    el.setAttribute("aria-pressed", ativo ? "true" : "false");
  });
}

function toggleFiltroStatMaquina(filtro) {
  const sel = document.getElementById("mq-filter-status");
  if (!sel) return;
  sel.value = (filtro === "todos" || sel.value === filtro) ? "todos" : filtro;
  renderMatrizMaquinas();
}

function sincronizarStatsMaquina() {
  const atual = document.getElementById("mq-filter-status")?.value || "todos";
  document.querySelectorAll("[data-mq-filter]").forEach(el => {
    const ativo = el.dataset.mqFilter === atual && atual !== "todos";
    el.classList.toggle("active", ativo);
    el.setAttribute("aria-pressed", ativo ? "true" : "false");
  });
}

function atualizarMasterCheckbox(lista = filtrarLista()) {
  const master = document.getElementById("chk-master");
  if (!master) return;
  if (!lista.length) {
    master.checked = false;
    master.indeterminate = false;
    return;
  }
  const marcados = lista.filter(sw => SELECTED.has(sw.id)).length;
  master.checked = marcados === lista.length;
  master.indeterminate = marcados > 0 && marcados < lista.length;
}

function resetarFiltrosTabela() {
  document.getElementById("search-input").value = "";
  document.getElementById("filter-status").value = "todos";
  document.getElementById("filter-cat").value = "todas";
  renderTabela();
}

let DL_SORT = { by: "", dir: "asc" };
let MQ_SORT_DIR = "asc";

function ordenarTabelaDownloads(col) {
  if (DL_SORT.by === col) {
    DL_SORT.dir = DL_SORT.dir === "asc" ? "desc" : "asc";
  } else {
    DL_SORT.by = col;
    DL_SORT.dir = col === "progresso" ? "desc" : "asc";
  }
  renderTabela();
}

function atualizarCabecalhosOrdenacaoDownloads() {
  document.querySelectorAll("button[data-dl-sort]").forEach(btn => {
    const col = btn.dataset.dlSort;
    const isSorted = DL_SORT.by === col;
    btn.classList.toggle("sorted", isSorted);
    const arrow = btn.querySelector(".sort-arrow");
    if (arrow) arrow.textContent = isSorted ? (DL_SORT.dir === "asc" ? "↑" : "↓") : "↕";
    const th = btn.closest("th");
    if (th) th.setAttribute("aria-sort", isSorted ? (DL_SORT.dir === "asc" ? "ascending" : "descending") : "none");
  });
}

function ordenarListaDownloads(lista) {
  if (!DL_SORT.by) return lista;
  const mul = DL_SORT.dir === "desc" ? -1 : 1;
  const stOrder = { falha: 0, baixando: 1, resolvendo: 2, pendente: 3, manual: 4, ok: 5, existente: 6 };
  return [...lista].sort((a, b) => {
    const sa = ITEMS[a.id] || { status: "pendente", progress_pct: 0, filename: "" };
    const sb = ITEMS[b.id] || { status: "pendente", progress_pct: 0, filename: "" };
    let cmp = 0;
    if (DL_SORT.by === "nome") {
      cmp = (a.nome || "").localeCompare(b.nome || "", "pt-BR", { sensitivity: "base" });
    } else if (DL_SORT.by === "categoria") {
      cmp = (a.categoria || "").localeCompare(b.categoria || "", "pt-BR", { sensitivity: "base" })
        || (a.fase_ps1 || "").localeCompare(b.fase_ps1 || "");
    } else if (DL_SORT.by === "status") {
      cmp = (stOrder[sa.status] ?? 9) - (stOrder[sb.status] ?? 9);
    } else if (DL_SORT.by === "progresso") {
      cmp = Number(sa.progress_pct || 0) - Number(sb.progress_pct || 0);
    } else if (DL_SORT.by === "arquivo") {
      cmp = (sa.filename || sa.message || "").localeCompare(sb.filename || sb.message || "", "pt-BR", { sensitivity: "base" });
    }
    if (cmp === 0) cmp = (a.nome || "").localeCompare(b.nome || "", "pt-BR", { sensitivity: "base" });
    return cmp * mul;
  });
}

function renderTabela() {
  const tbody = document.getElementById("tbody-softwares");
  const lista = ordenarListaDownloads(filtrarLista());
  atualizarCabecalhosOrdenacaoDownloads();
  if (lista.length === 0) {
    tbody.innerHTML = `
      <tr>
        <td colspan="7" style="text-align:center; padding:28px 16px; color:var(--text-muted);">
          <div style="margin-bottom:10px;">Nenhum software visível com os filtros atuais.</div>
          <button class="btn-sm" onclick="resetarFiltrosTabela()"><i class="fi fi-sr-refresh"></i> Mostrar todos os softwares</button>
        </td>
      </tr>
    `;
  } else {
    tbody.innerHTML = lista.map(sw => criarLinhaHtml(sw)).join("");
  }
  atualizarMasterCheckbox(lista);
  atualizarResumo();
  sincronizarStatsDownload();
}

function criarLinhaHtml(sw) {
  const st = ITEMS[sw.id] || { status: "pendente", progress_pct: 0, message: "" };
  const [label, cls, icon] = statusMeta(st.status);
  const iconHtml = icon ? `<i class="fi ${icon}"></i>` : "";
  const checked = SELECTED.has(sw.id) ? "checked" : "";
  const pct = st.progress_pct || 0;
  const fillCls = st.status === "falha" ? "err" : (["ok", "existente"].includes(st.status) ? "done" : "");
  const linkHtml = st.resolved_url
    ? `<a href="${escapeHtml(st.resolved_url)}" target="_blank" rel="noopener" title="Abrir link"><i class="fi fi-sr-link-alt"></i></a>`
    : "";
  const shaBadge = st.sha256_ok ? ` <span class="badge b-ok"><i class="fi fi-sr-shield-check"></i> SHA256</span>` : "";

  return `
    <tr id="row-${sw.id}">
      <td><input type="checkbox" ${checked} onchange="toggleSelect('${sw.id}', this.checked)" /></td>
      <td>
        <div style="font-weight:500;">${escapeHtml(sw.nome)}</div>
        ${sw.winget_id ? `<div class="small" style="margin-top:2px;"><code>${escapeHtml(sw.winget_id)}</code></div>` : ""}
      </td>
      <td>
        <div>${escapeHtml(sw.categoria)}</div>
        <div class="small">Fase: ${escapeHtml(sw.fase_ps1)}</div>
      </td>
      <td><span class="badge ${cls}">${iconHtml}${label}</span>${shaBadge}</td>
      <td class="tabular">
        <div class="progress-bar"><div class="progress-fill ${fillCls}" style="width:${pct}%"></div></div>
        <div class="small" style="margin-top:3px;">${pct}% ${st.total_mb ? `(${st.downloaded_mb || 0}/${st.total_mb} MB)` : (st.file_size_mb ? `(${st.file_size_mb} MB)` : "")}</div>
      </td>
      <td>
        <div class="small" style="color:var(--text); font-weight:500;">${escapeHtml(st.filename || "")}</div>
        <div class="small">${escapeHtml(st.message || sw.nota || "")}</div>
      </td>
      <td>
        <div class="row" style="gap:6px;">
          <button type="button" class="btn-sm" onclick="baixarUm('${sw.id}')" title="Baixar apenas este"><i class="fi fi-sr-download" aria-hidden="true"></i></button>
          <button type="button" class="btn-sm" onclick="selecionarArquivoUploadSoftware('${sw.id}')" title="Enviar arquivo local (.rar/.zip/.7z/.exe/.msi) para o Samba e registrar como instalador/portátil"><i class="fi fi-sr-upload" aria-hidden="true"></i></button>
          <button type="button" class="btn-sm" onclick="abrirModalLink('${sw.id}')" title="Informar ou editar link de download"><i class="fi fi-sr-link-alt" aria-hidden="true"></i></button>
          <button type="button" class="btn-sm" onclick="abrirModalEditarSoftware('${sw.id}')" title="Editar comandos silenciosos, detecção e fonte"><i class="fi fi-sr-settings" aria-hidden="true"></i></button>
        </div>
      </td>
    </tr>
  `;
}

function atualizarLinha(swId) {
  const row = document.getElementById(`row-${swId}`);
  if (!row) return;
  const sw = CATALOGO.find(x => x.id === swId);
  if (!sw) return;
  row.outerHTML = criarLinhaHtml(sw);
}

function atualizarResumo() {
  let ex = 0, ok = 0, dl = 0, man = 0, err = 0;
  CATALOGO.forEach(sw => {
    const s = (ITEMS[sw.id] || {}).status || "pendente";
    if (s === "existente") ex++;
    else if (s === "ok") ok++;
    else if (s === "baixando" || s === "resolvendo") dl++;
    else if (s === "manual") man++;
    else if (s === "falha") err++;
  });
  document.getElementById("st-total").textContent = CATALOGO.length;
  document.getElementById("st-ex").textContent = ex;
  document.getElementById("st-ok").textContent = ok;
  document.getElementById("st-dl").textContent = dl;
  document.getElementById("st-man").textContent = man;
  document.getElementById("st-err").textContent = err;
}

function toggleSelect(id, val) {
  if (val) SELECTED.add(id);
  else SELECTED.delete(id);
  atualizarMasterCheckbox();
  atualizarResumo();
}

function selecionarTodosVisiveis(val) {
  const fst = document.getElementById("filter-status");
  if (fst.value === "selecionados" && (!val || filtrarLista().length === 0)) {
    // Evita que a tabela inteira desapareça ao desmarcar todos ou fique presa vazia ao marcar
    fst.value = "todos";
  }
  filtrarLista().forEach(sw => {
    if (val) SELECTED.add(sw.id);
    else SELECTED.delete(sw.id);
  });
  renderTabela();
}

function atualizarStatusSmb(autenticado, usuario) {
  SMB_AUTHENTICATED = !!autenticado;
  const badge = document.getElementById("smb-session-badge");
  const btnAuth = document.getElementById("btn-smb-auth");
  const btnLogout = document.getElementById("btn-smb-logout");
  const wbBtnAuth = document.getElementById("wb-btn-smb-auth");
  if (autenticado) {
    badge.className = "badge b-ok";
    badge.innerHTML = `<i class="fi fi-sr-unlock"></i> TI: ${escapeHtml(usuario)}`;
    btnAuth.style.display = "none";
    btnLogout.style.display = "inline-flex";
    if (wbBtnAuth) wbBtnAuth.style.display = "none";
  } else {
    badge.className = "badge b-pendente";
    badge.innerHTML = `<i class="fi fi-sr-lock"></i> SMB não autenticado`;
    btnAuth.style.display = "inline-flex";
    btnLogout.style.display = "none";
    if (wbBtnAuth) wbBtnAuth.style.display = "inline-flex";
  }
}

function abrirModalSmbAuth(pendingAction, erroMsg = "") {
  PENDING_SMB_ACTION = pendingAction;
  document.getElementById("smb-auth-target").textContent = document.getElementById("destino-input").value.trim();
  const errBox = document.getElementById("smb-auth-err");
  if (erroMsg) {
    errBox.textContent = erroMsg;
    errBox.style.display = "flex";
  } else {
    errBox.style.display = "none";
  }
  document.getElementById("smb-pass").value = "";
  const dlg = document.getElementById("modal-smb-auth");
  if (!dlg.open) dlg.showModal();
  setTimeout(() => {
    const u = document.getElementById("smb-user");
    (u.value ? document.getElementById("smb-pass") : u).focus();
  }, 40);
}

function fecharModalSmbAuth() {
  document.getElementById("smb-pass").value = "";
  PENDING_SMB_ACTION = null;
  document.getElementById("modal-smb-auth").close();
}

async function enviarAuthSmb() {
  const btn = document.getElementById("btn-smb-submit");
  const errBox = document.getElementById("smb-auth-err");
  const destino = document.getElementById("destino-input").value.trim();
  const username = document.getElementById("smb-user").value.trim();
  const password = document.getElementById("smb-pass").value;

  btn.disabled = true;
  errBox.style.display = "none";
  try {
    const resp = await fetch("/api/smb/auth", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ destino, username, password }),
    });
    const data = await resp.json();
    if (!resp.ok || !data.ok) {
      errBox.textContent = data.error || "Falha na autenticação.";
      errBox.style.display = "flex";
      return;
    }
    atualizarStatusSmb(true, data.smb_username || username);
    const acao = PENDING_SMB_ACTION;
    PENDING_SMB_ACTION = null;
    document.getElementById("modal-smb-auth").close();
    toast(`Conectado como ${data.smb_username || username}`, "fi-sr-unlock");

    if (acao && acao.type === "scan") {
      await verificarDestino();
    } else if (acao && acao.type === "download") {
      await iniciarDownloadCustom(acao.ids);
    } else if (acao && acao.type === "workbench_install") {
      await dispararJobBancada(acao.payload);
    } else if (acao && acao.type === "workbench_save_bat") {
      await salvarLauncherBancadaSmb();
    } else if (acao && acao.type === "workbench_only") {
      await verificarDestino();
    } else if (acao && acao.type === "fleet_deploy_preview" && typeof recarregarModalDeployFrota === "function") {
      await recarregarModalDeployFrota();
    } else if (acao && acao.type === "upload_installer") {
      await enviarArquivoSoftware(acao.swId, acao.file);
    } else {
      await verificarDestino();
    }
  } finally {
    document.getElementById("smb-pass").value = "";
    btn.disabled = false;
  }
}

async function encerrarSessaoSmb() {
  await fetch("/api/smb/logout", { method: "POST" });
  atualizarStatusSmb(false, "");
  document.getElementById("smb-user").value = "";
  document.getElementById("smb-pass").value = "";
  toast("Sessão SMB encerrada da memória", "fi-sr-lock");
}

async function atualizarTudo() {
  if (TELA_ATUAL === "frota" && typeof carregarFrota === "function") {
    const btnRefresh = document.getElementById("btn-refresh");
    if (btnRefresh) btnRefresh.disabled = true;
    try {
      await carregarFrota(false);
      toast("Lista de máquinas dos laboratórios atualizada.");
    } finally {
      if (btnRefresh) btnRefresh.disabled = false;
    }
    return;
  }
  await verificarDestino();
  const resp = await fetch("/api/state");
  const data = await resp.json();
  CATALOGO = data.catalogo || CATALOGO;
  ITEMS = data.items || ITEMS;
  popularCategorias();
  renderTabela();
}

async function verificarDestino() {
  const btnRefresh = document.getElementById("btn-refresh");
  const btnScan = document.getElementById("btn-scan");
  if (btnRefresh) btnRefresh.disabled = true;
  if (btnScan) btnScan.disabled = true;
  try {
    const destino = document.getElementById("destino-input").value.trim();
    const resp = await fetch("/api/scan", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ destino }),
    });
    const data = await resp.json();
    if (data.needs_auth) {
      atualizarStatusSmb(false, "");
      atualizarStatusDestino("", data.error);
      abrirModalSmbAuth({ type: "scan" }, "");
      return;
    }
    if (!data.ok) {
      atualizarStatusDestino("", data.error);
      toast("Não foi possível acessar o destino", "fi-sr-exclamation");
    } else {
      atualizarStatusDestino(data.destino_resolvido, "");
      toast(`Verificação concluída: ${data.existentes} encontrado(s)`);
    }
    renderTabela();
  } finally {
    if (!IS_RUNNING) {
      if (btnRefresh) btnRefresh.disabled = false;
      if (btnScan) btnScan.disabled = false;
    }
  }
}

async function iniciarDownload(apenasFaltantes) {
  let ids;
  if (apenasFaltantes) {
    const baseIds = SELECTED.size > 0 ? [...SELECTED] : CATALOGO.map(sw => sw.id);
    ids = baseIds.filter(id => {
      const st = (ITEMS[id] || {}).status || "pendente";
      return st !== "existente" && st !== "ok" && st !== "manual";
    });
    if (ids.length === 0) {
      toast(
        SELECTED.size > 0
          ? "Nenhum software faltante entre os selecionados"
          : "Nenhum software faltante no catálogo",
        "fi-sr-check"
      );
      return;
    }
  } else {
    ids = [...SELECTED];
    if (ids.length === 0) {
      toast("Selecione ao menos um software na lista", "fi-sr-exclamation");
      return;
    }
  }
  iniciarDownloadCustom(ids);
}

function baixarUm(id) {
  SELECTED.add(id);
  renderTabela();
  iniciarDownloadCustom([id]);
}

async function iniciarDownloadCustom(ids) {
  const resp = await fetch("/api/download", {
    method: "POST",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify({
      ids,
      destino: document.getElementById("destino-input").value.trim(),
      forcar_atualizacao: document.getElementById("chk-forcar").checked,
      somente_diretos: document.getElementById("chk-diretos").checked,
    }),
  });
  const data = await resp.json();
  if (data.needs_auth) {
    atualizarStatusSmb(false, "");
    abrirModalSmbAuth({ type: "download", ids }, data.error || "");
    return;
  }
  if (!resp.ok) {
    toast(data.error || "Erro ao iniciar downloads", "fi-sr-exclamation");
  } else {
    toast(`Download iniciado (${ids.length} item(ns))`, "fi-sr-download");
  }
}

async function cancelarDownload() {
  await fetch("/api/cancel", { method: "POST" });
  toast("Cancelamento solicitado", "fi-sr-stop");
}

// Drag & Drop Planilha
const dz = document.getElementById("dropzone");
const fi = document.getElementById("file-input");
dz.addEventListener("click", () => fi.click());
dz.addEventListener("dragover", (e) => { e.preventDefault(); dz.classList.add("dragover"); });
dz.addEventListener("dragleave", () => dz.classList.remove("dragover"));
dz.addEventListener("drop", (e) => {
  e.preventDefault();
  dz.classList.remove("dragover");
  if (e.dataTransfer.files.length) enviarPlanilha(e.dataTransfer.files[0]);
});
fi.addEventListener("change", () => {
  if (fi.files.length) enviarPlanilha(fi.files[0]);
});

async function enviarPlanilha(file) {
  document.getElementById("sheet-summary").textContent = `Analisando ${file.name}...`;
  const resp = await fetch("/api/upload-sheet", {
    method: "POST",
    headers: { "X-Filename": encodeURIComponent(file.name) },
    body: file,
  });
  const data = await resp.json();
  if (!resp.ok) {
    toast(data.error || "Falha ao ler planilha", "fi-sr-exclamation");
    return;
  }
  LAST_SHEET = data;
  ACTIVE_MACHINE = "TODAS";
  aplicarDeteccaoPlanilha("TODAS");
  document.getElementById("sheet-summary").textContent =
    `${data.arquivo} (${data.aba}) — ${data.detectados.length} softwares`;
  document.getElementById("sheet-result").style.display = "block";
  renderChipsMaquinas();
  renderAlertasPlanilha();
  toast(`${data.detectados.length} softwares detectados da planilha`);
}

function aplicarDeteccaoPlanilha(maquina) {
  if (!LAST_SHEET) return;
  ACTIVE_MACHINE = maquina;
  SELECTED.clear();
  LAST_SHEET.detectados.forEach(item => {
    if (maquina === "TODAS" || item.maquinas.includes(maquina)) {
      SELECTED.add(item.id);
    }
  });
  document.getElementById("filter-status").value = "selecionados";
  renderChipsMaquinas();
  renderTabela();
}

function renderChipsMaquinas() {
  const box = document.getElementById("machine-chips");
  if (!LAST_SHEET) return;
  const maqs = ["TODAS", ...(LAST_SHEET.colunas_maquinas || [])];
  box.innerHTML = maqs.map(m => {
    const label = m === "TODAS" ? `Todos da planilha (${LAST_SHEET.detectados.length})` : m;
    const active = ACTIVE_MACHINE === m ? "active" : "";
    return `<span class="chip ${active}" onclick="aplicarDeteccaoPlanilha('${escapeJs(m)}')">${escapeHtml(label)}</span>`;
  }).join("");
}

function renderAlertasPlanilha() {
  const box = document.getElementById("sheet-alerts");
  if (!LAST_SHEET) return;
  let html = "";
  if (LAST_SHEET.detectados.length) {
    html += `<div class="alert alert-ok"><i class="fi fi-sr-check"></i> ${LAST_SHEET.detectados.length} software(s) reconhecido(s) e selecionado(s).</div>`;
  }
  if (LAST_SHEET.duvidas.length) {
    html += `<div class="alert alert-warn"><i class="fi fi-sr-exclamation"></i> <strong>Sugestões:</strong> ${LAST_SHEET.duvidas.map(d =>
      `<span>${escapeHtml(d.nome_planilha)} &rarr; <em>${escapeHtml(d.match_nome)}</em> <button class="btn-sm" onclick="aceitarSugestao('${d.match_id}')">Marcar</button></span>`
    ).join(" | ")}</div>`;
  }
  if (LAST_SHEET.nao_catalogados.length) {
    html += `<div class="alert alert-warn"><i class="fi fi-sr-exclamation"></i> <strong>Não catalogados:</strong> ${LAST_SHEET.nao_catalogados.map(n =>
      `<span>${escapeHtml(n.nome_planilha)} <button class="btn-sm" onclick="abrirModalNovo('${escapeJs(n.nome_planilha)}','${escapeJs(n.link_planilha || "")}')">Cadastrar</button></span>`
    ).join(" | ")}</div>`;
  }
  box.innerHTML = html;
}

function aceitarSugestao(id) {
  SELECTED.add(id);
  renderTabela();
  toast("Sugestão adicionada à seleção");
}

// Modal PS1
let ULTIMO_PS1 = { filename: "instalar_softwares_lab.ps1", content: "" };
function abrirModalPs1() {
  if (ACTIVE_MACHINE && ACTIVE_MACHINE !== "TODAS") {
    document.getElementById("ps1-perfil").value = ACTIVE_MACHINE.toLowerCase().replace(/[^a-z0-9]+/g, "_").replace(/^_|_$/g, "");
  }
  document.getElementById("modal-ps1").showModal();
  gerarPs1(false);
}

async function gerarPs1(salvarEmPasta) {
  const perfil = document.getElementById("ps1-perfil").value.trim() || "personalizado";
  const destino = document.getElementById("destino-input").value.trim();
  const resp = await fetch("/api/generate-ps1", {
    method: "POST",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify({ ids: [...SELECTED], destino, perfil, salvar_em_pasta: salvarEmPasta }),
  });
  const data = await resp.json();
  if (!resp.ok) {
    toast(data.error || "Erro ao gerar script", "fi-sr-exclamation");
    return;
  }
  ULTIMO_PS1 = data;
  document.getElementById("ps1-preview").value = data.content;
  document.getElementById("bat-name-hint").textContent = data.bat_filename || `instalar_softwares_${DEFAULT_PROFILE}.bat`;
  const pastaWin = destino.startsWith("smb://")
    ? "\\\\" + destino.slice(6).replace(/\//g, "\\")
    : destino;
  let scriptUnc = `.\\${data.filename}`;
  if (destino.startsWith("smb://")) {
    const parts = destino.slice(6).replace(/^\/+|\/+$/g, "").split("/");
    if (parts.length >= 2) {
      const scriptsSub = SCRIPTS_SUBPATH.replace(/^\/+|\/+$/g, "").replace(/\//g, "\\");
      scriptUnc = `\\\\${parts[0]}\\${parts[1]}\\${scriptsSub}\\${data.filename}`;
    }
  }
  document.getElementById("ps1-cmd-text").textContent =
    `Set-ExecutionPolicy -Scope Process -ExecutionPolicy Bypass -Force; & "${scriptUnc}" -PastaInstaladores "${pastaWin}"`;
  if (salvarEmPasta) {
    if (data.saved_smb) {
      toast(`Salvo no Samba: ${data.bat_filename}`, "fi-sr-disk");
    } else if (data.saved_path) {
      toast(`Salvo localmente: ${data.bat_filename} e ${data.filename}`, "fi-sr-disk");
    }
  }
}

function _baixarTexto(conteudo, nomeArquivo, comBom = false) {
  const blob = new Blob([(comBom ? "\uFEFF" : "") + conteudo], { type: "text/plain;charset=utf-8" });
  const a = document.createElement("a");
  a.href = URL.createObjectURL(blob);
  a.download = nomeArquivo;
  a.click();
}

function baixarPacoteInstalador() {
  if (ULTIMO_PS1.bat_content && ULTIMO_PS1.bat_filename) {
    _baixarTexto(ULTIMO_PS1.bat_content, ULTIMO_PS1.bat_filename, false);
  }
  setTimeout(() => {
    _baixarTexto(ULTIMO_PS1.content, ULTIMO_PS1.filename, true);
  }, 200);
}

function copiarComandoPs1() {
  navigator.clipboard.writeText(document.getElementById("ps1-cmd-text").textContent);
  toast("Comando copiado", "fi-sr-copy");
}

// Modal Novo Software + Descoberta Automática
let DISCOVER_CANDIDATES = [];
let DISCOVER_ORIGINAL_STATE = null;
let DISCOVER_DISMISSED = false;

function _capturarEstadoFormularioNovo() {
  return {
    winget_id: document.getElementById("novo-winget").value,
    url_fallback: document.getElementById("novo-url").value,
    padrao_arquivo: document.getElementById("novo-padrao").value,
    fase_ps1: document.getElementById("novo-fase").value,
    args_ps1: document.getElementById("novo-args").value,
    check_registry: document.getElementById("novo-check-reg").value,
    nota: document.getElementById("novo-nota").value,
  };
}

function descartarFontesDescobertas() {
  if (DISCOVER_ORIGINAL_STATE) {
    document.getElementById("novo-winget").value = DISCOVER_ORIGINAL_STATE.winget_id;
    document.getElementById("novo-url").value = DISCOVER_ORIGINAL_STATE.url_fallback;
    document.getElementById("novo-padrao").value = DISCOVER_ORIGINAL_STATE.padrao_arquivo;
    document.getElementById("novo-fase").value = DISCOVER_ORIGINAL_STATE.fase_ps1;
    document.getElementById("novo-args").value = DISCOVER_ORIGINAL_STATE.args_ps1;
    document.getElementById("novo-check-reg").value = DISCOVER_ORIGINAL_STATE.check_registry;
    document.getElementById("novo-nota").value = DISCOVER_ORIGINAL_STATE.nota;
  } else {
    document.getElementById("novo-winget").value = "";
    document.getElementById("novo-padrao").value = "";
    document.getElementById("novo-args").value = "AUTO";
    document.getElementById("novo-fase").value = "silencioso";
    document.getElementById("novo-check-reg").value = "";
    document.getElementById("novo-nota").value = "";
  }
  DISCOVER_CANDIDATES = [];
  DISCOVER_DISMISSED = true;
  document.getElementById("discover-box").style.display = "none";
  document.getElementById("discover-list").innerHTML = "";
  const clearBtn = document.getElementById("btn-discover-clear");
  if (clearBtn) clearBtn.style.display = "none";
  const urlEl = document.getElementById("novo-url");
  if (urlEl) {
    urlEl.focus();
    urlEl.select();
  }
}

function abrirModalNovo(nomePref = "", urlPref = "") {
  DISCOVER_CANDIDATES = [];
  DISCOVER_ORIGINAL_STATE = null;
  DISCOVER_DISMISSED = false;
  document.getElementById("novo-edit-id").value = "";
  document.getElementById("novo-modal-title").textContent = "Adicionar software ao catálogo";
  document.getElementById("novo-modal-icon").className = "fi fi-sr-plus";
  document.getElementById("novo-nome").value = nomePref;
  document.getElementById("novo-url").value = urlPref;
  document.getElementById("novo-winget").value = "";
  document.getElementById("novo-padrao").value = "";
  document.getElementById("novo-args").value = "AUTO";
  document.getElementById("novo-fase").value = "silencioso";
  document.getElementById("novo-check-reg").value = "";
  document.getElementById("novo-check-path").value = "";
  document.getElementById("novo-shortcut-path").value = "";
  document.getElementById("novo-create-shortcut").checked = true;
  document.getElementById("btn-excluir-novo").style.display = "none";
  document.getElementById("novo-det-avancado").open = false;
  document.getElementById("novo-nota").value = "";
  document.getElementById("discover-box").style.display = "none";
  document.getElementById("discover-list").innerHTML = "";
  const clearBtn = document.getElementById("btn-discover-clear");
  if (clearBtn) clearBtn.style.display = "none";
  DISCOVER_ORIGINAL_STATE = _capturarEstadoFormularioNovo();
  document.getElementById("modal-novo").showModal();
  if (nomePref) {
    detectarFontesNovo();
  } else {
    setTimeout(() => document.getElementById("novo-nome").focus(), 40);
  }
}

function abrirModalEditarSoftware(swId) {
  const sw = CATALOGO.find(x => x.id === swId);
  if (!sw) return;
  DISCOVER_CANDIDATES = [];
  document.getElementById("novo-edit-id").value = sw.id;
  document.getElementById("novo-modal-title").textContent = `Configurar — ${sw.nome}`;
  document.getElementById("novo-modal-icon").className = "fi fi-sr-settings";
  document.getElementById("novo-nome").value = sw.nome || "";
  document.getElementById("novo-winget").value = sw.winget_id || "";
  document.getElementById("novo-url").value = sw.url_fallback || "";
  document.getElementById("novo-padrao").value = sw.padrao_arquivo || "";
  document.getElementById("novo-fase").value = sw.fase_ps1 || "silencioso";
  document.getElementById("novo-args").value = sw.args_ps1 || (sw.fase_ps1 === "silencioso" ? "AUTO" : "");
  document.getElementById("novo-check-reg").value = sw.check_registry || "";
  document.getElementById("novo-check-path").value = sw.check_path || "";
  document.getElementById("novo-shortcut-path").value = sw.shortcut_path || "";
  document.getElementById("novo-create-shortcut").checked = sw.create_shortcut !== false;
  document.getElementById("btn-excluir-novo").style.display = "inline-flex";
  document.getElementById("novo-det-avancado").open = !!(sw.check_registry || sw.check_path || sw.shortcut_path || sw.create_shortcut === false);
  document.getElementById("novo-nota").value = sw.nota || "";
  document.getElementById("discover-box").style.display = "none";
  document.getElementById("discover-list").innerHTML = "";
  const clearBtn = document.getElementById("btn-discover-clear");
  if (clearBtn) clearBtn.style.display = "none";
  DISCOVER_ORIGINAL_STATE = _capturarEstadoFormularioNovo();
  document.getElementById("modal-novo").showModal();
}

function aplicarCandidatoDescoberto(idx) {
  const c = DISCOVER_CANDIDATES[idx];
  if (!c) return;
  document.getElementById("novo-winget").value = c.winget_id || "";
  document.getElementById("novo-url").value = c.url_fallback || "";
  document.getElementById("novo-padrao").value = c.padrao_arquivo || "";
  document.getElementById("novo-fase").value = c.fase_ps1 || "silencioso";
  document.getElementById("novo-args").value = c.args_ps1 || (c.fase_ps1 === "silencioso" ? "AUTO" : "");
  if (c.check_registry) {
    document.getElementById("novo-check-reg").value = c.check_registry;
  }
  const tipoTxt = c.installer_type ? ` [${c.installer_type}]` : "";
  document.getElementById("novo-nota").value =
    `Detectado via ${c.origem}${tipoTxt}` + (c.publisher ? ` (${c.publisher})` : "") + (c.versao ? ` — v${c.versao}` : "") + ".";
  renderListaDescoberta(idx);
}

function renderListaDescoberta(selectedIdx) {
  const list = document.getElementById("discover-list");
  list.innerHTML = DISCOVER_CANDIDATES.map((c, idx) => {
    const ativo = idx === selectedIdx;
    const fonte = c.winget_id || c.url_fallback || "";
    const ver = c.versao ? ` v${c.versao}` : "";
    const dlBadge = c.download_url ? `<span class="badge b-ok">Link verificado</span>` : `<span class="badge">Candidato</span>`;
    return `
      <div style="display:flex; justify-content:space-between; align-items:center; gap:8px; padding:7px 9px; border:1px solid ${ativo ? "var(--accent)" : "var(--border)"}; border-radius:6px; background:var(--bg);">
        <div style="min-width:0; flex:1;">
          <div style="font-size:0.83rem; font-weight:500;">${escapeHtml(c.nome)}${escapeHtml(ver)} <span class="badge">${escapeHtml(c.origem)}</span> ${dlBadge}</div>
          <div class="small" style="overflow:hidden; text-overflow:ellipsis; white-space:nowrap;"><code>${escapeHtml(fonte)}</code> ${c.filename ? "— " + escapeHtml(c.filename) : ""}</div>
        </div>
        <button type="button" class="btn-sm ${ativo ? "btn-primary" : ""}" onclick="aplicarCandidatoDescoberto(${idx})">${ativo ? "Selecionado" : "Usar"}</button>
      </div>
    `;
  }).join("");
}

async function detectarFontesNovo() {
  const nome = document.getElementById("novo-nome").value.trim();
  const urlHint = document.getElementById("novo-url").value.trim();
  if (!nome) {
    toast("Digite o nome do software primeiro", "fi-sr-exclamation");
    return;
  }
  const btn = document.getElementById("btn-detectar-novo");
  const box = document.getElementById("discover-box");
  const status = document.getElementById("discover-status");
  const clearBtn = document.getElementById("btn-discover-clear");
  if (!DISCOVER_CANDIDATES.length) {
    DISCOVER_ORIGINAL_STATE = _capturarEstadoFormularioNovo();
  }
  btn.disabled = true;
  box.style.display = "block";
  if (clearBtn) clearBtn.style.display = "none";
  status.textContent = `Buscando repositórios Winget e GitHub para "${nome}"...`;
  document.getElementById("discover-list").innerHTML = "";
  try {
    const resp = await fetch("/api/discover", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ nome, url_fallback: urlHint }),
    });
    const data = await resp.json();
    DISCOVER_CANDIDATES = data.candidatos || [];
    if (DISCOVER_CANDIDATES.length === 0) {
      status.textContent = "Nenhuma fonte automática encontrada. Você pode informar a URL manualmente ou salvar como manual.";
      return;
    }
    const temLinkOrig = !!(DISCOVER_ORIGINAL_STATE && DISCOVER_ORIGINAL_STATE.url_fallback);
    if (clearBtn) {
      clearBtn.innerHTML = temLinkOrig
        ? '<i class="fi fi-sr-undo" aria-hidden="true"></i> Usar link da planilha'
        : '<i class="fi fi-sr-cross-small" aria-hidden="true"></i> Usar link manual';
      clearBtn.style.display = "inline-flex";
    }
    status.textContent = `${DISCOVER_CANDIDATES.length} fonte(s) encontrada(s). A melhor opção foi preenchida automaticamente:`;
    aplicarCandidatoDescoberto(0);
  } catch (e) {
    status.textContent = "Falha ao consultar fontes externas.";
  } finally {
    btn.disabled = false;
  }
}

async function salvarNovoSoftware() {
  const btn = document.getElementById("btn-salvar-novo");
  const editId = document.getElementById("novo-edit-id").value.trim();
  btn.disabled = true;
  try {
    const payload = {
      id: editId,
      nome: document.getElementById("novo-nome").value.trim(),
      winget_id: document.getElementById("novo-winget").value.trim(),
      url_fallback: document.getElementById("novo-url").value.trim(),
      fase_ps1: document.getElementById("novo-fase").value,
      padrao_arquivo: document.getElementById("novo-padrao").value.trim(),
      args_ps1: document.getElementById("novo-args").value.trim(),
      check_registry: document.getElementById("novo-check-reg").value.trim(),
      check_path: document.getElementById("novo-check-path").value.trim(),
      shortcut_path: document.getElementById("novo-shortcut-path").value.trim(),
      create_shortcut: document.getElementById("novo-create-shortcut").checked,
      nota: document.getElementById("novo-nota").value.trim(),
      auto_discover: !editId && !DISCOVER_DISMISSED && document.getElementById("novo-fase").value !== "manual",
    };
    const endpoint = editId ? "/api/catalog/update" : "/api/catalog/add";
    const resp = await fetch(endpoint, {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify(payload),
    });
    const data = await resp.json();
    if (!resp.ok) {
      toast(data.error || "Erro ao salvar", "fi-sr-exclamation");
      return;
    }
    CATALOGO = data.catalogo;
    if (!editId) {
      SELECTED.add(data.item.id);
      ITEMS[data.item.id] = {
        status: (data.item.winget_id || data.item.url_fallback) ? "pendente" : "manual",
        progress_pct: 0,
        message: data.item.nota,
        resolved_url: data.item.url_fallback || "",
      };
    }
    popularCategorias();
    renderTabela();
    renderMatrizMaquinas();
    document.getElementById("modal-novo").close();
    if (editId) {
      toast(`"${data.item.nome}" atualizado no catálogo`, "fi-sr-disk");
    } else {
      const fonteTxt = data.item.winget_id || data.item.url_fallback;
      toast(fonteTxt ? `"${data.item.nome}" adicionado (${fonteTxt})` : `"${data.item.nome}" adicionado ao catálogo`);
    }
  } finally {
    btn.disabled = false;
  }
}

async function excluirSoftwareEditado() {
  const editId = document.getElementById("novo-edit-id").value.trim();
  const nome = document.getElementById("novo-nome").value.trim() || editId;
  if (!editId) return;
  if (!confirm(`Remover "${nome}" do catálogo?`)) return;
  const resp = await fetch("/api/catalog/delete", {
    method: "POST",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify({ id: editId }),
  });
  const data = await resp.json();
  if (!resp.ok || !data.ok) {
    toast(data.error || "Erro ao excluir software", "fi-sr-exclamation");
    return;
  }
  CATALOGO = data.catalogo;
  SELECTED.delete(editId);
  delete ITEMS[editId];
  popularCategorias();
  renderTabela();
  renderMatrizMaquinas();
  document.getElementById("modal-novo").close();
  toast(`"${nome}" removido do catálogo`, "fi-sr-trash");
}

let UPLOAD_SW_TARGET_ID = null;

function selecionarArquivoUploadSoftware(swId) {
  const inp = document.getElementById("sw-upload-input");
  if (!inp) return;
  UPLOAD_SW_TARGET_ID = swId;
  inp.value = "";
  inp.onchange = async () => {
    const file = inp.files && inp.files[0];
    if (!file || !UPLOAD_SW_TARGET_ID) return;
    const targetId = UPLOAD_SW_TARGET_ID;
    UPLOAD_SW_TARGET_ID = null;
    await enviarArquivoSoftware(targetId, file);
  };
  inp.click();
}

async function enviarArquivoSoftware(swId, file) {
  const sw = CATALOGO.find((x) => x.id === swId);
  const nomeSw = sw ? sw.nome : swId;
  const destino = document.getElementById("destino-input")?.value.trim() || "";
  const force = document.getElementById("chk-forcar")?.checked ? "1" : "0";
  toast(`Enviando "${file.name}" para ${nomeSw}...`, "fi-sr-upload");
  try {
    const resp = await fetch("/api/catalog/upload-installer", {
      method: "POST",
      headers: {
        "Content-Type": "application/octet-stream",
        "X-Software-Id": swId,
        "X-Filename": encodeURIComponent(file.name),
        "X-Destino": encodeURIComponent(destino),
        "X-Force": force,
        "X-As-Portable": "1",
      },
      body: file,
    });
    const data = await resp.json().catch(() => ({}));
    if (data.needs_auth) {
      abrirModalSmbAuth({ type: "upload_installer", swId, file }, data.error || "");
      return;
    }
    if (!resp.ok || !data.ok) {
      toast(data.error || "Erro ao enviar arquivo.", "fi-sr-exclamation");
      return;
    }
    if (Array.isArray(data.catalogo)) {
      CATALOGO = data.catalogo;
    }
    toast(`"${data.filename}" enviado e registrado em ${nomeSw}!`, "fi-sr-check");
    renderTabela();
  } catch (e) {
    toast("Falha de comunicação ao enviar o arquivo.", "fi-sr-exclamation");
  }
}

function abrirModalLink(swId) {
  const sw = CATALOGO.find(x => x.id === swId);
  if (!sw) return;
  const st = ITEMS[swId] || {};
  const atual = sw.url_fallback || st.resolved_url || "";
  document.getElementById("link-sw-id").value = swId;
  document.getElementById("link-sw-nome").textContent = sw.nome;
  document.getElementById("link-sw-url").value = atual;
  document.getElementById("link-sw-err").style.display = "none";
  const openWrap = document.getElementById("link-sw-open-wrap");
  const openA = document.getElementById("link-sw-open");
  if (atual && atual.startsWith("http")) {
    openA.href = atual;
    openWrap.style.display = "block";
  } else {
    openWrap.style.display = "none";
  }
  document.getElementById("modal-link").showModal();
  setTimeout(() => document.getElementById("link-sw-url").focus(), 40);
}

async function salvarLinkSoftware(baixarAgora) {
  const swId = document.getElementById("link-sw-id").value;
  const url = document.getElementById("link-sw-url").value.trim();
  const btnSave = document.getElementById("btn-link-save");
  const btnDl = document.getElementById("btn-link-dl");
  const errBox = document.getElementById("link-sw-err");
  errBox.style.display = "none";
  if (!url) {
    errBox.textContent = "Informe o link de download.";
    errBox.style.display = "flex";
    return;
  }
  btnSave.disabled = true;
  btnDl.disabled = true;
  try {
    const resp = await fetch("/api/catalog/set-url", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ id: swId, url }),
    });
    const text = await resp.text();
    let data = {};
    try {
      data = JSON.parse(text);
    } catch {
      errBox.textContent = resp.status === 404
        ? "Servidor desatualizado (404). Reinicie 'python3 app.py' no terminal e tente novamente."
        : `Erro inesperado do servidor (HTTP ${resp.status}).`;
      errBox.style.display = "flex";
      return;
    }
    if (!resp.ok || !data.ok) {
      errBox.textContent = data.error || "Erro ao salvar link.";
      errBox.style.display = "flex";
      return;
    }
    CATALOGO = data.catalogo;
    ITEMS[swId] = {
      ...(ITEMS[swId] || {}),
      status: "pendente",
      resolved_url: url,
      message: "Link de download salvo (pronto para baixar).",
      progress_pct: 0,
    };
    renderTabela();
    document.getElementById("modal-link").close();
    toast("Link salvo no catálogo", "fi-sr-disk");
    if (baixarAgora) {
      SELECTED.add(swId);
      renderTabela();
      await iniciarDownloadCustom([swId]);
    }
  } catch (err) {
    errBox.textContent = "Falha de conexão com o servidor local.";
    errBox.style.display = "flex";
  } finally {
    btnSave.disabled = false;
    btnDl.disabled = false;
  }
}

// =========================================================================
// Tela Computadores (Matriz de Modelos x Softwares)
// =========================================================================
const TELA_TO_PATH = {
  downloads: "/downloads",
  maquinas: "/computadores",
  bancada: "/bancada",
  frota: "/laboratorios",
};

const PATH_TO_TELA = {
  "/": "downloads",
  "/index.html": "downloads",
  "/downloads": "downloads",
  "/computadores": "maquinas",
  "/bancada": "bancada",
  "/laboratorios": "frota",
  "/frota": "frota",
};

function _telaFromPathname(pathname) {
  const clean = (pathname || "/").replace(/\/+$/, "") || "/";
  return PATH_TO_TELA[clean] || "downloads";
}

function trocarTela(tela, opts = {}) {
  const destinoTela = TELA_TO_PATH[tela] ? tela : "downloads";
  TELA_ATUAL = destinoTela;
  if (!opts.skipHistory && window.history && typeof window.history.pushState === "function") {
    const targetPath = TELA_TO_PATH[destinoTela];
    if (window.location.pathname !== targetPath) {
      if (opts.replaceHistory) {
        window.history.replaceState({ tela: destinoTela }, "", targetPath);
      } else {
        window.history.pushState({ tela: destinoTela }, "", targetPath);
      }
    }
  }
  document.getElementById("view-downloads").style.display = destinoTela === "downloads" ? "block" : "none";
  document.getElementById("view-maquinas").style.display = destinoTela === "maquinas" ? "block" : "none";
  document.getElementById("view-bancada").style.display = destinoTela === "bancada" ? "block" : "none";
  const vf = document.getElementById("view-frota");
  if (vf) vf.style.display = destinoTela === "frota" ? "block" : "none";
  const tabMap = [
    ["tab-downloads", destinoTela === "downloads"],
    ["tab-maquinas", destinoTela === "maquinas"],
    ["tab-bancada", destinoTela === "bancada"],
    ["tab-frota", destinoTela === "frota"],
  ];
  for (const [id, active] of tabMap) {
    const el = document.getElementById(id);
    if (!el) continue;
    el.classList.toggle("active", active);
    if (active) el.setAttribute("aria-current", "page");
    else el.removeAttribute("aria-current");
  }
  const btnRefresh = document.getElementById("btn-refresh");
  if (btnRefresh) {
    btnRefresh.title = destinoTela === "frota"
      ? "Atualizar máquinas dos laboratórios"
      : "Atualizar catálogo e verificar pasta";
  }
  const btnNovoSw = document.getElementById("btn-novo-sw");
  const btnGerarPs1 = document.getElementById("btn-gerar-ps1");
  const esconderAcoesCatalogo = destinoTela === "frota";
  if (btnNovoSw) btnNovoSw.style.display = esconderAcoesCatalogo ? "none" : "";
  if (btnGerarPs1) btnGerarPs1.style.display = esconderAcoesCatalogo ? "none" : "";
  if (destinoTela === "maquinas") {
    carregarMaquinas();
  } else if (destinoTela === "bancada") {
    carregarBancada();
  } else if (destinoTela === "frota" && typeof carregarFrota === "function") {
    carregarFrota(true);
  }
}

window.addEventListener("popstate", () => {
  trocarTela(_telaFromPathname(window.location.pathname), { skipHistory: true });
});

async function carregarMaquinas() {
  try {
    const resp = await fetch("/api/machines");
    if (!resp.ok) return;
    const data = await resp.json();
    MAQUINAS = data.maquinas || [];
    INSTALACOES = data.instalacoes || {};
    popularFiltroMaquinas();
    renderMatrizMaquinas();
  } catch (e) {}
}

function popularFiltroMaquinas() {
  const sel = document.getElementById("mq-filter-machine");
  if (!sel) return;
  const atual = sel.value || "todas";
  sel.innerHTML = '<option value="todas">Todos os modelos</option>' +
    MAQUINAS.map(m => `<option value="${escapeHtml(m.id)}">${escapeHtml(m.nome)}</option>`).join("");
  if (atual === "todas" || MAQUINAS.some(m => m.id === atual)) {
    sel.value = atual;
  }
}

function alternarOrdenacaoMatrizMaquinas() {
  MQ_SORT_DIR = MQ_SORT_DIR === "asc" ? "desc" : "asc";
  renderMatrizMaquinas();
}

function renderMatrizMaquinas() {
  const thead = document.getElementById("mq-thead");
  const tbody = document.getElementById("mq-tbody");
  if (!thead || !tbody) return;

  const q = (document.getElementById("mq-search").value || "").trim().toLowerCase();
  const fMaq = document.getElementById("mq-filter-machine").value;
  const fSt = document.getElementById("mq-filter-status").value;
  const fCat = document.getElementById("mq-filter-cat").value;

  const maquinasVisiveis = fMaq === "todas" ? MAQUINAS : MAQUINAS.filter(m => m.id === fMaq);

  // Estatísticas gerais
  let totalOk = 0;
  let totalErr = 0;
  let totalNao = 0;
  MAQUINAS.forEach(m => {
    const inst = INSTALACOES[m.id] || {};
    Object.values(inst).forEach(r => {
      if (r.status === "instalado") totalOk++;
      else if (r.status === "erro") totalErr++;
      else if (r.status === "nao_instalado") totalNao++;
    });
  });
  document.getElementById("mq-st-modelos").textContent = MAQUINAS.length;
  document.getElementById("mq-st-sw").textContent = CATALOGO.length;
  document.getElementById("mq-st-ok").textContent = totalOk;
  document.getElementById("mq-st-err").textContent = totalErr;
  const stNaoEl = document.getElementById("mq-st-nao");
  if (stNaoEl) stNaoEl.textContent = totalNao;
  sincronizarStatsMaquina();

  // Cabeçalho com progresso por máquina
  const mqArrow = MQ_SORT_DIR === "asc" ? "↑" : "↓";
  thead.innerHTML = `
    <tr>
      <th aria-sort="${MQ_SORT_DIR === "asc" ? "ascending" : "descending"}">
        <button type="button" class="th-sort sorted" onclick="alternarOrdenacaoMatrizMaquinas()">Software <span class="sort-arrow">${mqArrow}</span></button>
      </th>
      ${maquinasVisiveis.map(m => {
        const inst = INSTALACOES[m.id] || {};
        const qtdOk = CATALOGO.filter(sw => (inst[sw.id] || {}).status === "instalado").length;
        const qtdErr = CATALOGO.filter(sw => (inst[sw.id] || {}).status === "erro").length;
        const qtdNao = CATALOGO.filter(sw => (inst[sw.id] || {}).status === "nao_instalado").length;
        const pct = CATALOGO.length ? Math.round((qtdOk / CATALOGO.length) * 100) : 0;
        return `
          <th class="col-machine">
            <button type="button" class="machine-name-btn" onclick="abrirResumoMaquina('${m.id}')" title="Clique para ver o resumo de instalados, erros e faltantes deste modelo">
              <span>${escapeHtml(m.nome)}</span>
              <i class="fi fi-sr-angle-small-right" style="font-size:0.85rem; color:var(--text-muted);"></i>
            </button>
            <div class="progress-bar" style="width:100%; height:5px; margin-bottom:4px; cursor:pointer;" onclick="abrirResumoMaquina('${m.id}')" title="Ver resumo deste modelo"><div class="progress-fill done" style="width:${pct}%"></div></div>
            <div class="small tabular" style="margin-bottom:6px; cursor:pointer;" onclick="abrirResumoMaquina('${m.id}')" title="Ver resumo deste modelo">
              ${qtdOk}/${CATALOGO.length} (${pct}%)${qtdErr ? ` &middot; <span style="color:var(--red);">${qtdErr} erro</span>` : ""}${qtdNao ? ` &middot; <span style="color:var(--amber);">${qtdNao} aus.</span>` : ""}
            </div>
            <div class="row" style="justify-content:center; gap:4px;">
              <button class="btn-sm" onclick="abrirResumoMaquina('${m.id}')" title="Ver resumo completo (erros e faltantes)"><i class="fi fi-sr-list-check"></i></button>
              <button class="btn-sm" onclick="gerarPs1FaltantesMaquina('${m.id}')" title="Gerar .bat/.ps1 apenas dos softwares faltantes neste modelo"><i class="fi fi-sr-terminal"></i></button>
              <button class="btn-sm" onclick="removerMaquina('${m.id}','${escapeJs(m.nome)}')" title="Remover modelo"><i class="fi fi-sr-trash"></i></button>
            </div>
          </th>
        `;
      }).join("")}
    </tr>
  `;

  // Filtra e ordena linhas de softwares
  const swsVisiveis = CATALOGO.filter(sw => {
    if (q && !sw.nome.toLowerCase().includes(q) && !(sw.aliases || []).some(a => a.includes(q))) return false;
    if (fCat !== "todas" && sw.categoria !== fCat) return false;
    if (fSt !== "todos" && maquinasVisiveis.length > 0) {
      const statuses = maquinasVisiveis.map(m => ((INSTALACOES[m.id] || {})[sw.id] || {}).status || "pendente");
      if (fSt === "instalados" && !statuses.some(s => s === "instalado")) return false;
      if (fSt === "faltantes" && !statuses.some(s => s !== "instalado")) return false;
      if (fSt === "erros" && !statuses.some(s => s === "erro")) return false;
      if (fSt === "nao_instalados" && !statuses.some(s => s === "nao_instalado")) return false;
    }
    return true;
  }).sort((a, b) => {
    const cmp = (a.nome || "").localeCompare(b.nome || "", "pt-BR", { sensitivity: "base" });
    return MQ_SORT_DIR === "desc" ? -cmp : cmp;
  });

  if (maquinasVisiveis.length === 0) {
    tbody.innerHTML = `<tr><td style="padding:24px; color:var(--text-muted);">Nenhum modelo cadastrado. Clique em <strong>Nova máquina</strong> para começar.</td></tr>`;
    return;
  }
  if (swsVisiveis.length === 0) {
    tbody.innerHTML = `<tr><td colspan="${maquinasVisiveis.length + 1}" style="text-align:center; padding:24px; color:var(--text-muted);">Nenhum software corresponde aos filtros selecionados.</td></tr>`;
    return;
  }

  tbody.innerHTML = swsVisiveis.map(sw => `
    <tr>
      <td>
        <div style="font-weight:500;">${escapeHtml(sw.nome)}</div>
        <div class="small">${escapeHtml(sw.categoria)}</div>
      </td>
      ${maquinasVisiveis.map(m => {
        const reg = (INSTALACOES[m.id] || {})[sw.id] || { status: "pendente", motivo: "" };
        const isOk = reg.status === "instalado";
        const isErr = reg.status === "erro";
        const isNao = reg.status === "nao_instalado";
        const tip = reg.motivo
          ? `${reg.motivo}${reg.atualizado_em ? " (" + reg.atualizado_em + ")" : ""}`
          : (reg.atualizado_em ? `Atualizado em ${reg.atualizado_em}` : "Clique no ícone para detalhes ou registrar erro");
        let badgeHtml = `<button type="button" class="cell-note-btn" onclick="abrirModalCelula('${m.id}','${sw.id}')" title="Detalhes / registrar erro"><i class="fi fi-sr-info"></i></button>`;
        if (isErr) {
          badgeHtml = `<button type="button" class="badge b-falha" style="cursor:pointer;" onclick="abrirModalCelula('${m.id}','${sw.id}')"><i class="fi fi-sr-exclamation"></i> Erro</button>`;
        } else if (isNao) {
          badgeHtml = `<button type="button" class="badge b-manual" style="cursor:pointer;" onclick="abrirModalCelula('${m.id}','${sw.id}')"><i class="fi fi-sr-ban"></i> Não inst.</button>`;
        }
        return `
          <td class="col-cell">
            <div class="cell-ctrl" title="${escapeHtml(tip)}">
              <input type="checkbox" ${isOk ? "checked" : ""} onchange="toggleMaquinaSoftware('${m.id}', '${sw.id}', this.checked)" />
              ${badgeHtml}
            </div>
          </td>
        `;
      }).join("")}
    </tr>
  `).join("");
}

async function toggleMaquinaSoftware(machineId, softwareId, checked) {
  const status = checked ? "instalado" : "pendente";
  const resp = await fetch("/api/machines/toggle", {
    method: "POST",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify({ machine_id: machineId, software_id: softwareId, status, motivo: "" }),
  });
  const data = await resp.json();
  if (!resp.ok || !data.ok) {
    toast(data.error || "Erro ao atualizar status", "fi-sr-exclamation");
    renderMatrizMaquinas();
    return;
  }
  MAQUINAS = data.maquinas;
  INSTALACOES = data.instalacoes;
  renderMatrizMaquinas();
}

function abrirModalNovaMaquina() {
  document.getElementById("mq-novo-nome").value = "";
  document.getElementById("mq-novo-desc").value = "";
  document.getElementById("modal-add-machine").showModal();
  setTimeout(() => document.getElementById("mq-novo-nome").focus(), 40);
}

async function salvarNovaMaquina() {
  const btn = document.getElementById("btn-mq-add");
  const nome = document.getElementById("mq-novo-nome").value.trim();
  const descricao = document.getElementById("mq-novo-desc").value.trim();
  if (!nome) return;
  btn.disabled = true;
  try {
    const resp = await fetch("/api/machines/add", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ nome, descricao }),
    });
    const data = await resp.json();
    if (!resp.ok || !data.ok) {
      toast(data.error || "Erro ao adicionar máquina", "fi-sr-exclamation");
      return;
    }
    MAQUINAS = data.maquinas;
    INSTALACOES = data.instalacoes;
    popularFiltroMaquinas();
    renderMatrizMaquinas();
    document.getElementById("modal-add-machine").close();
    toast(`Modelo "${nome}" adicionado`);
  } finally {
    btn.disabled = false;
  }
}

async function removerMaquina(id, nome) {
  if (!confirm(`Remover o modelo "${nome}" e todo o seu histórico de instalações?`)) return;
  const resp = await fetch("/api/machines/delete", {
    method: "POST",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify({ id }),
  });
  const data = await resp.json();
  if (!resp.ok || !data.ok) {
    toast(data.error || "Erro ao remover máquina", "fi-sr-exclamation");
    return;
  }
  MAQUINAS = data.maquinas;
  INSTALACOES = data.instalacoes;
  popularFiltroMaquinas();
  renderMatrizMaquinas();
  toast(`Modelo "${nome}" removido`, "fi-sr-trash");
}

function abrirModalCelula(machineId, softwareId) {
  const m = MAQUINAS.find(x => x.id === machineId);
  const sw = CATALOGO.find(x => x.id === softwareId);
  if (!m || !sw) return;
  const reg = (INSTALACOES[machineId] || {})[softwareId] || { status: "pendente", motivo: "" };
  document.getElementById("cell-mq-id").value = machineId;
  document.getElementById("cell-sw-id").value = softwareId;
  document.getElementById("cell-mq-nome").textContent = m.nome;
  document.getElementById("cell-sw-nome").textContent = sw.nome;
  document.getElementById("cell-status").value = reg.status || "pendente";
  document.getElementById("cell-motivo").value = reg.motivo || "";
  const meta = [];
  if (reg.origem) meta.push(`Origem: ${reg.origem}`);
  if (reg.hostname) meta.push(`Hostname: ${reg.hostname}`);
  if (reg.atualizado_em) meta.push(`Atualizado: ${reg.atualizado_em}`);
  document.getElementById("cell-meta").textContent = meta.join(" | ");
  document.getElementById("modal-cell-status").showModal();
}

async function salvarStatusCelula() {
  const machine_id = document.getElementById("cell-mq-id").value;
  const software_id = document.getElementById("cell-sw-id").value;
  const status = document.getElementById("cell-status").value;
  const motivo = document.getElementById("cell-motivo").value.trim();
  const resp = await fetch("/api/machines/toggle", {
    method: "POST",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify({ machine_id, software_id, status, motivo }),
  });
  const data = await resp.json();
  if (!resp.ok || !data.ok) {
    toast(data.error || "Erro ao salvar", "fi-sr-exclamation");
    return;
  }
  MAQUINAS = data.maquinas;
  INSTALACOES = data.instalacoes;
  renderMatrizMaquinas();
  document.getElementById("modal-cell-status").close();
  toast("Status atualizado");
}

function gerarPs1FaltantesMaquina(machineId) {
  const m = MAQUINAS.find(x => x.id === machineId);
  if (!m) return;
  const inst = INSTALACOES[machineId] || {};
  const faltantes = CATALOGO.filter(sw => (inst[sw.id] || {}).status !== "instalado").map(sw => sw.id);
  if (faltantes.length === 0) {
    toast(`Todos os softwares já estão marcados como instalados em "${m.nome}"`, "fi-sr-check");
    return;
  }
  SELECTED = new Set(faltantes);
  document.getElementById("ps1-perfil").value = m.id;
  document.getElementById("modal-ps1").showModal();
  gerarPs1(false);
  toast(`Script gerado com ${faltantes.length} faltante(s) para ${m.nome}`, "fi-sr-terminal");
}

let ULTIMA_MAQUINA_IMPORTADA = "";

function abrirModalRelatorioImportado(data, opcoes = {}) {
  ULTIMA_MAQUINA_IMPORTADA = data.machine_id || "";
  document.getElementById("rep-title").textContent = opcoes.titulo || "Relatório importado";
  document.getElementById("rep-lbl-nao").textContent = opcoes.labelNao || "Não instalados";
  document.getElementById("rep-nao-title").textContent = opcoes.labelNao || "Não instalados";

  const partes = [];
  if (data.maquina && data.maquina.nome) partes.push(`Modelo: ${data.maquina.nome}`);
  if (data.hostname) partes.push(`Máquina: ${data.hostname}`);
  if (data.hardware) partes.push(`Hardware: ${data.hardware}`);
  if (data.progresso) partes.push(data.progresso);
  if (data.duration) partes.push(`Duração: ${data.duration}`);
  if (data.atualizado_em) partes.push(`Atualizado: ${data.atualizado_em}`);
  if (data.status_final) partes.push(`Status: ${data.status_final}`);
  document.getElementById("rep-meta").textContent = partes.join(" | ");

  document.getElementById("rep-st-ok").textContent = data.instalados || 0;
  document.getElementById("rep-st-err").textContent = data.erros || 0;
  document.getElementById("rep-st-nao").textContent = data.nao_instalados || 0;

  const erros = data.lista_erros || [];
  const secErr = document.getElementById("rep-sec-err");
  secErr.style.display = erros.length ? "block" : "none";
  document.getElementById("rep-err-count").textContent = erros.length;
  document.getElementById("rep-list-err").innerHTML = erros.map(item => `
    <div class="report-item">
      <strong>${escapeHtml(item.nome)}</strong>
      <span class="reason">${escapeHtml(item.motivo || "Erro")}${item.exit_code !== undefined && item.exit_code !== 0 && !String(item.motivo || "").includes(String(item.exit_code)) ? ` (Código: ${escapeHtml(item.exit_code)})` : ""}</span>
    </div>
  `).join("");

  const nao = data.lista_nao_instalados || [];
  const secNao = document.getElementById("rep-sec-nao");
  secNao.style.display = nao.length ? "block" : "none";
  document.getElementById("rep-nao-count").textContent = nao.length;
  document.getElementById("rep-list-nao").innerHTML = nao.map(item => `
    <div class="report-item">
      <strong>${escapeHtml(item.nome)}</strong>
      <span class="reason">${escapeHtml(item.motivo || "Pendente / não instalado")}</span>
    </div>
  `).join("");

  const oks = data.lista_instalados || [];
  const secOk = document.getElementById("rep-sec-ok");
  secOk.style.display = oks.length ? "block" : "none";
  secOk.open = false;
  document.getElementById("rep-ok-count").textContent = oks.length;
  document.getElementById("rep-list-ok").innerHTML = oks.map(item => `
    <div class="report-item">
      <strong>${escapeHtml(item.nome)}</strong>
      <span class="reason">${escapeHtml(item.motivo || "Instalado")}</span>
    </div>
  `).join("");

  document.getElementById("btn-rep-ps1").style.display = (erros.length + nao.length) > 0 ? "inline-flex" : "none";
  document.getElementById("modal-import-report").showModal();
}

function abrirResumoMaquina(machineId) {
  const m = MAQUINAS.find(x => x.id === machineId);
  if (!m) return;
  const inst = INSTALACOES[machineId] || {};
  const listaInstalados = [];
  const listaErros = [];
  const listaNaoInst = [];
  const listaPendentes = [];
  let ultimoHost = "";
  let ultimaData = "";

  CATALOGO.forEach(sw => {
    const reg = inst[sw.id];
    if (reg) {
      if (reg.hostname && !ultimoHost) ultimoHost = reg.hostname;
      if (reg.atualizado_em && reg.atualizado_em > ultimaData) ultimaData = reg.atualizado_em;
    }
    const st = (reg && reg.status) || "pendente";
    if (st === "instalado") {
      listaInstalados.push({
        software_id: sw.id,
        nome: sw.nome,
        motivo: (reg && reg.motivo) || (reg && reg.origem ? `Origem: ${reg.origem}` : "Instalado"),
      });
    } else if (st === "erro") {
      listaErros.push({
        software_id: sw.id,
        nome: sw.nome,
        motivo: (reg && reg.motivo) || "Erro na instalação",
        exit_code: reg ? reg.exit_code : 0,
      });
    } else if (st === "nao_instalado") {
      listaNaoInst.push({
        software_id: sw.id,
        nome: sw.nome,
        motivo: (reg && reg.motivo) || "Instalador não encontrado",
      });
    } else {
      listaPendentes.push({
        software_id: sw.id,
        nome: sw.nome,
        motivo: (reg && reg.motivo) || "Pendente / ainda não instalado",
      });
    }
  });

  const faltantes = [...listaNaoInst, ...listaPendentes];
  const pct = CATALOGO.length ? Math.round((listaInstalados.length / CATALOGO.length) * 100) : 0;

  abrirModalRelatorioImportado({
    machine_id: m.id,
    maquina: m,
    hostname: ultimoHost,
    hardware: m.descricao || "",
    progresso: `${listaInstalados.length}/${CATALOGO.length} instalados (${pct}%)`,
    atualizado_em: ultimaData,
    instalados: listaInstalados.length,
    erros: listaErros.length,
    nao_instalados: faltantes.length,
    lista_instalados: listaInstalados,
    lista_erros: listaErros,
    lista_nao_instalados: faltantes,
  }, {
    titulo: `Resumo — ${m.nome}`,
    labelNao: "Faltantes / Não instalados",
  });
}

function filtrarMaquinaImportada() {
  if (ULTIMA_MAQUINA_IMPORTADA) {
    const sel = document.getElementById("mq-filter-machine");
    if (sel) sel.value = ULTIMA_MAQUINA_IMPORTADA;
    renderMatrizMaquinas();
  }
  document.getElementById("modal-import-report").close();
}

function gerarPs1DaImportada() {
  document.getElementById("modal-import-report").close();
  if (ULTIMA_MAQUINA_IMPORTADA) {
    gerarPs1FaltantesMaquina(ULTIMA_MAQUINA_IMPORTADA);
  }
}

async function importarArquivosRelatorio(files) {
  const lista = Array.from(files || []).filter(Boolean);
  if (lista.length === 0) return;
  let ultimoSucesso = null;
  let totalImportados = 0;

  for (const file of lista) {
    try {
      const resp = await fetch("/api/machines/import-report", {
        method: "POST",
        headers: { "X-Filename": encodeURIComponent(file.name) },
        body: file,
      });
      const data = await resp.json();
      if (!resp.ok || !data.ok) {
        toast(`${file.name}: ${data.error || "Erro ao importar relatório"}`, "fi-sr-exclamation");
        continue;
      }
      MAQUINAS = data.maquinas;
      INSTALACOES = data.instalacoes;
      ultimoSucesso = data;
      totalImportados++;
    } catch (err) {
      toast(`${file.name}: falha ao enviar arquivo`, "fi-sr-exclamation");
    }
  }

  if (ultimoSucesso) {
    popularFiltroMaquinas();
    renderMatrizMaquinas();
    abrirModalRelatorioImportado(ultimoSucesso, {
      titulo: `Relatório importado — ${ultimoSucesso.maquina.nome}`,
      labelNao: "Não instalados",
    });
    toast(
      totalImportados > 1
        ? `${totalImportados} relatórios importados`
        : `Relatório importado em ${ultimoSucesso.maquina.nome}`
    );
  }
}

document.getElementById("mq-report-input").addEventListener("change", async (e) => {
  try {
    await importarArquivosRelatorio(e.target.files);
  } finally {
    e.target.value = "";
  }
});

(function configurarDropzoneRelatorio() {
  const dz = document.getElementById("mq-report-dropzone");
  const card = document.getElementById("mq-card");
  const inp = document.getElementById("mq-report-input");
  if (!dz || !card || !inp) return;

  dz.addEventListener("click", () => inp.click());

  let dragDepth = 0;
  card.addEventListener("dragenter", (e) => {
    e.preventDefault();
    dragDepth++;
    dz.classList.add("dragover");
  });
  card.addEventListener("dragover", (e) => {
    e.preventDefault();
    dz.classList.add("dragover");
  });
  card.addEventListener("dragleave", (e) => {
    e.preventDefault();
    dragDepth = Math.max(0, dragDepth - 1);
    if (dragDepth === 0) dz.classList.remove("dragover");
  });
  card.addEventListener("drop", async (e) => {
    e.preventDefault();
    dragDepth = 0;
    dz.classList.remove("dragover");
    const files = e.dataTransfer ? e.dataTransfer.files : null;
    if (files && files.length) {
      await importarArquivosRelatorio(files);
    }
  });
})();

document.getElementById("mq-sheet-input").addEventListener("change", async (e) => {
  const file = e.target.files[0];
  if (!file) return;
  try {
    const resp = await fetch("/api/machines/import-sheet", {
      method: "POST",
      headers: { "X-Filename": encodeURIComponent(file.name) },
      body: file,
    });
    const data = await resp.json();
    if (!resp.ok || !data.ok) {
      toast(data.error || "Erro ao importar planilha", "fi-sr-exclamation");
      return;
    }
    MAQUINAS = data.maquinas;
    INSTALACOES = data.instalacoes;
    popularFiltroMaquinas();
    renderMatrizMaquinas();
    toast(`Importado: +${data.novas_maquinas} modelo(s), +${data.novas_marcacoes} marcação(ões)`);
  } finally {
    e.target.value = "";
  }
});

function escapeHtml(s) {
  return String(s || "").replace(/[&<>"']/g, m => ({ "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;" }[m]));
}
function escapeJs(s) {
  return String(s || "").replace(/\\/g, "\\\\").replace(/'/g, "\\'");
}

// =========================================================================
// Tela Bancada (Instalação Remota na Bancada da TI)
// =========================================================================
async function carregarBancada() {
  try {
    const resp = await fetch("/api/workbench/state");
    if (!resp.ok) return;
    const data = await resp.json();
    aplicarEstadoBancada(data);
  } catch (e) {}
}

function aplicarEstadoBancada(data) {
  if (!data || typeof data !== "object") return;
  WORKBENCH = data;
  const pill = document.getElementById("bancada-online-pill");
  const onlineCount = data.online_count || 0;
  if (pill) {
    pill.textContent = String(onlineCount);
    pill.style.display = onlineCount > 0 ? "inline-flex" : "none";
  }

  // Alerta de confirmação manual no título da página + toast
  const manualJob = (data.jobs || []).find(j => j.status === "waiting_manual" && j.waiting_manual_software);
  if (manualJob) {
    const swNome = manualJob.waiting_manual_software.nome || "";
    document.title = `⚠ Confirmar: ${swNome} — ${APP_TITLE}`;
    const mKey = `${manualJob.job_id}:${manualJob.waiting_manual_software.software_id}`;
    if (mKey !== WB_LAST_MANUAL_KEY) {
      WB_LAST_MANUAL_KEY = mKey;
      toast(`Bancada (${manualJob.hostname}): confirme "${swNome}" na tela do PC!`, "fi-sr-exclamation");
    }
  } else {
    WB_LAST_MANUAL_KEY = "";
    document.title = APP_TITLE;
  }

  renderBancada();
}

function wbStatusSessaoMeta(sess) {
  if (!sess.online || sess.status === "offline") return ["Offline", "b-pendente", ""];
  if (sess.status === "waiting_manual") return ["Confirmar na tela!", "b-manual", "manual"];
  if (sess.status === "installing") return ["Instalando...", "b-baixando", "busy"];
  if (sess.status === "scanning") return ["Escaneando...", "b-resolvendo", "busy"];
  return ["Pronto na bancada", "b-ok", "online"];
}

function wbStatusItemMeta(st) {
  const map = {
    na_fila: ["Na fila", "b-pendente", ""],
    baixando: ["Baixando...", "b-baixando", "fi-sr-arrow-small-down"],
    instalando: ["Instalando...", "b-baixando", "fi-sr-refresh"],
    aguardando_manual: ["Confirmar na tela!", "b-manual", "fi-sr-exclamation"],
    instalado: ["Instalado", "b-ok", "fi-sr-check"],
    erro: ["Erro", "b-falha", "fi-sr-cross-small"],
    nao_instalado: ["Ausente", "b-manual", "fi-sr-ban"],
  };
  return map[st] || [st || "Na fila", "b-pendente", ""];
}

function renderBancada() {
  const url = WORKBENCH.server_url || window.location.origin;
  const warnLocal = document.getElementById("wb-local-only-warn");
  if (warnLocal) warnLocal.style.display = WORKBENCH.is_network_exposed === false ? "flex" : "none";

  const urlText = document.getElementById("wb-server-url-text");
  if (urlText) urlText.textContent = url;
  const oneLiner = document.getElementById("wb-oneliner");
  if (oneLiner) oneLiner.textContent = `irm ${url}/bancada | iex`;

  const wbBtnAuth = document.getElementById("wb-btn-smb-auth");
  if (wbBtnAuth) {
    const dest = (document.getElementById("destino-input")?.value || "").trim().toLowerCase();
    wbBtnAuth.style.display = (!SMB_AUTHENTICATED && dest.startsWith("smb://")) ? "inline-flex" : "none";
  }

  // Banner de confirmação manual
  const manualJob = (WORKBENCH.jobs || []).find(j => j.status === "waiting_manual" && j.waiting_manual_software);
  const banner = document.getElementById("wb-manual-banner");
  if (banner) {
    if (manualJob) {
      banner.style.display = "flex";
      document.getElementById("wb-manual-banner-title").textContent =
        `Aguardando confirmação manual em ${manualJob.hostname}: ${manualJob.waiting_manual_software.nome}`;
    } else {
      banner.style.display = "none";
    }
  }

  // Lista de PCs conectados na bancada
  const listEl = document.getElementById("wb-sessions-list");
  if (!listEl) return;
  const sessions = WORKBENCH.sessions || [];
  if (sessions.length === 0) {
    listEl.innerHTML = `
      <div class="wb-empty">
        <div style="font-size:1.4rem; margin-bottom:6px;"><i class="fi fi-sr-laptop"></i></div>
        <div><strong>Nenhum computador conectado na bancada ainda.</strong></div>
        <div class="small" style="margin-top:4px;">Execute o comando acima (ou dê duplo clique em <code>Conectar_LabSync.bat</code>) no PC Windows da bancada — ele aparecerá aqui automaticamente.</div>
      </div>
    `;
  } else {
    listEl.innerHTML = `<div class="wb-session-list">` + sessions.map(s => {
      const [stLabel, stBadge, dotCls] = wbStatusSessaoMeta(s);
      const instSet = new Set(s.installed_ids || []);
      const totalCat = CATALOGO.length;
      const qtdInst = CATALOGO.filter(sw => instSet.has(sw.id)).length;
      const qtdFalt = Math.max(0, totalCat - qtdInst);
      const busy = s.status === "installing" || s.status === "waiting_manual" || s.status === "scanning";
      const cardCls = !s.online ? "offline" : (s.status === "waiting_manual" ? "waiting-manual" : "");

      const modelOpts = `<option value="">(Criar/detectar automaticamente: ${escapeHtml(s.machine_name || s.hardware)})</option>` +
        MAQUINAS.map(m => `<option value="${escapeHtml(m.id)}" ${s.machine_id === m.id ? "selected" : ""}>${escapeHtml(m.nome)}</option>`).join("");

      return `
        <div class="wb-session-card ${cardCls}">
          <div style="min-width:260px; flex:1;">
            <div class="row" style="gap:8px; margin-bottom:4px;">
              <strong><span class="wb-dot ${dotCls}"></span>${escapeHtml(s.hostname)}</strong>
              <span class="badge ${stBadge}">${escapeHtml(stLabel)}</span>
              <span class="small"><code>${escapeHtml(s.ip || "")}</code></span>
            </div>
            <div class="small">
              Hardware: <strong>${escapeHtml(s.hardware || "Desconhecido")}</strong>
              ${s.username ? ` &middot; Usuário: <code>${escapeHtml(s.username)}</code>` : ""}
              &middot; <strong>${qtdInst}/${totalCat}</strong> instalados (${qtdFalt} faltando)
            </div>
            <div class="row" style="margin-top:8px; gap:8px;">
              <span class="small">Modelo na matriz:</span>
              <select style="height:28px; font-size:0.8rem;" onchange="vincularModeloBancada('${escapeJs(s.session_id)}', this.value)">
                ${modelOpts}
              </select>
            </div>
          </div>

          <div class="row" style="gap:6px; flex-wrap:wrap;">
            ${s.online ? `
              <button class="btn-primary" ${busy ? "disabled" : ""} onclick="abrirModalInstalarBancada('${escapeJs(s.session_id)}', 'faltantes')">
                <i class="fi fi-sr-play"></i> Instalar faltantes (${qtdFalt})
              </button>
              <button ${busy ? "disabled" : ""} onclick="abrirModalInstalarBancada('${escapeJs(s.session_id)}', 'todos')">
                <i class="fi fi-sr-list-check"></i> Escolher softwares
              </button>
              <button class="btn-sm" ${busy ? "disabled" : ""} onclick="reescanearBancada('${escapeJs(s.session_id)}')" title="Re-escanear softwares já instalados neste PC">
                <i class="fi fi-sr-refresh"></i>
              </button>
            ` : `
              <button class="btn-sm" onclick="removerSessaoBancada('${escapeJs(s.session_id)}')" title="Remover da lista">
                <i class="fi fi-sr-trash"></i> Remover
              </button>
            `}
          </div>
        </div>
      `;
    }).join("") + `</div>`;
  }

  renderJobBancada();
}

function renderJobBancada() {
  const card = document.getElementById("wb-job-card");
  if (!card) return;
  const jobs = WORKBENCH.jobs || [];
  let job = jobs.find(j => j.job_id === WB_ACTIVE_JOB_ID);
  if (!job) {
    job = jobs.find(j => ["running", "waiting_manual", "pending"].includes(j.status)) || jobs[0];
  }
  if (!job) {
    card.style.display = "none";
    return;
  }
  WB_ACTIVE_JOB_ID = job.job_id;
  card.style.display = "block";

  const isActive = ["running", "waiting_manual", "pending"].includes(job.status);
  const pct = job.total ? Math.round((job.done / job.total) * 100) : 0;

  document.getElementById("wb-job-title").textContent =
    `Instalação em ${job.hostname} (${job.machine_name || "Bancada"})`;
  document.getElementById("wb-job-meta").textContent =
    `Início: ${job.started_at}${job.finished_at ? ` | Término: ${job.finished_at}` : ""}${job.status_final ? ` | ${job.status_final}` : ""}`;

  const badge = document.getElementById("wb-job-status-badge");
  const stMap = {
    pending: ["Aguardando PC...", "b-resolvendo"],
    running: ["Instalando...", "b-baixando"],
    waiting_manual: ["Aguardando confirmação na tela", "b-manual"],
    completed: ["Concluído", "b-ok"],
    cancelled: ["Cancelado", "b-falha"],
    failed: ["Falha", "b-falha"],
  };
  const [bLbl, bCls] = stMap[job.status] || [job.status, "b-pendente"];
  badge.className = `badge ${bCls}`;
  badge.textContent = bLbl;

  const btnCancel = document.getElementById("wb-btn-cancel-job");
  if (btnCancel) {
    btnCancel.style.display = isActive ? "inline-flex" : "none";
    btnCancel.disabled = !!job.cancel_requested;
  }

  const fill = document.getElementById("wb-job-progress-fill");
  fill.style.width = `${pct}%`;
  fill.className = `progress-fill ${job.status === "completed" ? "done" : (job.status === "failed" || job.status === "cancelled" ? "err" : "")}`;
  document.getElementById("wb-job-progress-text").textContent =
    `${job.done} / ${job.total} processados (${pct}%) · ${job.instalados} instalados · ${job.erros} erros · ${job.nao_instalados} ausentes`;

  const tbody = document.getElementById("wb-job-tbody");
  tbody.innerHTML = (job.items || []).map(it => {
    const [lbl, cls, icon] = wbStatusItemMeta(it.status);
    const iconHtml = icon ? `<i class="fi ${icon}"></i>` : "";
    const extraCode = it.status === "erro" && it.exit_code ? ` (Código: ${it.exit_code})` : "";
    return `
      <tr>
        <td style="font-weight:500;">${escapeHtml(it.nome)}</td>
        <td><span class="small">${escapeHtml(it.fase || "")}</span></td>
        <td><span class="badge ${cls}">${iconHtml}${escapeHtml(lbl)}</span></td>
        <td><span class="small">${escapeHtml((it.motivo || "") + extraCode)}</span></td>
      </tr>
    `;
  }).join("");

  const logEl = document.getElementById("wb-job-log");
  logEl.textContent = (job.logs || []).join("\n");
  logEl.scrollTop = logEl.scrollHeight;
}

async function copiarComandoBancada() {
  const txt = document.getElementById("wb-oneliner")?.textContent || "";
  if (!txt) return;
  try {
    await navigator.clipboard.writeText(txt);
    toast("Comando copiado! Cole no PowerShell do PC da bancada", "fi-sr-copy");
  } catch (e) {
    toast("Selecione e copie o comando manualmente", "fi-sr-exclamation");
  }
}

function baixarLauncherBancada() {
  window.location.href = "/api/workbench/launcher.bat";
  toast("Baixando Conectar_LabSync.bat...", "fi-sr-download");
}

async function salvarLauncherBancadaSmb() {
  const destino = document.getElementById("destino-input")?.value.trim() || "";
  const resp = await fetch("/api/workbench/save-bat-smb", {
    method: "POST",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify({ destino }),
  });
  const data = await resp.json();
  if (data.needs_auth) {
    abrirModalSmbAuth({ type: "workbench_save_bat" }, data.error || "");
    return;
  }
  if (!resp.ok || !data.ok) {
    toast(data.error || "Erro ao salvar .bat no Samba", "fi-sr-exclamation");
    return;
  }
  toast(data.saved_smb ? `Salvo em ${data.saved_smb}` : `Salvo em ${data.saved_path}`, "fi-sr-disk");
}

async function vincularModeloBancada(sessionId, machineId) {
  const resp = await fetch("/api/workbench/bind-machine", {
    method: "POST",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify({ session_id: sessionId, machine_id: machineId }),
  });
  const data = await resp.json();
  if (!resp.ok || !data.ok) {
    toast(data.error || "Erro ao vincular modelo", "fi-sr-exclamation");
    return;
  }
  toast("Modelo vinculado ao PC da bancada");
}

async function reescanearBancada(sessionId) {
  const resp = await fetch("/api/workbench/rescan", {
    method: "POST",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify({ session_id: sessionId }),
  });
  const data = await resp.json();
  if (!resp.ok || !data.ok) {
    toast(data.error || "Erro ao solicitar scan", "fi-sr-exclamation");
    return;
  }
  toast("Re-escaneamento solicitado ao PC da bancada", "fi-sr-refresh");
}

async function removerSessaoBancada(sessionId) {
  await fetch("/api/workbench/remove", {
    method: "POST",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify({ session_id: sessionId }),
  });
}

function abrirModalInstalarBancada(sessionId, modo = "faltantes") {
  const sess = (WORKBENCH.sessions || []).find(s => s.session_id === sessionId);
  if (!sess) return;
  WB_MODAL_SESSION_ID = sessionId;
  const instSet = new Set(sess.installed_ids || []);
  WB_MODAL_SELECTED = new Set();

  if (modo === "faltantes") {
    CATALOGO.forEach(sw => {
      if (!instSet.has(sw.id)) WB_MODAL_SELECTED.add(sw.id);
    });
    document.getElementById("wb-inst-filter").value = "faltantes";
  } else {
    document.getElementById("wb-inst-filter").value = "todos";
  }

  document.getElementById("wb-inst-search").value = "";
  document.getElementById("wb-inst-skip-manual").checked = false;
  document.getElementById("wb-inst-force").checked = false;
  document.getElementById("wb-inst-pc-name").textContent = `${sess.hostname} (${sess.machine_name || sess.hardware})`;
  document.getElementById("wb-inst-pc-meta").textContent =
    `IP: ${sess.ip} | Já detectados no PC: ${instSet.size} de ${CATALOGO.length} softwares.`;

  renderListaModalBancada();
  document.getElementById("modal-wb-install").showModal();
}

function getListaFiltradaModalBancada() {
  const sess = (WORKBENCH.sessions || []).find(s => s.session_id === WB_MODAL_SESSION_ID);
  const instSet = new Set((sess && sess.installed_ids) || []);
  const q = (document.getElementById("wb-inst-search")?.value || "").trim().toLowerCase();
  const flt = document.getElementById("wb-inst-filter")?.value || "faltantes";

  return CATALOGO.filter(sw => {
    if (q && !sw.nome.toLowerCase().includes(q) && !(sw.aliases || []).some(a => a.includes(q))) return false;
    if (flt === "faltantes" && instSet.has(sw.id)) return false;
    if (flt === "silenciosos" && sw.fase_ps1 === "manual") return false;
    if (flt === "manuais" && sw.fase_ps1 !== "manual") return false;
    return true;
  });
}

function renderListaModalBancada() {
  const sess = (WORKBENCH.sessions || []).find(s => s.session_id === WB_MODAL_SESSION_ID);
  const instSet = new Set((sess && sess.installed_ids) || []);
  const lista = getListaFiltradaModalBancada();
  const box = document.getElementById("wb-inst-list");
  if (!box) return;

  if (lista.length === 0) {
    box.innerHTML = `<div class="small" style="padding:20px; text-align:center;">Nenhum software neste filtro.</div>`;
  } else {
    box.innerHTML = lista.map(sw => {
      const checked = WB_MODAL_SELECTED.has(sw.id) ? "checked" : "";
      const jaTem = instSet.has(sw.id);
      const itemSt = ITEMS[sw.id] || {};
      const temArq = ["existente", "ok"].includes(itemSt.status);
      const faseBadge = sw.fase_ps1 === "manual"
        ? `<span class="badge b-manual">Manual</span>`
        : (sw.fase_ps1 === "portatil" ? `<span class="badge b-pendente">Portátil</span>` : `<span class="badge b-pendente">Silencioso</span>`);
      const pcBadge = jaTem ? `<span class="badge b-ok">Já no PC</span>` : "";
      const arqBadge = temArq ? `<span class="small" style="color:var(--green);">Na pasta</span>` : `<span class="small">Verificar pasta</span>`;
      return `
        <label class="wb-sw-row">
          <span class="wb-sw-row-left">
            <input type="checkbox" ${checked} onchange="toggleSoftwareModalBancada('${escapeJs(sw.id)}', this.checked)" />
            <span>
              <div style="font-weight:500;">${escapeHtml(sw.nome)}</div>
              <div class="small">${escapeHtml(sw.categoria)}</div>
            </span>
          </span>
          <span class="row" style="gap:6px;">
            ${pcBadge}
            ${faseBadge}
            ${arqBadge}
          </span>
        </label>
      `;
    }).join("");
  }
  document.getElementById("wb-inst-count").textContent = `${WB_MODAL_SELECTED.size} selecionado(s)`;
  document.getElementById("wb-btn-start-install").disabled = WB_MODAL_SELECTED.size === 0;
}

function toggleSoftwareModalBancada(swId, checked) {
  if (checked) WB_MODAL_SELECTED.add(swId);
  else WB_MODAL_SELECTED.delete(swId);
  document.getElementById("wb-inst-count").textContent = `${WB_MODAL_SELECTED.size} selecionado(s)`;
  document.getElementById("wb-btn-start-install").disabled = WB_MODAL_SELECTED.size === 0;
}

function selecionarVisiveisModalBancada(val) {
  getListaFiltradaModalBancada().forEach(sw => {
    if (val) WB_MODAL_SELECTED.add(sw.id);
    else WB_MODAL_SELECTED.delete(sw.id);
  });
  renderListaModalBancada();
}

async function confirmarInstalacaoBancada() {
  const ids = Array.from(WB_MODAL_SELECTED);
  if (!WB_MODAL_SESSION_ID || ids.length === 0) return;
  const payload = {
    session_id: WB_MODAL_SESSION_ID,
    ids,
    destino: document.getElementById("destino-input")?.value.trim() || "",
    pular_interativos: document.getElementById("wb-inst-skip-manual").checked,
    forcar_reinstalacao: document.getElementById("wb-inst-force").checked,
  };
  document.getElementById("modal-wb-install").close();
  await dispararJobBancada(payload);
}

async function dispararJobBancada(payload) {
  const resp = await fetch("/api/workbench/start-job", {
    method: "POST",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify(payload),
  });
  const data = await resp.json();
  if (data.needs_auth) {
    abrirModalSmbAuth({ type: "workbench_install", payload }, data.error || "");
    return;
  }
  if (!resp.ok || !data.ok) {
    toast(data.error || "Erro ao iniciar instalação na bancada", "fi-sr-exclamation");
    return;
  }
  WB_ACTIVE_JOB_ID = data.job.job_id;
  toast(`Instalação iniciada em ${data.job.hostname} (${data.job.total} softwares)`, "fi-sr-play");
  await carregarBancada();
}

async function cancelarJobBancada() {
  if (!WB_ACTIVE_JOB_ID) return;
  const resp = await fetch("/api/workbench/cancel-job", {
    method: "POST",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify({ job_id: WB_ACTIVE_JOB_ID }),
  });
  const data = await resp.json();
  if (!resp.ok || !data.ok) {
    toast(data.error || "Erro ao cancelar", "fi-sr-exclamation");
    return;
  }
  toast("Cancelamento solicitado (parará após o instalador atual)", "fi-sr-stop");
}

carregarEstadoInicial();
window.addEventListener("DOMContentLoaded", () => {
  trocarTela(_telaFromPathname(window.location.pathname), { replaceHistory: true });
});
