/* Frota (Hierarquia Global -> Categorias -> Salas + Paginação Server-Side + Kit Serviço Windows) */

let FLEET_LOCATIONS = [];
let FLEET_SELECTED_LOC = "global";
let FLEET_PAGE = 1;
let FLEET_TOTAL_PAGES = 1;
let FLEET_PAGE_ITEMS = [];
let FLEET_SELECTED_MACHINES = new Set();
let FLEET_SEARCH_TIMER = null;
let FLEET_PROFILE_CTX = null; // { mode: 'location'|'machine', id, inherited: Set, rules: Object }
let FLEET_AGENT_KIT = null;
let FLEET_EVENTS_BOUND = false;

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

async function autenticarOperadorFrota() {
  const token = (document.getElementById("fl-auth-token")?.value || "").trim();
  if (!token) return;
  const resp = await fleetFetch("/api/fleet/admin/login", {
    method: "POST",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify({ token }),
  });
  const data = await resp.json().catch(() => ({}));
  if (!resp.ok || !data.ok) {
    toast(data.error || "Token administrativo inválido.", "fi-sr-exclamation");
    return;
  }
  document.getElementById("modal-fleet-auth").close();
  toast("Sessão administrativa TI autenticada.");
  carregarFrota(true);
}

function _bindFleetDelegatedEvents() {
  if (FLEET_EVENTS_BOUND) return;
  FLEET_EVENTS_BOUND = true;

  const tree = document.getElementById("fl-tree");
  if (tree) {
    tree.addEventListener("click", (e) => {
      const btn = e.target.closest("button[data-loc-id]");
      if (!btn) return;
      const locId = btn.dataset.locId;
      if (locId) selecionarLocalFrota(locId);
    });
  }

  const tbody = document.getElementById("fl-tbody");
  if (tbody) {
    tbody.addEventListener("change", (e) => {
      const chk = e.target.closest("input[data-machine-check]");
      if (!chk) return;
      toggleMaquinaFrota(chk.dataset.machineCheck, chk.checked);
    });
    tbody.addEventListener("click", (e) => {
      const btn = e.target.closest("button[data-action][data-machine-id]");
      if (!btn) return;
      const action = btn.dataset.action;
      const mid = btn.dataset.machineId;
      if (!mid) return;
      if (action === "overrides") {
        abrirModalOverridesMaquina(mid);
      } else if (action === "edit") {
        abrirModalEditarMaquinaFrota(mid);
      } else if (action === "delete") {
        const item = FLEET_PAGE_ITEMS.find((x) => x.id === mid);
        excluirMaquinaFrota(mid, item ? item.hostname : mid);
      }
    });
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
  await carregarFrotaLocalizacoes();
  await carregarFrotaMaquinas(FLEET_PAGE);
  await carregarFrotaDeployments();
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
  } catch (e) {}
}

function renderArvoreFrota() {
  const box = document.getElementById("fl-tree");
  if (!box) return;
  const byParent = {};
  FLEET_LOCATIONS.forEach((loc) => {
    const pid = loc.parent_id || "__root__";
    (byParent[pid] = byParent[pid] || []).push(loc);
  });

  const html = [];
  function walk(parentKey, depth) {
    const children = byParent[parentKey] || [];
    children.forEach((loc) => {
      const isSel = loc.id === FLEET_SELECTED_LOC;
      const indentCls = depth === 1 ? "fleet-node-indent-1" : depth >= 2 ? "fleet-node-indent-2" : "";
      const icon = loc.kind === "global" ? "fi-sr-globe" : loc.kind === "category" ? "fi-sr-folder" : "fi-sr-computer";
      const count = loc.kind === "room" ? loc.direct_machine_count : loc.total_machine_count;
      html.push(
        `<button type="button" class="fleet-node ${indentCls} ${isSel ? "active" : ""}" data-loc-id="${escapeHtml(loc.id)}">` +
          `<span style="display:inline-flex;align-items:center;gap:6px;min-width:0;overflow:hidden;text-overflow:ellipsis;white-space:nowrap;">` +
          `<i class="fi ${icon}"></i><span>${escapeHtml(loc.name)}</span></span>` +
          `<span class="fleet-count">${Number(count || 0)}</span>` +
        `</button>`
      );
      walk(loc.id, depth + 1);
    });
  }
  walk("__root__", 0);
  box.innerHTML = html.join("");

  const cur = FLEET_LOCATIONS.find((l) => l.id === FLEET_SELECTED_LOC);
  const infoEl = document.getElementById("fl-selected-loc-info");
  if (infoEl && cur) {
    infoEl.textContent = `Escopo: ${cur.name} (${cur.include_count || 0} incl., ${cur.exclude_count || 0} excl.)`;
  }
  const delBtn = document.getElementById("fl-btn-del-loc");
  if (delBtn) delBtn.style.display = cur && cur.id !== "global" ? "inline-flex" : "none";
}

function selecionarLocalFrota(locId) {
  FLEET_SELECTED_LOC = locId;
  FLEET_SELECTED_MACHINES.clear();
  renderArvoreFrota();
  carregarFrotaMaquinas(1);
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
  if (q) params.set("q", q);
  if (status) params.set("status", status);
  if (compliance) params.set("compliance", compliance);

  const curLoc = FLEET_LOCATIONS.find((l) => l.id === FLEET_SELECTED_LOC);
  if (curLoc && curLoc.kind === "room") {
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
    renderTabelaFrota(data);
  } catch (e) {}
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

  const tbody = document.getElementById("fl-tbody");
  if (!tbody) return;
  if (!FLEET_PAGE_ITEMS.length) {
    tbody.innerHTML =
      `<tr><td colspan="7" style="text-align:center; padding:28px; color:var(--text-muted);">` +
      `Nenhuma máquina encontrada para este filtro. Cadastre manualmente, importe o CSV do OCS Inventory ou instale o Serviço Windows nas máquinas.` +
      `</td></tr>`;
  } else {
    tbody.innerHTML = FLEET_PAGE_ITEMS.map((m) => {
      const checked = FLEET_SELECTED_MACHINES.has(m.id) ? "checked" : "";
      const stBadge = _badgeStatusFrota(m.status);
      const compBadge = _badgeConformidadeFrota(m);
      return (
        `<tr>` +
        `<td><input type="checkbox" ${checked} data-machine-check="${escapeHtml(m.id)}" /></td>` +
        `<td><strong>${escapeHtml(m.hostname)}</strong>` +
          `<div class="small">${escapeHtml(m.hardware_model || m.manufacturer || "Hardware não informado")}</div></td>` +
        `<td><span class="badge">${escapeHtml(m.location_name || "Global")}</span></td>` +
        `<td class="tabular"><code>${escapeHtml(m.ip_address || "—")}</code>` +
          `<div class="small">${escapeHtml(m.mac_address || "")}</div></td>` +
        `<td>${stBadge}<div class="small">${escapeHtml(m.last_seen_at || "nunca conectou")}</div></td>` +
        `<td>${compBadge}<div class="small tabular">${Number(m.installed_count || 0)}/${Number(m.expected_count || 0)} softwares${m.overrides_count ? ` · ${Number(m.overrides_count)} exc.` : ""}</div></td>` +
        `<td><div class="row" style="gap:4px;">` +
          `<button type="button" class="btn-sm" title="Exceções de softwares desta máquina" data-action="overrides" data-machine-id="${escapeHtml(m.id)}"><i class="fi fi-sr-apps-add"></i></button>` +
          `<button type="button" class="btn-sm" title="Editar máquina" data-action="edit" data-machine-id="${escapeHtml(m.id)}"><i class="fi fi-sr-settings"></i></button>` +
          `<button type="button" class="btn-sm" title="Excluir máquina" data-action="delete" data-machine-id="${escapeHtml(m.id)}" style="color:var(--red);"><i class="fi fi-sr-trash"></i></button>` +
        `</div></td>` +
        `</tr>`
      );
    }).join("");
  }

  setTxt("fl-page-info", `Página ${FLEET_PAGE} de ${FLEET_TOTAL_PAGES} (${data.total || 0} máquinas)`);
  const prev = document.getElementById("fl-btn-prev");
  const next = document.getElementById("fl-btn-next");
  if (prev) prev.disabled = FLEET_PAGE <= 1;
  if (next) next.disabled = FLEET_PAGE >= FLEET_TOTAL_PAGES;
}

function _badgeStatusFrota(st) {
  if (st === "sleeping") return '<span class="badge b-ok">Dormente</span>';
  if (st === "online") return '<span class="badge b-ok">Online</span>';
  if (st === "installing") return '<span class="badge b-baixando">Instalando</span>';
  if (st === "waiting_manual") return '<span class="badge b-manual">Manual</span>';
  return '<span class="badge b-pendente">Offline</span>';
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
}

function selecionarTodosFrotaPagina(checked) {
  FLEET_PAGE_ITEMS.forEach((m) => {
    if (checked) FLEET_SELECTED_MACHINES.add(m.id);
    else FLEET_SELECTED_MACHINES.delete(m.id);
  });
  carregarFrotaMaquinas(FLEET_PAGE);
}

function _popularSelectLocais(selectId, incluirRooms = true) {
  const sel = document.getElementById(selectId);
  if (!sel) return;
  const list = FLEET_LOCATIONS.filter((l) => incluirRooms || l.kind !== "room");
  sel.innerHTML = list
    .map((l) => {
      const prefix = l.kind === "global" ? "" : l.kind === "category" ? "— " : "—— ";
      return `<option value="${escapeHtml(l.id)}">${prefix}${escapeHtml(l.name)}</option>`;
    })
    .join("");
}

function abrirModalNovaLocalizacao() {
  _popularSelectLocais("fl-loc-parent", false);
  const cur = FLEET_LOCATIONS.find((l) => l.id === FLEET_SELECTED_LOC);
  if (cur && cur.kind !== "room") {
    document.getElementById("fl-loc-parent").value = cur.id;
  }
  document.getElementById("fl-loc-name").value = "";
  document.getElementById("fl-loc-desc").value = "";
  document.getElementById("modal-fleet-location").showModal();
}

async function salvarNovaLocalizacao() {
  const kind = document.getElementById("fl-loc-kind").value;
  const parent_id = document.getElementById("fl-loc-parent").value;
  const name = document.getElementById("fl-loc-name").value.trim();
  const description = document.getElementById("fl-loc-desc").value.trim();
  const resp = await fleetFetch("/api/fleet/locations", {
    method: "POST",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify({ kind, parent_id, name, description }),
  });
  const data = await resp.json().catch(() => ({}));
  if (!resp.ok || !data.ok) {
    toast(data.error || "Erro ao criar local.", "fi-sr-exclamation");
    return;
  }
  document.getElementById("modal-fleet-location").close();
  FLEET_SELECTED_LOC = data.location.id;
  toast(`Criado: ${data.location.name}`);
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
  FLEET_SELECTED_LOC = "global";
  toast("Local excluído.");
  carregarFrota(true);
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
  };
  document.getElementById("fl-prof-title").textContent = `Exceções da máquina — ${data.machine?.hostname || machineId}`;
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
    rows.push(
      `<div class="fleet-rule-row">` +
        `<div><strong>${escapeHtml(sw.nome)}</strong> <span class="small">${escapeHtml(sw.categoria || "")}</span> ${inhLabel}</div>` +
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
}

function definirRegraPerfil(swId, mode) {
  if (!FLEET_PROFILE_CTX) return;
  if (mode === "inherit") delete FLEET_PROFILE_CTX.rules[swId];
  else FLEET_PROFILE_CTX.rules[swId] = mode;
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
  document.getElementById("fl-mc-title").textContent = "Cadastrar máquina na frota";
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
  if (!confirm(`Remover "${hostname}" da frota?`)) return;
  const resp = await fleetFetch("/api/fleet/machines/delete", {
    method: "POST",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify({ id }),
  });
  if (resp.ok) {
    FLEET_SELECTED_MACHINES.delete(id);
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

async function dispararImplantacaoFrota() {
  const max_concurrent = parseInt(document.getElementById("fl-max-conc")?.value || "5", 10) || 5;
  let payload;
  if (FLEET_SELECTED_MACHINES.size > 0) {
    payload = {
      scope_type: "machines",
      machine_ids: Array.from(FLEET_SELECTED_MACHINES),
      only_missing: true,
      max_concurrent,
    };
  } else {
    const cur = FLEET_LOCATIONS.find((l) => l.id === FLEET_SELECTED_LOC);
    if (!cur || cur.id === "global") {
      toast("Selecione uma categoria, sala ou marque máquinas específicas para disparar a fila.", "fi-sr-exclamation");
      return;
    }
    payload = {
      scope_type: cur.kind,
      scope_id: cur.id,
      name: `Faltantes — ${cur.name}`,
      only_missing: true,
      max_concurrent,
    };
  }

  const resp = await fleetFetch("/api/fleet/deploy", {
    method: "POST",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify(payload),
  });
  const data = await resp.json().catch(() => ({}));
  if (!resp.ok || !data.ok) {
    toast(data.error || "Não foi possível iniciar a fila.", "fi-sr-exclamation");
    return;
  }
  toast(`Fila iniciada: ${data.deployment.targets.length} PC(s) (até ${data.deployment.max_concurrent} por vez).`);
  carregarFrotaDeployments();
}

async function carregarFrotaDeployments() {
  try {
    const resp = await fleetFetch("/api/fleet/deployments?limit=5");
    if (!resp.ok) return;
    const data = await resp.json();
    const list = data.deployments || [];
    const box = document.getElementById("fl-deployments-box");
    const el = document.getElementById("fl-deployments-list");
    if (!box || !el) return;
    if (!list.length) {
      box.style.display = "none";
      return;
    }
    box.style.display = "block";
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

function baixarArquivoKit(key, filename) {
  if (!FLEET_AGENT_KIT || !FLEET_AGENT_KIT[key]) return;
  const blob = new Blob([FLEET_AGENT_KIT[key]], { type: "text/plain;charset=utf-8" });
  const a = document.createElement("a");
  a.href = URL.createObjectURL(blob);
  a.download = filename;
  a.click();
  setTimeout(() => URL.revokeObjectURL(a.href), 1500);
}
