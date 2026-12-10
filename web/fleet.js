/* Laboratórios (Hierarquia Multi-nível Campus/Andar/Sala + Visão Agrupada + Ordenação Server-Side + Drawer + Kit Windows) */

let FLEET_LOCATIONS = [];
let FLEET_SELECTED_LOC = "global";
let FLEET_ONLY_UNASSIGNED = false;
let FLEET_ASSIGN_CANDIDATES = [];
let FLEET_ASSIGN_SELECTED = new Set();
let FLEET_COLLAPSED = new Set();
let FLEET_PAGE = 1;
let FLEET_TOTAL_PAGES = 1;
let FLEET_PAGE_ITEMS = [];
let FLEET_SELECTED_MACHINES = new Set();
let FLEET_SORT = { by: "hostname", dir: "asc" };
let FLEET_VIEW_MODE = "table"; // 'table' | 'grouped'
let FLEET_SEARCH_TIMER = null;
let FLEET_PROFILE_CTX = null; // { mode: 'location'|'machine', id, inherited: Set, rules: Object, installedMap?: Object }
let FLEET_MACHINE_VIEW = null; // { machine, softwares, filter, sortBy, sortDir }
let FLEET_DEPLOY_CTX = null; // { scopePayload, title, preview, selected: Set }
let FLEET_AGENT_KIT = null;
let FLEET_EVENTS_BOUND = false;
let FLEET_LOGS_BUFFER = [];

async function fleetFetch(url, options = {}) {
  const opts = { credentials: "same-origin", ...options };
  const headers = new Headers(opts.headers || {});
  headers.set("X-LabSync-UI", "1");
  opts.headers = headers;

  const resp = await fetch(url, opts);
  if (resp.status === 401) {
    const dlg = document.getElementById("modal-fleet-auth");
    if (dlg && !dlg.open) {
      const inp = document.getElementById("fl-auth-token");
      if (inp) inp.value = "";
      dlg.showModal();
    }
  }
  return resp;
}

function fecharMenuFrota() {
  const menu = document.getElementById("fl-more-menu");
  if (menu) menu.open = false;
}

async function autenticarOperadorFrota() {
  const password = document.getElementById("fl-auth-token")?.value || "";
  if (!password) return;
  const resp = await fleetFetch("/api/fleet/admin/login", {
    method: "POST",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify({ password }),
  });
  const data = await resp.json().catch(() => ({}));
  if (!resp.ok || !data.ok) {
    toast(data.error || "Senha administrativa inválida.", "fi-sr-exclamation");
    return;
  }
  document.getElementById("modal-fleet-auth").close();
  const wrap = document.getElementById("fl-logout-wrap");
  if (wrap) wrap.style.display = "block";
  toast("Acesso de operador TI liberado.");
  carregarFrota(true);
}

async function sairOperadorFrota() {
  await fleetFetch("/api/fleet/admin/logout", { method: "POST" }).catch(() => {});
  const wrap = document.getElementById("fl-logout-wrap");
  if (wrap) wrap.style.display = "none";
  toast("Sessão encerrada.");
  carregarFrota(true);
}

async function atualizarEstadoAuthFrota() {
  try {
    const resp = await fleetFetch("/api/fleet/admin/status");
    if (!resp.ok) return;
    const st = await resp.json();
    const wrap = document.getElementById("fl-logout-wrap");
    if (wrap) wrap.style.display = st.authenticated && !st.local_access ? "block" : "none";
  } catch (e) {}
}

function _handleMachineActionClick(e) {
  const chk = e.target.closest("input[data-machine-check]");
  if (chk) {
    toggleMaquinaFrota(chk.dataset.machineCheck, chk.checked);
    return;
  }
  const btn = e.target.closest("button[data-action][data-machine-id]");
  if (btn) {
    const action = btn.dataset.action;
    const mid = btn.dataset.machineId;
    if (!mid) return;
    if (action === "profile") {
      abrirPerfilMaquinaFrota(mid);
    } else if (action === "rescan") {
      varrerMaquinaFrota(mid);
    } else if (action === "overrides") {
      abrirModalOverridesMaquina(mid);
    } else if (action === "edit") {
      abrirModalEditarMaquinaFrota(mid);
    } else if (action === "delete") {
      const item = FLEET_PAGE_ITEMS.find((x) => x.id === mid);
      excluirMaquinaFrota(mid, item ? item.hostname : mid);
    }
    return;
  }
  const grpBtn = e.target.closest("button[data-group-action][data-group-loc]");
  if (grpBtn) {
    e.preventDefault();
    e.stopPropagation();
    const act = grpBtn.dataset.groupAction;
    const lid = grpBtn.dataset.groupLoc;
    if (act === "rescan") {
      varrerEscopoFrota(lid);
    } else if (act === "deploy") {
      dispararImplantacaoEscopo(lid);
    } else if (act === "focus") {
      selecionarLocalFrota(lid);
    }
  }
}

function _bindFleetDelegatedEvents() {
  if (FLEET_EVENTS_BOUND) return;
  FLEET_EVENTS_BOUND = true;

  // Fecha menu overflow ao clicar fora
  document.addEventListener("click", (e) => {
    const menu = document.getElementById("fl-more-menu");
    if (menu && menu.open && !menu.contains(e.target)) {
      menu.open = false;
    }
  });

  const tree = document.getElementById("fl-tree");
  if (tree) {
    tree.addEventListener("click", (e) => {
      const chev = e.target.closest("button[data-toggle-loc]");
      if (chev) {
        const lid = chev.dataset.toggleLoc;
        if (FLEET_COLLAPSED.has(lid)) FLEET_COLLAPSED.delete(lid);
        else FLEET_COLLAPSED.add(lid);
        renderArvoreFrota();
        return;
      }
      const addBtn = e.target.closest("button[data-add-child]");
      if (addBtn) {
        abrirModalNovaLocalizacao(addBtn.dataset.addChild);
        return;
      }
      const btn = e.target.closest("button[data-loc-id]");
      if (btn && btn.dataset.locId) {
        selecionarLocalFrota(btn.dataset.locId);
      }
    });
  }

  const crumb = document.getElementById("fl-breadcrumb");
  if (crumb) {
    crumb.addEventListener("click", (e) => {
      const btn = e.target.closest("button[data-crumb-id]");
      if (btn && btn.dataset.crumbId) selecionarLocalFrota(btn.dataset.crumbId);
    });
  }

  const tbody = document.getElementById("fl-tbody");
  if (tbody) {
    tbody.addEventListener("change", (e) => {
      const chk = e.target.closest("input[data-machine-check]");
      if (chk) toggleMaquinaFrota(chk.dataset.machineCheck, chk.checked);
    });
    tbody.addEventListener("click", _handleMachineActionClick);
  }

  const grpWrap = document.getElementById("fl-view-grouped");
  if (grpWrap) {
    grpWrap.addEventListener("change", (e) => {
      const chk = e.target.closest("input[data-machine-check]");
      if (chk) toggleMaquinaFrota(chk.dataset.machineCheck, chk.checked);
    });
    grpWrap.addEventListener("click", _handleMachineActionClick);
  }

  const profList = document.getElementById("fl-prof-list");
  if (profList) {
    profList.addEventListener("click", (e) => {
      const btn = e.target.closest("button[data-sw-id][data-sw-mode]");
      if (!btn) return;
      definirRegraPerfil(btn.dataset.swId, btn.dataset.swMode);
    });
  }
}

async function carregarFrota(resetPage = false) {
  _bindFleetDelegatedEvents();
  if (resetPage) FLEET_PAGE = 1;
  await atualizarEstadoAuthFrota();
  await carregarFrotaLocalizacoes();
  await carregarFrotaMaquinas(FLEET_PAGE);
  await carregarFrotaDeployments();
  await carregarLogsFrota();
}

async function carregarLogsFrota() {
  try {
    const resp = await fleetFetch("/api/fleet/logs");
    if (!resp.ok) return;
    const data = await resp.json();
    FLEET_LOGS_BUFFER = Array.isArray(data.logs) ? data.logs : [];
    renderConsoleFrota();
  } catch (e) {}
}

function appendFleetLog(line) {
  if (!line) return;
  FLEET_LOGS_BUFFER.push(line);
  if (FLEET_LOGS_BUFFER.length > 250) {
    FLEET_LOGS_BUFFER = FLEET_LOGS_BUFFER.slice(-250);
  }
  renderConsoleFrota();
}

function limparConsoleFrota() {
  FLEET_LOGS_BUFFER = [];
  renderConsoleFrota();
}

function renderConsoleFrota() {
  const el = document.getElementById("fl-console");
  const badge = document.getElementById("fl-console-badge");
  if (badge) {
    const n = FLEET_LOGS_BUFFER.length;
    badge.textContent = `${n} ${n === 1 ? "evento" : "eventos"}`;
    badge.className = n > 0 ? "badge b-ok tabular" : "badge b-pendente tabular";
  }
  if (!el) return;
  if (!FLEET_LOGS_BUFFER.length) {
    el.textContent = "Aguardando eventos dos laboratórios (check-in, varredura, wake, bancada)...";
    return;
  }
  el.textContent = FLEET_LOGS_BUFFER.join("\n");
  el.scrollTop = el.scrollHeight;
}

async function carregarFrotaLocalizacoes() {
  try {
    const resp = await fleetFetch("/api/fleet/locations");
    if (!resp.ok) return;
    const data = await resp.json();
    FLEET_LOCATIONS = data.locations || [];
    if (!FLEET_LOCATIONS.some((l) => l.id === FLEET_SELECTED_LOC)) {
      FLEET_SELECTED_LOC = "global";
    }
    renderArvoreFrota();
    renderBreadcrumbFrota();
  } catch (e) {}
}

function _getLocationAncestors(locId) {
  const byId = {};
  FLEET_LOCATIONS.forEach((l) => { byId[l.id] = l; });
  const chain = [];
  const seen = new Set();
  let cur = byId[locId];
  while (cur && !seen.has(cur.id)) {
    seen.add(cur.id);
    chain.push(cur);
    cur = cur.parent_id ? byId[cur.parent_id] : null;
  }
  return chain.reverse();
}

function renderBreadcrumbFrota() {
  const el = document.getElementById("fl-breadcrumb");
  if (!el) return;
  const chain = _getLocationAncestors(FLEET_SELECTED_LOC);
  if (!chain.length) {
    el.innerHTML = '<span class="fleet-crumb current">Global (Base do Campus)</span>';
    return;
  }
  el.innerHTML = chain
    .map((loc, idx) => {
      const isLast = idx === chain.length - 1;
      const sep = idx > 0 ? '<span class="fleet-crumb-sep">›</span>' : "";
      const icon = loc.kind === "global" ? "fi-sr-globe" : loc.kind === "category" ? "fi-sr-building" : "fi-sr-computer";
      if (isLast) {
        return `${sep}<span class="fleet-crumb current" style="display:inline-flex;align-items:center;gap:5px;"><i class="fi ${icon}"></i>${escapeHtml(loc.name)}</span>`;
      }
      return `${sep}<button type="button" class="fleet-crumb" data-crumb-id="${escapeHtml(loc.id)}">${escapeHtml(loc.name)}</button>`;
    })
    .join("");
}

function renderArvoreFrota() {
  const box = document.getElementById("fl-tree");
  if (!box) return;
  const filterQ = (document.getElementById("fl-loc-search")?.value || "").trim().toLowerCase();

  const byParent = {};
  FLEET_LOCATIONS.forEach((loc) => {
    const pid = loc.parent_id || "__root__";
    (byParent[pid] = byParent[pid] || []).push(loc);
  });

  // Quando há filtro de texto na árvore, mantém nós que casam ou têm descendentes que casam
  const matchSet = new Set();
  if (filterQ) {
    const visitMatch = (loc) => {
      const selfOk = (loc.name || "").toLowerCase().includes(filterQ) || (loc.description || "").toLowerCase().includes(filterQ);
      const kids = byParent[loc.id] || [];
      let childOk = false;
      kids.forEach((k) => { if (visitMatch(k)) childOk = true; });
      if (selfOk || childOk) {
        matchSet.add(loc.id);
        return true;
      }
      return false;
    };
    (byParent["__root__"] || []).forEach(visitMatch);
  }

  const html = [];
  function walk(parentKey, depth) {
    const children = byParent[parentKey] || [];
    children.forEach((loc) => {
      if (filterQ && !matchSet.has(loc.id)) return;
      const kids = byParent[loc.id] || [];
      const hasKids = kids.length > 0;
      const isCollapsed = !filterQ && FLEET_COLLAPSED.has(loc.id);
      const isSel = loc.id === FLEET_SELECTED_LOC;
      const padLeft = Math.min(depth, 5) * 12;
      const icon = loc.kind === "global"
        ? "fi-sr-globe"
        : loc.kind === "category"
          ? "fi-sr-building"
          : "fi-sr-computer";
      const count = loc.kind === "room" ? loc.direct_machine_count : loc.total_machine_count;
      const chevHtml = hasKids
        ? `<button type="button" class="fleet-chevron" data-toggle-loc="${escapeHtml(loc.id)}" title="${isCollapsed ? "Expandir" : "Recolher"}">${isCollapsed ? "▸" : "▾"}</button>`
        : `<span class="fleet-chevron placeholder">▸</span>`;
      const addHtml = loc.kind !== "room"
        ? `<button type="button" class="fleet-quick-add" data-add-child="${escapeHtml(loc.id)}" title="Criar subnível ou sala dentro de ${escapeHtml(loc.name)}"><i class="fi fi-sr-plus"></i></button>`
        : `<span class="fleet-quick-add placeholder">+</span>`;

      html.push(
        `<div class="fleet-tree-row" style="padding-left:${padLeft}px;">` +
          chevHtml +
          `<button type="button" class="fleet-node ${isSel ? "active" : ""}" data-loc-id="${escapeHtml(loc.id)}" title="${escapeHtml(loc.name)}">` +
            `<span style="display:inline-flex;align-items:center;gap:6px;flex:1;min-width:0;overflow:hidden;">` +
            `<i class="fi ${icon}" style="flex-shrink:0;"></i><span style="overflow:hidden;text-overflow:ellipsis;white-space:nowrap;">${escapeHtml(loc.name)}</span></span>` +
            `<span class="fleet-count">${Number(count || 0)}</span>` +
          `</button>` +
          addHtml +
        `</div>`
      );
      if (hasKids && !isCollapsed) {
        walk(loc.id, depth + 1);
      }
    });
  }
  walk("__root__", 0);
  box.innerHTML = html.join("") || '<div class="small" style="padding:10px;text-align:center;">Nenhum local encontrado.</div>';

  const cur = FLEET_LOCATIONS.find((l) => l.id === FLEET_SELECTED_LOC);
  const infoEl = document.getElementById("fl-selected-loc-info");
  if (infoEl && cur) {
    infoEl.textContent = `${cur.name} · ${cur.include_count || 0} incl., ${cur.exclude_count || 0} excl.`;
  }
  const editActions = document.getElementById("fl-loc-edit-actions");
  if (editActions) editActions.style.display = cur && cur.id !== "global" ? "flex" : "none";

  const btnAssign = document.getElementById("fl-btn-assign-loc");
  if (btnAssign) btnAssign.style.display = cur && cur.id !== "global" ? "inline-flex" : "none";

  const globalLoc = FLEET_LOCATIONS.find((l) => l.id === "global");
  const hasOtherLocs = FLEET_LOCATIONS.some((l) => l.id !== "global");
  const unassignedCount = globalLoc ? Number(globalLoc.direct_machine_count || 0) : 0;
  const btnUn = document.getElementById("fl-btn-unassigned");
  const txtUn = document.getElementById("fl-btn-unassigned-txt");
  if (btnUn && txtUn) {
    const showUn = hasOtherLocs && (unassignedCount > 0 || FLEET_ONLY_UNASSIGNED);
    btnUn.style.display = showUn ? "inline-flex" : "none";
    txtUn.textContent = FLEET_ONLY_UNASSIGNED
      ? `Mostrando sem sala (${unassignedCount}) — ver todas`
      : `${unassignedCount} máquina${unassignedCount === 1 ? "" : "s"} sem sala`;
  }
}

function selecionarLocalFrota(locId) {
  FLEET_SELECTED_LOC = locId;
  FLEET_ONLY_UNASSIGNED = false;
  FLEET_SELECTED_MACHINES.clear();
  atualizarBarraSelecaoFrota();
  renderArvoreFrota();
  renderBreadcrumbFrota();
  carregarFrotaMaquinas(1);
}

function toggleFiltroSemSalaFrota() {
  FLEET_SELECTED_LOC = "global";
  FLEET_ONLY_UNASSIGNED = !FLEET_ONLY_UNASSIGNED;
  FLEET_SELECTED_MACHINES.clear();
  atualizarBarraSelecaoFrota();
  renderArvoreFrota();
  renderBreadcrumbFrota();
  carregarFrotaMaquinas(1);
}

function toggleFiltroKpiFrota(kpi) {
  const stSel = document.getElementById("fl-filter-status");
  const cpSel = document.getElementById("fl-filter-compliance");
  if (!stSel || !cpSel) return;

  if (kpi === "all") {
    stSel.value = "";
    cpSel.value = "";
  } else if (kpi === "sleeping") {
    stSel.value = stSel.value === "sleeping" ? "" : "sleeping";
    cpSel.value = "";
  } else if (kpi === "installing") {
    stSel.value = stSel.value === "installing" ? "" : "installing";
    cpSel.value = "";
  } else if (kpi === "missing") {
    cpSel.value = cpSel.value === "missing" ? "" : "missing";
    stSel.value = "";
  } else if (kpi === "error") {
    cpSel.value = cpSel.value === "error" ? "" : "error";
    stSel.value = "";
  }
  sincronizarKpiFrota();
  carregarFrotaMaquinas(1);
}

function sincronizarKpiFrota() {
  const st = document.getElementById("fl-filter-status")?.value || "";
  const cp = document.getElementById("fl-filter-compliance")?.value || "";
  let active = "all";
  if (cp === "error") active = "error";
  else if (cp === "missing") active = "missing";
  else if (st === "installing" || st === "waiting_manual") active = "installing";
  else if (st === "sleeping" || st === "online") active = "sleeping";
  else if (st || cp) active = "";

  document.querySelectorAll("[data-fl-kpi]").forEach((el) => {
    const isAtivo = el.dataset.flKpi === active;
    el.classList.toggle("active", isAtivo);
    el.setAttribute("aria-pressed", isAtivo ? "true" : "false");
  });
}

function sincronizarKpiEBuscarFrota() {
  sincronizarKpiFrota();
  carregarFrotaMaquinas(1);
}

function ordenarTabelaFrota(col) {
  if (FLEET_SORT.by === col) {
    FLEET_SORT.dir = FLEET_SORT.dir === "asc" ? "desc" : "asc";
  } else {
    FLEET_SORT.by = col;
    FLEET_SORT.dir = col === "compliance" ? "asc" : "asc";
  }
  atualizarCabecalhosOrdenacaoFrota();
  carregarFrotaMaquinas(1);
}

function atualizarCabecalhosOrdenacaoFrota() {
  document.querySelectorAll("button[data-fl-sort]").forEach((btn) => {
    const col = btn.dataset.flSort;
    const isSorted = FLEET_SORT.by === col;
    btn.classList.toggle("sorted", isSorted);
    const arrow = btn.querySelector(".sort-arrow");
    if (arrow) arrow.textContent = isSorted ? (FLEET_SORT.dir === "asc" ? "↑" : "↓") : "↕";
    const th = btn.closest("th");
    if (th) th.setAttribute("aria-sort", isSorted ? (FLEET_SORT.dir === "asc" ? "ascending" : "descending") : "none");
  });
}

function definirModoVisaoFrota(mode) {
  FLEET_VIEW_MODE = mode === "grouped" ? "grouped" : "table";
  const btnT = document.getElementById("fl-view-btn-table");
  const btnG = document.getElementById("fl-view-btn-grouped");
  const vT = document.getElementById("fl-view-table");
  const vG = document.getElementById("fl-view-grouped");
  if (btnT) btnT.classList.toggle("active", FLEET_VIEW_MODE === "table");
  if (btnG) btnG.classList.toggle("active", FLEET_VIEW_MODE === "grouped");
  if (vT) vT.style.display = FLEET_VIEW_MODE === "table" ? "block" : "none";
  if (vG) vG.style.display = FLEET_VIEW_MODE === "grouped" ? "grid" : "none";
  if (FLEET_VIEW_MODE === "grouped") renderAgrupadoFrota();
}

function agendarBuscaFrota() {
  clearTimeout(FLEET_SEARCH_TIMER);
  FLEET_SEARCH_TIMER = setTimeout(() => carregarFrotaMaquinas(1), 220);
}

async function carregarFrotaMaquinas(page = 1) {
  FLEET_PAGE = Math.max(1, page);
  const q = (document.getElementById("fl-search")?.value || "").trim();
  const status = document.getElementById("fl-filter-status")?.value || "";
  const compliance = document.getElementById("fl-filter-compliance")?.value || "";
  const pageSize = document.getElementById("fl-page-size")?.value || "25";

  const params = new URLSearchParams();
  params.set("page", String(FLEET_PAGE));
  params.set("page_size", String(pageSize));
  params.set("sort_by", FLEET_SORT.by);
  params.set("sort_dir", FLEET_SORT.dir);
  if (q) params.set("q", q);
  if (status) params.set("status", status);
  if (compliance) params.set("compliance", compliance);

  const curLoc = FLEET_LOCATIONS.find((l) => l.id === FLEET_SELECTED_LOC);
  if (FLEET_ONLY_UNASSIGNED) {
    params.set("room_id", "global");
  } else if (curLoc && curLoc.kind === "room") {
    params.set("room_id", curLoc.id);
  } else if (curLoc && curLoc.kind === "category") {
    params.set("category_id", curLoc.id);
  }

  try {
    const resp = await fleetFetch(`/api/fleet/machines?${params.toString()}`);
    if (!resp.ok) return;
    const data = await resp.json();
    FLEET_PAGE = data.page || 1;
    FLEET_TOTAL_PAGES = data.total_pages || 1;
    FLEET_PAGE_ITEMS = data.items || [];
    atualizarCabecalhosOrdenacaoFrota();
    renderTabelaFrota(data);
    if (FLEET_VIEW_MODE === "grouped") renderAgrupadoFrota();
    atualizarBarraSelecaoFrota();
  } catch (e) {}
}

function _renderMachineRowHtml(m, showLocationCol = true) {
  const checked = FLEET_SELECTED_MACHINES.has(m.id) ? "checked" : "";
  const stBadge = _badgeStatusFrota(m.status);
  const compBadge = _badgeConformidadeFrota(m);
  const locText = m.location_id === "global"
    ? "Sem sala (Global)"
    : (m.location_path || m.location_name || "Global");
  const locCls = m.location_id === "global" ? "badge b-pendente" : "badge";
  return (
    `<tr>` +
    `<td style="width:32px;"><input type="checkbox" ${checked} data-machine-check="${escapeHtml(m.id)}" /></td>` +
    `<td><button type="button" class="fleet-machine-link" data-action="profile" data-machine-id="${escapeHtml(m.id)}" title="Abrir perfil completo desta máquina">${escapeHtml(m.hostname)}</button>` +
      `<div class="small">${escapeHtml(m.hardware_model || m.manufacturer || "Hardware não informado")}</div></td>` +
    (showLocationCol ? `<td><span class="${locCls}" title="${escapeHtml(locText)}">${escapeHtml(locText)}</span></td>` : "") +
    `<td class="tabular"><code>${escapeHtml(m.ip_address || "—")}</code>` +
      `<div class="small">${escapeHtml(m.mac_address || "")}</div></td>` +
    `<td>${stBadge}<div class="small">${escapeHtml(m.last_seen_at || "nunca conectou")}</div></td>` +
    `<td><button type="button" style="border:none;background:transparent;padding:0;height:auto;text-align:left;cursor:pointer;" data-action="profile" data-machine-id="${escapeHtml(m.id)}" title="Ver softwares instalados e faltantes">${compBadge}<div class="small tabular">${Number(m.installed_count || 0)}/${Number(m.expected_count || 0)} softwares${m.overrides_count ? ` · ${Number(m.overrides_count)} exc.` : ""}</div></button></td>` +
    `<td><div class="row" style="gap:4px; flex-wrap:nowrap;">` +
      `<button type="button" class="btn-sm" title="Abrir perfil da máquina" data-action="profile" data-machine-id="${escapeHtml(m.id)}"><i class="fi fi-sr-eye"></i></button>` +
      `<button type="button" class="btn-sm" title="Varrer softwares agora" data-action="rescan" data-machine-id="${escapeHtml(m.id)}"><i class="fi fi-sr-search"></i></button>` +
      `<button type="button" class="btn-sm" title="Editar cadastro / sala" data-action="edit" data-machine-id="${escapeHtml(m.id)}"><i class="fi fi-sr-settings"></i></button>` +
      `<button type="button" class="btn-sm" title="Excluir máquina" data-action="delete" data-machine-id="${escapeHtml(m.id)}" style="color:var(--red);"><i class="fi fi-sr-trash"></i></button>` +
    `</div></td>` +
    `</tr>`
  );
}

function renderTabelaFrota(data) {
  const facets = data.facets || {};
  const sc = facets.status_counts || {};
  const cc = facets.compliance_counts || {};

  const setTxt = (id, v) => {
    const el = document.getElementById(id);
    if (el) el.textContent = String(v);
  };
  setTxt("fl-st-total", data.total || 0);
  setTxt("fl-st-sleep", (sc.sleeping || 0) + (sc.online || 0));
  setTxt("fl-st-inst", (sc.installing || 0) + (sc.waiting_manual || 0));
  setTxt("fl-st-miss", cc.missing || 0);
  setTxt("fl-st-err", cc.error || 0);
  sincronizarKpiFrota();

  const tbody = document.getElementById("fl-tbody");
  if (tbody) {
    if (!FLEET_PAGE_ITEMS.length) {
      const curLoc = FLEET_LOCATIONS.find((l) => l.id === FLEET_SELECTED_LOC);
      const assignBtn = curLoc && curLoc.id !== "global"
        ? `<div style="margin-top:10px;"><button type="button" class="btn-sm btn-primary" onclick="abrirModalVincularMaquinasLocal()"><i class="fi fi-sr-computer"></i> Vincular máquinas a ${escapeHtml(curLoc.name)}</button></div>`
        : "";
      tbody.innerHTML =
        `<tr><td colspan="7" style="text-align:center; padding:32px; color:var(--text-muted);">` +
        `<div>Nenhuma máquina encontrada neste escopo/filtro.</div>${assignBtn}` +
        `</td></tr>`;
    } else {
      tbody.innerHTML = FLEET_PAGE_ITEMS.map((m) => _renderMachineRowHtml(m, true)).join("");
    }
  }

  const chkAll = document.getElementById("fl-chk-all");
  if (chkAll) {
    const nSel = FLEET_PAGE_ITEMS.filter((m) => FLEET_SELECTED_MACHINES.has(m.id)).length;
    chkAll.checked = FLEET_PAGE_ITEMS.length > 0 && nSel === FLEET_PAGE_ITEMS.length;
    chkAll.indeterminate = nSel > 0 && nSel < FLEET_PAGE_ITEMS.length;
  }

  setTxt("fl-page-info", `Página ${FLEET_PAGE} de ${FLEET_TOTAL_PAGES} (${data.total || 0} máquinas)`);
  const prev = document.getElementById("fl-btn-prev");
  const next = document.getElementById("fl-btn-next");
  if (prev) prev.disabled = FLEET_PAGE <= 1;
  if (next) next.disabled = FLEET_PAGE >= FLEET_TOTAL_PAGES;
}

function renderAgrupadoFrota() {
  const wrap = document.getElementById("fl-view-grouped");
  if (!wrap) return;
  if (!FLEET_PAGE_ITEMS.length) {
    wrap.innerHTML =
      `<div style="text-align:center; padding:32px; color:var(--text-muted); border:1px solid var(--border); border-radius:var(--radius);">` +
      `Nenhuma máquina encontrada neste escopo/filtro.` +
      `</div>`;
    return;
  }

  const groups = new Map();
  FLEET_PAGE_ITEMS.forEach((m) => {
    const key = m.location_id || "global";
    if (!groups.has(key)) {
      groups.set(key, {
        locId: key,
        title: m.location_path || m.location_name || "Global (Base do Campus)",
        items: [],
      });
    }
    groups.get(key).items.push(m);
  });

  const blocks = [];
  groups.forEach((g) => {
    const total = g.items.length;
    const okN = g.items.filter((x) => x.compliance === "compliant").length;
    const missN = g.items.filter((x) => x.compliance === "missing").length;
    const errN = g.items.filter((x) => x.compliance === "error").length;
    const okPct = total ? Math.round((okN / total) * 100) : 0;
    const missPct = total ? Math.round((missN / total) * 100) : 0;
    const errPct = total ? Math.max(0, 100 - okPct - missPct) : 0;

    blocks.push(
      `<details class="fleet-group-card" open>` +
        `<summary>` +
          `<span class="fleet-group-title">` +
            `<i class="fi fi-sr-building"></i>` +
            `<span>${escapeHtml(g.title)}</span>` +
            `<span class="fleet-count">${total} PC${total === 1 ? "" : "s"}</span>` +
          `</span>` +
          `<div class="fleet-group-health">` +
            `<span class="small tabular">${okN} ok${missN ? ` · ${missN} pend.` : ""}${errN ? ` · ${errN} erro` : ""}</span>` +
            `<div class="fleet-mini-bar" title="${okPct}% atualizados">` +
              `<div class="seg-ok" style="width:${okPct}%"></div>` +
              `<div class="seg-miss" style="width:${missPct}%"></div>` +
              `<div class="seg-err" style="width:${errPct}%"></div>` +
            `</div>` +
            `<button type="button" class="btn-sm" data-group-action="rescan" data-group-loc="${escapeHtml(g.locId)}" title="Varrer todas as máquinas desta sala"><i class="fi fi-sr-search"></i></button>` +
            `<button type="button" class="btn-sm" data-group-action="deploy" data-group-loc="${escapeHtml(g.locId)}" title="Instalar faltantes nesta sala"><i class="fi fi-sr-bolt"></i></button>` +
          `</div>` +
        `</summary>` +
        `<div style="overflow-x:auto;">` +
          `<table>` +
            `<tbody>${g.items.map((m) => _renderMachineRowHtml(m, false)).join("")}</tbody>` +
          `</table>` +
        `</div>` +
      `</details>`
    );
  });
  wrap.innerHTML = blocks.join("");
}

function _badgeStatusFrota(st) {
  if (st === "sleeping") return '<span class="badge b-ok"><span class="status-dot green"></span>Dormente</span>';
  if (st === "online") return '<span class="badge b-ok"><span class="status-dot green"></span>Online</span>';
  if (st === "installing") return '<span class="badge b-baixando"><span class="status-dot blue"></span>Instalando</span>';
  if (st === "waiting_manual") return '<span class="badge b-manual"><span class="status-dot amber"></span>Manual</span>';
  return '<span class="badge b-pendente"><span class="status-dot gray"></span>Offline</span>';
}

function _badgeConformidadeFrota(m) {
  if (m.compliance === "error") return `<span class="badge b-falha">${Number(m.error_count || 0)} erro(s)</span>`;
  if (m.compliance === "missing") return `<span class="badge b-manual">Faltam ${Number(m.missing_count || 0)}</span>`;
  return '<span class="badge b-ok">Atualizado</span>';
}

function mudarPaginaFrota(delta) {
  const alvo = Math.max(1, Math.min(FLEET_TOTAL_PAGES, FLEET_PAGE + delta));
  if (alvo !== FLEET_PAGE) carregarFrotaMaquinas(alvo);
}

function toggleMaquinaFrota(id, checked) {
  if (checked) FLEET_SELECTED_MACHINES.add(id);
  else FLEET_SELECTED_MACHINES.delete(id);
  atualizarBarraSelecaoFrota();
}

function selecionarTodosFrotaPagina(checked) {
  FLEET_PAGE_ITEMS.forEach((m) => {
    if (checked) FLEET_SELECTED_MACHINES.add(m.id);
    else FLEET_SELECTED_MACHINES.delete(m.id);
  });
  atualizarBarraSelecaoFrota();
  carregarFrotaMaquinas(FLEET_PAGE);
}

function limparSelecaoFrota() {
  FLEET_SELECTED_MACHINES.clear();
  atualizarBarraSelecaoFrota();
  carregarFrotaMaquinas(FLEET_PAGE);
}

function atualizarBarraSelecaoFrota() {
  const bar = document.getElementById("fl-bulk-bar");
  const cnt = document.getElementById("fl-bulk-count");
  const n = FLEET_SELECTED_MACHINES.size;
  if (bar) bar.style.display = n > 0 ? "flex" : "none";
  if (cnt) cnt.textContent = `${n} máquina${n === 1 ? "" : "s"} selecionada${n === 1 ? "" : "s"}`;
}

function _popularSelectLocais(selectId, incluirRooms = true, excluirId = "") {
  const sel = document.getElementById(selectId);
  if (!sel) return;
  const byParent = {};
  FLEET_LOCATIONS.forEach((l) => {
    const pid = l.parent_id || "__root__";
    (byParent[pid] = byParent[pid] || []).push(l);
  });
  const opts = [];
  function walk(parentKey, depth) {
    (byParent[parentKey] || []).forEach((l) => {
      if (excluirId && l.id === excluirId) return;
      if (incluirRooms || l.kind !== "room") {
        const prefix = depth === 0 ? "" : `${"— ".repeat(depth)}`;
        opts.push(`<option value="${escapeHtml(l.id)}">${prefix}${escapeHtml(l.name)}</option>`);
      }
      walk(l.id, depth + 1);
    });
  }
  walk("__root__", 0);
  sel.innerHTML = opts.join("");
}

function abrirModalNovaLocalizacao(parentOverride = "") {
  document.getElementById("fl-loc-modal-title").textContent = "Novo Local no Campus";
  document.getElementById("fl-loc-edit-id").value = "";
  const kindEl = document.getElementById("fl-loc-kind");
  kindEl.disabled = false;
  kindEl.value = parentOverride ? "room" : "category";
  _popularSelectLocais("fl-loc-parent", false);
  const targetParent = parentOverride || FLEET_SELECTED_LOC;
  const cur = FLEET_LOCATIONS.find((l) => l.id === targetParent);
  if (cur && cur.kind !== "room") {
    document.getElementById("fl-loc-parent").value = cur.id;
  } else if (cur && cur.parent_id) {
    document.getElementById("fl-loc-parent").value = cur.parent_id;
  }
  document.getElementById("fl-loc-name").value = "";
  document.getElementById("fl-loc-desc").value = "";
  document.getElementById("modal-fleet-location").showModal();
}

function abrirModalEditarLocalSelecionado() {
  if (FLEET_SELECTED_LOC === "global") return;
  const cur = FLEET_LOCATIONS.find((l) => l.id === FLEET_SELECTED_LOC);
  if (!cur) return;
  document.getElementById("fl-loc-modal-title").textContent = `Editar local — ${cur.name}`;
  document.getElementById("fl-loc-edit-id").value = cur.id;
  const kindEl = document.getElementById("fl-loc-kind");
  kindEl.value = cur.kind;
  kindEl.disabled = true;
  _popularSelectLocais("fl-loc-parent", false, cur.id);
  document.getElementById("fl-loc-parent").value = cur.parent_id || "global";
  document.getElementById("fl-loc-name").value = cur.name || "";
  document.getElementById("fl-loc-desc").value = cur.description || "";
  document.getElementById("modal-fleet-location").showModal();
}

async function salvarLocalizacaoFrota() {
  const editId = document.getElementById("fl-loc-edit-id").value.trim();
  const kind = document.getElementById("fl-loc-kind").value;
  const parent_id = document.getElementById("fl-loc-parent").value;
  const name = document.getElementById("fl-loc-name").value.trim();
  const description = document.getElementById("fl-loc-desc").value.trim();

  const endpoint = editId ? "/api/fleet/locations/update" : "/api/fleet/locations";
  const payload = editId
    ? { id: editId, parent_id, name, description }
    : { kind, parent_id, name, description };

  const resp = await fleetFetch(endpoint, {
    method: "POST",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify(payload),
  });
  const data = await resp.json().catch(() => ({}));
  if (!resp.ok || !data.ok) {
    toast(data.error || "Erro ao salvar local.", "fi-sr-exclamation");
    return;
  }
  document.getElementById("modal-fleet-location").close();
  FLEET_SELECTED_LOC = data.location.id;
  FLEET_COLLAPSED.delete(parent_id);
  toast(editId ? `Atualizado: ${data.location.name}` : `Criado: ${data.location.name}`);
  carregarFrota(true);
}

async function excluirLocalSelecionado() {
  if (FLEET_SELECTED_LOC === "global") return;
  const cur = FLEET_LOCATIONS.find((l) => l.id === FLEET_SELECTED_LOC);
  if (!confirm(`Excluir "${cur?.name || FLEET_SELECTED_LOC}"? As máquinas serão movidas para o nível superior.`)) return;
  const resp = await fleetFetch("/api/fleet/locations/delete", {
    method: "POST",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify({ id: FLEET_SELECTED_LOC }),
  });
  const data = await resp.json().catch(() => ({}));
  if (!resp.ok || !data.ok) {
    toast(data.error || "Erro ao excluir local.", "fi-sr-exclamation");
    return;
  }
  FLEET_SELECTED_LOC = cur?.parent_id || "global";
  toast("Local excluído.");
  carregarFrota(true);
}

function abrirModalMoverMaquinas() {
  const n = FLEET_SELECTED_MACHINES.size;
  if (!n) return;
  _popularSelectLocais("fl-move-target", true);
  document.getElementById("fl-move-target").value = FLEET_SELECTED_LOC;
  const desc = document.getElementById("fl-move-desc");
  if (desc) desc.textContent = `Mover ${n} máquina${n === 1 ? "" : "s"} selecionada${n === 1 ? "" : "s"} para:`;
  document.getElementById("modal-fleet-move").showModal();
}

async function confirmarMoverMaquinas() {
  const machine_ids = Array.from(FLEET_SELECTED_MACHINES);
  const location_id = document.getElementById("fl-move-target").value;
  if (!machine_ids.length || !location_id) return;
  const resp = await fleetFetch("/api/fleet/machines/move", {
    method: "POST",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify({ machine_ids, location_id }),
  });
  const data = await resp.json().catch(() => ({}));
  if (!resp.ok || !data.ok) {
    toast(data.error || "Erro ao mover máquinas.", "fi-sr-exclamation");
    return;
  }
  document.getElementById("modal-fleet-move").close();
  FLEET_SELECTED_MACHINES.clear();
  atualizarBarraSelecaoFrota();
  toast(`${data.moved} máquina(s) movida(s) com sucesso.`);
  carregarFrota(false);
}

async function abrirModalVincularMaquinasLocal() {
  if (FLEET_SELECTED_LOC === "global") return;
  const cur = FLEET_LOCATIONS.find((l) => l.id === FLEET_SELECTED_LOC);
  const resp = await fleetFetch("/api/fleet/machines?page=1&page_size=100&sort_by=hostname&sort_dir=asc");
  if (!resp.ok) return;
  const data = await resp.json();
  FLEET_ASSIGN_CANDIDATES = (data.items || []).filter((m) => m.location_id !== FLEET_SELECTED_LOC);
  // Máquinas sem sala (global) aparecem primeiro
  FLEET_ASSIGN_CANDIDATES.sort((a, b) => {
    const aUn = a.location_id === "global" ? 0 : 1;
    const bUn = b.location_id === "global" ? 0 : 1;
    if (aUn !== bUn) return aUn - bUn;
    return (a.hostname || "").localeCompare(b.hostname || "", "pt-BR", { sensitivity: "base" });
  });
  FLEET_ASSIGN_SELECTED = new Set();
  document.getElementById("fl-assign-title").textContent = `Vincular máquinas a ${cur ? cur.name : FLEET_SELECTED_LOC}`;
  document.getElementById("fl-assign-search").value = "";
  renderListaVincularMaquinas();
  document.getElementById("modal-fleet-assign").showModal();
}

function toggleCandidatoVinculo(mid, checked) {
  if (checked) FLEET_ASSIGN_SELECTED.add(mid);
  else FLEET_ASSIGN_SELECTED.delete(mid);
  const cnt = document.getElementById("fl-assign-count");
  if (cnt) cnt.textContent = `${FLEET_ASSIGN_SELECTED.size} selecionada(s)`;
}

function renderListaVincularMaquinas() {
  const listEl = document.getElementById("fl-assign-list");
  if (!listEl) return;
  const q = (document.getElementById("fl-assign-search")?.value || "").trim().toLowerCase();
  const vis = FLEET_ASSIGN_CANDIDATES.filter((m) => {
    if (!q) return true;
    const txt = `${m.hostname || ""} ${m.ip_address || ""} ${m.location_path || m.location_name || ""}`.toLowerCase();
    return txt.includes(q);
  });
  if (!vis.length) {
    listEl.innerHTML = '<div style="padding:18px; text-align:center; color:var(--text-muted);">Nenhuma outra máquina disponível para vincular.</div>';
  } else {
    listEl.innerHTML = vis
      .map((m) => {
        const chk = FLEET_ASSIGN_SELECTED.has(m.id) ? "checked" : "";
        const locLbl = m.location_id === "global" ? "Sem sala (Global)" : (m.location_path || m.location_name || "Global");
        const locCls = m.location_id === "global" ? "badge b-manual" : "badge";
        return (
          `<label class="fleet-rule-row" style="cursor:pointer;">` +
            `<span class="row" style="gap:8px; flex-wrap:nowrap; min-width:0;">` +
              `<input type="checkbox" ${chk} onchange="toggleCandidatoVinculo('${escapeHtml(m.id)}', this.checked)" />` +
              `<span style="min-width:0;"><strong>${escapeHtml(m.hostname)}</strong> <span class="small">${escapeHtml(m.ip_address || "")}</span></span>` +
            `</span>` +
            `<span class="${locCls}">${escapeHtml(locLbl)}</span>` +
          `</label>`
        );
      })
      .join("");
  }
  const cnt = document.getElementById("fl-assign-count");
  if (cnt) cnt.textContent = `${FLEET_ASSIGN_SELECTED.size} selecionada(s)`;
}

async function confirmarVincularMaquinasLocal() {
  const machine_ids = Array.from(FLEET_ASSIGN_SELECTED);
  if (!machine_ids.length) {
    toast("Selecione pelo menos uma máquina.", "fi-sr-exclamation");
    return;
  }
  const resp = await fleetFetch("/api/fleet/machines/move", {
    method: "POST",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify({ machine_ids, location_id: FLEET_SELECTED_LOC }),
  });
  const data = await resp.json().catch(() => ({}));
  if (!resp.ok || !data.ok) {
    toast(data.error || "Erro ao vincular máquinas.", "fi-sr-exclamation");
    return;
  }
  document.getElementById("modal-fleet-assign").close();
  toast(`${data.moved} máquina(s) vinculada(s) com sucesso.`);
  carregarFrota(false);
}

async function abrirModalPerfilLocal() {
  const resp = await fleetFetch(`/api/fleet/locations/softwares?location_id=${encodeURIComponent(FLEET_SELECTED_LOC)}`);
  if (!resp.ok) return;
  const data = await resp.json();
  const cur = FLEET_LOCATIONS.find((l) => l.id === FLEET_SELECTED_LOC);
  FLEET_PROFILE_CTX = {
    mode: "location",
    id: FLEET_SELECTED_LOC,
    inherited: new Set(data.inherited_ids || []),
    rules: { ...(data.direct_rules || {}) },
  };
  document.getElementById("fl-prof-title").textContent = `Perfil de softwares — ${cur ? cur.name : FLEET_SELECTED_LOC}`;
  document.getElementById("fl-prof-search").value = "";
  renderListaPerfilFrota();
  document.getElementById("modal-fleet-profile").showModal();
}

async function abrirPerfilMaquinaFrota(machineId, manterFiltro = false) {
  const resp = await fleetFetch(`/api/fleet/machine-detail?machine_id=${encodeURIComponent(machineId)}`);
  if (!resp.ok) return;
  const data = await resp.json();
  if (!data.ok || !data.machine) return;
  const prev = manterFiltro && FLEET_MACHINE_VIEW ? FLEET_MACHINE_VIEW : null;
  FLEET_MACHINE_VIEW = {
    machine: data.machine,
    softwares: data.softwares || {},
    filter: prev ? prev.filter : "all",
    sortBy: prev ? prev.sortBy : "nome",
    sortDir: prev ? prev.sortDir : "asc",
  };
  if (!manterFiltro) {
    const srch = document.getElementById("fl-mp-search");
    if (srch) srch.value = "";
  }
  renderPerfilMaquinaFrota();
  const dlg = document.getElementById("modal-fleet-machine-profile");
  if (dlg && !dlg.open) dlg.showModal();
}

function atualizarPerfilMaquinaAberto() {
  const dlg = document.getElementById("modal-fleet-machine-profile");
  if (dlg && dlg.open && FLEET_MACHINE_VIEW && FLEET_MACHINE_VIEW.machine) {
    abrirPerfilMaquinaFrota(FLEET_MACHINE_VIEW.machine.id, true);
  }
}

function filtrarPerfilMaquina(filter) {
  if (!FLEET_MACHINE_VIEW) return;
  FLEET_MACHINE_VIEW.filter = filter;
  renderPerfilMaquinaFrota();
}

function ordenarPerfilMaquina(col) {
  if (!FLEET_MACHINE_VIEW) return;
  if (FLEET_MACHINE_VIEW.sortBy === col) {
    FLEET_MACHINE_VIEW.sortDir = FLEET_MACHINE_VIEW.sortDir === "asc" ? "desc" : "asc";
  } else {
    FLEET_MACHINE_VIEW.sortBy = col;
    FLEET_MACHINE_VIEW.sortDir = "asc";
  }
  renderPerfilMaquinaFrota();
}

function renderPerfilMaquinaFrota() {
  if (!FLEET_MACHINE_VIEW) return;
  const m = FLEET_MACHINE_VIEW.machine;
  const sw = FLEET_MACHINE_VIEW.softwares || {};
  const filter = FLEET_MACHINE_VIEW.filter || "all";
  const sortBy = FLEET_MACHINE_VIEW.sortBy || "nome";
  const sortDir = FLEET_MACHINE_VIEW.sortDir || "asc";

  document.getElementById("fl-mp-hostname").textContent = m.hostname || m.id;
  document.getElementById("fl-mp-status").innerHTML = _badgeStatusFrota(m.status);

  const chainNames = (sw.chain || []).map((c) => c.name || c.id).join(" › ");
  document.getElementById("fl-mp-chain").textContent = chainNames ? chainNames : "";

  const metaEl = document.getElementById("fl-mp-meta");
  if (metaEl) {
    metaEl.innerHTML =
      `<div><span>IP / Porta</span><code>${escapeHtml(m.ip_address || "—")}:${Number(m.agent_port || 8766)}</code></div>` +
      `<div><span>MAC</span><code>${escapeHtml(m.mac_address || "—")}</code></div>` +
      `<div><span>Hardware</span>${escapeHtml([m.manufacturer, m.hardware_model].filter(Boolean).join(" ") || "Não informado")}</div>` +
      `<div><span>Sistema</span>${escapeHtml(m.os_caption || "Windows")}</div>` +
      `<div><span>Último contato</span>${escapeHtml(m.last_seen_at || "Nunca")}</div>` +
      `<div><span>Último boot</span>${escapeHtml(m.last_boot_at || "—")}</div>`;
  }

  const effectiveIds = new Set(sw.effective_ids || []);
  const installedIds = new Set(sw.installed_ids || []);
  const missingIds = new Set(sw.missing_ids || []);
  const errorIds = new Set(sw.error_ids || []);
  const installedMap = sw.installed_map || {};
  const sources = sw.sources || {};

  const instExpectedCount = Array.from(effectiveIds).filter((id) => installedIds.has(id)).length;
  document.getElementById("fl-mp-st-exp").textContent = String(effectiveIds.size);
  document.getElementById("fl-mp-st-inst").textContent = String(instExpectedCount);
  document.getElementById("fl-mp-st-miss").textContent = String(missingIds.size);
  document.getElementById("fl-mp-st-err").textContent = String(errorIds.size);

  const chipsBox = document.getElementById("fl-mp-filter-chips");
  if (chipsBox) {
    chipsBox.querySelectorAll("button[data-mp-filter]").forEach((btn) => {
      const f = btn.dataset.mpFilter;
      btn.classList.toggle("active", f === filter);
      if (f === "all") btn.textContent = `Todos (${effectiveIds.size})`;
      else if (f === "missing") btn.textContent = `Faltando (${missingIds.size})`;
      else if (f === "installed") btn.textContent = `Instalados (${instExpectedCount})`;
      else if (f === "error") btn.textContent = `Com erro (${errorIds.size})`;
    });
  }

  document.querySelectorAll("button[data-mp-sort]").forEach((btn) => {
    const col = btn.dataset.mpSort;
    const isSorted = sortBy === col;
    btn.classList.toggle("sorted", isSorted);
    const arrow = btn.querySelector(".sort-arrow");
    if (arrow) arrow.textContent = isSorted ? (sortDir === "asc" ? "↑" : "↓") : "↕";
  });

  const btnInst = document.getElementById("fl-mp-btn-install");
  if (btnInst) btnInst.disabled = missingIds.size === 0;

  const q = (document.getElementById("fl-mp-search")?.value || "").trim().toLowerCase();
  const catMap = {};
  (CATALOGO || []).forEach((item) => { catMap[item.id] = item; });
  const locNameMap = { machine: "Exceção" };
  (sw.chain || []).forEach((c) => { locNameMap[c.id] = c.name || c.id; });

  const entries = [];
  Array.from(effectiveIds).forEach((sid) => {
    const info = catMap[sid] || { id: sid, nome: sid, categoria: "" };
    if (q && !info.nome.toLowerCase().includes(q) && !(info.categoria || "").toLowerCase().includes(q)) return;

    const stObj = installedMap[sid];
    const isErr = errorIds.has(sid);
    const isInst = installedIds.has(sid);
    const isMiss = missingIds.has(sid);

    if (filter === "missing" && !isMiss) return;
    if (filter === "installed" && !isInst) return;
    if (filter === "error" && !isErr) return;

    const srcLabel = locNameMap[sources[sid]] || sources[sid] || "Perfil";
    const statusRank = isErr ? 0 : isMiss ? 1 : 2;
    entries.push({ info, stObj, isErr, isInst, srcLabel, statusRank });
  });

  const mul = sortDir === "desc" ? -1 : 1;
  entries.sort((a, b) => {
    let cmp = 0;
    if (sortBy === "origem") {
      cmp = a.srcLabel.localeCompare(b.srcLabel, "pt-BR", { sensitivity: "base" });
    } else if (sortBy === "status") {
      cmp = a.statusRank - b.statusRank;
    } else {
      cmp = (a.info.nome || "").localeCompare(b.info.nome || "", "pt-BR", { sensitivity: "base" });
    }
    if (cmp === 0) cmp = (a.info.nome || "").localeCompare(b.info.nome || "", "pt-BR", { sensitivity: "base" });
    return cmp * mul;
  });

  const listEl = document.getElementById("fl-mp-sw-list");
  if (listEl) {
    if (!entries.length) {
      listEl.innerHTML = '<tr><td colspan="3" style="padding:20px; text-align:center; color:var(--text-muted);">Nenhum software neste filtro.</td></tr>';
    } else {
      listEl.innerHTML = entries
        .map(({ info, stObj, isErr, isInst, srcLabel }) => {
          let stBadge = '<span class="badge b-manual">Faltando</span>';
          if (isErr) stBadge = '<span class="badge b-falha">Erro</span>';
          else if (isInst) stBadge = '<span class="badge b-ok">Instalado</span>';
          const detHtml = stObj && stObj.detail
            ? `<div class="fleet-profile-sw-detail">${escapeHtml(stObj.detail)}</div>`
            : "";
          return (
            `<tr>` +
              `<td><div style="font-weight:500;">${escapeHtml(info.nome)}</div><div class="small">${escapeHtml(info.categoria || "")}</div>${detHtml}</td>` +
              `<td><span class="badge">${escapeHtml(srcLabel)}</span></td>` +
              `<td>${stBadge}</td>` +
            `</tr>`
          );
        })
        .join("");
    }
  }
}

async function varrerMaquinaDoPerfil() {
  if (!FLEET_MACHINE_VIEW?.machine) return;
  await varrerMaquinaFrota(FLEET_MACHINE_VIEW.machine.id);
}

async function instalarFaltantesDoPerfil() {
  if (!FLEET_MACHINE_VIEW?.machine) return;
  const m = FLEET_MACHINE_VIEW.machine;
  document.getElementById("modal-fleet-machine-profile").close();
  await abrirModalDeployFrota(
    {
      scope_type: "machines",
      machine_ids: [m.id],
      name: `Faltantes — ${m.hostname}`,
      only_missing: true,
      max_concurrent: 1,
    },
    `Implantar faltantes — ${m.hostname}`
  );
}

function editarRegrasDoPerfil() {
  if (!FLEET_MACHINE_VIEW?.machine) return;
  const mid = FLEET_MACHINE_VIEW.machine.id;
  document.getElementById("modal-fleet-machine-profile").close();
  abrirModalOverridesMaquina(mid);
}

function editarCadastroDoPerfil() {
  if (!FLEET_MACHINE_VIEW?.machine) return;
  const m = FLEET_MACHINE_VIEW.machine;
  if (!FLEET_PAGE_ITEMS.some((x) => x.id === m.id)) {
    FLEET_PAGE_ITEMS.push(m);
  }
  document.getElementById("modal-fleet-machine-profile").close();
  abrirModalEditarMaquinaFrota(m.id);
}

async function abrirModalOverridesMaquina(machineId) {
  const resp = await fleetFetch(`/api/fleet/machine-detail?machine_id=${encodeURIComponent(machineId)}`);
  if (!resp.ok) return;
  const data = await resp.json();
  const sw = data.softwares || {};
  FLEET_PROFILE_CTX = {
    mode: "machine",
    id: machineId,
    inherited: new Set(sw.inherited_ids || []),
    rules: { ...(sw.overrides || {}) },
    installedMap: sw.installed_map || {},
  };
  document.getElementById("fl-prof-title").textContent = `Softwares e exceções — ${data.machine?.hostname || machineId}`;
  document.getElementById("fl-prof-search").value = "";
  renderListaPerfilFrota();
  document.getElementById("modal-fleet-profile").showModal();
}

function renderListaPerfilFrota() {
  if (!FLEET_PROFILE_CTX) return;
  const q = (document.getElementById("fl-prof-search")?.value || "").trim().toLowerCase();
  const listEl = document.getElementById("fl-prof-list");
  if (!listEl) return;

  let effCount = 0;
  const rows = [];
  (CATALOGO || []).forEach((sw) => {
    const inh = FLEET_PROFILE_CTX.inherited.has(sw.id);
    const rule = FLEET_PROFILE_CTX.rules[sw.id] || "inherit";
    const effective = rule === "include" || (rule === "inherit" && inh);
    if (effective) effCount++;
    if (q && !sw.nome.toLowerCase().includes(q) && !(sw.categoria || "").toLowerCase().includes(q)) return;

    const inhLabel = inh ? '<span class="badge b-ok">Herdado</span>' : '<span class="badge b-pendente">Fora da base</span>';
    let instBadge = "";
    if (FLEET_PROFILE_CTX.mode === "machine") {
      const stObj = (FLEET_PROFILE_CTX.installedMap || {})[sw.id];
      if (stObj && stObj.status === "instalado") {
        instBadge = ` <span class="badge b-ok" title="${escapeHtml(stObj.detail || "")}">Instalado</span>`;
      } else if (stObj && stObj.status === "erro") {
        instBadge = ` <span class="badge b-falha" title="${escapeHtml(stObj.detail || "")}">Erro</span>`;
      } else if (effective) {
        instBadge = ' <span class="badge b-manual">Faltando</span>';
      }
    }
    rows.push(
      `<div class="fleet-rule-row">` +
        `<div><strong>${escapeHtml(sw.nome)}</strong> <span class="small">${escapeHtml(sw.categoria || "")}</span> ${inhLabel}${instBadge}</div>` +
        `<div class="fleet-seg">` +
          `<button type="button" class="${rule === "inherit" ? "active-inherit" : ""}" data-sw-id="${escapeHtml(sw.id)}" data-sw-mode="inherit">Herdar</button>` +
          `<button type="button" class="${rule === "include" ? "active-include" : ""}" data-sw-id="${escapeHtml(sw.id)}" data-sw-mode="include">+ Incluir</button>` +
          `<button type="button" class="${rule === "exclude" ? "active-exclude" : ""}" data-sw-id="${escapeHtml(sw.id)}" data-sw-mode="exclude">− Excluir</button>` +
        `</div>` +
      `</div>`
    );
  });
  listEl.innerHTML = rows.join("") || '<div style="padding:16px; color:var(--text-muted); text-align:center;">Nenhum software corresponde ao filtro.</div>';
  const cEl = document.getElementById("fl-prof-count");
  if (cEl) cEl.textContent = `${effCount} efetivo(s)`;
  const bulkEl = document.getElementById("fl-prof-bulk-hint");
  if (bulkEl) {
    bulkEl.textContent = q
      ? `Aplicar aos ${rows.length} software(s) filtrado(s):`
      : `Aplicar a todos os ${rows.length} software(s):`;
  }
}

function definirRegraPerfil(swId, mode) {
  if (!FLEET_PROFILE_CTX) return;
  if (mode === "inherit") delete FLEET_PROFILE_CTX.rules[swId];
  else FLEET_PROFILE_CTX.rules[swId] = mode;
  renderListaPerfilFrota();
}

function aplicarRegraEmLotePerfil(mode) {
  if (!FLEET_PROFILE_CTX) return;
  const q = (document.getElementById("fl-prof-search")?.value || "").trim().toLowerCase();
  (CATALOGO || []).forEach((sw) => {
    if (q && !sw.nome.toLowerCase().includes(q) && !(sw.categoria || "").toLowerCase().includes(q)) return;
    if (mode === "inherit") delete FLEET_PROFILE_CTX.rules[sw.id];
    else FLEET_PROFILE_CTX.rules[sw.id] = mode;
  });
  renderListaPerfilFrota();
}

async function salvarPerfilFrota() {
  if (!FLEET_PROFILE_CTX) return;
  const endpoint = FLEET_PROFILE_CTX.mode === "location" ? "/api/fleet/locations/softwares" : "/api/fleet/machines/overrides";
  const payload =
    FLEET_PROFILE_CTX.mode === "location"
      ? { location_id: FLEET_PROFILE_CTX.id, rules: FLEET_PROFILE_CTX.rules }
      : { machine_id: FLEET_PROFILE_CTX.id, rules: FLEET_PROFILE_CTX.rules };

  const resp = await fleetFetch(endpoint, {
    method: "POST",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify(payload),
  });
  const data = await resp.json().catch(() => ({}));
  if (!resp.ok || !data.ok) {
    toast(data.error || "Erro ao salvar regras.", "fi-sr-exclamation");
    return;
  }
  document.getElementById("modal-fleet-profile").close();
  toast("Regras de softwares atualizadas.");
  carregarFrota(false);
}

function abrirModalNovaMaquinaFrota() {
  _popularSelectLocais("fl-mc-loc", true);
  document.getElementById("fl-mc-title").textContent = "Cadastrar máquina nos laboratórios";
  document.getElementById("fl-mc-id").value = "";
  document.getElementById("fl-mc-host").value = "";
  document.getElementById("fl-mc-loc").value = FLEET_SELECTED_LOC;
  document.getElementById("fl-mc-ip").value = "";
  document.getElementById("fl-mc-mac").value = "";
  document.getElementById("fl-mc-fab").value = "";
  document.getElementById("fl-mc-mod").value = "";
  document.getElementById("fl-mc-notes").value = "";
  document.getElementById("modal-fleet-machine").showModal();
}

function abrirModalEditarMaquinaFrota(machineId) {
  const m = FLEET_PAGE_ITEMS.find((x) => x.id === machineId);
  if (!m) return;
  _popularSelectLocais("fl-mc-loc", true);
  document.getElementById("fl-mc-title").textContent = `Editar máquina — ${m.hostname}`;
  document.getElementById("fl-mc-id").value = m.id;
  document.getElementById("fl-mc-host").value = m.hostname || "";
  document.getElementById("fl-mc-loc").value = m.location_id || "global";
  document.getElementById("fl-mc-ip").value = m.ip_address || "";
  document.getElementById("fl-mc-mac").value = m.mac_address || "";
  document.getElementById("fl-mc-fab").value = m.manufacturer || "";
  document.getElementById("fl-mc-mod").value = m.hardware_model || "";
  document.getElementById("fl-mc-notes").value = m.notes || "";
  document.getElementById("modal-fleet-machine").showModal();
}

async function salvarMaquinaFrota() {
  const payload = {
    id: document.getElementById("fl-mc-id").value.trim() || undefined,
    hostname: document.getElementById("fl-mc-host").value.trim(),
    location_id: document.getElementById("fl-mc-loc").value,
    ip_address: document.getElementById("fl-mc-ip").value.trim(),
    mac_address: document.getElementById("fl-mc-mac").value.trim(),
    manufacturer: document.getElementById("fl-mc-fab").value.trim(),
    hardware_model: document.getElementById("fl-mc-mod").value.trim(),
    notes: document.getElementById("fl-mc-notes").value.trim(),
  };
  const resp = await fleetFetch("/api/fleet/machines", {
    method: "POST",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify(payload),
  });
  const data = await resp.json().catch(() => ({}));
  if (!resp.ok || !data.ok) {
    toast(data.error || "Erro ao salvar máquina.", "fi-sr-exclamation");
    return;
  }
  document.getElementById("modal-fleet-machine").close();
  toast(`Máquina salva: ${data.machine.hostname}`);
  carregarFrota(false);
}

async function excluirMaquinaFrota(id, hostname) {
  if (!confirm(`Remover "${hostname}" dos laboratórios?`)) return;
  const resp = await fleetFetch("/api/fleet/machines/delete", {
    method: "POST",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify({ id }),
  });
  if (resp.ok) {
    FLEET_SELECTED_MACHINES.delete(id);
    atualizarBarraSelecaoFrota();
    toast(`Removida: ${hostname}`);
    carregarFrota(false);
  }
}

function abrirModalImportarOcs() {
  _popularSelectLocais("fl-ocs-parent", false);
  document.getElementById("fl-ocs-file").value = "";
  document.getElementById("modal-fleet-ocs").showModal();
}

async function enviarImportacaoOcs() {
  const inp = document.getElementById("fl-ocs-file");
  const file = inp?.files?.[0];
  if (!file) {
    toast("Selecione um arquivo CSV do OCS Inventory.", "fi-sr-exclamation");
    return;
  }
  const catId = document.getElementById("fl-ocs-parent").value || "global";
  const resp = await fleetFetch("/api/fleet/import-ocs", {
    method: "POST",
    headers: { "X-Category-Id": catId },
    body: file,
  });
  const data = await resp.json().catch(() => ({}));
  if (!resp.ok || !data.ok) {
    toast(data.error || "Erro ao importar CSV.", "fi-sr-exclamation");
    return;
  }
  document.getElementById("modal-fleet-ocs").close();
  toast(`OCS importado: ${data.imported} máquina(s), ${data.rooms_created} sala(s) criada(s).`);
  carregarFrota(true);
}

async function varrerMaquinaFrota(machineId) {
  const item = FLEET_PAGE_ITEMS.find((x) => x.id === machineId);
  toast(`Solicitando varredura em ${item ? item.hostname : machineId}...`);
  const resp = await fleetFetch("/api/fleet/rescan", {
    method: "POST",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify({ machine_id: machineId }),
  });
  const data = await resp.json().catch(() => ({}));
  if (!resp.ok || !data.ok) {
    toast(data.error || "Não foi possível acionar a varredura.", "fi-sr-exclamation");
    return;
  }
  toast(`Varredura iniciada em ${data.hostname || machineId}. Atualizando em instantes...`);
}

async function varrerEscopoFrota(locId) {
  const loc = FLEET_LOCATIONS.find((l) => l.id === locId);
  const max_concurrent = parseInt(document.getElementById("fl-max-conc")?.value || "5", 10) || 5;
  const resp = await fleetFetch("/api/fleet/rescan", {
    method: "POST",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify({
      scope_type: loc ? loc.kind : "global",
      scope_id: loc ? loc.id : "global",
      max_concurrent,
    }),
  });
  const data = await resp.json().catch(() => ({}));
  if (!resp.ok || !data.ok) {
    toast(data.error || "Não foi possível iniciar a varredura.", "fi-sr-exclamation");
    return;
  }
  toast(`Varredura disparada para ${data.count} máquina(s) em ${loc ? loc.name : "Global"}.`);
}

async function varrerFrota() {
  const max_concurrent = parseInt(document.getElementById("fl-max-conc")?.value || "5", 10) || 5;
  let payload;
  if (FLEET_SELECTED_MACHINES.size > 0) {
    payload = {
      machine_ids: Array.from(FLEET_SELECTED_MACHINES),
      max_concurrent,
    };
  } else {
    const cur = FLEET_LOCATIONS.find((l) => l.id === FLEET_SELECTED_LOC);
    payload = {
      scope_type: cur ? cur.kind : "global",
      scope_id: cur ? cur.id : "global",
      max_concurrent,
    };
  }

  const resp = await fleetFetch("/api/fleet/rescan", {
    method: "POST",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify(payload),
  });
  const data = await resp.json().catch(() => ({}));
  if (!resp.ok || !data.ok) {
    toast(data.error || "Não foi possível iniciar a varredura.", "fi-sr-exclamation");
    return;
  }
  if (data.count === 1 && data.hostname) {
    toast(`Varredura iniciada em ${data.hostname}. Atualizando em instantes...`);
  } else {
    toast(`Varredura disparada para ${data.count} máquina(s). O inventário será atualizado automaticamente.`);
  }
}

async function verificarOnlineFrota() {
  const btn = document.getElementById("fl-btn-probe");
  if (btn) btn.disabled = true;
  let payload;
  if (FLEET_SELECTED_MACHINES.size > 0) {
    payload = { machine_ids: Array.from(FLEET_SELECTED_MACHINES), max_concurrent: 10 };
  } else {
    const cur = FLEET_LOCATIONS.find((l) => l.id === FLEET_SELECTED_LOC);
    payload = {
      scope_type: cur ? cur.kind : "global",
      scope_id: cur ? cur.id : "global",
      max_concurrent: 10,
    };
  }
  toast("Verificando conectividade das máquinas...");
  try {
    const resp = await fleetFetch("/api/fleet/machines/probe", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify(payload),
    });
    const data = await resp.json().catch(() => ({}));
    if (!resp.ok || !data.ok) {
      toast(data.error || "Não foi possível verificar as máquinas.", "fi-sr-exclamation");
      return;
    }
    toast(`Verificação concluída: ${data.online} ligada(s), ${data.offline} offline (de ${data.total}).`);
    carregarFrota(false);
  } catch (e) {
    toast("Erro de comunicação ao verificar máquinas.", "fi-sr-exclamation");
  } finally {
    if (btn) btn.disabled = false;
  }
}

async function atualizarAgenteFrota() {
  const max_concurrent = parseInt(document.getElementById("fl-max-conc")?.value || "5", 10) || 5;
  let payload;
  if (FLEET_SELECTED_MACHINES.size > 0) {
    payload = { machine_ids: Array.from(FLEET_SELECTED_MACHINES), max_concurrent };
  } else {
    const cur = FLEET_LOCATIONS.find((l) => l.id === FLEET_SELECTED_LOC);
    payload = {
      scope_type: cur ? cur.kind : "global",
      scope_id: cur ? cur.id : "global",
      max_concurrent,
    };
  }
  const resp = await fleetFetch("/api/fleet/agent/update", {
    method: "POST",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify(payload),
  });
  const data = await resp.json().catch(() => ({}));
  if (!resp.ok || !data.ok) {
    toast(data.error || "Não foi possível disparar atualização do agente.", "fi-sr-exclamation");
    return;
  }
  if (data.count === 1 && data.hostname) {
    toast(`Atualização enviada para ${data.hostname}. O agente reiniciará em instantes.`);
  } else {
    toast(`Atualização disparada para ${data.count} máquina(s). Máquinas offline atualizarão no próximo boot.`);
  }
}

async function dispararImplantacaoEscopo(locId) {
  const loc = FLEET_LOCATIONS.find((l) => l.id === locId);
  if (!loc) return;
  const max_concurrent = parseInt(document.getElementById("fl-max-conc")?.value || "5", 10) || 5;
  await abrirModalDeployFrota(
    {
      scope_type: loc.kind,
      scope_id: loc.id,
      name: `Faltantes — ${loc.name}`,
      only_missing: true,
      max_concurrent,
    },
    `Implantar faltantes — ${loc.name}`
  );
}

async function dispararImplantacaoFrota() {
  const max_concurrent = parseInt(document.getElementById("fl-max-conc")?.value || "5", 10) || 5;
  let payload;
  let titulo;
  if (FLEET_SELECTED_MACHINES.size > 0) {
    payload = {
      scope_type: "machines",
      machine_ids: Array.from(FLEET_SELECTED_MACHINES),
      name: `Implantação (${FLEET_SELECTED_MACHINES.size} máquina${FLEET_SELECTED_MACHINES.size === 1 ? "" : "s"})`,
      only_missing: true,
      max_concurrent,
    };
    titulo = `Implantar faltantes (${FLEET_SELECTED_MACHINES.size} selecionada${FLEET_SELECTED_MACHINES.size === 1 ? "" : "s"})`;
  } else {
    const cur = FLEET_LOCATIONS.find((l) => l.id === FLEET_SELECTED_LOC);
    if (!cur) return;
    payload = {
      scope_type: cur.kind,
      scope_id: cur.id,
      name: `Faltantes — ${cur.name}`,
      only_missing: true,
      max_concurrent,
    };
    titulo = `Implantar faltantes — ${cur.name}`;
  }
  await abrirModalDeployFrota(payload, titulo);
}

async function abrirModalDeployFrota(scopePayload, titulo) {
  FLEET_DEPLOY_CTX = {
    scopePayload,
    title: titulo || "Implantar softwares faltantes",
    preview: null,
    selected: new Set(),
  };
  document.getElementById("fl-dep-title").textContent = FLEET_DEPLOY_CTX.title;
  document.getElementById("fl-dep-subtitle").textContent = "Verificando softwares faltantes e instaladores no Samba/pasta...";
  document.getElementById("fl-dep-alert").innerHTML = "";
  document.getElementById("fl-dep-search").value = "";
  document.getElementById("fl-dep-list").innerHTML = '<div style="padding:20px; text-align:center; color:var(--text-muted);">Consultando instaladores...</div>';
  document.getElementById("fl-dep-confirm-btn").disabled = true;
  const dlg = document.getElementById("modal-fleet-deploy");
  if (dlg && !dlg.open) dlg.showModal();
  await recarregarModalDeployFrota();
}

async function recarregarModalDeployFrota() {
  if (!FLEET_DEPLOY_CTX) return;
  const destino = (document.getElementById("destino-input")?.value || "").trim();
  const body = { ...FLEET_DEPLOY_CTX.scopePayload };
  if (destino) body.destino = destino;

  const resp = await fleetFetch("/api/fleet/deploy-preview", {
    method: "POST",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify(body),
  });
  const data = await resp.json().catch(() => ({}));
  if (!resp.ok || !data.ok) {
    document.getElementById("fl-dep-alert").innerHTML =
      `<div class="alert alert-warn" style="margin:0;"><i class="fi fi-sr-exclamation"></i><span>${escapeHtml(data.error || "Não foi possível consultar o escopo.")}</span></div>`;
    document.getElementById("fl-dep-list").innerHTML = "";
    document.getElementById("fl-dep-confirm-btn").disabled = true;
    return;
  }

  FLEET_DEPLOY_CTX.preview = data;
  // Pré-seleciona automaticamente apenas os softwares cujo instalador está disponível
  FLEET_DEPLOY_CTX.selected = new Set(
    (data.softwares || []).filter((s) => s.available).map((s) => s.id)
  );

  const sum = data.summary || {};
  document.getElementById("fl-dep-subtitle").innerHTML =
    `${sum.machines_with_missing || 0} de ${sum.total_machines || 0} máquina(s) com pendências · Destino: <code>${escapeHtml(data.destino || "")}</code>`;

  const alertEl = document.getElementById("fl-dep-alert");
  if (data.needs_auth) {
    alertEl.innerHTML =
      `<div class="alert alert-warn" style="margin:0; justify-content:space-between;">` +
        `<span><i class="fi fi-sr-lock"></i> <strong>Samba não autenticado:</strong> ${escapeHtml(data.source_error)}</span>` +
        `<button type="button" class="btn-sm btn-primary" onclick="autenticarSmbDoDeployFrota()"><i class="fi fi-sr-key"></i> Autenticar no Samba</button>` +
      `</div>`;
  } else if (!data.source_ok) {
    alertEl.innerHTML =
      `<div class="alert alert-warn" style="margin:0;"><i class="fi fi-sr-exclamation"></i><span>${escapeHtml(data.source_error || "Destino inacessível.")}</span></div>`;
  } else if ((sum.total_missing_softwares || 0) === 0) {
    alertEl.innerHTML =
      `<div class="alert alert-ok" style="margin:0;"><i class="fi fi-sr-check"></i><span>Todas as máquinas deste escopo já estão com os softwares esperados instalados!</span></div>`;
  } else if ((sum.available_count || 0) === 0) {
    const origemTxt = data.is_smb ? "no Samba" : "na pasta de instaladores";
    alertEl.innerHTML =
      `<div class="alert alert-warn" style="margin:0; justify-content:space-between;">` +
        `<span><i class="fi fi-sr-exclamation"></i> <strong>Nenhum instalador disponível ${origemTxt}:</strong> os ${sum.unavailable_count} software(s) faltante(s) abaixo ainda não foram baixados.</span>` +
        `<button type="button" class="btn-sm" onclick="irParaDownloadsDoDeploy()"><i class="fi fi-sr-download"></i> Ir para Downloads</button>` +
      `</div>`;
  } else if ((sum.unavailable_count || 0) > 0) {
    const origemTxt = data.is_smb ? "no Samba" : "na pasta";
    alertEl.innerHTML =
      `<div class="alert alert-warn" style="margin:0; justify-content:space-between;">` +
        `<span><i class="fi fi-sr-exclamation"></i> <strong>${sum.available_count} pronto(s)</strong> para instalar e <strong>${sum.unavailable_count} sem instalador ${origemTxt}</strong> (desmarcados).</span>` +
        `<button type="button" class="btn-sm" onclick="irParaDownloadsDoDeploy()"><i class="fi fi-sr-download"></i> Baixar faltantes</button>` +
      `</div>`;
  } else {
    alertEl.innerHTML =
      `<div class="alert alert-ok" style="margin:0;"><i class="fi fi-sr-check"></i><span>Todos os ${sum.available_count} software(s) faltante(s) possuem instalador pronto. Selecione os que deseja instalar agora.</span></div>`;
  }

  renderListaDeployFrota();
}

function autenticarSmbDoDeployFrota() {
  if (typeof abrirModalSmbAuth === "function") {
    abrirModalSmbAuth({ type: "fleet_deploy_preview" }, "");
  }
}

function irParaDownloadsDoDeploy() {
  document.getElementById("modal-fleet-deploy").close();
  if (typeof trocarTela === "function") trocarTela("downloads");
}

function toggleSoftwareDeployFrota(swId, checked) {
  if (!FLEET_DEPLOY_CTX) return;
  if (checked) FLEET_DEPLOY_CTX.selected.add(swId);
  else FLEET_DEPLOY_CTX.selected.delete(swId);
  atualizarRodapeDeployFrota();
}

function selecionarDeployFrota(mode) {
  if (!FLEET_DEPLOY_CTX?.preview) return;
  const sws = FLEET_DEPLOY_CTX.preview.softwares || [];
  if (mode === "available") {
    FLEET_DEPLOY_CTX.selected = new Set(sws.filter((s) => s.available).map((s) => s.id));
  } else {
    FLEET_DEPLOY_CTX.selected = new Set();
  }
  renderListaDeployFrota();
}

function atualizarRodapeDeployFrota() {
  if (!FLEET_DEPLOY_CTX?.preview) return;
  const p = FLEET_DEPLOY_CTX.preview;
  const avail = (p.softwares || []).filter((s) => s.available).length;
  const selCount = FLEET_DEPLOY_CTX.selected.size;
  const cntEl = document.getElementById("fl-dep-count");
  if (cntEl) {
    cntEl.textContent = `${selCount} selecionado(s) de ${avail} com instalador disponível`;
  }
  const btn = document.getElementById("fl-dep-confirm-btn");
  if (btn) {
    btn.disabled = p.needs_auth || !p.source_ok || selCount === 0;
    btn.innerHTML = selCount > 0
      ? `<i class="fi fi-sr-bolt"></i> Iniciar implantação (${selCount})`
      : `<i class="fi fi-sr-bolt"></i> Iniciar implantação`;
  }
}

function renderListaDeployFrota() {
  if (!FLEET_DEPLOY_CTX?.preview) return;
  const p = FLEET_DEPLOY_CTX.preview;
  const totalMachines = (p.summary && p.summary.total_machines) || 1;
  const q = (document.getElementById("fl-dep-search")?.value || "").trim().toLowerCase();
  const list = (p.softwares || []).filter((s) => {
    if (!q) return true;
    return (s.nome || "").toLowerCase().includes(q) || (s.categoria || "").toLowerCase().includes(q);
  });

  const el = document.getElementById("fl-dep-list");
  if (!el) return;
  if (!list.length) {
    el.innerHTML = '<div style="padding:20px; text-align:center; color:var(--text-muted);">Nenhum software faltante para exibir.</div>';
  } else {
    el.innerHTML = list
      .map((s) => {
        const disabled = !s.available || p.needs_auth || !p.source_ok;
        const checked = !disabled && FLEET_DEPLOY_CTX.selected.has(s.id) ? "checked" : "";
        const statusBadge = s.available
          ? `<span class="badge b-ok" title="${escapeHtml(s.filename)}">Instalador pronto</span>`
          : `<span class="badge b-falha" title="${escapeHtml(s.reason)}">${p.needs_auth ? "Aguardando Samba" : "Sem instalador"}</span>`;
        const subDetail = s.available
          ? `<div class="fleet-profile-sw-detail">${escapeHtml(s.filename)}</div>`
          : `<div class="small" style="color:var(--red);">${escapeHtml(s.reason)}</div>`;
        return (
          `<label class="fleet-rule-row" style="cursor:${disabled ? "not-allowed" : "pointer"}; opacity:${disabled ? "0.68" : "1"};">` +
            `<span class="row" style="gap:10px; flex-wrap:nowrap; align-items:flex-start; min-width:0; flex:1;">` +
              `<input type="checkbox" ${checked} ${disabled ? "disabled" : ""} style="margin-top:3px;" onchange="toggleSoftwareDeployFrota('${escapeHtml(s.id)}', this.checked)" />` +
              `<span style="min-width:0;">` +
                `<div><strong>${escapeHtml(s.nome)}</strong> <span class="small">${escapeHtml(s.categoria || "")} · fase: ${escapeHtml(s.fase_ps1)} · falta em ${s.missing_machine_count}/${totalMachines} PC(s)</span></div>` +
                subDetail +
              `</span>` +
            `</span>` +
            `<span style="flex-shrink:0;">${statusBadge}</span>` +
          `</label>`
        );
      })
      .join("");
  }
  atualizarRodapeDeployFrota();
}

async function confirmarImplantacaoFrota() {
  if (!FLEET_DEPLOY_CTX?.preview) return;
  const software_ids = Array.from(FLEET_DEPLOY_CTX.selected);
  if (!software_ids.length) {
    toast("Selecione pelo menos um software com instalador disponível.", "fi-sr-exclamation");
    return;
  }
  if (FLEET_DEPLOY_CTX.scopePayload.scope_type === "global") {
    const nPc = FLEET_DEPLOY_CTX.preview.summary?.machines_with_missing || 0;
    if (!confirm(`Confirmar implantação de ${software_ids.length} software(s) para ${nPc} máquina(s) de todo o Campus (Global)?`)) {
      return;
    }
  }

  const destino = (document.getElementById("destino-input")?.value || "").trim();
  const payload = {
    ...FLEET_DEPLOY_CTX.scopePayload,
    software_ids,
    only_missing: true,
  };
  if (destino) payload.destino = destino;

  const btn = document.getElementById("fl-dep-confirm-btn");
  if (btn) btn.disabled = true;
  try {
    const resp = await fleetFetch("/api/fleet/deploy", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify(payload),
    });
    const data = await resp.json().catch(() => ({}));
    if (data.needs_auth) {
      toast(data.error || "Autentique a TI no Samba primeiro.", "fi-sr-lock");
      autenticarSmbDoDeployFrota();
      return;
    }
    if (!resp.ok || !data.ok) {
      toast(data.error || "Não foi possível iniciar a implantação.", "fi-sr-exclamation");
      return;
    }
    document.getElementById("modal-fleet-deploy").close();
    toast(`Implantação iniciada: ${data.deployment.targets.length} PC(s), ${software_ids.length} software(s).`);
    carregarFrotaDeployments();
  } finally {
    if (btn) btn.disabled = false;
  }
}

async function carregarFrotaDeployments() {
  try {
    const resp = await fleetFetch("/api/fleet/deployments?limit=5");
    if (!resp.ok) return;
    const data = await resp.json();
    const list = data.deployments || [];
    const box = document.getElementById("fl-deployments-box");
    const el = document.getElementById("fl-deployments-list");
    const badge = document.getElementById("fl-deployments-badge");
    if (!box || !el) return;
    if (!list.length) {
      box.style.display = "none";
      box.open = false;
      el.innerHTML = "";
      if (badge) badge.textContent = "0";
      return;
    }
    box.style.display = "block";
    if (badge) badge.textContent = `${list.length} recente${list.length === 1 ? "" : "s"}`;
    el.innerHTML = list
      .map((d) => {
        const targets = d.targets || [];
        const okCount = targets.filter((t) => t.status === "running" || t.status === "completed").length;
        const errCount = targets.filter((t) => t.status === "unreachable" || t.status === "error").length;
        return (
          `<div class="report-item">` +
            `<div><strong>${escapeHtml(d.name)}</strong> <span class="small">(${escapeHtml(d.created_at)})</span></div>` +
            `<div class="reason tabular">${targets.length} alvo(s) · ${okCount} acordado(s) · ${errCount} inacessível(is)</div>` +
          `</div>`
        );
      })
      .join("");
  } catch (e) {}
}

async function limparHistoricoDeploymentsFrota() {
  if (!confirm("Limpar o histórico de implantações recentes?")) return;
  const resp = await fleetFetch("/api/fleet/deployments/clear", {
    method: "POST",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify({}),
  });
  const data = await resp.json().catch(() => ({}));
  if (!resp.ok || !data.ok) {
    toast(data.error || "Não foi possível limpar o histórico.", "fi-sr-exclamation");
    return;
  }
  toast("Histórico de implantações limpo.");
  carregarFrotaDeployments();
}

async function abrirModalKitServico() {
  const resp = await fleetFetch("/api/fleet/agent-kit", {
    method: "POST",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify({}),
  });
  if (!resp.ok) return;
  FLEET_AGENT_KIT = await resp.json();
  const portEl = document.getElementById("fl-kit-port");
  if (portEl) portEl.textContent = String(FLEET_AGENT_KIT.agent_port || 8766);
  const prev = document.getElementById("fl-kit-preview");
  if (prev) prev.value = FLEET_AGENT_KIT.install_bat || "";
  document.getElementById("modal-fleet-agent-kit").showModal();
}

function baixarKitCompletoServico() {
  if (!FLEET_AGENT_KIT) return;
  baixarArquivoKit("install_bat", "Instalar_Servico_LabSync.bat");
  setTimeout(() => {
    baixarArquivoKit("agent_ps1", "LabSyncAgent.ps1");
  }, 200);
  toast("Baixando Instalar_Servico_LabSync.bat e LabSyncAgent.ps1...");
}

function baixarArquivoKit(key, filename) {
  if (!FLEET_AGENT_KIT || !FLEET_AGENT_KIT[key]) return;
  const blob = new Blob([FLEET_AGENT_KIT[key]], { type: "text/plain;charset=utf-8" });
  const a = document.createElement("a");
  a.href = URL.createObjectURL(blob);
  a.download = filename;
  a.click();
  setTimeout(() => URL.revokeObjectURL(a.href), 1500);
}
