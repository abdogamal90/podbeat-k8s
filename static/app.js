'use strict';

/* ==========================================================================
   podbeat ui - no framework, no build step. state in, html out.
   ========================================================================== */

const $ = (sel, root = document) => root.querySelector(sel);
const $$ = (sel, root = document) => Array.from(root.querySelectorAll(sel));

const state = {
  ctx: '',
  ns: '',
  tab: 'pods',
  q: '',
  filter: 'all',
  pods: [],
  summary: { total: 0, ready: 0, problems: 0, restarts: 0, nodes: 0 },
  nodes: [],
  nodeNote: '',
  loaded: { view: '', rows: [] },  // last rows fetched for a generic tab or restarts
  watch: [],
  rows: [],          // rows of the active tab
  selIdx: -1,
  selKey: null,      // identity of the selected row; its index moves when the table re-sorts
  selected: null,    // {kind, ns, name, row}
  drawerTab: '',
  detail: {},        // cache: key -> payload (dropped on refresh)
  writes: false,
  lastRestartSeq: null,
  logAbort: null,
  logPrevious: false,  // open the next log view on the previous container
  editorDirty: null,   // () => bool while a configmap is being edited
  sort: {
    pods: { key: 'upSec', dir: 1 },
    restarts: { key: 'ts', dir: -1 },
    events: { key: 'lastSeenAgoSec', dir: 1 },
  },
  tick: 0,
  connected: false,  // false = tick() keeps retrying connect()
  ticking: false,
  token: '',
  prodPattern: 'prod',
};

const TAB_ORDER = ['pods', 'nodes', 'deployments', 'services', 'configmaps', 'secrets', 'events', 'restarts'];
const DRAWER_TABS = {
  pods: ['overview', 'logs', 'restarts', 'yaml', 'describe', 'actions'],
  configmaps: ['data', 'yaml', 'describe'],
  secrets: ['data', 'yaml', 'describe'],
  deployments: ['overview', 'pods', 'logs', 'yaml', 'describe', 'actions'],
  statefulsets: ['overview', 'pods', 'logs', 'yaml', 'describe', 'actions'],
  daemonsets: ['overview', 'pods', 'logs', 'yaml', 'describe', 'actions'],
  jobs: ['overview', 'pods', 'logs', 'yaml', 'describe'],
};

/* ---------- utils ---------- */

function esc(value) {
  return String(value == null ? '' : value)
    .replace(/&/g, '&amp;').replace(/</g, '&lt;').replace(/>/g, '&gt;')
    .replace(/"/g, '&quot;').replace(/'/g, '&#39;');
}

// null = it never happened
function within(ageSec, limit) {
  return ageSec != null && ageSec < limit;
}

function fmtAge(sec) {
  if (sec == null || sec < 0) return '-';
  if (sec < 60) return sec + 's';
  if (sec < 3600) return Math.floor(sec / 60) + 'm';
  if (sec < 86400) return Math.floor(sec / 3600) + 'h';
  return Math.floor(sec / 86400) + 'd';
}

function fmtDur(sec) {
  if (!sec || sec < 0) return '-';
  if (sec < 100) return sec + 's';
  if (sec < 3600) return Math.floor(sec / 60) + 'm';
  if (sec < 86400) {
    const hours = Math.floor(sec / 3600);
    const mins = Math.floor((sec % 3600) / 60);
    return hours + 'h' + (mins ? mins + 'm' : '');
  }
  return Math.floor(sec / 86400) + 'd';
}

// Anything not listed here is an error reason, so a new or rare one shows red, not green.
const STATUS_CLASS = {
  Running: 's-running', Completed: 's-done', Succeeded: 's-done',
  Pending: 's-warn', Terminating: 's-warn', ContainerCreating: 's-warn',
  PodInitializing: 's-warn', Unknown: 's-warn',
};

function statusClass(status) {
  if (/^Init:\d/.test(status)) return 's-warn';
  return STATUS_CLASS[status] || 's-bad';
}

function restartClass(n) {
  return n === 0 ? 'r0' : n < 3 ? 'r1' : 'r2';
}

// The signature: an EKG blip per restart. Old restarts sit still, a restart in
// the last hour traces live, and a quiet namespace flatlines.
const BEAT_PATH = 'M1 7 L4 7 L5.5 3.2 L7 10.4 L8.6 7 L14 7';
const FLAT_PATH = 'M1 7 L14 7';

function beatGlyph(live, cls = '') {
  const path = cls === 'flat' ? FLAT_PATH : BEAT_PATH;
  const classes = `beat ${cls}${live ? ' live' : ''}`;
  return `<svg class="${classes}" viewBox="0 0 15 14" width="15" height="10" aria-hidden="true"><path d="${path}"/></svg>`;
}

async function loadHealth() {
  const res = await fetch('/api/health');
  if (!res.ok) throw new Error('podbeat server is not answering');
  const health = await res.json();
  state.writes = health.writes;
  state.watch = health.watch;
  state.prodPattern = health.prodPattern;
  state.token = health.token;
}

// Every /api call carries the per-launch token from /api/health; without it the
// server refuses (that is what stops other websites from driving us). A restarted
// server has a new token and answers 401, so fetch it again and retry once.
async function authFetch(path, opts = {}) {
  const send = () => fetch(path, { ...opts, headers: { ...opts.headers, 'X-Podbeat-Token': state.token } });
  const res = await send();
  if (res.status !== 401) return res;
  await loadHealth();
  return send();
}

async function api(path, opts = {}) {
  const res = await authFetch(path, opts);
  const type = res.headers.get('content-type') || '';
  const body = type.includes('json') ? await res.json() : await res.text();
  if (!res.ok) throw new Error((body && body.error) || body || res.statusText);
  return body;
}

// one detail-payload cache for every drawer tab; refresh() clears state.detail
function objectCacheKey(prefix, sel) {
  return `${prefix}:${state.ctx}:${sel.kind}:${sel.ns}:${sel.name}`;
}

function objectQuery(sel) {
  return `kind=${sel.kind}&ctx=${encodeURIComponent(state.ctx)}`
    + `&ns=${encodeURIComponent(sel.ns)}&name=${encodeURIComponent(sel.name)}`;
}

async function cachedGet(key, load) {
  if (key in state.detail) return state.detail[key];
  const value = await load();
  state.detail[key] = value;
  return value;
}

function banner(message) {
  const el = $('#banner');
  if (!message) { el.hidden = true; el.textContent = ''; return; }
  el.hidden = false;
  el.textContent = message;
}

function toast(html, opts = {}) {
  const el = document.createElement('div');
  el.className = 'toast' + (opts.info ? ' info' : '');
  el.innerHTML = html;
  el.addEventListener('click', () => {
    if (opts.onClick) opts.onClick();
    el.remove();
  });
  $('#toasts').appendChild(el);
  setTimeout(() => el.remove(), opts.info ? 5000 : 15000);
}

async function copy(text, label) {
  try {
    await navigator.clipboard.writeText(text);
    toast(`<div class="t-pod">copied ${esc(label || '')}</div>`, { info: true });
  } catch (e) {
    toast(`<div class="t-pod">copy failed</div><div class="t-meta">${esc(e.message)}</div>`);
  }
}

// In-page confirm. Native confirm() is a different beast in every webview,
// so the app owns its own dialog.
let modalResolve = null;

function uiConfirm(title, body, okLabel = 'confirm', danger = true) {
  closeModal(false);
  return new Promise((resolve) => {
    modalResolve = resolve;
    $('#modal-title').textContent = title;
    $('#modal-body').textContent = body;
    const ok = $('#modal-ok');
    ok.textContent = okLabel;
    ok.className = 'btn ' + (danger ? 'bad' : '');
    $('#modal').hidden = false;
    ok.focus();
  });
}

function closeModal(result) {
  if ($('#modal').hidden) return;
  $('#modal').hidden = true;
  const resolve = modalResolve;
  modalResolve = null;
  if (resolve) resolve(result);
}

$('#modal-ok').onclick = () => closeModal(true);
$('#modal-cancel').onclick = () => closeModal(false);
$('#modal').addEventListener('click', (e) => { if (e.target.id === 'modal') closeModal(false); });

/* ---------- api calls ---------- */

// EKS ARNs all end in the same place; show "cluster · account" so prod/qa are obvious
function contextLabel(name) {
  const m = name.match(/^arn:aws:eks:[^:]+:(\d+):cluster\/(.+)$/);
  return m ? `${m[2]} · ${m[1]}` : name;
}

async function loadContexts() {
  const data = await api('/api/contexts');
  const sel = $('#ctx');
  // a reconnect must keep the context the user picked, not jump back to kubectl's
  const picked = data.contexts.find(c => c.name === state.ctx);
  const current = picked || data.contexts.find(c => c.current) || data.contexts[0];
  if (!current) throw new Error('no contexts in your kubeconfig');
  sel.innerHTML = data.contexts.map(c =>
    `<option value="${esc(c.name)}" title="${esc(c.name)}"${c === current ? ' selected' : ''}>${esc(contextLabel(c.name))}</option>`
  ).join('');
  state.ctx = current.name;
  if (!picked) state.ns = current.namespace;
  sel.onchange = async () => {
    if (!await leaveEditor()) { sel.value = state.ctx; return; }
    closeDrawer();
    state.ctx = sel.value;
    state.ns = data.contexts.find(c => c.name === sel.value).namespace;
    clearData();
    await connect();
  };
}

// nothing from the previous context or namespace may stay on screen or in cache
function clearData() {
  state.pods = [];
  state.nodes = [];
  state.detail = {};
  $('#view').innerHTML = skeletonTable();
}

async function loadNamespaces() {
  const ctx = state.ctx;
  let names;
  try {
    names = (await api('/api/namespaces?ctx=' + encodeURIComponent(ctx))).namespaces;
  } catch (err) {
    // many users may not list namespaces but can still work inside their own
    if (!rbacBlocked(err.message)) throw err;
    names = [state.ns];
  }
  if (ctx !== state.ctx) return;
  const sel = $('#ns');
  const current = names.includes(state.ns) ? state.ns : (names.includes('default') ? 'default' : names[0]);
  sel.innerHTML = names.map(n =>
    `<option value="${esc(n)}"${n === current ? ' selected' : ''}>${esc(n)}</option>`
  ).join('');
  state.ns = sel.value;
  sel.onchange = async () => {
    if (!await leaveEditor()) { sel.value = state.ns; return; }
    closeDrawer();
    state.ns = sel.value;
    clearData();
    refresh();
  };
}

async function loadPods() {
  const { ctx, ns } = state;
  const data = await api(`/api/pods?ctx=${encodeURIComponent(ctx)}&ns=${encodeURIComponent(ns)}`);
  if (ctx !== state.ctx || ns !== state.ns) return;
  state.pods = data.pods;
  state.summary = data.summary;
  $('#n-pods').textContent = data.summary.problems ? `${data.summary.problems}!` : data.summary.total;
  $('#n-pods').style.color = data.summary.problems ? 'var(--bad)' : '';
  refreshOpenPod();
}

// the open pod panel follows the list instead of freezing at the moment it was opened
function refreshOpenPod() {
  const sel = state.selected;
  if (!sel || sel.kind !== 'pods') return;
  const row = state.pods.find(p => p.name === sel.name && p.ns === sel.ns);
  if (!row) return;
  sel.row = row;
  if (state.drawerTab === 'overview' && !selectingText()) $('#d-body').innerHTML = podOverview(sel);
}

// re-rendering would drop the text the user is selecting to copy
function selectingText() {
  return !window.getSelection().isCollapsed;
}

async function pollRestarts(silent = false) {
  const after = state.lastRestartSeq == null ? 0 : state.lastRestartSeq;
  const data = await api('/api/restarts?after=' + after);
  const first = state.lastRestartSeq == null;
  state.lastRestartSeq = data.latest;
  const badge = $('#n-restarts');
  if (badge) {
    const count = data.count24h[state.ctx] || 0;
    badge.textContent = count || '';
    badge.style.color = count ? 'var(--warn)' : '';
  }
  if (first || silent) return;
  for (const ev of data.events) {
    if (ev.historical) continue;
    const here = ev.ctx === state.ctx;
    toast(
      `<div class="t-pod">${esc(ev.pod)}</div>
       <div class="t-meta">${here ? '' : `on ${esc(contextLabel(ev.ctx))} · `}restarted · ${esc(ev.reason)}${ev.exitCode != null ? ' · exit ' + ev.exitCode : ''}${ev.ranForSec ? ' · ran ' + fmtDur(ev.ranForSec) : ''}</div>`,
      { onClick: () => { if (here) openPodByName(ev.ns, ev.pod); } }
    );
  }
}

async function loadForwards() {
  try {
    const data = await api('/api/forwards');
    $('#fwdbar').innerHTML = data.forwards.map(f =>
      `<span class="fwd" title="stop port-forward">${esc(f.ports)} → <b data-fwd="${f.id}">${esc(f.pod.slice(0, 22))}</b></span>`
    ).join('');
  } catch (e) { /* non fatal */ }
}

/* ---------- table helper ---------- */

// loading state: quiet shimmering rows instead of a spinner
function skeletonTable(cells = 9, rows = 14) {
  const row = `<tr class="skeleton">${'<td></td>'.repeat(cells)}</tr>`;
  return `<table><tbody>${row.repeat(rows)}</tbody></table>`;
}

function table(columns, rows, opts = {}) {
  const sort = opts.sortKey ? currentSort(opts.sortKey) : null;
  const html = [];
  html.push('<table><thead><tr>');
  for (const c of columns) {
    const sorted = sort && sort.key === c.key;
    const arrow = sorted ? (sort.dir > 0 ? ' ▲' : ' ▼') : '';
    html.push(`<th class="${c.num ? 'num' : ''}${sorted ? ' sorted' : ''}" data-sort="${esc(c.key || '')}">${esc(c.label)}${arrow}</th>`);
  }
  html.push('</tr></thead><tbody>');
  if (!rows.length) {
    html.push(`<tr><td colspan="${columns.length}" class="empty">nothing here</td></tr>`);
  }
  rows.forEach((row, idx) => {
    html.push(`<tr data-idx="${idx}" class="${opts.sortKey && idx === state.selIdx ? 'sel' : ''} ${opts.rowClass ? opts.rowClass(row) : ''}">`);
    for (const c of columns) {
      html.push(`<td class="${c.cls || ''}${c.num ? ' num' : ''}${c.wrap ? ' wrap' : ''}"${c.title ? ` title="${esc(c.title(row))}"` : ''}>${c.render ? c.render(row) : esc(row[c.key])}</td>`);
    }
    html.push('</tr>');
  });
  html.push('</tbody></table>');
  return html.join('');
}

function currentSort(tab) {
  return state.sort[tab] || (state.sort[tab] = { key: 'name', dir: 1 });
}

function rowKey(row) {
  return row.seq != null ? row.seq : row.name;  // restart events have no name of their own
}

function setRows(rows) {
  state.rows = rows;
  state.selIdx = rows.findIndex(r => rowKey(r) === state.selKey);
}

function selectRow(idx) {
  state.selIdx = idx;
  state.selKey = rowKey(state.rows[idx]);
  $$('#view tbody tr[data-idx]').forEach(tr => tr.classList.toggle('sel', Number(tr.dataset.idx) === idx));
}

function clearSelection() {
  state.selIdx = -1;
  state.selKey = null;
}

function bindTable() {
  const view = $('#view');
  view.querySelectorAll('thead th[data-sort]').forEach(th => {
    th.onclick = () => {
      const key = th.dataset.sort;
      if (!key) return;
      const s = currentSort(state.tab);
      if (s.key === key) s.dir = -s.dir; else { s.key = key; s.dir = 1; }
      draw();
    };
  });
  view.querySelectorAll('tbody tr[data-idx]').forEach(tr => {
    tr.onclick = (e) => {
      if (e.target.closest('button') || selectingText()) return;
      selectRow(Number(tr.dataset.idx));
      openRow(state.rows[state.selIdx]);
    };
  });
}

function sortRows(rows, key, dir) {
  const arr = rows.slice();
  arr.sort((a, b) => {
    const av = a[key], bv = b[key];
    if (av == null && bv == null) return tiebreak(a, b);
    if (av == null) return 1;
    if (bv == null) return -1;
    const delta = typeof av === 'number' && typeof bv === 'number'
      ? av - bv
      : String(av).localeCompare(String(bv));
    return delta !== 0 ? delta * dir : tiebreak(a, b);
  });
  return arr;
}

// stable, readable order when the sorted column has equal values
function tiebreak(a, b) {
  if (!a.name || !b.name) return 0;
  return a.name.localeCompare(b.name);
}

function isProblem(status) {
  return !['Running', 'Completed', 'Succeeded'].includes(status);
}

// PRODUCTION marker: matches the context name against the server-provided
// pattern (PODBEAT_PROD_PATTERN, default "prod"), so no account is hardcoded.
function isProdContext() {
  const pattern = state.prodPattern || '';
  return pattern.length > 0 && state.ctx.toLowerCase().includes(pattern.toLowerCase());
}

function rbacBlocked(message) {
  return /forbidden|RBAC/i.test(message || '');
}

function blockedPanel(what, message) {
  return `
    <div class="empty">
      <div class="blocked-title">${esc(what)} are blocked for your user</div>
      <div class="blocked-reason">${esc(message)}</div>
      <div>
        That's an RBAC limit on your cluster user, not a podbeat bug.<br>
        Everything else still works: pods, logs, nodes, deploys, services, configmaps.<br>
        Restart history comes from podbeat's own watcher, so you don't need events for that.
      </div>
    </div>`;
}

function searchMatch(row, fields) {
  if (!state.q) return true;
  const q = state.q.toLowerCase();
  return fields.some(f => {
    const v = typeof f === 'function' ? f(row) : row[f];
    return String(v == null ? '' : v).toLowerCase().includes(q);
  });
}

/* ---------- render: pods ---------- */

const USAGE_WARN_PCT = 75;  // of the container's limit
const USAGE_BAD_PCT = 90;

// "850Mi 92%": the percentage is of the limit, for the fullest container in the pod
function usageCell(text, pct) {
  if (pct == null) return esc(text);
  const cls = pct >= USAGE_BAD_PCT ? 's-bad' : pct >= USAGE_WARN_PCT ? 's-warn' : 'r0';
  return `${esc(text)} <span class="pct ${cls}" title="of the limit, fullest container">${pct}%</span>`;
}

const POD_COLUMNS = [
  { key: 'name', label: 'pod', cls: 'name', render: p => esc(p.name) },
  {
    key: 'status', label: 'status', render: p =>
      `<span class="${statusClass(p.status)}">${esc(p.status)}</span>` +
      (p.status === 'Running' && !p.ready ? ' <span class="tag warn">not ready</span>' : '')
  },
  { key: 'readyText', label: 'ready', cls: 'mono' },
  {
    key: 'restarts', label: 'restarts', num: true, render: p => {
      if (!p.restarts) return `<span class="r0">${beatGlyph(false, 'flat')}0</span>`;
      const fresh = within(p.lastRestartAgoSec, 3600);
      return `<span class="${restartClass(p.restarts)}">${beatGlyph(fresh, fresh ? '' : (within(p.lastRestartAgoSec, 86400) ? 'warn' : ''))}${p.restarts}</span>`;
    }
  },
  {
    key: 'lastRestartAgoSec', label: 'last restart', cls: 'mono', render: p => {
      if (p.lastRestartAgoSec == null) return '<span class="r0">never</span>';
      return `<span class="${p.lastRestartAgoSec < 3600 ? 's-bad' : 's-warn'}">${fmtAge(p.lastRestartAgoSec)} ago</span>` +
        (p.lastReason ? ` <span class="tag bad">${esc(p.lastReason)}</span>` : '');
    }
  },
  {
    // uptime = since the running container started; age = since the pod object was created
    key: 'upSec', label: 'up', num: true, render: p => {
      if (!p.upSec) return '<span class="r0">-</span>';
      const cls = p.upSec < 600 ? 's-bad' : p.upSec < 3600 ? 's-warn' : '';
      return `<span class="${cls}" title="container uptime · pod age ${fmtAge(p.ageSec)}">${fmtDur(p.upSec)}</span>`;
    }
  },
  { key: 'cpu', label: 'cpu', num: true, render: p => usageCell(p.cpuText, p.cpuPct) },
  { key: 'mem', label: 'mem', num: true, render: p => usageCell(p.memText, p.memPct) },
  {
    key: 'node', label: 'node', cls: 'mono', render: p => esc((p.node || '-').split('.')[0]),
    title: p => p.node
  },
  { key: 'ageSec', label: 'age', num: true, render: p => fmtAge(p.ageSec) },
];

function renderPods() {
  const f = state.filter;
  let rows = state.pods.filter(p => searchMatch(p, ['name', 'node', 'owner', 'status', 'images', 'ns']));
  if (f === 'problems') rows = rows.filter(p => isProblem(p.status));
  if (f === 'restarted') rows = rows.filter(p => within(p.lastRestartAgoSec, 86400));
  if (f === 'crash') rows = rows.filter(p => p.status.endsWith('CrashLoopBackOff') || p.lastReason === 'OOMKilled');
  if (f === 'notready') rows = rows.filter(p => !p.ready && p.status !== 'Completed');
  const s = currentSort('pods');
  rows = sortRows(rows, s.key, s.dir);
  setRows(rows);

  const sm = state.summary || {};
  $('#view').innerHTML = `
    <div class="filters">
      <button class="chip ${f === 'all' ? 'on' : ''}" data-filter="all">all (${state.pods.length})</button>
      <button class="chip ${f === 'problems' ? 'on' : ''}" data-filter="problems">problems (${sm.problems || 0})</button>
      <button class="chip ${f === 'restarted' ? 'on' : ''}" data-filter="restarted">restarted &lt;24h (${state.pods.filter(p => within(p.lastRestartAgoSec, 86400)).length})</button>
      <button class="chip ${f === 'crash' ? 'on' : ''}" data-filter="crash">crashloop/oom</button>
      <button class="chip ${f === 'notready' ? 'on' : ''}" data-filter="notready">not ready</button>
      <span class="spacer"></span>
      <span class="muted">${state.pods.length} pods · ${sm.nodes || 0} nodes · ${sm.restarts || 0} total restarts</span>
    </div>
    ${table(POD_COLUMNS, rows, { sortKey: 'pods', rowClass: p => p.status === 'Completed' ? 'dim' : '' })}`;

  bindTable();
  $$('#view .chip').forEach(chip => {
    chip.onclick = () => { state.filter = chip.dataset.filter; clearSelection(); draw(); };
  });
}

/* ---------- render: nodes ---------- */

function renderNodes() {
  let rows = state.nodes.filter(n => searchMatch(n, ['name', 'instanceType', 'nodegroup', 'zone', 'capacityType']));
  const s = currentSort('nodes');
  rows = sortRows(rows, s.key, s.dir);
  setRows(rows);
  const cols = [
    { key: 'short', label: 'node', cls: 'name', render: n => esc(n.short), title: n => n.name },
    { key: 'instanceType', label: 'type', cls: 'mono' },
    { key: 'nodegroup', label: 'node group', cls: 'mono' },
    { key: 'capacityType', label: 'capacity', render: n => `<span class="tag ${n.capacityType === 'SPOT' ? 'warn' : ''}">${esc(n.capacityType || '?')}</span>` },
    { key: 'zone', label: 'zone', cls: 'mono' },
    { key: 'pods', label: 'pods', num: true },
    { key: 'restarts', label: 'restarts', num: true, render: n => `<span class="${restartClass(n.restarts)}">${n.restarts}</span>` },
    { key: 'cpu', label: 'cpu', num: true, render: n => esc(n.cpuText) },
    { key: 'mem', label: 'mem', num: true, render: n => esc(n.memText) },
  ];
  $('#view').innerHTML = `
    ${state.nodeNote ? `<div class="banner">${esc(state.nodeNote)} — showing what node metrics expose (nodes are RBAC-locked for your IAM user).</div>` : ''}
    ${table(cols, rows, { sortKey: 'nodes' })}`;
  bindTable();
}

/* ---------- render: restarts ---------- */

function restartsQuery(ns) {
  return `/api/restarts?after=0&limit=500&ctx=${encodeURIComponent(state.ctx)}&ns=${encodeURIComponent(ns)}`;
}

function renderRestarts(all) {
  const s = currentSort('restarts');
  const events = sortRows(all.filter(e => searchMatch(e, ['pod', 'container', 'reason'])), s.key, s.dir);
  setRows(events);
  const cols = [
    { key: 'ts', label: 'when', cls: 'mono', render: e => {
      const fresh = e.ts > Math.floor(Date.now() / 1000) - 3600;
      return `${beatGlyph(fresh, fresh ? '' : 'flat')}${fmtAge(Math.floor(Date.now() / 1000) - e.ts)} ago`;
    }, title: e => new Date(e.ts * 1000).toLocaleString() },
    { key: 'ns', label: 'ns', cls: 'mono' },
    { key: 'pod', label: 'pod', cls: 'name', render: e => esc(e.pod) + (e.historical ? ' <span class="tag" title="read from the pod\'s last state when podbeat started">prior</span>' : '') },
    { key: 'container', label: 'container', cls: 'mono' },
    { key: 'reason', label: 'reason', render: e => `<span class="${e.reason === 'Completed' ? 's-done' : 's-bad'}">${esc(e.reason)}</span>` },
    { key: 'exitCode', label: 'exit', num: true, render: e => e.exitCode == null ? '-' : esc(e.exitCode) },
    { key: 'ranForSec', label: 'ran for', num: true, render: e => fmtDur(e.ranForSec) },
    { key: 'delta', label: 'restarts', num: true, render: e => `+${e.delta} → ${e.total}` },
  ];
  $('#view').innerHTML = events.length
    ? table(cols, events, { sortKey: 'restarts' })
    : `<div class="empty">${beatGlyph(false, 'flat')} steady — no restarts recorded<br><span class="muted">watcher is polling namespace(s): ${esc(state.watch.join(', ') || 'none configured')}</span></div>`;
  bindTable();
}

/* ---------- render: generic (deployments/services/cm/secrets/events) ---------- */

const WORKLOAD_TABLE = {
  fields: ['name', 'readyText', 'images', 'ageSec'],
  cols: [
    { key: 'name', label: 'name', cls: 'name' },
    { key: 'readyText', label: 'ready', cls: 'mono', render: d => d.desired === 0
      ? `<span class="muted">0/0 · scaled to zero</span>`
      : `<span class="${d.healthy ? 's-running' : 's-bad'}">${esc(d.readyText)}</span>` },
    { key: 'images', label: 'image', cls: 'mono', render: d => esc((d.images || []).join(', ')), title: d => (d.images || []).join('\n') },
    { key: 'strategy', label: 'strategy', cls: 'mono' },
    { key: 'ageSec', label: 'age', num: true, render: d => fmtAge(d.ageSec) },
  ],
};

const ageColumn = { key: 'ageSec', label: 'age', num: true, render: o => fmtAge(o.ageSec) };

const GENERIC = {
  deployments: WORKLOAD_TABLE,
  statefulsets: WORKLOAD_TABLE,
  daemonsets: WORKLOAD_TABLE,
  jobs: {
    fields: ['name', 'status'],
    cols: [
      { key: 'name', label: 'name', cls: 'name' },
      { key: 'status', label: 'status', render: j => `<span class="${statusClass(j.status)}">${esc(j.status)}</span>` },
      { key: 'succeeded', label: 'done', cls: 'mono', render: j => `${j.succeeded}/${j.completions}` },
      { key: 'failed', label: 'failed pods', num: true, render: j => `<span class="${restartClass(j.failed)}">${j.failed}</span>` },
      { key: 'durationSec', label: 'took', num: true, render: j => fmtDur(j.durationSec) },
      ageColumn,
    ],
  },
  cronjobs: {
    fields: ['name', 'schedule'],
    cols: [
      { key: 'name', label: 'name', cls: 'name' },
      { key: 'schedule', label: 'schedule', cls: 'mono' },
      { key: 'suspend', label: 'state', render: c => c.suspend ? '<span class="tag warn">suspended</span>' : '<span class="muted">on</span>' },
      { key: 'active', label: 'running', num: true },
      { key: 'lastScheduleAgoSec', label: 'last run', num: true, render: c => c.lastScheduleAgoSec == null ? 'never' : fmtAge(c.lastScheduleAgoSec) + ' ago' },
      ageColumn,
    ],
  },
  ingresses: {
    fields: ['name', 'hosts', 'class', 'loadBalancers'],
    cols: [
      { key: 'name', label: 'name', cls: 'name' },
      { key: 'hosts', label: 'hosts', cls: 'mono', title: i => i.hosts },
      { key: 'class', label: 'class', cls: 'mono' },
      { key: 'loadBalancers', label: 'load balancer', cls: 'mono', title: i => i.loadBalancers },
      ageColumn,
    ],
  },
  persistentvolumeclaims: {
    fields: ['name', 'status', 'storageClass'],
    cols: [
      { key: 'name', label: 'name', cls: 'name' },
      { key: 'status', label: 'status', render: v => `<span class="${v.status === 'Bound' ? 's-running' : 's-bad'}">${esc(v.status)}</span>` },
      { key: 'size', label: 'size', cls: 'mono' },
      { key: 'storageClass', label: 'class', cls: 'mono' },
      { key: 'accessModes', label: 'access', cls: 'mono' },
      ageColumn,
    ],
  },
  horizontalpodautoscalers: {
    fields: ['name', 'target'],
    cols: [
      { key: 'name', label: 'name', cls: 'name' },
      { key: 'target', label: 'scales', cls: 'mono' },
      { key: 'current', label: 'replicas', cls: 'mono', render: h => `<span class="${h.current >= h.max ? 's-warn' : ''}">${h.current}</span> <span class="muted">of ${h.min}–${h.max}</span>` },
      { key: 'cpuNow', label: 'cpu now / target', cls: 'mono', render: h => h.cpuTarget == null ? '-' : `${h.cpuNow ?? '?'}% / ${h.cpuTarget}%` },
      ageColumn,
    ],
  },
  services: {
    fields: ['name', 'type', 'clusterIP', 'ports', 'selector', 'external'],
    cols: [
      { key: 'name', label: 'name', cls: 'name' },
      { key: 'type', label: 'type', cls: 'mono' },
      { key: 'clusterIP', label: 'cluster ip', cls: 'mono' },
      { key: 'ports', label: 'ports', cls: 'mono' },
      { key: 'external', label: 'external', cls: 'mono' },
      { key: 'selector', label: 'selector', cls: 'mono' },
      { key: 'ageSec', label: 'age', num: true, render: s => fmtAge(s.ageSec) },
    ],
  },
  configmaps: {
    fields: ['name', 'keys'],
    cols: [
      { key: 'name', label: 'name', cls: 'name' },
      { key: 'keyCount', label: 'keys', num: true },
      { key: 'keys', label: 'contents', cls: 'mono', render: c => esc((c.keys || []).join('  ')) },
      { key: 'ageSec', label: 'age', num: true, render: c => fmtAge(c.ageSec) },
    ],
  },
  secrets: {
    fields: ['name', 'keys', 'type'],
    cols: [
      { key: 'name', label: 'name', cls: 'name' },
      { key: 'type', label: 'type', cls: 'mono' },
      { key: 'keyCount', label: 'keys', num: true },
      { key: 'keys', label: 'contents', cls: 'mono', render: c => esc((c.keys || []).join('  ')) },
      { key: 'ageSec', label: 'age', num: true, render: c => fmtAge(c.ageSec) },
    ],
  },
  events: {
    fields: ['reason', 'objectName', 'message', 'type', 'source'],
    cols: [
      { key: 'type', label: 'type', render: e => `<span class="${e.type === 'Warning' ? 's-warn' : 'muted'}">${esc(e.type)}</span>` },
      { key: 'reason', label: 'reason', cls: 'mono' },
      { key: 'objectName', label: 'object', cls: 'mono', render: e => `${esc((e.objectKind || '').toLowerCase())}/${esc(e.objectName)}` },
      { key: 'message', label: 'message', cls: '', wrap: true },
      { key: 'count', label: 'count', num: true },
      { key: 'lastSeenAgoSec', label: 'last seen', num: true, render: e => fmtAge(e.lastSeenAgoSec) },
    ],
    rowClass: e => e.type === 'Warning' ? '' : 'dim',
  },
};

function renderGeneric(kind, all) {
  const conf = GENERIC[kind];
  if (!conf) throw new Error(`this tab has no columns for kind ${kind}`);
  let rows = all.filter(r => searchMatch(r, conf.fields));
  const s = currentSort(kind);
  rows = sortRows(rows, s.key, s.dir);
  setRows(rows);
  $('#view').innerHTML = table(conf.cols, rows, {
    sortKey: kind,
    rowClass: conf.rowClass,
  });
  bindTable();
}

/* ---------- render dispatch ---------- */

// what the main view is showing; a response for anything else arrived too late
function viewKey() {
  return `${state.ctx}|${state.ns}|${state.tab}`;
}

// Fetch what the active tab shows, then draw it. Typing in the filter, sorting and
// chips only draw(): they must never cost a cluster call.
async function render() {
  const view = viewKey();
  banner('');
  try {
    if (state.tab === 'nodes') {
      const data = await api(`/api/nodes?ctx=${encodeURIComponent(state.ctx)}&ns=${encodeURIComponent(state.ns)}`);
      if (view !== viewKey()) return;
      state.nodes = data.nodes; state.nodeNote = data.note;
    } else if (state.tab !== 'pods') {
      const rows = await fetchRows();
      if (view !== viewKey()) return;
      state.loaded = { view, rows };
    }
    draw();
  } catch (err) {
    if (view !== viewKey()) return;
    banner(err.message);
    if (rbacBlocked(err.message)) {
      $('#view').innerHTML = blockedPanel(state.tab, err.message);
    } else if ($('#view .skeleton')) {
      $('#view').innerHTML = `<div class="empty">${esc(err.message)}</div>`;
    }
  }
}

async function fetchRows() {
  if (state.tab === 'restarts') return (await api(restartsQuery(state.ns))).events;
  const query = `kind=${state.tab}&ctx=${encodeURIComponent(state.ctx)}&ns=${encodeURIComponent(state.ns)}`;
  return (await api('/api/resources?' + query)).rows;
}

function draw() {
  if (state.tab === 'pods') return renderPods();
  if (state.tab === 'nodes') return renderNodes();
  if (state.loaded.view !== viewKey()) return;  // still loading: the skeleton stays
  if (state.tab === 'restarts') return renderRestarts(state.loaded.rows);
  renderGeneric(state.tab, state.loaded.rows);
}

async function refresh() {
  $('#clock').textContent = new Date().toLocaleTimeString();
  try {
    if (state.tab !== 'nodes') await loadPods();
    await render();
  } catch (err) {
    banner(err.message);
    if (/unreachable|expired|timed out|not answering/i.test(err.message)) state.connected = false;
  }
  loadForwards();
}

// the menu reads as a tab: it shows the open resource, or "more…" when none of its own is
function showMoreTab() {
  const more = $('#more-tabs');
  const mine = [...more.options].some(o => o.value === state.tab);
  more.value = mine ? state.tab : '';
  more.classList.toggle('active', mine);
}

async function switchTab(tab) {
  if (!await leaveEditor()) return;
  // a leftover detail panel on top of another tab is just clutter
  if (!$('#drawer').hidden) closeDrawer();
  state.tab = tab;
  clearSelection();
  $$('#tabs button[data-tab]').forEach(b => b.classList.toggle('active', b.dataset.tab === tab));
  showMoreTab();
  if (tab === 'nodes') state.nodes = [];
  if (tab !== 'pods') $('#view').innerHTML = skeletonTable();
  await render();
}

// the one place that decides what opening a row means, for click and enter alike
function openRow(row) {
  if (!row) return;
  if (state.tab === 'pods') return openPod(row);
  if (state.tab === 'nodes') return showPodsOnNode(row);
  if (state.tab === 'restarts') return openPodByName(row.ns, row.pod);
  if (state.tab === 'events' && row.objectKind === 'Pod') return openPodByName(state.ns, row.objectName);
  return openObject(state.tab, row.name, row);
}

// nodes are read-only here; the useful action is "show me the pods on it"
async function showPodsOnNode(node) {
  $('#search').value = node.short;
  state.q = node.short;
  await switchTab('pods');
}

/* ---------- drawer ---------- */

function showDrawer() {
  const sel = state.selected;
  $('#drawer').hidden = false;
  $('#d-rail-title').textContent = sel ? sel.name : '';
  // selecting something always opens the panel, even if it was collapsed before
  setDrawerCollapsed(false);
}

function setDrawerCollapsed(collapsed) {
  if (collapsed && state.logAbort) { state.logAbort.abort(); state.logAbort = null; }
  $('#drawer').classList.toggle('collapsed', collapsed);
  $('#d-rail-title').textContent = state.selected ? state.selected.name : '';
}

function toggleDrawerCollapsed() {
  if ($('#drawer').hidden) return;
  setDrawerCollapsed(!$('#drawer').classList.contains('collapsed'));
}

function closeDrawer() {
  if (state.logAbort) { state.logAbort.abort(); state.logAbort = null; }
  $('#drawer').hidden = true;
  $('#drawer').classList.remove('collapsed');
  state.selected = null;
  state.drawerTab = '';
}

async function openDrawer(selected) {
  if (!await leaveEditor()) return;
  state.selected = selected;
  state.drawerTab = (DRAWER_TABS[selected.kind] || ['overview'])[0];
  showDrawer();
  renderDrawer();
}

function openPod(row) {
  return openDrawer({ kind: 'pods', ns: row.ns, name: row.name, row });
}

function openPodByName(ns, name) {
  const row = state.pods.find(p => p.name === name && p.ns === ns) || null;
  return openDrawer({ kind: 'pods', ns, name, row });
}

function openObject(kind, name, row) {
  return openDrawer({ kind, ns: state.ns, name, row });
}

async function switchDrawerTab(tab) {
  if (!state.selected || !await leaveEditor()) return;
  state.drawerTab = tab;
  renderDrawer();
}

// false = the user chose to stay with their unsaved edits
async function leaveEditor() {
  if (state.editorDirty && state.editorDirty()
      && !await uiConfirm('Discard your edits?', 'This configmap has changes you have not saved.', 'discard')) {
    return false;
  }
  state.editorDirty = null;
  return true;
}

async function dismissDrawer() {
  if (await leaveEditor()) closeDrawer();
}

// true when a response arrives after the user moved to another object or drawer tab
function drawerMoved(sel, tab) {
  return state.selected !== sel || state.drawerTab !== tab;
}

function renderDrawer() {
  const sel = state.selected;
  if (!sel) return;
  const tabs = DRAWER_TABS[sel.kind] || ['overview', 'yaml', 'describe'];
  const row = sel.row || {};
  $('#d-title').textContent = sel.name;
  const meta = [];
  if (sel.kind === 'pods' && row.status) meta.push(row.status);
  if (row.readyText) meta.push('ready ' + row.readyText);
  if (sel.kind === 'pods' && row.restarts) meta.push(row.restarts + ' restarts');
  meta.push(`${sel.kind} · ${sel.ns}`);
  $('#d-sub').textContent = meta.join('  ·  ');
  $('#d-tabs').innerHTML = tabs.map(t =>
    `<button data-dtab="${t}" class="${t === state.drawerTab ? 'active' : ''}">${t}</button>`
  ).join('');
  $$('#d-tabs button').forEach(b => {
    b.onclick = () => switchDrawerTab(b.dataset.dtab);
  });
  renderDrawerBody();
}

function renderDrawerBody() {
  const sel = state.selected;
  if (!sel) return;
  const tab = state.drawerTab;
  const body = $('#d-body');
  if (state.logAbort && tab !== 'logs') { state.logAbort.abort(); state.logAbort = null; }

  if (sel.kind === 'pods' && tab === 'overview') return body.innerHTML = podOverview(sel);
  if (tab === 'logs') return mountLogs(sel);
  if (sel.kind === 'pods' && tab === 'restarts') return mountPodRestarts(sel);
  if (tab === 'pods') return mountWorkloadPods(sel);
  if (tab === 'data') return mountData(sel);
  if (tab === 'yaml') return mountText(sel, 'yaml');
  if (tab === 'describe') return mountText(sel, 'describe');
  if (tab === 'actions') return mountActions(sel);
  if (tab === 'overview') return mountObjectOverview(sel);
  body.innerHTML = '';
}

function podOverview(sel) {
  const row = sel.row;
  if (!row) return '<div class="empty">pod not in the current list (different namespace?)</div>';
  const every = [...row.initContainers.map(c => ({ ...c, init: true })), ...row.containers];
  const containers = every.map(c => `
    <tr>
      <td class="name">${esc(c.name)}${c.init ? ' <span class="tag">init</span>' : ''}</td>
      <td><span class="${c.ready ? 's-running' : c.reason === 'Completed' ? 's-done' : 's-bad'}">${c.ready ? 'ready' : c.state}</span></td>
      <td class="mono">${esc(c.state)}${c.reason ? ' · ' + esc(c.reason) : ''}</td>
      <td class="num"><span class="${restartClass(c.restarts)}">${c.restarts}</span></td>
      <td class="mono">${c.lastReason ? esc(c.lastReason) : '-'}${c.lastExitCode != null ? ' / exit ' + c.lastExitCode : ''}</td>
      <td class="num mono">${c.ranForSec ? fmtDur(c.ranForSec) : '-'}</td>
      <td class="num">${usageCell(c.cpuText || '-', c.cpuPct)}</td>
      <td class="num">${usageCell(c.memText || '-', c.memPct)}</td>
      <td class="mono">${esc(c.cpuReq ? Math.round(c.cpuReq * 1000) + 'm' : '-')} / ${esc(c.cpuLim ? Math.round(c.cpuLim * 1000) + 'm' : '-')}</td>
      <td class="mono">${esc(c.memReq ? Math.round(c.memReq / 1048576) + 'Mi' : '-')} / ${esc(c.memLim ? Math.round(c.memLim / 1048576) + 'Mi' : '-')}</td>
    </tr>`).join('');

  const d = [
    ['status', `<span class="${statusClass(row.status)}">${esc(row.status)}</span>`],
    ['namespace', esc(row.ns)],
    ['node', esc(row.node || '-')],
    ['owner', esc(row.owner || '-')],
    ['qos', esc(row.qos || '-')],
    ['up', row.upSec ? `${fmtDur(row.upSec)} <span class="muted">(pod age ${fmtAge(row.ageSec)})</span>` : '-'],
    ['age', fmtAge(row.ageSec)],
    ['restarts', `<span class="${restartClass(row.restarts)}">${row.restarts}</span>` +
      (row.lastRestartAgoSec != null ? ` <span class="muted">last ${fmtAge(row.lastRestartAgoSec)} ago · ${esc(row.lastReason || '')}</span>` : '')],
    ['cpu / mem', `${usageCell(row.cpuText, row.cpuPct)} / ${usageCell(row.memText, row.memPct)}`],
    ['pod ip', esc(row.podIP || '-')],
  ].map(([k, v]) => `<dt>${esc(k)}</dt><dd>${v}</dd>`).join('');

  return `
    <dl class="kv">${d}</dl>
    <h4 class="section">containers</h4>
    <table>
      <thead><tr><th>container</th><th>state</th><th>detail</th><th class="num">restarts</th><th>last exit</th><th class="num">ran for</th><th class="num">cpu</th><th class="num">mem</th><th>cpu req/lim</th><th>mem req/lim</th></tr></thead>
      <tbody>${containers}</tbody>
    </table>
    <div class="toolbar below">
      <button class="btn" data-act="prev-logs">logs of previous (crashed) container</button>
      <button class="btn" data-act="copy-cmd">copy kubectl describe</button>
    </div>`;
}

async function mountObjectOverview(sel) {
  const body = $('#d-body');
  body.innerHTML = '<div class="empty">loading…</div>';
  const key = objectCacheKey('obj', sel);
  try {
    const data = await cachedGet(key, () => api(`/api/object?${objectQuery(sel)}`));
    if (drawerMoved(sel, 'overview')) return;
    const obj = data.object || {};
    const spec = obj.spec || {};
    const status = obj.status || {};
    const pairs = [
      ['namespace', esc(obj.metadata?.namespace || sel.ns)],
      ['created', obj.metadata?.creationTimestamp ? fmtAge(Math.floor(Date.now() / 1000) - Date.parse(obj.metadata.creationTimestamp) / 1000) + ' ago' : '-'],
      ['replicas', spec.replicas != null ? `${status.readyReplicas || 0} ready / ${spec.replicas} desired` : '-'],
      ['image', esc((((spec.template || {}).spec || {}).containers || []).map(c => c.image).join(', ') || '-')],
      ['selector', esc(Object.entries(spec.selector?.matchLabels || {}).map(([k, v]) => k + '=' + v).join(', ') || '-')],
      ['labels', esc(Object.entries(obj.metadata?.labels || {}).map(([k, v]) => k + '=' + v).join(', ') || '-')],
    ].filter(([, value]) => value !== '-');
    const conditions = (status.conditions || []).map(c =>
      `<tr><td class="mono">${esc(c.type)}</td><td><span class="${c.status === 'True' ? 's-running' : 's-warn'}">${esc(c.status)}</span></td><td class="mono wrap">${esc(c.reason || '')} ${esc(c.message || '')}</td></tr>`
    ).join('');
    body.innerHTML = `
      <dl class="kv">${pairs.map(([k, v]) => `<dt>${esc(k)}</dt><dd>${v}</dd>`).join('')}</dl>
      ${conditions ? `<h4 class="section">conditions</h4>
      <table><thead><tr><th>type</th><th>status</th><th>message</th></tr></thead><tbody>${conditions}</tbody></table>` : ''}`;
  } catch (err) {
    if (drawerMoved(sel, 'overview')) return;
    body.innerHTML = `<div class="empty">${esc(err.message)}</div>`;
  }
}

/* ---------- drawer: the pods of a workload ---------- */

const WORKLOAD_POD_COLUMNS = POD_COLUMNS.filter(c =>
  ['name', 'status', 'readyText', 'restarts', 'upSec', 'cpu', 'mem'].includes(c.key));

function mountWorkloadPods(sel) {
  $('#d-body').innerHTML = '<div class="empty">loading…</div>';
  return loadWorkloadPods(sel);
}

// also called by the poll, so a rollout can be watched here
async function loadWorkloadPods(sel) {
  const body = $('#d-body');
  try {
    const { pods } = await api(`/api/workload-pods?${objectQuery(sel)}`);
    if (drawerMoved(sel, 'pods')) return;
    body.innerHTML = table(WORKLOAD_POD_COLUMNS, pods);
    $$('#d-body tr[data-idx]').forEach(tr => {
      tr.onclick = () => { if (!selectingText()) openPod(pods[Number(tr.dataset.idx)]); };
    });
  } catch (err) {
    if (drawerMoved(sel, 'pods')) return;
    body.innerHTML = `<div class="empty">${esc(err.message)}</div>`;
  }
}

/* ---------- drawer: configmap / secret data ---------- */

async function mountData(sel) {
  const body = $('#d-body');
  body.innerHTML = '<div class="empty">loading…</div>';
  try {
    if (sel.kind === 'secrets') {
      const data = await api(`/api/secret?ctx=${encodeURIComponent(state.ctx)}&ns=${encodeURIComponent(sel.ns)}&name=${encodeURIComponent(sel.name)}`);
      if (drawerMoved(sel, 'data')) return;
      const entries = Object.entries(data.data || {});
      body.innerHTML = `
        <div class="toolbar">
          <span class="muted">${esc(data.type)} · ${entries.length} keys</span>
          <span class="spacer"></span>
          <button class="btn" id="reveal">reveal values</button>
        </div>
        ${entries.map(([k, v]) => `
          <details class="cm-key">
            <summary>${esc(k)} <span class="muted">(${v.length} chars)</span></summary>
            <div class="sec-value blurred">${esc(v)}</div>
          </details>`).join('')}`;
      const btn = $('#reveal');
      if (btn) btn.onclick = () => {
        $$('.sec-value').forEach(el => el.classList.remove('blurred'));
        btn.textContent = 'values revealed';
        btn.disabled = true;
      };
      return;
    }
    const data = await cachedGet(objectCacheKey('obj', sel), () => api(`/api/object?${objectQuery(sel)}`));
    if (drawerMoved(sel, 'data')) return;
    const obj = data.object || {};
    renderConfigMapView(sel, obj);
  } catch (err) {
    if (drawerMoved(sel, 'data')) return;
    body.innerHTML = `<div class="empty">${esc(err.message)}</div>`;
  }
}

/* ---------- configmaps: view + edit ---------- */

function invalidateObject(sel) {
  const suffix = `:${sel.kind}:${sel.ns}:${sel.name}`;
  for (const key of Object.keys(state.detail)) {
    if (key.endsWith(suffix)) delete state.detail[key];
  }
}

function renderConfigMapView(sel, obj) {
  state.editorDirty = null;
  const entries = Object.entries(obj.data || {});
  const rv = obj.metadata?.resourceVersion || '';
  const why = obj.immutable ? 'immutable configmap' : !state.writes ? 'read-only mode: restart with PODBEAT_ALLOW_WRITES=1' : 'edit keys';
  $('#d-body').innerHTML = `
    <div class="toolbar">
      <span class="muted">${entries.length} keys</span>
      ${obj.immutable ? '<span class="tag warn">immutable</span>' : ''}
      ${state.writes ? '' : '<span class="tag" title="restart with PODBEAT_ALLOW_WRITES=1, or ./install.sh --writes">read-only</span>'}
      <span class="spacer"></span>
      <button class="btn" id="cm-edit" ${state.writes && !obj.immutable ? '' : 'disabled'} title="${esc(why)}">edit</button>
      <button class="btn" id="copy-all">copy all</button>
    </div>
    ${entries.length ? entries.map(([k, v]) => `
      <details class="cm-key" ${entries.length < 4 ? 'open' : ''}>
        <summary>${esc(k)} <span class="muted">(${v.length} chars)</span></summary>
        <pre class="code">${esc(v)}</pre>
      </details>`).join('') : '<div class="empty">no data — use edit to add keys</div>'}`;
  $('#copy-all').onclick = () => copy(entries.map(([k, v]) => `# ${k}\n${v}`).join('\n\n'), sel.name);
  $('#cm-edit').onclick = () => renderConfigMapEditor(sel, obj, rv);
}

// A textarea turns \r\n into \n. Give untouched values back byte for byte, and keep
// the file's own line endings on edited ones, so saving only changes what was typed.
function restoreNewlines(edited, original) {
  if (original == null || !original.includes('\r\n')) return edited;
  if (original.replace(/\r\n/g, '\n') === edited) return original;
  return edited.replace(/\n/g, '\r\n');
}

function cmRow(key, value) {
  // the parser drops one newline right after <textarea>, so the template adds its own
  return `
    <div class="cm-row">
      <div class="cm-row-head">
        <input class="cm-key" value="${esc(key)}" placeholder="key" spellcheck="false" autocomplete="off">
        <button class="btn ghost cm-del" title="remove key">✕</button>
      </div>
      <textarea class="cm-val" spellcheck="false" rows="${Math.min(14, Math.max(4, (value.match(/\n/g) || []).length + 2))}">
${esc(value)}</textarea>
    </div>`;
}

function renderConfigMapEditor(sel, obj, rv) {
  const entries = Object.entries(obj.data || {});
  const body = $('#d-body');
  body.innerHTML = `
    <div class="toolbar">
      <span class="muted">editing <b>${esc(sel.name)}</b> · ${isProdContext() ? 'PRODUCTION' : 'this cluster'}</span>
      <span class="spacer"></span>
      <button class="btn" id="cm-add">+ key</button>
      <button class="btn" id="cm-cancel">cancel</button>
      <button class="btn warn" id="cm-save">save</button>
    </div>
    <div id="cm-rows">${entries.map(([k, v]) => cmRow(k, v)).join('')}</div>
    <div class="muted note">
      keys: letters, digits, <code>-</code>, <code>_</code>, <code>.</code> · empty value deletes nothing, remove the key instead<br>
      mounted files pick this up in ~1 minute · env vars need a pod restart
    </div>`;

  const rows = () => $$('#cm-rows .cm-row');
  const original = obj.data || {};
  const snapshot = () => JSON.stringify(rows().map(row =>
    [row.querySelector('.cm-key').value, row.querySelector('.cm-val').value]));
  const wire = (row) => {
    row.querySelector('.cm-del').onclick = () => row.remove();
  };
  rows().forEach(wire);
  const opened = snapshot();
  state.editorDirty = () => snapshot() !== opened;
  $('#cm-add').onclick = () => {
    $('#cm-rows').insertAdjacentHTML('beforeend', cmRow('', ''));
    const last = rows()[rows().length - 1];
    wire(last);
    last.querySelector('.cm-key').focus();
  };
  $('#cm-cancel').onclick = async () => { if (await leaveEditor()) renderConfigMapView(sel, obj); };
  $('#cm-save').onclick = async () => {
    const data = {};
    const problems = [];
    for (const row of rows()) {
      const key = row.querySelector('.cm-key').value.trim();
      if (!key) { problems.push('a key is empty'); continue; }
      if (!/^[-._a-zA-Z0-9]+$/.test(key)) { problems.push(`invalid key "${key}"`); continue; }
      if (Object.prototype.hasOwnProperty.call(data, key)) { problems.push(`duplicate key "${key}"`); continue; }
      data[key] = restoreNewlines(row.querySelector('.cm-val').value, original[key]);
    }
    if (problems.length) {
      return toast(`<div class="t-pod">not saved</div><div class="t-meta">${esc(problems.join(' · '))}</div>`);
    }
    const changed = Object.keys(data).filter(k => original[k] !== data[k]);
    const removed = Object.keys(original).filter(k => !(k in data));
    if (!changed.length && !removed.length) {
      return toast('<div class="t-pod">no changes</div>', { info: true });
    }
    const summary = [
      changed.length ? `changed: ${changed.join(', ')}` : '',
      removed.length ? `removed: ${removed.join(', ')}` : '',
    ].filter(Boolean).join('\n');
    const confirmed = await uiConfirm(
      `Save configmap ${sel.name}?`,
      `${summary}\n\nThis writes to the live cluster. Mounted files refresh in ~1 min; env vars need a pod restart.`,
      'save');
    if (!confirmed) return;
    try {
      const res = await api('/api/action', {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({
          action: 'save-configmap', ctx: state.ctx, ns: sel.ns, name: sel.name,
          data, resourceVersion: rv,
        }),
      });
      state.editorDirty = null;
      invalidateObject(sel);
      toast(`<div class="t-pod">saved ${esc(sel.name)}</div><div class="t-meta">${res.changed.length} changed · ${res.removed.length} removed · ${res.keys} keys</div>`, { info: true });
      await mountData(sel);
      render();
    } catch (err) {
      toast(`<div class="t-pod">save failed</div><div class="t-meta">${esc(err.message)}</div>`);
      if (/changed since/i.test(err.message)) {
        invalidateObject(sel);  // the edits stay on screen to copy; reopening reads the new version
      }
    }
  };
}

/* ---------- drawer: yaml / describe ---------- */

async function mountText(sel, kind) {
  const body = $('#d-body');
  body.innerHTML = '<div class="empty">loading…</div>';
  const key = objectCacheKey(kind, sel);
  try {
    const text = await cachedGet(key, () => api(`/api/${kind}?${objectQuery(sel)}`));
    if (drawerMoved(sel, kind)) return;
    body.innerHTML = `
      <div class="toolbar">
        <span class="muted">${esc(kind)} · ${text.split('\n').length} lines</span>
        <span class="spacer"></span>
        <button class="btn" id="copy-text">copy</button>
      </div>
      <pre class="code">${esc(text)}</pre>`;
    $('#copy-text').onclick = () => copy(text, kind);
  } catch (err) {
    if (drawerMoved(sel, kind)) return;
    body.innerHTML = `<div class="empty">${esc(err.message)}</div>`;
  }
}

/* ---------- drawer: pod restart history ---------- */

async function mountPodRestarts(sel) {
  const body = $('#d-body');
  body.innerHTML = '<div class="empty">loading…</div>';
  try {
    const data = await api(restartsQuery(sel.ns));
    if (drawerMoved(sel, 'restarts')) return;
    const events = data.events.filter(e => e.pod === sel.name).reverse();
    if (!events.length) {
      body.innerHTML = `<div class="empty">no restarts recorded for this pod<br>
        <span class="muted">podbeat records every restart it sees while running, plus the watcher in ${esc(state.watch.join(', ') || 'no namespaces')}</span></div>`;
      return;
    }
    body.innerHTML = `<table><thead><tr><th>when</th><th>container</th><th>reason</th><th class="num">exit</th><th class="num">ran for</th><th class="num">count</th></tr></thead><tbody>
      ${events.map(e => `<tr>
        <td class="mono" title="${esc(new Date(e.ts * 1000).toLocaleString())}">${fmtAge(Math.floor(Date.now() / 1000) - e.ts)} ago</td>
        <td class="mono">${esc(e.container)}</td>
        <td><span class="${e.reason === 'Completed' ? 's-done' : 's-bad'}">${esc(e.reason)}</span></td>
        <td class="num mono">${e.exitCode == null ? '-' : esc(e.exitCode)}</td>
        <td class="num mono">${fmtDur(e.ranForSec)}</td>
        <td class="num mono">+${e.delta} → ${e.total}</td>
      </tr>`).join('')}</tbody></table>
      <div class="muted note">restart history is podbeat's own record; k8s events are not required.</div>`;
  } catch (err) {
    if (drawerMoved(sel, 'restarts')) return;
    body.innerHTML = `<div class="empty">${esc(err.message)}</div>`;
  }
}

/* ---------- drawer: logs ---------- */

const LOG_MAX_LINES = 10000;   // nobody scrolls back further, and the DOM stays small
const LOG_FLUSH_MS = 100;      // draw a chatty pod ten times a second, not once per line
const LOG_ERROR_RE = /\b(error|exception|fatal|panic|critical|traceback)\b/i;

// Appends lines to a <pre> in batches and drops the oldest ones past the limit.
class LogView {
  constructor(out) {
    this.out = out;
    this.partial = '';   // text after the last newline, until the rest arrives
    this.pending = [];
    this.timer = null;
    this.query = '';
    this.errorsOnly = false;
  }

  filter(query, errorsOnly) {
    this.query = query.toLowerCase();
    this.errorsOnly = errorsOnly;
    for (const el of this.out.children) el.hidden = !this.matches(el);
    this.out.scrollTop = this.out.scrollHeight;
  }

  matches(el) {
    return (!this.errorsOnly || el.className === 'err')
      && (!this.query || el.textContent.toLowerCase().includes(this.query));
  }

  text() {
    return Array.from(this.out.children, el => el.textContent + '\n').join('');
  }

  write(text) {
    const lines = (this.partial + text).split('\n');
    this.partial = lines.pop();
    this.pending.push(...lines);
    if (!this.timer) this.timer = setTimeout(() => this.flush(), LOG_FLUSH_MS);
  }

  end() {
    if (this.partial) this.pending.push(this.partial);
    this.partial = '';
    this.flush();
  }

  flush() {
    clearTimeout(this.timer);
    this.timer = null;
    const { out } = this;
    const stick = out.scrollTop + out.clientHeight >= out.scrollHeight - 40 && !selectingText();
    const batch = document.createDocumentFragment();
    for (const line of this.pending.splice(0).slice(-LOG_MAX_LINES)) {
      const el = document.createElement('div');
      el.textContent = line;
      if (LOG_ERROR_RE.test(line)) el.className = 'err';
      el.hidden = !this.matches(el);
      batch.append(el);
    }
    out.append(batch);
    while (out.childElementCount > LOG_MAX_LINES) out.firstElementChild.remove();
    if (stick) out.scrollTop = out.scrollHeight;
  }
}

// one pod's container, or every pod of a workload in one stream
function mountLogs(sel) {
  const isPod = sel.kind === 'pods';
  const body = $('#d-body');
  const row = sel.row || {};
  const containers = [...(row.containers || []), ...(row.initContainers || [])].map(c => c.name);
  const previous = state.logPrevious;
  state.logPrevious = false;
  body.innerHTML = `
    <div class="toolbar">
      ${isPod ? `<select id="log-container">${containers.map(c => `<option>${esc(c)}</option>`).join('')}</select>` : ''}
      <label><input type="checkbox" id="log-follow" checked> follow</label>
      ${isPod ? `<label><input type="checkbox" id="log-prev" ${previous ? 'checked' : ''}> previous</label>` : ''}
      <label><input type="checkbox" id="log-ts"> timestamps</label>
      <select id="log-tail">
        <option>200</option><option selected>500</option><option>2000</option><option>10000</option>
      </select>
      <button class="btn" id="log-reload">reload</button>
      <span class="spacer"></span>
      <span class="muted" id="log-status"></span>
    </div>
    <div class="toolbar">
      <input id="log-find" type="search" placeholder="find in these lines…" autocomplete="off" spellcheck="false">
      <label><input type="checkbox" id="log-errors"> errors only</label>
      <button class="btn" id="log-download" title="save the loaded lines to a file">download</button>
    </div>
    <pre class="log" id="log-out"></pre>`;

  let log;
  const applyFilter = () => log.filter($('#log-find').value.trim(), $('#log-errors').checked);
  const start = () => {
    if (state.logAbort) state.logAbort.abort();
    const controller = new AbortController();
    state.logAbort = controller;
    const out = $('#log-out');
    const status = $('#log-status');
    out.textContent = '';
    log = new LogView(out);
    applyFilter();
    const view = log;  // a restarted stream must not write into its successor's view
    status.textContent = 'connecting…';
    const follow = $('#log-follow').checked && !$('#log-prev')?.checked;  // a dead container has no new lines
    const params = new URLSearchParams({
      ctx: state.ctx, ns: sel.ns,
      ...(isPod ? { pod: sel.name, container: $('#log-container').value } : { kind: sel.kind, name: sel.name }),
      tail: $('#log-tail').value,
      follow: follow ? '1' : '0',
      previous: $('#log-prev')?.checked ? '1' : '0',
      timestamps: $('#log-ts').checked ? '1' : '0',
    });
    authFetch('/api/logs?' + params, { signal: controller.signal }).then(async res => {
      if (!res.ok) { out.textContent = (await res.json()).error; status.textContent = ''; return; }
      status.innerHTML = follow ? '<span class="live-dot"></span>LIVE' : 'loaded';
      const reader = res.body.getReader();
      const dec = new TextDecoder();
      for (;;) {
        const { done, value } = await reader.read();
        if (done) break;
        view.write(dec.decode(value, { stream: true }));
      }
      view.end();
      status.textContent = follow ? 'stream ended' : 'loaded';
    }).catch(err => {
      if (err.name !== 'AbortError') { view.write('\n' + err.message); view.end(); status.textContent = 'error'; }
    });
  };
  $('#log-reload').onclick = start;
  $$('#log-container, #log-follow, #log-prev, #log-ts, #log-tail').forEach(el => { el.onchange = start; });
  $('#log-find').oninput = applyFilter;
  $('#log-find').onkeydown = (e) => {
    // the first esc clears the search, the next one closes the panel
    if (e.key === 'Escape' && e.target.value) { e.stopPropagation(); e.target.value = ''; applyFilter(); }
  };
  $('#log-errors').onchange = applyFilter;
  $('#log-download').onclick = () => downloadText(`${sel.name}.log`, log.text());
  start();
}

function downloadText(filename, text) {
  const link = document.createElement('a');
  link.href = URL.createObjectURL(new Blob([text], { type: 'text/plain' }));
  link.download = filename;
  link.click();
  setTimeout(() => URL.revokeObjectURL(link.href), 10000);  // the download reads it after click() returns
  toast(`<div class="t-pod">saving ${esc(filename)}</div><div class="t-meta">to your downloads folder</div>`, { info: true });
}

/* ---------- drawer: actions ---------- */

function mountActions(sel) {
  const body = $('#d-body');
  const ro = state.writes ? '' : 'disabled';
  const roNote = state.writes ? '' : '<div class="muted note">read-only mode. restart with <code>PODBEAT_ALLOW_WRITES=1</code> to unlock writes.</div>';

  if (sel.kind === 'pods') {
    body.innerHTML = `
      ${roNote}
      <div class="toolbar">
        <button class="btn bad" ${ro} data-act="delete-pod">delete pod</button>
        <span class="muted">the ReplicaSet will recreate it</span>
      </div>
      <h4 class="section">port forward</h4>
      <div class="toolbar">
        <input id="pf-ports" type="text" placeholder="8080:80" size="12" ${ro}>
        <button class="btn" ${ro} data-act="pf-start">start</button>
        <span class="muted">then localhost:8080</span>
      </div>
      <h4 class="section">exec</h4>
      <div class="toolbar">
        <select id="exec-container">${(sel.row?.containers || []).map(c => `<option>${esc(c.name)}</option>`).join('')}</select>
        <input id="exec-cmd" type="text" placeholder="ls -la /app" size="30" ${ro}>
        <button class="btn" ${ro} data-act="exec">run</button>
      </div>
      <pre class="code" id="exec-out"></pre>`;
    return;
  }

  const kindArg = sel.kind === 'deployments' ? 'deployment' : sel.kind === 'statefulsets' ? 'statefulset' : 'daemonset';
  body.innerHTML = `
    ${roNote}
    <div class="toolbar">
      <button class="btn warn" ${ro} data-act="rollout-restart" data-kind="${kindArg}">rollout restart</button>
      <span class="muted">rolling restart, zero-downtime</span>
    </div>
    ${sel.kind === 'daemonsets' ? '' : `
    <h4 class="section">scale</h4>
    <div class="toolbar">
      <input id="scale-replicas" type="text" size="4" value="${sel.row?.desired ?? ''}" ${ro}>
      <button class="btn" ${ro} data-act="scale" data-kind="${kindArg}">apply</button>
    </div>`}`;
}

async function runAction(action, payload, doneMessage) {
  try {
    const out = await api('/api/action', {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ action, ctx: state.ctx, ns: state.selected?.ns || state.ns, ...payload }),
    });
    toast(`<div class="t-pod">${esc(doneMessage)}</div><div class="t-meta">${esc((out.output || '').trim().slice(0, 200))}</div>`, { info: true });
    refresh();
    return out;
  } catch (err) {
    toast(`<div class="t-pod">action failed</div><div class="t-meta">${esc(err.message)}</div>`);
  }
}

/* ---------- drawer event wiring (delegated) ---------- */

$('#d-body').addEventListener('click', async (e) => {
  const btn = e.target.closest('[data-act]');
  const sel = state.selected;
  if (!btn || !sel) return;
  const act = btn.dataset.act;

  if (act === 'copy-cmd') {
    const cmd = `kubectl --context ${state.ctx} -n ${sel.ns} describe pod ${sel.name}`;
    return copy(cmd, 'kubectl describe');
  }
  if (act === 'prev-logs') {
    state.logPrevious = true;
    return switchDrawerTab('logs');
  }
  if (act === 'delete-pod') {
    if (!await uiConfirm(`Delete pod ${sel.name}?`, 'Its ReplicaSet (or StatefulSet) will recreate it. Traffic goes to the other replicas meanwhile.')) return;
    return runAction('delete-pod', { pod: sel.name }, 'pod deleted');
  }
  if (act === 'rollout-restart') {
    if (!await uiConfirm(`Rollout restart ${sel.name}?`, 'Rolling restart: pods are replaced one by one, no downtime.')) return;
    return runAction('rollout-restart', { kind: btn.dataset.kind, name: sel.name }, 'rollout restarted');
  }
  if (act === 'scale') {
    const replicas = $('#scale-replicas').value.trim();
    if (!/^\d+$/.test(replicas)) return toast('<div class="t-pod">replicas must be a number</div>');
    if (!await uiConfirm(`Scale ${sel.name} to ${replicas}?`, `This changes live replica count in ${isProdContext() ? 'PRODUCTION' : 'this cluster'}.`)) return;
    return runAction('scale', { kind: btn.dataset.kind, name: sel.name, replicas }, 'scaled');
  }
  if (act === 'pf-start') {
    const ports = $('#pf-ports').value.trim();
    if (!ports) return;
    try {
      const res = await api('/api/forwards/start', {
        method: 'POST', headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({ ctx: state.ctx, ns: sel.ns, pod: sel.name, ports }),
      });
      toast(`<div class="t-pod">port-forward started</div><div class="t-meta">localhost:${esc(res.local)} → ${esc(sel.name)}</div>`, { info: true });
      loadForwards();
    } catch (err) {
      toast(`<div class="t-pod">port-forward failed</div><div class="t-meta">${esc(err.message)}</div>`);
    }
    return;
  }
  if (act === 'exec') {
    const cmd = $('#exec-cmd').value.trim();
    if (!cmd) return;
    // exec is the one action with no undo; confirm it when the marker says prod
    if (isProdContext() && !await uiConfirm(`Run in ${sel.name}?`, `This executes a shell command in a PRODUCTION pod:\n${cmd.slice(0, 200)}`)) return;
    const out = $('#exec-out');
    out.textContent = '$ ' + cmd + '\n…';
    try {
      const res = await api('/api/action', {
        method: 'POST', headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({
          action: 'exec', ctx: state.ctx, ns: sel.ns, pod: sel.name,
          container: $('#exec-container').value, cmd,
        }),
      });
      out.textContent = '$ ' + cmd + '\n' + (res.output || '(no output)') + (res.exitCode ? `\n[exit ${res.exitCode}]` : '');
    } catch (err) {
      out.textContent = '$ ' + cmd + '\n' + err.message;
    }
  }
});

$('#d-close').onclick = dismissDrawer;
$('#d-collapse').onclick = () => setDrawerCollapsed(true);
$('#d-expand').onclick = () => setDrawerCollapsed(false);

/* ---------- header wiring ---------- */

$('#search').oninput = (e) => { state.q = e.target.value.trim(); clearSelection(); draw(); };
$('#refresh').onclick = () => { state.detail = {}; refresh(); };
$('#tabs').addEventListener('click', (e) => {
  const b = e.target.closest('button[data-tab]');
  if (b) switchTab(b.dataset.tab);
});
$('#more-tabs').onchange = async (e) => {
  const tab = e.target.value;
  e.target.blur();  // keep j/k and the other keys on the table, not on the menu
  if (tab) await switchTab(tab);
  showMoreTab();  // the switch may have been refused to protect unsaved edits
};
$('#fwdbar').addEventListener('click', async (e) => {
  const b = e.target.closest('[data-fwd]');
  if (!b) return;
  try {
    await api('/api/forwards/stop', {
      method: 'POST', headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ id: Number(b.dataset.fwd) }),
    });
  } catch (err) { banner(err.message); }
  loadForwards();
});

/* ---------- keyboard ---------- */

function moveSel(delta) {
  if (!state.rows.length) return;
  selectRow(Math.max(0, Math.min(state.rows.length - 1, state.selIdx + delta)));
  $(`#view tbody tr[data-idx="${state.selIdx}"]`)?.scrollIntoView({ block: 'nearest' });
}

document.addEventListener('keydown', (e) => {
  if (!$('#modal').hidden) {
    if (e.key === 'Escape') { e.preventDefault(); closeModal(false); }
    else if (e.key === 'Enter' && document.activeElement?.id !== 'modal-cancel') { e.preventDefault(); closeModal(true); }
    return;
  }
  const typing = ['INPUT', 'TEXTAREA', 'SELECT'].includes(document.activeElement?.tagName);
  if (e.key === 'Escape') {
    if (state.selected) dismissDrawer();
    else if (state.q) { $('#search').value = ''; state.q = ''; draw(); }
    if (typing) document.activeElement.blur();
    return;
  }
  // ctrl+c copies a log line, ctrl+r reloads: the single-letter keys are ours only alone
  if (typing || e.ctrlKey || e.metaKey || e.altKey) return;
  if (e.key === '/') { e.preventDefault(); $('#search').focus(); $('#search').select(); return; }
  if (e.key === 'r') { state.detail = {}; refresh(); return; }
  if (e.key === 'j') { e.preventDefault(); moveSel(1); return; }
  if (e.key === 'k') { e.preventDefault(); moveSel(-1); return; }
  if (e.key === 'Enter') {
    // enter on a focused button or summary is that control's own click
    if (!['BUTTON', 'SUMMARY'].includes(document.activeElement?.tagName)) openRow(state.rows[state.selIdx]);
    return;
  }
  if (e.key === 'g' || e.key === 'l') { if (DRAWER_TABS[state.selected?.kind]?.includes('logs')) switchDrawerTab('logs'); return; }
  if (e.key === 'c') { toggleDrawerCollapsed(); return; }
  if (e.key === 'y') { switchDrawerTab('yaml'); return; }
  if (e.key === 'd') { switchDrawerTab('describe'); return; }
  const n = Number(e.key);
  if (n >= 1 && n <= TAB_ORDER.length) switchTab(TAB_ORDER[n - 1]);
});

/* ---------- polling ---------- */

async function tick() {
  if (state.ticking) return;  // a slow cluster must not pile up overlapping polls
  state.ticking = true;
  try {
    await poll();
  } catch (err) {
    banner(err.message);
  } finally {
    state.ticking = false;
  }
}

async function poll() {
  state.tick++;
  if (!state.connected) return connect();
  await pollRestarts();
  if (document.hidden) return;

  if (state.tab === 'pods' || state.tab === 'restarts') await loadPods();
  const everyTicks = {
    pods: 1, restarts: 1, nodes: 2, deployments: 2, statefulsets: 2, daemonsets: 2, jobs: 2, events: 3,
  }[state.tab];
  if (everyTicks && state.tick % everyTicks === 0 && !selectingText()) await render();
  if (state.drawerTab === 'pods' && !selectingText()) await loadWorkloadPods(state.selected);
  if (state.tick % 2 === 0) loadForwards();
  $('#clock').textContent = new Date().toLocaleTimeString();
}

/* ---------- boot ---------- */

function showWriteMode() {
  const pill = $('#writes');
  pill.textContent = state.writes ? 'write mode' : 'read-only';
  pill.className = 'pill ' + (state.writes ? 'rw' : 'ro');
  pill.title = state.writes
    ? 'delete / restart / scale / exec are enabled'
    : 'view only. restart podbeat with PODBEAT_ALLOW_WRITES=1 to unlock';
  $('#hint').textContent = `watching ${state.watch.join(', ')} for restarts`;
}

// Everything the UI needs before it can poll. tick() calls it again until it works,
// so an expired login or a dead VPN at launch heals without a reload.
async function connect() {
  const ctx = state.ctx;
  try {
    await loadHealth();
    showWriteMode();
    await loadContexts();
    await loadNamespaces();
    state.connected = true;
    await refresh();  // sets connected back to false if the cluster stopped answering
    await pollRestarts(true);  // swallow the existing history, don't toast 90 pods
  } catch (err) {
    if (ctx && ctx !== state.ctx) return;  // the user already moved to another context
    state.connected = false;
    banner(`${err.message} Retrying…`);
    if (!state.pods.length) $('#view').innerHTML = `<div class="empty">${esc(err.message)}</div>`;
  }
}

$('#view').innerHTML = skeletonTable();
tick();
setInterval(tick, 5000);
