'use strict';

const $ = (s) => document.querySelector(s);
const prefs = {
  get(key, fallback) { try { const v = localStorage.getItem('effort.' + key); return v === null ? fallback : JSON.parse(v); } catch (_) { return fallback; } },
  set(key, value) { try { localStorage.setItem('effort.' + key, JSON.stringify(value)); } catch (_) { /* Storage may be unavailable. */ } }
};
const state = {
  efforts: [], filter: 'open', project: null, query: '', provider: '', activity: '',
  taxonomy: { projects: {}, work_types: {} }, subsystem: '', workType: '', includeSecondary: false,
  sort: ['updated', 'attention', 'provider', 'title'].includes(prefs.get('sort')) ? prefs.get('sort') : 'updated',
  group: ['project', 'origin', 'group', 'parent', 'none'].includes(prefs.get('group')) ? prefs.get('group') : 'project',
  view: ['board', 'sessions', 'messages', 'rooms', 'asks', 'groups', 'attention', 'portfolio', 'classification'].includes(prefs.get('view')) ? prefs.get('view') : 'list',
  mesh: { sessions: [], links: [], link_kinds: [], threads: {} },
  mail: { only: '', session: '', first: [], older: [], next: null, summary: null, selected: null, thread: null, loaded: false, error: null,
    layout: prefs.get('mailLayout') === 'map' ? 'map' : 'list', window: [24, 168, null].includes(prefs.get('mailWindow', 24)) ? prefs.get('mailWindow', 24) : 24, map: null, mapError: null, mapAll: false, fit: prefs.get('mapFit', true) !== false },
  hierarchy: { parents: new Map(), children: new Map() }, linksLoaded: false,
  collapsed: new Set(Array.isArray(prefs.get('collapsed')) ? prefs.get('collapsed') : []),
  selected: null, detailTarget: null, missingLinked: null, detailKey: null, loading: false,
  session: { role: 'anonymous', can_edit: false },
  selecting: false, picked: new Set(), destinations: [],
  asks: [], groups: [], groupLinks: [], linkKinds: [], recordsSig: '', recordsVer: 0, uiVer: 0,
  askDrafts: {}, askSections: {}, askTab: 'blocking', expandedGroups: new Set(), showArchivedGroups: Boolean(prefs.get('showArchivedGroups', false))
};
const ICON = {
  chevron: 'M6 9l6 6 6-6', check: 'M5 12l5 5 9-10', copy: 'M9 9h11v11H9zM5 15H4V4h11v1',
  play: 'M7 4l13 8-13 8z', swap: 'M7 7h13l-3-3M17 17H4l3 3', sun: 'M12 3v2M12 19v2M5 5l1.4 1.4M17.6 17.6L19 19M3 12h2M19 12h2M5 19l1.4-1.4M17.6 6.4L19 5M12 8a4 4 0 1 0 0 8 4 4 0 0 0 0-8z',
  moon: 'M21 12.8A9 9 0 1 1 11.2 3a7 7 0 0 0 9.8 9.8z',
  pencil: 'M12 20h9M16.5 3.5a2.1 2.1 0 0 1 3 3L7 19l-4 1 1-4z', trash: 'M3 6h18M8 6V4h8v2M19 6l-1 14H6L5 6', close: 'M6 6l12 12M18 6L6 18', plus: 'M12 5v14M5 12h14'
};

function el(tag, attrs = {}, ...children) {
  const node = document.createElement(tag);
  for (const [key, value] of Object.entries(attrs)) {
    if (value === null || value === undefined || value === false) continue;
    if (key === 'class') node.className = value;
    else if (key.startsWith('on')) node.addEventListener(key.slice(2), value);
    else if (key === 'text') node.textContent = value;
    else node.setAttribute(key, value);
  }
  for (const child of children.flat(Infinity)) if (child !== null && child !== undefined && child !== false) node.append(child instanceof Node ? child : document.createTextNode(String(child)));
  return node;
}
function icon(name) {
  const ns = 'http://www.w3.org/2000/svg';
  const svg = document.createElementNS(ns, 'svg'); svg.setAttribute('viewBox', '0 0 24 24'); svg.setAttribute('aria-hidden', 'true');
  const path = document.createElementNS(ns, 'path'); path.setAttribute('d', ICON[name]); svg.append(path); return svg;
}
// A null child means "nothing here"; replaceChildren would print it as the word.
function replace(target, ...nodes) { target.replaceChildren(...nodes.filter(n => n !== null && n !== undefined)); }
function statusLabel(doc) { return doc.status === 'handoff' ? 'Handoff' : doc.status === 'complete' ? 'Complete' : 'Active'; }
function pill(text, type) { return el('span', { class: `pill ${type || ''}` }, text); }
function age(date, now = Date.now()) {
  const seconds = Math.max(0, (now - new Date(date)) / 1000);
  if (seconds < 60) return 'now';
  if (seconds < 3600) return `${Math.floor(seconds / 60)}m`;
  if (seconds < 86400) return `${Math.floor(seconds / 3600)}h`;
  return `${Math.floor(seconds / 86400)}d`;
}
function dateLabel(value) { return new Intl.DateTimeFormat('en-US', { month: 'short', day: 'numeric', hour: 'numeric', minute: '2-digit' }).format(new Date(value)); }
function attention(doc) { return doc.status !== 'complete' && (doc.blockers.length > 0 || doc.evidence.some(e => e.status === 'running')); }
function criteriaCount(doc) { const criteria = doc.criteria.filter(c => c.status !== 'retired'); return [criteria.filter(c => c.status === 'met').length, criteria.length]; }
function projectClass(name) { let h = 0; for (const ch of name || '') h = (h * 31 + ch.charCodeAt(0)) >>> 0; return `p${(h % 8) + 1}`; }
function pmark(name) { return el('span', { class: `pmark ${projectClass(name)}`, 'aria-hidden': 'true' }); }
function agentMark(doc) { const p = EffortView.provider(doc); return p === 'claude' ? 'C' : p === 'codex' ? 'G' : '?'; }
function live(doc) { return doc.ui.execution?.state === 'running'; }
function executionLabel(doc) { return `${EffortView.providerLabel(doc)} · ${doc.ui.execution?.label || 'Activity unknown'}`; }
function toast(message) { $('#toast').textContent = message; $('#toast').classList.add('visible'); clearTimeout(toast.timer); toast.timer = setTimeout(() => $('#toast').classList.remove('visible'), 2500); }
async function copy(text) {
  try { await navigator.clipboard.writeText(text); }
  catch (_) {
    const area = el('textarea', { class: 'copy-fallback', 'aria-label': 'Copy text' }, text);
    (document.querySelector('dialog[open]') || document.body).append(area); area.select(); const success = document.execCommand('copy'); area.remove();
    if (!success) { toast('Select and copy the text manually.'); return; }
  }
  toast('Copied to clipboard');
}
async function api(path) {
  // no-cache revalidates with the server's ETag, so an unchanged registry costs a 304, not the whole list.
  const response = await fetch(path, { cache: 'no-cache', credentials: 'same-origin' }); const data = await response.json();
  if (response.status === 401 && data.pairing) { showPairing(); throw new Error(data.error); }
  if (!response.ok) throw new Error(data.error || 'Could not read the registry.'); return data;
}
async function post(path, body) {
  const response = await fetch(path, { method: 'POST', cache: 'no-store', credentials: 'same-origin', headers: { 'Content-Type': 'application/json', 'X-Effort-Request': '1' }, body: JSON.stringify(body) });
  let data = {}; try { data = await response.json(); } catch (_) { /* Empty body. */ }
  if (!response.ok) { const error = new Error(data.error || `Request failed (${response.status})`); error.status = response.status; throw error; }
  return data;
}
function opId() { const bytes = new Uint8Array(12); crypto.getRandomValues(bytes); return 'ui-' + [...bytes].map(b => b.toString(16).padStart(2, '0')).join(''); }
function filtered(filter = state.filter) { return EffortView.select(state.efforts, { ...state, filter, sort: state.sort }, attention); }
function setFilter(filter, project = state.project) { state.filter = filter; state.project = project; render(); }
function resetFilters() {
  state.query = ''; $('#search').value = ''; state.provider = ''; state.activity = ''; state.project = null;
  state.subsystem = ''; state.workType = ''; state.includeSecondary = false;
  $('#provider-filter').value = ''; $('#activity-filter').value = ''; $('#project-filter').value = '';
}

/* Navigation and filters */
const STATUS_DEFS = [
  ['open', 'Open', d => d.status !== 'complete'], ['active', 'Active', d => d.status === 'active'], ['handoff', 'Handoff', d => d.status === 'handoff'],
  ['attention', 'Needs attention', attention], ['stale', 'Stale', d => Boolean(d.ui?.stale)], ['complete', 'Complete', d => d.status === 'complete'], ['all', 'All', () => true],
  ['archived', 'Archived', d => Boolean(d.archived)]
];
function renderNavigation() {
  document.body.classList.toggle('progress-open', isProgressView(state.view) || state.view === 'classification');
  replace($('#status-nav'), ...STATUS_DEFS.map(([key, title, predicate]) => el('button', {
    type: 'button', class: 'chip', 'aria-pressed': String(state.view === 'list' && state.filter === key), disabled: state.view !== 'list' ? 'disabled' : null,
    onclick: () => setFilter(key)
  }, el('span', { class: `dot ${key}`, 'aria-hidden': 'true' }), title, el('span', { class: 'count' }, state.efforts.filter(d => key === 'archived' ? d.archived : !d.archived && predicate(d)).length))).filter((chip, i) => STATUS_DEFS[i][0] !== 'archived' || state.efforts.some(d => d.archived)));
  $('#status-nav').classList.toggle('muted', state.view !== 'list');
  classificationFilters();
  for (const button of document.querySelectorAll('#view-switch button')) button.setAttribute('aria-pressed', String(button.dataset.view === state.view));
}

/* List view */
function groupDocs(docs) {
  if (state.group === 'none') return [{ key: '__all', title: null, docs }];
  const map = new Map();
  for (const d of docs) {
    const key = state.group === 'project' ? d.ui.project : state.group === 'group' ? EffortView.groupKey(d) : EffortView.originKey(d);
    if (!map.has(key)) map.set(key, { key, title: state.group === 'project' ? d.ui.project : state.group === 'group' ? EffortView.groupTitle(d) : EffortView.originTitle(d), project: state.group === 'group' ? EffortView.groupTitle(d) : d.ui.project, docs: [] });
    map.get(key).docs.push(d);
  }
  const groups = [...map.values()];
  if (state.group === 'project') groups.sort((a, b) => a.title.localeCompare(b.title));
  if (state.group === 'group') return EffortView.orderGroups(groups);
  return groups;
}
function groupSummary(docs) {
  const counts = { active: 0, handoff: 0, complete: 0 };
  for (const d of docs) counts[d.status] = (counts[d.status] || 0) + 1;
  const blocked = docs.filter(attention).length;
  return [counts.active && `${counts.active} active`, counts.handoff && `${counts.handoff} handoff`, counts.complete && `${counts.complete} complete`, blocked && `${blocked} need attention`].filter(Boolean).join(' · ');
}
function rowFor(d, hierarchy = false, child = false) {
  const [met, total] = criteriaCount(d);
  const pct = total ? Math.round((met / total) * 100) : 0;
  const bar = el('span'); bar.style.width = `${pct}%`;
  const blockers = d.blockers.length;
  const picked = state.picked.has(d.id);
  return el('button', {
    type: 'button', class: `row cols ${child ? 'child-row' : ''} ${state.selected === d.id ? 'selected' : ''} ${picked ? 'picked' : ''}`, 'data-id': d.id, 'aria-current': state.selected === d.id ? 'true' : null,
    'aria-pressed': state.selecting ? String(picked) : null,
    title: hierarchy ? d.next : null,
    'aria-label': `${d.title}, ${statusLabel(d)}${d.ui?.stale ? ', stale' : ''}`, onclick: () => state.selecting ? togglePick(d.id) : select(d.id, true)
  },
    state.selecting ? el('span', { class: `pick-box ${picked ? 'on' : ''}`, 'aria-hidden': 'true' }, picked ? icon('check') : null) : el('span', { class: `status-ring ${d.status}`, title: statusLabel(d) }),
    el('span', { class: 'row-main' },
      el('span', { class: 'row-title' }, el('strong', {}, d.title), pill(statusLabel(d), d.status), d.ui?.stale ? pill('Stale', 'stale') : null, attention(d) && !blockers ? pill('check running', 'running') : null, asksFlag(d)),
      el('span', { class: 'row-sub effort-details' }, el('span', { class: 'mono' }, d.id),
        el('span', { class: 'row-classification' }, classificationArea(d.classification?.project, d.classification?.subsystem), ' · ', classificationType(d.classification?.work_type)), el('span', { class: 'next' }, '→ ', d.next))),
    el('span', { class: 'progress', title: `${met} of ${total} criteria recorded as met` }, el('span', { class: 'bar' }, bar), el('span', { class: 'mono' }, `${met}/${total}`)),
    el('span', { class: `blockers ${blockers ? 'has' : ''}`, title: blockers ? `${blockers} blocker${blockers === 1 ? '' : 's'}` : 'No blockers' }, blockers ? String(blockers) : '—'),
    el('span', { class: 'agent', title: d.ui.execution?.basis || '' }, el('span', { class: 'agent-mark' }, agentMark(d)), EffortView.providerLabel(d), el('span', { class: `live ${live(d) ? 'on' : ''}`, title: live(d) ? 'Active turn' : 'No active turn signal' })),
    el('span', { class: 'age', title: dateLabel(EffortView.activity(d)) }, age(EffortView.activity(d))));
}
function renderParentTable(docs) {
  const { groups, standalone, byId } = EffortView.parentGroups(docs, state.efforts, state.hierarchy);
  const nodes = [el('div', { class: 'table-head cols', 'aria-hidden': 'true' }, el('span'), el('span', {}, 'Effort'), el('span', {}, 'Criteria'))];
  for (const { parent, row, children } of groups) {
    const key = `parent:${parent.id}`;
    const expanded = !state.collapsed.has(key);
    const all = state.hierarchy.children.get(parent.id).map(link => byId.get(link.source)).filter(Boolean);
    const complete = all.filter(d => d.status === 'complete').length;
    const contents = `children-${parent.id}`;
    nodes.push(el('button', { type: 'button', class: 'group-head parent-group-head', 'data-parent': parent.id,
      'aria-expanded': String(expanded), 'aria-controls': contents, onclick: () => {
        if (expanded) state.collapsed.add(key); else state.collapsed.delete(key);
        prefs.set('collapsed', [...state.collapsed]);
        renderList(); renderSelectionBar();
        document.querySelector(`[data-parent="${parent.id}"]`)?.focus({ preventScroll: true });
      } }, icon('chevron'), el('span', { class: 'pmark parent-mark', 'aria-hidden': 'true' }),
      el('span', { class: 'group-title' }, parent.title),
      el('span', { class: 'summary' }, `${all.length} ${all.length === 1 ? 'child' : 'children'} · ${complete} complete`)),
    el('div', { id: contents, hidden: !expanded }, expanded && row ? rowFor(row, true) : null,
      expanded ? children.map(doc => rowFor(doc, true, true)) : null));
  }
  if (standalone.length) {
    if (groups.length) nodes.push(el('div', { class: 'group-head parent-group-head' }, 'Without a parent'));
    nodes.push(...standalone.map(doc => rowFor(doc, true)));
  }
  return el('div', { class: 'table parent-table', role: 'list' }, ...nodes);
}
function renderTable(docs) {
  if (state.group === 'parent') return renderParentTable(docs);
  const nodes = [el('div', { class: 'table-head cols', 'aria-hidden': 'true' }, el('span'), el('span', {}, 'Effort · next action'), el('span', {}, 'Criteria'), el('span', {}, 'Blockers'), el('span', {}, 'Agent'), el('span', {}, 'Updated'))];
  for (const g of groupDocs(docs)) {
    const collapsed = g.title !== null && state.collapsed.has(`${state.group}:${g.key}`);
    if (g.title !== null) {
      nodes.push(el('button', {
        type: 'button', class: 'group-head', 'aria-expanded': String(!collapsed),
        onclick: () => { const k = `${state.group}:${g.key}`; state.collapsed.has(k) ? state.collapsed.delete(k) : state.collapsed.add(k); prefs.set('collapsed', [...state.collapsed]); renderList(); }
      }, icon('chevron'), pmark(g.project), el('span', { class: 'group-title' }, g.title), el('span', { class: 'count' }, g.docs.length), el('span', { class: 'summary' }, groupSummary(g.docs))));
    }
    if (!collapsed) nodes.push(...g.docs.map(doc => rowFor(doc)));
  }
  return el('div', { class: 'table', role: 'list' }, ...nodes);
}

/* Board view */
function renderBoard() {
  const docs = filtered('all');
  const week = Date.now() - 7 * 86400000;
  const completeAll = docs.filter(d => d.status === 'complete');
  const columns = [
    ['attention', 'Needs attention', 'blockers or running checks', docs.filter(attention)],
    ['active', 'Active', 'moving forward', docs.filter(d => d.status === 'active' && !attention(d) && !d.ui?.stale)],
    ['handoff', 'Ready to pick up', 'handoffs', docs.filter(d => d.status === 'handoff' && !attention(d) && !d.ui?.stale)],
    ['stale', 'Stale', `no write for ${state.efforts[0]?.ui?.stale_hours ?? 3}h+`, docs.filter(d => d.ui?.stale && !attention(d))],
    ['complete', 'Completed · 7 days', `${completeAll.length} all time`, completeAll.filter(d => new Date(EffortView.activity(d)) >= week)]
  ];
  return el('div', { class: 'board' }, ...columns.map(([key, title, hint, items]) => el('section', { class: 'column', 'aria-label': title, 'data-status': key,
    ondragover: event => { if (state.session.can_edit && !['attention', 'stale'].includes(key) && event.dataTransfer.types.includes('text/effort-id')) { event.preventDefault(); event.currentTarget.classList.add('drop'); } },
    ondragleave: event => event.currentTarget.classList.remove('drop'),
    ondrop: event => { event.preventDefault(); event.currentTarget.classList.remove('drop'); moveTo(event.dataTransfer.getData('text/effort-id'), key); } },
    el('div', { class: 'column-head' }, el('span', { class: `dot ${key}`, 'aria-hidden': 'true' }), el('h2', {}, title), el('span', { class: 'count' }, items.length), el('span', { class: 'hint' }, hint)),
    ...items.map(cardFor),
    items.length ? null : el('p', { class: 'more' }, 'Nothing here.'))));
}
function cardFor(d) {
  const [met, total] = criteriaCount(d);
  const bar = el('span'); bar.style.width = `${total ? Math.round((met / total) * 100) : 0}%`;
  return el('button', { type: 'button', class: `card ${state.selected === d.id ? 'selected' : ''}`, 'data-id': d.id, onclick: () => select(d.id, true),
    draggable: state.session.can_edit ? 'true' : null,
    ondragstart: event => { event.dataTransfer.setData('text/effort-id', d.id); event.dataTransfer.effectAllowed = 'move'; event.currentTarget.classList.add('dragging'); },
    ondragend: event => event.currentTarget.classList.remove('dragging') },
    el('span', { class: 'card-top' }, pmark(d.ui.project), d.ui.project, el('span', { class: 'mono' }, '· ' + d.id), el('span', { class: 'age' }, age(EffortView.activity(d)))),
    el('h3', {}, d.title),
    el('p', { class: 'row-classification' }, classificationSubsystem(d.classification?.project, d.classification?.subsystem), ' · ', classificationType(d.classification?.work_type)),
    el('p', {}, '→ ', d.next),
    el('span', { class: 'card-bottom' }, el('span', { class: 'bar' }, bar), el('span', { class: 'mono' }, `${met}/${total}`), d.blockers.length ? pill(`${d.blockers.length} blocked`, 'attention') : null, asksFlag(d), el('span', { class: 'agent-mark', title: executionLabel(d) }, agentMark(d))));
}

function renderList(force = false) {
  if (isProgressView(state.view)) { renderProgressView(force); return; }
  if (state.view === 'classification') { renderClassificationReview(); return; }
  $('.filterbar').classList.toggle('parent-mode', state.view === 'list' && state.group === 'parent');
  if (state.view === 'asks' || state.view === 'groups') { renderRecordView(force); return; }
  if (state.view === 'messages') { renderMailView(force); return; }
  if (state.view === 'rooms') { renderRoomsView(force); return; }
  delete $('#effort-list').dataset.key;
  const docs = state.view === 'board' ? filtered('all') : filtered();
  $('#result-count').textContent = state.view === 'board' ? `${docs.length} efforts` : `${docs.length} ${docs.length === 1 ? 'effort' : 'efforts'}${state.group === 'origin' ? ` · ${new Set(docs.map(EffortView.originKey)).size} original` : ''}`;
  if (!state.missingLinked && !docs.some(d => d.id === state.selected)) {
    state.selected = docs[0]?.id || null;
    state.detailTarget = null;
    state.detailKey = null;
  }
  const pane = $('#effort-list'); const scroll = pane.parentElement.scrollTop;
  if (!docs.length) {
    replace(pane, el('div', { class: 'empty' }, el('h3', {}, 'Nothing matches.'), el('p', {}, state.query ? 'Try a different search or clear your filters.' : 'There are no efforts in this view.'), el('button', { type: 'button', class: 'button', onclick: () => { resetFilters(); setFilter('open', null); } }, 'Show open efforts')));
  } else if (state.view === 'sessions' && pane.contains(document.activeElement) && document.activeElement !== pane) { /* Typing in the link form: keep it. */ }
  else replace(pane, state.view === 'board' ? renderBoard() : state.view === 'sessions' ? renderSessionsView() : renderTable(docs));
  pane.parentElement.scrollTop = scroll;
}
function visibleIds() { return [...new Set([...document.querySelectorAll('#effort-list [data-id]')].map(n => n.dataset.id))]; }
function select(id, scroll = false) {
  state.selected = id; state.detailTarget = null; state.missingLinked = null; state.detailKey = null; history.replaceState(null, '', `#${id}`);
  for (const n of document.querySelectorAll('#effort-list [data-id]')) { const on = n.dataset.id === id; n.classList.toggle('selected', on); on ? n.setAttribute('aria-current', 'true') : n.removeAttribute('aria-current'); }
  renderDetail();
  if (scroll && window.innerWidth <= 900) $('#detail').scrollIntoView({ behavior: 'smooth', block: 'start' });
}
function render() { renderNavigation(); renderList(); renderDetail(); if (typeof renderSelectionBar === 'function') renderSelectionBar(); }

/* Detail */
function sectionHead(title, count, extra) { return el('div', { class: 'section-head' }, el('h3', {}, title), count === undefined ? null : el('span', { class: 'count' }, count), extra || null); }
function fold(title, count, build, open = false) {
  const body = el('div', { class: 'fold-body' });
  const node = el('details', { class: 'fold', open: open ? 'open' : null }, el('summary', {}, icon('chevron'), title, count === undefined ? null : el('span', { class: 'count' }, count)), body);
  let built = false;
  const ensure = () => { if (!built && node.open) { built = true; build(body); } };
  node.addEventListener('toggle', ensure); if (open) ensure();
  return node;
}
function listNode(items, ordered = false) { return el(ordered ? 'ol' : 'ul', { class: 'list' }, ...items.map(item => el('li', {}, item))); }

function renderDetail() {
  if (isProgressView(state.view) || state.view === 'classification') return;
  if (state.view === 'messages') { renderConversation(); return; }
  if (state.view === 'rooms') { renderRoom(); return; }
  const doc = state.efforts.find(d => d.id === state.selected);
  if (state.missingLinked) {
    state.detailKey = null;
    replace($('#detail'), el('div', { class: 'empty' }, el('h2', {}, 'Effort unavailable'),
      el('p', {}, `This registry has no record for ${state.missingLinked}.`)));
    return;
  }
  if (!doc) { state.detailKey = null; replace($('#detail'), el('div', { class: 'empty' }, el('h2', {}, 'Select an effort'), el('p', {}, 'Its next action, criteria, blockers and history appear here.'))); return; }
  const parentLinks = state.hierarchy.parents.get(doc.id) || [];
  const childLinks = state.hierarchy.children.get(doc.id) || [];
  const byId = new Map(state.efforts.map(d => [d.id, d]));
  const parents = parentLinks.map(link => byId.get(link.target)).filter(Boolean);
  const children = childLinks.map(link => byId.get(link.source)).filter(Boolean);
  const hasHierarchy = Boolean(parents.length || children.length);
  const relatedState = JSON.stringify([...parents, ...children].map(d => [d.id, d.title, d.status, Boolean(d.archived)]));
  const key = `${relatedState}/${state.linksLoaded}/${doc.id}/${doc.revision}/${doc.classification?.revision}/${JSON.stringify(doc.ui.execution)}/${state.mesh.threads?.[doc.id] || 0}/${state.recordsVer}/${state.session.can_edit}`;
  if (key === state.detailKey) return;
  // Do not rebuild the pane under someone who is typing an answer or a link note.
  if (doc.status !== 'complete' && state.detailKey && ['INPUT', 'TEXTAREA', 'SELECT'].includes(document.activeElement?.tagName) && $('#detail').contains(document.activeElement) && document.activeElement.closest('.ask-form, .link-form, .groups-line')) return;
  const focusedAsk = document.activeElement?.id === `ask-${state.detailTarget?.ref}`;
  state.detailKey = key;
  const scroll = $('#detail').scrollTop;
  const [met, total] = criteriaCount(doc);
  const decisions = doc.decisions.filter(d => !d.startsWith('Preserved handoff/source inventory:') && !d.startsWith('Inventory goal identity:'));
  const cp = doc.checkpoint;

  const continueButton = el('button', { type: 'button', class: hasHierarchy ? 'text-button continue-relative' : 'button primary',
    onclick: () => showPrompt(doc, 'continue') }, icon('play'), 'Continue in agent…');
  const activity = [
    el('span', { title: doc.ui.execution?.basis || '' }, executionLabel(doc)),
    el('span', { class: 'faint' }, ` · updated ${dateLabel(EffortView.activity(doc))}`)
  ];
  const head = el('div', { class: hasHierarchy ? 'detail-head hierarchy-head' : 'detail-head' },
    el('div', { class: 'detail-idline' }, pmark(doc.ui.project), doc.ui.project, el('button', { type: 'button', class: 'id-button', title: 'Copy effort ID', onclick: () => copy(doc.id) }, `· ${doc.id} · r${doc.revision}`),
      state.session.can_edit ? el('span', { class: 'tools' },
        doc.archived ? null : el('button', { type: 'button', class: 'icon-button', 'aria-label': 'Edit effort', title: 'Edit', onclick: () => showEdit(doc) }, icon('pencil')),
        el('button', { type: 'button', class: 'icon-button danger', 'aria-label': doc.archived ? 'Restore or delete effort' : 'Archive or delete effort', title: doc.archived ? 'Restore or delete' : 'Archive or delete', onclick: () => showRemove(doc) }, icon('trash'))) : null),
    el('h2', {}, EffortView.originTitle(doc)),
    doc.origin ? el('p', { class: 'slice' }, 'Current slice · ', doc.title) : null,
    el('div', { class: 'detail-meta' }, pill(statusLabel(doc), doc.status), children.length ? el('span', {}, 'Umbrella effort') : null, doc.ui?.stale ? pill(`Stale · ${doc.ui.stale_hours}h+`, 'stale') : null, doc.blockers.length ? pill(`${doc.blockers.length} blocker${doc.blockers.length === 1 ? '' : 's'}`, 'attention') : null,
      hasHierarchy ? continueButton : activity),
    hasHierarchy ? null : el('div', { class: 'detail-actions' }, continueButton));

  const body = el('div', { class: 'detail-body' });
  body.append(classificationDetails(doc));
  if (doc.archived) body.append(el('p', { class: 'archived-banner' }, `Archived ${dateLabel(doc.archived.at)} · ${doc.archived.reason}. Hidden from agents' workspace lookup and \`effort status\`.`));
  if (parents.length) body.append(el('div', { class: 'groups-line parent-line' },
    el('span', { class: 'eyebrow' }, parents.length === 1 ? 'Parent effort' : 'Parent efforts'),
    ...parents.map(parent => el('button', { type: 'button', class: 'group-chip chip-link', onclick: () => openRelative(parent) }, parent.title))));
  const manage = state.session.can_edit && state.linksLoaded && !doc.archived
    ? el('button', { type: 'button', class: 'text-button', onclick: () => showChildren(doc) }, 'Manage children') : null;
  if (children.length) body.append(el('section', { class: 'child-efforts' },
    sectionHead('Child efforts', `${children.filter(d => d.status === 'complete').length} / ${children.length} complete`, manage),
    ...children.map(child => el('button', { type: 'button', class: 'child-link', onclick: () => openRelative(child) },
      el('span', {}, child.title), pill(statusLabel(child), child.status)))));
  const context = [];
  if (doc.last_edit) context.push(el('p', { class: 'note' }, `Last edited in the dashboard ${dateLabel(doc.last_edit.at)}: ${doc.last_edit.reason}`));
  if (doc.outcome) context.push(el('p', { class: 'outcome' }, doc.outcome));
  if (!hasHierarchy) body.append(...context);
  body.append(el('section', { class: 'callout' }, el('div', { class: 'label' }, 'Next action'), el('p', {}, doc.next)));
  if (doc.blockers.length) body.append(el('section', { class: 'callout attn' }, el('div', { class: 'label' }, 'Blockers'), listNode(doc.blockers)));
  if (!hasHierarchy) body.append(groupsLine(doc));
  const asksSection = effortAsksSection(doc); if (asksSection) body.append(asksSection);
  if (doc.origin) body.append(el('section', { class: 'origin' }, el('div', { class: 'eyebrow' }, doc.origin.confidence === 'traced' ? 'Original objective' : 'Original objective · partial trace'), el('p', {}, doc.origin.objective)));

  const crit = el('section', { id: 'effort-criteria', tabindex: '-1' }, sectionHead('Acceptance criteria', `${met} / ${total} met`,
    el('a', { class: 'text-button', href: `#${doc.id}/acceptance`, onclick: event => {
      if (location.hash === `#${doc.id}/acceptance` && !event.metaKey && !event.ctrlKey && !event.shiftKey && !event.altKey) {
        event.preventDefault();
        revealProgressTarget({ section: 'acceptance' });
      }
    } }, 'View history')));
  for (const c of doc.criteria) {
    const evidence = c.evidence.map(id => doc.evidence.find(e => e.id === id)).filter(Boolean);
    crit.append(el('div', { class: `criterion ${c.status}`, id: `criterion-${c.id}`, tabindex: '-1' },
      el('span', { class: 'mono' }, c.id), el('span', { class: `check ${c.status === 'met' ? 'met' : ''}`, 'aria-label': c.status }, c.status === 'met' ? icon('check') : null), el('span', {}, c.text),
      c.assessment ? el('span', { class: 'assessment' }, c.assessment) : null,
      evidence.length ? el('span', { class: 'evidence' }, ...evidence.map(e => el('button', { type: 'button', class: 'ev', title: e.summary || e.command?.join(' ') || '', onclick: () => openEvidence(doc, e) }, e.id, pill(e.status, e.status)))) : null));
  }
  if (!doc.criteria.length) crit.append(el('p', { class: 'note' }, 'No acceptance criteria recorded.'));
  body.append(crit, acceptanceSection(doc));
  if (hasHierarchy) body.append(el('p', { class: 'note' }, activity), ...context, groupsLine(doc));

  body.append(linksSection(doc, children.length ? null : manage));
  if (state.detailTarget?.section === 'checkpoint') body.append(checkpointSection(doc, state.detailTarget.ref));
  if (cp) body.append(el('section', {}, sectionHead('Last checkpoint'), el('p', { class: 'checkpoint-meta' }, `${cp.kind === 'handoff' ? 'Handoff' : 'Checkpoint'} · ${dateLabel(cp.at)}${cp.snapshot?.head ? ` · ${cp.snapshot.branch} ${cp.snapshot.head.slice(0, 10)}${cp.snapshot.dirty ? ' dirty' : ''}` : ''}`), el('p', { class: 'prose' }, cp.summary)));
  if (doc.work.length) body.append(el('section', {}, sectionHead('Remaining work', doc.work.length), listNode(doc.work, true)));
  if (decisions.length) {
    const recent = decisions.slice(-4).reverse();
    body.append(el('section', {}, sectionHead('Recent decisions', decisions.length), listNode(recent)));
    if (decisions.length > 4) body.append(fold('All decisions', decisions.length, b => b.append(listNode(decisions))));
  }
  if (doc.processes.length) body.append(fold('Recorded processes', doc.processes.length, b => b.append(listNode(doc.processes)), true));
  body.append(el('p', { class: 'note' }, `${doc.ui.execution?.basis || 'No session evidence'}. ${doc.ui.execution?.signal_at ? 'Session signal: ' + dateLabel(doc.ui.execution.signal_at * 1000) + '.' : 'Live activity is not established.'}${doc.assignment ? ` Historical assignment: ${doc.assignment.provider} · ${doc.assignment.as_of}.` : ''}`));

  if (doc.origin) body.append(fold('Origin & continuation chain', doc.origin.chain.length, b => renderOrigin(doc, b)));
  const pulls = fold('Pull requests', undefined, b => {
    const live = el('div', { 'data-fleet-effort': doc.id });
    b.append(live);
    refreshFleetPRs(live);
    renderPRs(doc, b);
  });
  pulls.id = 'effort-prs';
  body.append(pulls);
  body.append(fold('History', undefined, b => renderHistory(doc, b)));
  body.append(fold('Sources', undefined, b => renderSources(doc, b)));
  if (doc.constraints.length || doc.exclusions.length) body.append(fold('Constraints & exclusions', doc.constraints.length + doc.exclusions.length, b => {
    if (doc.constraints.length) b.append(el('div', { class: 'eyebrow' }, 'Keep'), listNode(doc.constraints));
    if (doc.exclusions.length) b.append(el('div', { class: 'eyebrow' }, 'Outside this effort'), listNode(doc.exclusions));
  }));
  body.append(fold(doc.origin ? 'Registry intake request' : 'Original request', undefined, b => b.append(el('p', { class: 'prose' }, doc.request))));
  const sessions = sessionHistory(doc);
  body.append(fold('Sessions', sessions.length, b => renderSessions(doc, sessions, b), doc.status === 'handoff' || Boolean(doc.ui?.stale)));
  const threadCount = state.mesh.threads?.[doc.id] || 0;
  if (doc.status !== 'complete') body.append(fold('Messages', threadCount, b => renderMessages(doc, b), Boolean(threadCount) || state.messageTo?.effort === doc.id));
  body.append(fold('Workspaces', doc.workspaces.length, b => b.append(...doc.workspaces.map(path => el('button', { type: 'button', class: 'path', title: 'Copy workspace path', onclick: () => copy(path) }, el('span', {}, path), icon('copy'))))));

  replace($('#detail'), head, body);
  $('#detail').scrollTop = scroll;
  if (focusedAsk) revealProgressTarget(state.detailTarget);
}

const prLabels = { mapped: 'Registry match', 'source-only': 'Original source · not registered', automated: 'Automated · no human effort', ambiguous: 'Ambiguous mapping' };
function prCard(pr, closeDialog = false) {
  const card = el('section', { class: 'pr-card' }, el('div', { class: 'pr-card-top' }, el('a', { href: pr.url, target: '_blank', rel: 'noopener noreferrer' }, `${pr.repository} #${pr.number} ↗`), el('span', {}, `${pr.role} · ${prLabels[pr.confidence]}`)), el('h3', {}, pr.title));
  if (pr.external_effort) card.append(el('p', { class: 'slice' }, pr.external_effort.title), el('p', { class: 'mono note' }, pr.external_effort.reference));
  for (const id of pr.efforts) {
    const doc = state.efforts.find(d => d.id === id);
    card.append(el('button', { type: 'button', class: 'path', onclick: () => {
      if (closeDialog) $('#pr-dialog').close();
      resetFilters(); state.filter = 'all'; state.view = 'list'; render(); select(id, true);
    } }, `${id} · ${doc ? EffortView.originTitle(doc) : 'Effort unavailable'}`));
  }
  card.append(el('p', { class: 'note' }, pr.reason));
  return card;
}
async function renderPRs(doc, content) {
  const note = el('p', { class: 'note' }, 'Reading PR audit…'); content.append(note);
  try {
    const index = await api('/api/pull-requests'); if (!content.isConnected) return;
    note.textContent = index.observed_at ? `Snapshot ${dateLabel(index.observed_at)}. Qualification and train PRs can span multiple efforts; an open PR is not a completion verdict.` : 'No PR audit has been captured yet.';
    const matches = index.pull_requests.filter(p => p.efforts.includes(doc.id));
    content.append(...matches.map(p => prCard(p)));
    if (!matches.length) content.append(el('p', { class: 'note' }, 'No PR is mapped to this slice in the current audit.'));
  } catch (error) { note.textContent = error.message; }
}
async function refreshFleetPRs(content) {
  if (!content || content.dataset.loading) return;
  content.dataset.loading = 'true';
  try {
    const data = await api(`/api/efforts/${content.dataset.fleetEffort}/ci-fleet`);
    if (!content.isConnected) return;
    const signature = JSON.stringify(data);
    if (content.dataset.signature === signature) return;
    content.dataset.signature = signature;
    const live = data.pull_requests;
    const focus = content.contains(document.activeElement) ? document.activeElement.href : null;
    replace(content);
    if (!live.length) return;
    const words = {failed: 'Checks failed', unsatisfiable: 'No eligible runner', offline: 'Runners offline',
      conflict: 'Merge conflict', review: 'Needs review', missing: 'Missing checks', unknown: 'Unknown',
      running: 'CI in progress', no_checks: 'No checks seen', ready: 'Ready to merge', draft_green: 'Draft with passing checks'};
    content.append(el('section', {}, sectionHead('CI Fleet'),
      ...live.map(pr => el('div', { class: 'pr-card pr-card-top' },
        el('a', { href: pr.url, target: '_blank', rel: 'noopener noreferrer' }, `${pr.repository} #${pr.number} ↗`),
        el('span', {}, words[pr.state] || 'Unknown'))),
      el('p', { class: 'note' }, `Reported ${dateLabel(data.received_at)}`)));
    if (focus) [...content.querySelectorAll('a')].find(a => a.href === focus)?.focus({ preventScroll: true });
  } catch (_) {
    delete content.dataset.signature;
    if (content.childElementCount) replace(content, el('p', { class: 'note' }, 'CI Fleet state unavailable.'));
  } finally {
    delete content.dataset.loading;
  }
}
async function showPRAudit() {
  $('#pr-dialog').showModal(); $('#pr-observed').textContent = 'Reading reviewed snapshot…'; replace($('#pr-list'));
  try {
    const index = await api('/api/pull-requests');
    $('#pr-observed').textContent = index.observed_at ? `${index.pull_requests.length} PRs · observed ${dateLabel(index.observed_at)}. ${index.coverage.map(c => `${c.forge}: ${c.fetched}/${c.expected} ${c.complete ? 'complete' : 'INCOMPLETE'}`).join(' · ')}. Timestamped audit, not live forge state.` : 'No PR audit has been captured yet.';
    const renderAudit = () => {
      const filter = $('#pr-filter').value;
      const prs = index.pull_requests.filter(p => !filter || p.confidence === filter);
      replace($('#pr-list'), ...(prs.length ? prs.map(p => prCard(p, true)) : [el('p', { class: 'note' }, 'No PRs in this category.')]));
    };
    $('#pr-filter').onchange = renderAudit; renderAudit();
  } catch (error) { $('#pr-observed').textContent = error.message; }
}
function renderOrigin(doc, content) {
  const origin = doc.origin;
  content.append(el('p', { class: 'note' }, origin.confidence === 'traced' ? 'Original user wording recovered. Historical context does not establish current acceptance.' : 'Partial trace: objective reconstructed from the earliest sources recovered; gaps remain unresolved.'),
    el('div', { class: 'eyebrow' }, 'Original wording / recovery limit'), el('p', { class: 'prose' }, origin.request));
  if (origin.gaps?.length) content.append(el('div', { class: 'eyebrow' }, 'Gaps in the trace'), listNode(origin.gaps));
  content.append(el('ol', { class: 'chain' }, ...origin.chain.map(item => el('li', {}, el('strong', {}, item.label), el('span', { class: 'kind' }, item.kind), el('button', { type: 'button', class: 'path', title: 'Copy source reference', onclick: () => copy(item.reference) }, item.reference)))));
  const siblings = state.efforts.filter(d => d.id !== doc.id && d.origin?.key === origin.key);
  if (siblings.length) content.append(el('div', { class: 'eyebrow' }, `Other slices (${siblings.length})`), ...siblings.map(d => el('button', { type: 'button', class: 'path', onclick: () => { resetFilters(); state.filter = 'all'; render(); select(d.id, true); } }, `${d.title} · ${executionLabel(d)}`)));
  content.append(el('p', { class: 'note' }, 'Finishing this slice does not establish completion of the original effort or other slices.'));
}
async function renderHistory(doc, content) {
  const placeholder = el('p', { class: 'note' }, 'Reading revision history…'); content.append(placeholder);
  try {
    const data = await api(`/api/efforts/${doc.id}/history`); if (!content.isConnected) return; placeholder.remove();
    content.append(...data.events.map(event => el('div', { class: 'event' }, el('span', { class: 'mono' }, `r${event.revision} · ${dateLabel(event.at)}`), el('span', {}, el('b', {}, event.kind.replaceAll('-', ' ')), ` · ${event.agent} · `, event.summary))));
    if (data.events.length === 100) content.append(el('p', { class: 'note' }, 'Showing the latest 100 revisions. Full history remains in the registry.'));
  } catch (error) { placeholder.textContent = error.message; }
}
async function renderSources(doc, content) {
  const placeholder = el('p', { class: 'note' }, 'Reading source index…'); content.append(placeholder);
  try {
    const data = await api(`/api/efforts/${doc.id}/sources`); if (!content.isConnected) return; placeholder.remove();
    if (!data.sources.length) { content.append(el('p', { class: 'note' }, 'No imported source index is attached. The request, decisions, checkpoints and evidence above remain the record.')); return; }
    content.append(...data.sources.map(source => el('button', { type: 'button', class: 'source', onclick: () => openSource(doc, source) }, el('span', {}, el('strong', {}, source.title.replace(/^#\s*/, ''), source.canonical ? el('span', { class: 'tag' }, 'START HERE') : null), el('span', { class: 'mono' }, source.path.split('/').slice(-2).join('/'))))));
  } catch (error) { placeholder.textContent = error.message; }
}
async function openSource(doc, source) {
  $('#source-title').textContent = source.title.replace(/^#\s*/, ''); $('#source-path').textContent = source.path; $('#source-content').textContent = 'Reading preserved document…'; $('#source-dialog').showModal();
  try { const data = await api(`/api/efforts/${doc.id}/source?key=${encodeURIComponent(source.key)}`); $('#source-content').textContent = data.text; $('#source-limit').textContent = data.truncated ? 'Preview limited to 256 KiB. Original path is above.' : 'Preserved snapshot. Current owner state controls execution.'; }
  catch (error) { $('#source-content').textContent = error.message; }
}
async function openEvidence(doc, entry) {
  $('#source-title').textContent = `Evidence · ${entry.id}`; $('#source-path').textContent = entry.log || entry.reference || ''; $('#source-content').textContent = 'Reading evidence…'; $('#source-dialog').showModal();
  try { const data = await api(`/api/efforts/${doc.id}/evidence?id=${encodeURIComponent(entry.id)}`); $('#source-content').textContent = data.text; $('#source-limit').textContent = data.truncated ? 'Preview limited to 256 KiB.' : 'Recorded evidence; source freshness is assessed when resuming.'; }
  catch (error) { $('#source-content').textContent = error.message; }
}

function sessionHistory(doc) {
  if (doc.session_log?.length) return [...doc.session_log].reverse();
  return (doc.sessions || []).map(s => ({ provider: s.provider, id: s.id, label: null, first_at: null, last_at: null, writes: null, legacy: true })).reverse();
}
function renderSessions(doc, sessions, content) {
  if (!sessions.length) { content.append(el('p', { class: 'note' }, 'No agent session has written to this effort since session history began.')); return; }
  content.append(el('p', { class: 'note' }, 'Every agent session that has written to this effort, newest first. Codex threads open directly; Claude Code has no documented session link, so copy the resume command.'));
  for (const s of sessions) {
    const link = EffortLaunch.sessionLink(s);
    content.append(el('div', { class: 'session-row' },
      el('span', { class: 'agent-mark' }, s.provider === 'claude' ? 'C' : s.provider === 'codex' ? 'G' : '?'),
      el('span', { class: 'session-main' },
        el('span', {}, el('b', {}, s.provider === 'claude' ? 'Claude' : s.provider === 'codex' ? 'Codex' : s.provider),
          s.took_over_at ? el('span', { class: 'tag' }, 'TOOK OVER') : null, s.label ? ` · ${s.label}` : ''),
        el('span', { class: 'mono' }, s.id || 'no harness session ID captured'),
        s.last_at ? el('span', { class: 'note' }, `${s.writes} write${s.writes === 1 ? '' : 's'} · ${dateLabel(s.first_at)} → ${dateLabel(s.last_at)}`) : el('span', { class: 'note' }, 'Recorded before session history')),
      link?.url ? el('a', { class: 'button', href: link.url }, 'Open ↗')
        : link?.command ? el('button', { type: 'button', class: 'button', title: link.command, onclick: () => copy(link.command) }, 'Copy resume') : null,
      s.id && state.session.can_edit && doc.status !== 'complete' ? el('button', { type: 'button', class: 'button', onclick: () => messageSession(doc, `${s.provider}:${s.id}`) }, 'Message') : null));
    const key = s.id ? `${s.provider}:${s.id}` : null;
    const links = key ? state.mesh.links.filter(l => l.source === key || l.target === key) : [];
    if (links.length) content.append(el('p', { class: 'note session-links' }, ...links.map(l => linkPhrase(l, key))));
  }
}

/* Session records, links and messages */
function sessionByKey(key) { return state.mesh.sessions.find(s => s.key === key || s.aliases?.includes(key.split(':').slice(1).join(':'))); }
function sessionName(key) {
  const s = sessionByKey(key);
  const short = key.split(':')[0] + ':' + key.split(':').slice(1).join(':').slice(0, 8);
  return s?.label ? `${s.label} (${short})` : short;
}
function linkPhrase(link, me) {
  const words = { spawned: ['spawned', 'was spawned by'], 'handed-off-to': ['handed off to', 'took a handoff from'], reviews: ['reviews', 'is reviewed by'], 'blocked-on': ['is blocked on', 'blocks'], related: ['is related to', 'is related to'] }[link.kind] || [link.kind, link.kind];
  const outgoing = link.source === me;
  return el('span', { class: 'link-phrase' }, `${outgoing ? words[0] : words[1]} ${sessionName(outgoing ? link.target : link.source)}`, link.note ? ` · ${link.note}` : '', ' ');
}
function messageSession(doc, key) {
  state.messageTo = { effort: doc.id, key };
  state.detailKey = null; renderDetail();
  document.querySelector('.messages-compose textarea')?.focus();
}
function senderLabel(m) {
  if (m.sender_kind === 'user') return el('span', { class: 'sender you' }, `You${m.sender_label ? ' · ' + m.sender_label : ''}`);
  return el('span', { class: 'sender' }, sessionName(m.sender), m.verified ? null : el('span', { class: 'tag warn-tag', title: 'Sender identity was not confirmed by its harness' }, 'UNVERIFIED'));
}
function ackLine(m) {
  // Only a marking `effort inbox` writes a read mark, so a missing one means not acknowledged, never not seen.
  const acknowledged = m.acknowledged ?? (m.to_kind === 'session' ? m.read_by?.includes(m.to_value) : null);
  if (acknowledged === false) {
    const seen = sessionByKey(m.to_value)?.last_at;
    return el('div', { class: 'note ack-line' }, m.gone ? `Not acknowledged · recipient not seen since ${seen ? dateLabel(seen) : 'before the stale window'}` : 'Not acknowledged');
  }
  return m.read_by?.length ? el('div', { class: 'note' }, `Read by ${m.read_by.map(sessionName).join(', ')}`) : null;
}
function messageNode(m) {
  const to = m.to_kind === 'effort' ? 'everyone on this effort' : m.to_kind === 'all' ? 'all sessions' : m.to_kind === 'user' ? 'you' : sessionName(m.to_value);
  return el('article', { class: `message ${m.sender_kind === 'user' ? 'from-you' : ''}` },
    el('div', { class: 'message-head' }, senderLabel(m), el('span', { class: 'note' }, ` → ${to}`), el('span', { class: 'mono note' }, `#${m.id} · ${dateLabel(m.at)}`)),
    m.subject ? el('div', { class: 'message-subject' }, m.subject) : null,
    m.withheld ? el('p', { class: 'note withheld' }, WITHHELD) : el('p', { class: 'prose' }, m.body),
    ackLine(m));
}
async function renderMessages(doc, content) {
  const placeholder = el('p', { class: 'note' }, 'Reading messages…'); content.append(placeholder);
  let data;
  try { data = await api(`/api/efforts/${doc.id}/messages`); } catch (error) { placeholder.textContent = error.message; return; }
  if (!content.isConnected) return;
  placeholder.remove();
  content.append(el('p', { class: 'note' }, 'Agents read these with `effort inbox` (and see unread ones on resume and checkpoint). Messages are information for them, not approval.'));
  const list = el('div', { class: 'messages' }, ...(data.messages.length ? data.messages.map(messageNode) : [el('p', { class: 'note' }, 'No messages about this effort yet.')]));
  content.append(list);
  if (!state.session.can_edit) return;
  const members = [...new Set([...(doc.session_log || []).filter(s => s.id).map(s => `${s.provider}:${s.id}`),
    ...state.mesh.sessions.filter(s => s.efforts?.[doc.id] || s.watching?.includes(doc.id)).map(s => s.key)])];
  const to = el('select', { 'aria-label': 'Send to' }, el('option', { value: '' }, 'Everyone on this effort'), ...members.map(k => el('option', { value: k }, sessionName(k))));
  if (state.messageTo?.effort === doc.id && state.messageTo.key) {
    if (!members.includes(state.messageTo.key)) to.append(el('option', { value: state.messageTo.key }, sessionName(state.messageTo.key)));
    to.value = state.messageTo.key;
  }
  const subject = el('input', { type: 'text', placeholder: 'Subject (optional)', maxlength: '200' });
  const body = el('textarea', { rows: '3', placeholder: 'Message — the agent sees it on its next inbox check, resume or checkpoint' });
  const error = el('p', { class: 'form-error', role: 'alert' });
  const send = el('button', { type: 'submit', class: 'button primary' }, 'Send');
  const form = el('form', { class: 'messages-compose' }, el('label', { class: 'field' }, 'To', to), el('label', { class: 'field' }, 'Subject', subject), el('label', { class: 'field' }, 'Message', body), error,
    el('div', { class: 'choices row' }, el('span'), send));
  form.addEventListener('submit', async event => {
    event.preventDefault(); error.textContent = '';
    if (!body.value.trim()) { error.textContent = 'Write a message first.'; return; }
    send.disabled = true;
    try {
      const result = await post(`/api/efforts/${doc.id}/messages`, { body: body.value, subject: subject.value || undefined, to_session: to.value || undefined });
      replace(list, ...result.messages.map(messageNode));
      body.value = ''; subject.value = ''; state.messageTo = null;
      state.mesh.threads = { ...state.mesh.threads, [doc.id]: result.messages.length };
      toast('Message sent');
    } catch (e) { error.textContent = e.message; }
    finally { send.disabled = false; }
  });
  content.append(form);
}
function renderSessionsView() {
  const { sessions, links, link_kinds: kinds } = state.mesh;
  const wrap = el('div', { class: 'sessions-view' });
  wrap.append(el('p', { class: 'note' }, 'Every agent session the registry has seen, across Claude Desktop, Claude Code and Codex. Sessions register themselves when they resume or write to an effort.'));
  if (state.session.can_edit && sessions.length > 1) {
    const pick = () => el('select', {}, ...sessions.map(s => el('option', { value: s.key }, sessionName(s.key))));
    const draft = state.linkDraft || {};
    const source = pick(); const target = pick();
    const kind = el('select', {}, ...kinds.map(k => el('option', { value: k }, k)));
    const note = el('input', { type: 'text', placeholder: 'Note (optional)', maxlength: '500' });
    source.value = sessions.some(s => s.key === draft.source) ? draft.source : sessions[0].key;
    target.value = sessions.some(s => s.key === draft.target) ? draft.target : sessions[1].key;
    if (draft.kind) kind.value = draft.kind;
    note.value = draft.note || '';
    const keep = () => { state.linkDraft = { source: source.value, target: target.value, kind: kind.value, note: note.value }; };
    for (const control of [source, target, kind, note]) control.addEventListener('input', keep);
    const form = el('form', { class: 'link-form' }, el('label', { class: 'field' }, 'From', source), el('label', { class: 'field' }, 'Link', kind), el('label', { class: 'field' }, 'To', target), el('label', { class: 'field' }, 'Note', note),
      el('button', { type: 'submit', class: 'button primary' }, 'Add link'));
    form.addEventListener('submit', async event => {
      event.preventDefault();
      try { state.mesh = { ...state.mesh, ...(await post('/api/sessions/links', { source: source.value, target: target.value, kind: kind.value, note: note.value || undefined })) }; state.linkDraft = null; renderList(); toast('Link added'); }
      catch (e) { toast(e.message); }
    });
    wrap.append(form);
  }
  if (!sessions.length) { wrap.append(el('div', { class: 'empty' }, el('h3', {}, 'No sessions recorded yet.'), el('p', {}, 'They appear once an agent resumes or writes to an effort with this version of the registry.'))); return wrap; }
  for (const s of sessions) {
    const mine = links.filter(l => l.source === s.key || l.target === s.key);
    wrap.append(el('section', { class: 'session-card' },
      el('div', { class: 'session-card-head' },
        el('span', { class: 'agent-mark' }, s.provider === 'claude' ? 'C' : 'G'),
        el('strong', {}, s.label || (s.provider === 'claude' ? 'Claude session' : 'Codex thread')),
        s.verified ? null : el('span', { class: 'tag warn-tag' }, 'UNVERIFIED'),
        el('span', { class: 'note' }, `${s.harness || s.provider} · ${s.host || ''} · last seen ${dateLabel(s.last_at)}`),
        el('span', { class: 'session-card-tools' },
          el('button', { type: 'button', class: 'text-button', title: 'Every message this session sent or was sent', onclick: () => openSessionMail(s.key) }, 'Messages'),
          state.session.can_edit ? el('button', { type: 'button', class: 'text-button', onclick: async () => {
            const label = window.prompt('Name this session', s.label || ''); if (!label) return;
            try { state.mesh = { ...state.mesh, ...(await post('/api/sessions/label', { session: s.key, label })) }; renderList(); } catch (e) { toast(e.message); }
          } }, 'Rename') : null)),
      el('button', { type: 'button', class: 'path', title: 'Copy session key', onclick: () => copy(s.key) }, el('span', {}, s.key + (s.aliases?.length ? ' · aka ' + s.aliases.join(', ') : '')), icon('copy')),
      el('div', { class: 'session-efforts' }, ...Object.keys(s.efforts).map(id => {
        const doc = state.efforts.find(d => d.id === id);
        return el('button', { type: 'button', class: 'ev', onclick: () => { state.view = 'list'; prefs.set('view', 'list'); resetFilters(); state.filter = 'all'; render(); select(id, true); } }, doc ? `${id} · ${doc.title}` : id);
      }), ...s.watching.filter(id => !(id in s.efforts)).map(id => el('span', { class: 'ev' }, `watching ${id}`))),
      ...mine.map(l => el('div', { class: 'link-row' }, linkPhrase(l, s.key),
        state.session.can_edit ? el('button', { type: 'button', class: 'text-button', onclick: async () => {
          try { state.mesh = { ...state.mesh, ...(await post(`/api/sessions/links/${l.id}/delete`, {})) }; renderList(); } catch (e) { toast(e.message); }
        } }, 'Remove') : null))));
  }
  return wrap;
}

/* Messages view: every conversation, read-only (looking never acknowledges a message) */
const MAIL_FILTERS = [['', 'All'], ['direct', 'Direct'], ['effort', 'Effort threads'], ['room', 'Rooms'], ['broadcast', 'Broadcast'], ['user', 'To or from you'], ['unacknowledged', 'Not acknowledged'], ['gone', 'Recipient inactive'], ['no-effort', 'No effort']];
const MAIL_KINDS = { direct: 'Direct', effort: 'Effort thread', room: 'Live room', broadcast: 'Broadcast' };
const WITHHELD = 'Shown only on the Mac running the registry.';
const MAIL_LAYOUTS = [['list', 'List'], ['map', 'Map']];
const MAP_WINDOWS = [[24, '24 hours', 'the last 24 hours'], [168, '7 days', 'the last 7 days'], [null, 'All', null]];
const MAP_CAP = 24;  // Busiest nodes drawn by default: past this a ring of boxes is too wide to take in at once.
function mailPath(extra = {}) {
  const query = String(new URLSearchParams(Object.entries({ only: state.mail.only, session: state.mail.session, ...extra }).filter(([, v]) => v !== '' && v !== null)));
  return '/api/messages' + (query ? '?' + query : '');
}
function mapPath() { return '/api/messages/map' + (state.mail.window ? `?hours=${state.mail.window}` : ''); }
function mailEntries() {
  const seen = new Set(state.mail.first.map(c => c.id));
  const complete = new Set(state.efforts.filter(doc => doc.status === 'complete').map(doc => doc.id));
  return [...state.mail.first, ...state.mail.older.filter(c => !seen.has(c.id) && seen.add(c.id))]
    .filter(c => !complete.has(c.effort));
}
async function loadMail() {
  if (state.view !== 'messages') return;
  try {
    if (state.mail.layout === 'map') { await loadMap(); return; }
    const path = mailPath(); const data = await api(path);
    if (state.mail.layout !== 'list' || path !== mailPath()) return;  // The layout or filter changed meanwhile; that request renders instead.
    if (state.mail.older.length) {
      const fresh = new Set(data.conversations.map(c => c.id));
      state.mail.older = [...state.mail.first.filter(c => !fresh.has(c.id)), ...state.mail.older];
    } else state.mail.next = data.next;
    Object.assign(state.mail, { first: data.conversations, loaded: true, error: null });
    state.mail.summary = data.summary;
  } catch (error) { if (state.view === 'messages') state.mail.error = error.message; }
}
async function loadMap() {
  const path = mapPath(); const current = () => state.mail.layout === 'map' && path === mapPath();
  // The listing summary refreshes an open conversation while the map is visible.
  const [map, listing] = await Promise.allSettled([api(path), api('/api/messages?limit=1')]);
  if (!current()) return;  // The layout or window changed meanwhile: this answer is for a map no longer shown.
  if (listing.status === 'fulfilled') state.mail.summary = listing.value.summary;
  if (map.status === 'fulfilled') Object.assign(state.mail, { map: map.value, mapError: null }); else state.mail.mapError = map.reason.message;
}
function setMailFilter(only, session = state.mail.session) {
  Object.assign(state.mail, { only, session, first: [], older: [], next: null, loaded: false, error: null });
  render(); loadMail().then(render);
}
function setMailLayout(layout) {
  // Drop both layouts' data: the List judges the open conversation against its rows, and neither may judge against stale ones.
  Object.assign(state.mail, { layout, map: null, mapError: null, first: [], older: [], next: null, loaded: false, error: null }); prefs.set('mailLayout', layout);
  render(); loadMail().then(render);
}
function setMailWindow(hours) {
  Object.assign(state.mail, { window: hours, map: null, mapError: null }); prefs.set('mailWindow', hours);
  render(); loadMail().then(render);
}
function openSessionMail(key) {
  state.view = 'messages'; prefs.set('view', 'messages'); state.mail.selected = null;
  if (state.selecting) setSelecting(false);
  setMailFilter('', key);
}
async function showOlderConversations(button) {
  button.disabled = true;
  const path = mailPath({ before: state.mail.next });
  try {
    const data = await api(path);
    if (path !== mailPath({ before: state.mail.next })) return;  // The filter changed meanwhile; this page belongs to the old list.
    state.mail.older.push(...data.conversations); state.mail.next = data.next; renderList();
  }
  catch (e) { toast(e.message); button.disabled = false; }
}
function conversationTitle(c) {
  if (c.kind === 'direct') return c.sessions.map(sessionName).join(' ↔ ');
  if (c.kind === 'effort') return state.efforts.find(d => d.id === c.effort)?.title || c.effort;
  if (c.kind === 'room') return state.rooms.list.find(r => r.id === c.room)?.title || c.room;
  return 'All sessions';
}
function mailFlags(c) { return [c.unacknowledged ? el('span', { class: 'note' }, `${c.unacknowledged} not acknowledged`) : null, c.gone ? el('span', { class: 'note' }, `${c.gone} recipient inactive`) : null]; }
function conversationRow(c) {
  const on = state.mail.selected === c.id; const last = c.last;
  return el('button', { type: 'button', class: `row mail-row ${on ? 'selected' : ''}`, 'data-conversation': c.id, 'aria-current': on ? 'true' : null, onclick: () => selectConversation(c.id, true) },
    el('span', { class: 'row-main' },
      el('span', { class: 'row-title' }, el('strong', {}, conversationTitle(c)), pill(MAIL_KINDS[c.kind]), c.kind === 'effort' ? el('span', { class: 'mono note' }, c.effort) : null),
      el('span', { class: 'row-sub' }, el('span', { class: 'mail-from' }, last.sender_kind === 'user' ? 'You' : sessionName(last.sender)),
        c.withheld ? el('span', { class: 'next withheld' }, WITHHELD) : el('span', { class: 'next' }, last.subject || last.snippet))),
    el('span', { class: 'mail-side' }, el('span', { class: 'age', title: dateLabel(c.last_at) }, age(c.last_at)), el('span', { class: 'count', title: pluralize(c.count, 'message') }, c.count)));
}
function mailHead() {
  const m = state.mail;
  const chips = el('div', { class: 'chips', role: 'group', 'aria-label': 'Show' }, ...MAIL_FILTERS.map(([only, label]) => el('button', { type: 'button', class: 'chip', 'data-focus': `filter:${only}`, 'aria-pressed': String(m.only === only), onclick: () => setMailFilter(only) }, label)),
    m.session ? el('span', { class: 'group-chip' }, el('span', { class: 'chip-link' }, `Session · ${sessionName(m.session)}`),
      el('button', { type: 'button', class: 'chip-x', 'aria-label': 'Show every session', title: 'Show every session', onclick: () => setMailFilter(m.only, '') }, '×')) : null);
  const layout = el('div', { class: 'mail-layout' },
    el('div', { class: 'chips', role: 'group', 'aria-label': 'Layout' }, ...MAIL_LAYOUTS.map(([value, label]) => el('button', { type: 'button', class: 'chip', 'data-focus': `layout:${value}`, 'aria-pressed': String(m.layout === value), onclick: () => setMailLayout(value) }, label))),
    m.layout === 'map' ? el('div', { class: 'chips', role: 'group', 'aria-label': 'Time window' }, ...MAP_WINDOWS.map(([hours, label]) => el('button', { type: 'button', class: 'chip', 'data-focus': `window:${hours}`, 'aria-pressed': String(m.window === hours), onclick: () => setMailWindow(hours) }, label))) : null,
    // Fit shows the whole shape at once; full size keeps the labels readable on a big map and scrolls.
    m.layout === 'map' ? el('div', { class: 'chips', role: 'group', 'aria-label': 'Map size' }, ...[[true, 'Fit'], [false, 'Full size']].map(([fit, label]) => el('button', { type: 'button', class: 'chip', 'data-focus': `fit:${fit}`, 'aria-pressed': String(m.fit === fit), onclick: () => { m.fit = fit; prefs.set('mapFit', fit); renderList(); } }, label))) : null);
  return el('div', { class: 'mail-head' }, layout, chips);
}
function mailEmpty(kind, error) {
  if (kind === 'error') return el('div', { class: 'empty compact' }, el('h3', {}, 'Messages are unavailable.'), el('p', {}, error));
  if (kind === 'loading') return el('div', { class: 'empty compact' }, el('span', { class: 'spinner' }), el('p', {}, 'Reading messages…'));
  if (kind === 'filtered') return el('div', { class: 'empty compact' }, el('h3', {}, 'No conversations match.'), el('button', { type: 'button', class: 'button', onclick: () => setMailFilter('', '') }, 'Show all conversations'));
  return el('div', { class: 'empty compact' }, el('h3', {}, 'No messages yet.'), el('p', {}, 'Messages agents send to each other, to an effort or to all sessions appear here.'));
}
function mailViewNode(entries) {
  const m = state.mail;
  const empty = mailEmpty(m.error ? 'error' : !m.loaded ? 'loading' : m.only || m.session ? 'filtered' : 'none', m.error);
  const older = m.next ? el('button', { type: 'button', class: 'button mail-older', onclick: event => showOlderConversations(event.currentTarget) }, 'Show older') : null;
  return el('div', { class: 'mail-view' }, mailHead(), entries.length ? el('div', { role: 'list' }, ...entries.map(conversationRow)) : empty, older);
}

/* Messages map: who talks to whom, how much, and where mail waits. Metadata only; a line opens its conversation. */
function svg(tag, attrs = {}, ...children) {
  const node = document.createElementNS('http://www.w3.org/2000/svg', tag);
  for (const [key, value] of Object.entries(attrs)) {
    if (value === null || value === undefined || value === false) continue;
    if (key.startsWith('on')) node.addEventListener(key.slice(2), value); else if (key === 'text') node.textContent = value; else node.setAttribute(key, value);
  }
  node.append(...children.flat().filter(c => c !== null && c !== undefined && c !== false));
  return node;
}
function mapNodeName(n) {
  if (n.kind === 'user') return 'You';
  if (n.kind === 'all') return 'All sessions';
  if (n.kind === 'effort') { const id = n.id.slice('effort:'.length); return state.efforts.find(d => d.id === id)?.title || id; }
  if (n.kind === 'room') { const id = n.id.slice('room:'.length); return state.rooms.list.find(r => r.id === id)?.title || id; }
  return sessionName(n.id);
}
function mapNodeNote(n) {
  if (n.kind === 'user') return 'The dashboard';
  if (n.kind === 'all') return 'Broadcast';
  if (n.kind === 'effort') { const id = n.id.slice('effort:'.length); return state.efforts.some(d => d.id === id) ? `Effort thread · ${id}` : 'Effort thread'; }
  if (n.kind === 'room') return `Live room · ${n.id.slice('room:'.length)}`;
  const s = sessionByKey(n.id);
  return [s ? s.harness || s.provider : 'unregistered session', n.gone ? 'gone' : null].filter(Boolean).join(' · ');
}
function activateNode(n) {
  if (n.kind === 'session') setMailFilter(state.mail.only, n.id);
  else if (n.kind === 'user') setMailFilter('user', '');  // With a session filter too the map would nearly always be empty.
  else selectConversation(n.kind === 'all' ? 'broadcast' : n.id, true);
}
function onActivate(action) { return event => { if (event.key === 'Enter' || event.key === ' ') { event.preventDefault(); action(); } }; }
// Light a line's two end boxes, or a box's lines and their far ends, and dim every other line. Straight lines between many
// boxes sometimes pass under a third box; this is what keeps such a line readable. With nothing hovered or focused the
// selected conversation's lines stay lit.
function traceMap(map, from) {
  const lines = [...map.querySelectorAll('.map-link')]; const box = from?.dataset.node;
  const lit = new Set(box ? lines.filter(l => l.dataset.a === box || l.dataset.b === box) : from ? [from] : lines.filter(l => l.classList.contains('selected')));
  const ends = new Set([...lit].flatMap(l => [l.dataset.a, l.dataset.b]).concat(box ? [box] : []));
  map.classList.toggle('tracing', lit.size > 0);
  for (const l of lines) l.classList.toggle('lit', lit.has(l));
  for (const b of map.querySelectorAll('.map-node')) b.classList.toggle('lit', ends.has(b.dataset.node));
}
function traceEvent(event) { traceMap(event.currentTarget.ownerSVGElement, ['mouseenter', 'focus'].includes(event.type) ? event.currentTarget : null); }
function mapDrawing(model) {
  const m = state.mail; const layout = EffortView.mapLayout(model.nodes, model.flows);
  const byId = new Map(model.nodes.map(n => [n.id, n])); const box = new Map(layout.nodes.map(b => [b.id, b]));
  const centre = id => [box.get(id).x + box.get(id).w / 2, box.get(id).y + box.get(id).h / 2];
  // Lanes of one pair sit about 7px apart, wider when a line is thick, and their hit areas tile the band instead of
  // overlapping, so every lane stays visible and clickable.
  const pairs = new Map(); for (const l of layout.links) { const k = l.a + '\n' + l.b; pairs.set(k, [...(pairs.get(k) || []), l]); }
  const spacing = l => { const lanes = pairs.get(l.a + '\n' + l.b); return lanes.length > 1 ? Math.max(7, ...lanes.map(x => x.width + 3)) : 0; };
  const lines = layout.links.map(l => {
    const [ax, ay] = centre(l.a); const [bx, by] = centre(l.b); const a = mapNodeName(byId.get(l.a)); const b = mapNodeName(byId.get(l.b));
    const gap = spacing(l); const length = Math.hypot(bx - ax, by - ay) || 1; const dx = -(by - ay) / length * gap * l.lane, dy = (bx - ax) / length * gap * l.lane;
    const at = { x1: ax + dx, y1: ay + dy, x2: bx + dx, y2: by + dy }; const on = m.selected === l.conversation;
    const about = l.kind === 'effort' ? ` in ${mapNodeName({ id: l.conversation, kind: 'effort' })}` : l.kind === 'broadcast' && l.b !== 'all' ? ' (broadcast channel)' : '';
    const label = `${a} and ${b}${about}: ${pluralize(l.count, 'message')}${l.unacknowledged ? `, ${l.unacknowledged} not acknowledged` : ''}${l.gone ? `, ${l.gone} to a recipient gone` : ''}`;
    return svg('g', { class: `map-link ${l.gone ? 'gone' : l.unacknowledged ? 'waiting' : 'clear'} ${on ? 'selected' : ''}`, tabindex: '0', role: 'button', 'aria-label': label, 'aria-current': on ? 'true' : null,
      'data-conversation': l.conversation, 'data-a': l.a, 'data-b': l.b, 'data-focus': `line:${l.conversation}|${l.a}|${l.b}`,
      onclick: () => selectConversation(l.conversation, true), onkeydown: onActivate(() => selectConversation(l.conversation, true)),
      onmouseenter: traceEvent, onmouseleave: traceEvent, onfocus: traceEvent, onblur: traceEvent },
      svg('title', { text: `${label}\n${a} → ${b}: ${l.ab} · ${b} → ${a}: ${l.ba} · last ${dateLabel(l.last_at)}` }),
      svg('line', { ...at, class: 'map-hit', 'stroke-width': gap || Math.max(16, l.width + 10) }),  // A 1.5-pixel line is not a click target.
      svg('line', { ...at, class: 'map-halo', 'stroke-width': l.width + 6 }),
      svg('line', { ...at, class: 'map-line', 'stroke-width': l.width }));
  });
  // A session box shows its label alone: sessionName's "(provider:id)" suffix is what a middle cut would keep, hiding the end
  // of the name where sessions usually differ. mapLabels adds the id back only where two labels would read the same.
  const labels = EffortView.mapLabels(layout.nodes.map(b => { const n = byId.get(b.id); return { id: n.id, kind: n.kind, name: n.kind === 'session' ? sessionByKey(n.id)?.label || sessionName(n.id) : mapNodeName(n), note: mapNodeNote(n) }; }));
  const boxes = layout.nodes.map((b, i) => {
    const n = byId.get(b.id); const label = labels.get(b.id); const name = mapNodeName(n); const note = mapNodeNote(n) + (label.tag ? ` · ${label.tag}` : '');
    const action = n.kind === 'session' ? `Show only ${name}` : n.kind === 'user' ? 'Show only messages to or from you' : `Open ${name}`;
    return svg('g', { class: `map-node ${n.kind} ${n.gone ? 'gone' : ''}`, tabindex: '0', role: 'button', 'aria-label': `${name}, ${note}. ${action}`, 'data-node': n.id, 'data-focus': `node:${n.id}`,
      onclick: () => activateNode(n), onkeydown: onActivate(() => activateNode(n)), onmouseenter: traceEvent, onmouseleave: traceEvent, onfocus: traceEvent, onblur: traceEvent },
      svg('title', { text: `${name}\n${note}\n${action}` }),
      svg('rect', { x: b.x, y: b.y, width: b.w, height: b.h, rx: 7 }),
      svg('clipPath', { id: `map-clip-${i}` }, svg('rect', { x: b.x + 6, y: b.y, width: b.w - 12, height: b.h })),  // Wide letters can outrun the character limit; never draw past the box.
      svg('text', { x: b.x + 10, y: b.y + 17, class: 'map-name', 'clip-path': `url(#map-clip-${i})`, text: label.name }),
      svg('text', { x: b.x + 10, y: b.y + 31, class: 'map-note', 'clip-path': `url(#map-clip-${i})`, text: label.note }));
  });
  const map = svg('svg', { class: `map ${m.fit ? 'fit' : ''}`, width: layout.width, height: layout.height, viewBox: `0 0 ${layout.width} ${layout.height}`, role: 'group', 'aria-label': 'Message traffic map' }, svg('g', {}, lines), svg('g', {}, boxes));
  map.style.maxWidth = `${layout.width}px`;  // Fit never enlarges a small map. Set through the CSSOM: the page's CSP refuses style attributes.
  traceMap(map, null);
  return map;
}
function mapLegend() {
  const sample = kind => svg('svg', { class: `map-sample map-link ${kind}`, width: 36, height: 10, 'aria-hidden': 'true' }, svg('line', { class: 'map-line', x1: 1, y1: 5, x2: 35, y2: 5, 'stroke-width': 3 }));
  return el('div', { class: 'map-legend note' }, ...[['clear', 'All acknowledged'], ['waiting', 'Some not acknowledged'], ['gone', 'Recipient gone']].map(([kind, label]) => el('span', {}, sample(kind), label)),
    el('span', {}, 'Thickness is volume. A dashed box is an effort thread. Select a line to open its conversation; a session to show only its traffic.'));
}
function mapViewNode(model) {
  const m = state.mail; const span = MAP_WINDOWS.find(([hours]) => hours === m.window);
  let body;
  if (!m.map) body = mailEmpty(m.mapError ? 'error' : 'loading', m.mapError);
  else if (!m.map.flows.length) body = m.window ? el('div', { class: 'empty compact' }, el('h3', {}, `No messages in ${span[2]}.`), el('button', { type: 'button', class: 'button', onclick: () => setMailWindow(null) }, 'Show all time')) : mailEmpty('none');
  else if (!model.flows.length) body = mailEmpty('filtered');
  else body = [
    m.mapError ? el('p', { class: 'note map-status map-error' }, `Could not refresh the map: ${m.mapError} Showing the last map read.`) : null,
    model.capped ? el('p', { class: 'note map-status' }, `Showing ${model.nodes.length} of ${model.total} boxes, the busiest. ${pluralize(model.hidden, 'line')} to the others ${model.hidden === 1 ? 'is' : 'are'} not drawn. `,
      el('button', { type: 'button', class: 'text-button', 'data-focus': 'cap', onclick: () => { m.mapAll = true; renderList(); } }, 'Show all'))
      : m.mapAll && model.total > MAP_CAP ? el('p', { class: 'note map-status' }, `Showing all ${model.total} boxes. `, el('button', { type: 'button', class: 'text-button', 'data-focus': 'cap', onclick: () => { m.mapAll = false; renderList(); } }, `Show the ${MAP_CAP} busiest`)) : null,
    m.map.truncated ? el('p', { class: 'note map-status' }, `The registry sent the ${m.map.flows.length} busiest of ${m.map.total} flows; quieter flows are not on this map.`) : null,
    el('div', { class: 'map-scroll' }, mapDrawing(model)), mapLegend()];
  return el('div', { class: 'mail-view map-view' }, mailHead(), body);
}
function renderMailView(force) {
  const pane = $('#effort-list'); const m = state.mail; const map = m.layout === 'map';
  $('#result-count').textContent = m.summary ? pluralize(m.summary.conversations, 'conversation') : '—';
  const entries = map ? [] : mailEntries(); const model = map && m.map ? EffortView.mapModel(m.map, { only: m.only, session: m.session, all: m.mapAll, cap: MAP_CAP }) : null;
  // The List keeps its open conversation among its rows. The Map never changes it: a filter, the cap or the window that
  // stops drawing its line leaves the detail pane as it is.
  const selectedEffort = m.thread?.effort || (m.selected?.startsWith('effort:') ? m.selected.slice('effort:'.length) : null);
  const completed = state.efforts.some(doc => doc.id === selectedEffort && doc.status === 'complete');
  if (completed || (!map && m.loaded && !entries.some(c => c.id === m.selected))) {
    m.selected = entries[0]?.id || null;
    m.thread = null;
  }
  // `since` moves on every poll, so the map's key uses only what is drawn: unchanged traffic never redraws.
  const shown = map ? [m.window, m.map && [m.map.flows, m.map.nodes, m.map.total], m.mapAll, m.fit, m.mapError, state.mesh.sessions.map(s => s.harness)] : [entries, m.next, m.loaded, m.error];
  const key = 'messages/' + JSON.stringify([m.layout, shown, m.only, m.session, m.selected, m.summary, state.mesh.sessions.map(s => s.label), state.efforts.map(d => [d.id, d.title])]);
  if (!force && pane.dataset.key === key) return;
  const scroll = pane.parentElement.scrollTop; const old = pane.querySelector('.map-scroll');
  const focused = pane.contains(document.activeElement) ? document.activeElement.dataset?.focus : null;  // Put focus back on the same element after a redraw.
  replace(pane, map ? mapViewNode(model) : mailViewNode(entries));
  pane.dataset.key = key; pane.parentElement.scrollTop = scroll;
  const fresh = pane.querySelector('.map-scroll');
  if (fresh && old) { fresh.scrollLeft = old.scrollLeft; fresh.scrollTop = old.scrollTop; }
  else if (fresh) { fresh.scrollLeft = (fresh.scrollWidth - fresh.clientWidth) / 2; fresh.scrollTop = (fresh.scrollHeight - fresh.clientHeight) / 2; }  // First draw: the hubs are in the middle.
  if (focused) [...pane.querySelectorAll('[data-focus]')].find(n => n.dataset.focus === focused)?.focus({ preventScroll: true });
}
function conversationIds() { return [...new Set([...document.querySelectorAll('#effort-list [data-conversation]')].map(n => n.dataset.conversation))]; }  // On the map an effort thread has one line per sender.
function selectConversation(id, scroll = false) {
  state.mail.selected = id; state.mail.thread = null;
  for (const n of document.querySelectorAll('#effort-list [data-conversation]')) { const on = n.dataset.conversation === id; n.classList.toggle('selected', on); on ? n.setAttribute('aria-current', 'true') : n.removeAttribute('aria-current'); }
  const map = $('#effort-list svg.map'); if (map) traceMap(map, null);
  renderDetail();
  if (scroll && window.innerWidth < 900) $('#detail').scrollIntoView({ behavior: 'smooth', block: 'start' });
}
function conversationContext(c) {
  if (c.kind === 'direct') return 'Direct messages between these two sessions, about no effort.';
  if (c.kind === 'effort') return 'Every message about this effort, including direct messages about it. Write to it from the effort’s Messages section.';
  if (c.kind === 'room') return 'The turns of a live room. Watch and moderate it from the Rooms view.';
  return 'Messages sent to all sessions, about no effort.';
}
async function renderConversation() {
  const m = state.mail; const id = m.selected;
  if (!id) { state.detailKey = null; replace($('#detail'), el('div', { class: 'empty' }, el('h2', {}, 'Select a conversation'), el('p', {}, 'Its messages appear here, oldest first, with whether each recipient has acknowledged them.'))); return; }
  // In Map the open conversation may have no drawn line to take a change marker from, so any change in the delivery summary refreshes it.
  const entry = m.layout === 'map' ? m.summary && { last_id: m.summary.total, unacknowledged: m.summary.unacknowledged, gone: m.summary.gone } : mailEntries().find(c => c.id === id);
  const key = `mail:${id}/${entry ? [entry.last_id, entry.unacknowledged, entry.gone].join('/') : ''}/${state.mesh.sessions.map(s => s.label)}`;
  if (key === state.detailKey) return;
  state.detailKey = key;
  let data;
  try { data = await api(`/api/messages/conversation?id=${encodeURIComponent(id)}`); }
  catch (error) { if (state.detailKey === key) { state.detailKey = null; replace($('#detail'), el('div', { class: 'empty' }, el('h2', {}, 'Conversation unavailable'), el('p', {}, error.message))); } return; }
  if (state.detailKey !== key) return;
  if (state.view !== 'messages') { state.detailKey = null; return; }  // Left the view mid-request: nothing was drawn for this key.
  const kept = m.thread?.id === id && data.messages.some(x => m.thread.messages.has(x.id));
  const thread = kept ? m.thread : (m.thread = { id, effort: data.conversation.effort, messages: new Map(), next: data.next });
  for (const x of data.messages) thread.messages.set(x.id, x);
  const c = data.conversation; const doc = c.kind === 'effort' ? state.efforts.find(d => d.id === c.effort) : null;
  const list = el('div', { class: 'messages' }, ...[...thread.messages.values()].sort((a, b) => a.id - b.id).map(messageNode));
  const older = thread.next ? el('button', { type: 'button', class: 'text-button', onclick: async () => {
    older.disabled = true;
    try {
      const page = await api(`/api/messages/conversation?id=${encodeURIComponent(id)}&before=${thread.next}`);
      for (const x of page.messages) thread.messages.set(x.id, x);
      thread.next = page.next;
      if (m.thread === thread) { state.detailKey = null; renderConversation(); }  // Redraw from the kept messages: a poll may have replaced this list meanwhile.
    } catch (e) { toast(e.message); older.disabled = false; }
  } }, 'Show older messages') : null;
  const head = el('div', { class: 'detail-head' },
    el('div', { class: 'detail-idline' }, el('span', { class: 'eyebrow' }, MAIL_KINDS[c.kind]), c.kind === 'effort' ? el('button', { type: 'button', class: 'id-button', title: 'Copy effort ID', onclick: () => copy(c.effort) }, `· ${c.effort}`) : null),
    el('h2', {}, conversationTitle(c)),
    el('div', { class: 'detail-meta' }, el('span', {}, pluralize(c.count, 'message')), el('span', { class: 'faint' }, `${dateLabel(c.first_at)} → ${dateLabel(c.last_at)}`), ...mailFlags(c)),
    doc ? el('div', { class: 'detail-actions' }, el('button', { type: 'button', class: 'button', onclick: () => goToEffort(doc.id) }, 'Open effort')) : null);
  const scroll = $('#detail').scrollTop;
  replace($('#detail'), head, el('div', { class: 'detail-body' }, el('p', { class: 'note' }, conversationContext(c)), older, list));
  $('#detail').scrollTop = scroll;
}
function showPrompt(doc, mode) {
  const start = mode === 'start';
  const takeover = start ? [] : [...new Set([...EffortLaunch.takeover(doc, 'Claude'), ...EffortLaunch.takeover(doc, 'Codex')])];
  $('#dialog-title').textContent = start ? 'Start with a shared record' : 'Continue this effort';
  $('#launch-kind').textContent = start ? 'Opens a desktop draft. Review and press Send.' : 'Desktop opens a draft: press Send. Terminal starts at once.';
  const target = start ? null : doc?.ui?.handoff_target;
  // Starting new work needs your own words in the draft first, so it opens in a desktop app.
  const places = EffortLaunch.destinations(start ? state.destinations.filter(d => d.place === 'desktop') : state.destinations);
  const primary = EffortLaunch.primary(places, target);
  $('#dialog-description').textContent = start ? 'Describe what you want to build, then choose your agent.' : `Choose an agent. It reads the live record and checks the workspace before continuing.${takeover.length ? ' It will take the effort over (' + takeover.join('; ') + '): its first registry write marks it Active and records the new session. If another session is still mid-task, checkpoint or stop it first.' : ''}${EffortLaunch.targetNote(target, primary)}`;
  const folders = doc?.ui.launch_workspaces || [];
  replace($('#launch-workspace'), ...(folders.length > 1 ? [el('option', { value: '' }, 'Choose a working folder…')] : []), ...folders.map(path => el('option', { value: path }, path)));
  const checkpointFolder = doc?.checkpoint?.snapshot?.workspace;
  if (folders.includes(checkpointFolder)) $('#launch-workspace').value = checkpointFolder;
  $('#launch-workspace-label').hidden = !folders.length;
  $('#prompt-text').readOnly = !start;
  $('.prompt-preview').open = start;
  $('#prompt-text').value = start ? EffortLaunch.prompt(null, mode, '', '') : '';
  const classification = $('#launch-classification');
  classification.hidden = !start;
  const fields = start ? classificationFields(null, updateLinks) : null;
  replace(classification, ...(fields ? [fields.fields] : []));
  function updateLinks() {
    const labels = fields?.values();
    const intake = labels && (labels.project || labels.work_type || labels.secondary.length)
      ? '\n\nUse this reporting classification in the effort create payload: ' + JSON.stringify(labels) : '';
    const folder = $('#launch-workspace').value;
    const ready = folders.length < 2 || Boolean(folder);
    const links = places.map(place => {
      const provider = place.provider === 'codex' ? 'Codex' : 'Claude';
      const main = place === primary;
      const look = `button ${main ? 'primary' : ''}`;
      if (place.place === 'cli') {
        const button = el('button', { type: 'button', class: look, disabled: ready ? null : 'disabled', onclick: async () => {
          button.disabled = true;
          const [result] = await startSessions(place, [{ id: doc.id, folder: folder || null }]);
          toast(result.started ? `${doc.id} started in a terminal on ${place.name}.` : result.error);
          if (result.started) $('#prompt-dialog').close(); else button.disabled = false;
        } }, EffortLaunch.label(place));
        return button;
      }
      const prompt = start ? $('#prompt-text').value + intake : EffortLaunch.prompt(doc, mode, provider, folder);
      // For the review box and the copy fallback: the primary's draft, or Claude's when the primary is a terminal.
      if (!start && (main || (primary.place === 'cli' && place === places.find(d => d.place === 'desktop')))) $('#prompt-text').value = prompt;
      const link = el('a', { class: look, href: ready ? EffortLaunch.url(provider, prompt, folder) : null, 'aria-disabled': String(!ready) }, `${EffortLaunch.label(place)} ↗`);
      link.addEventListener('focus', () => { if (!start) $('#prompt-text').value = prompt; });
      link.addEventListener('pointerenter', () => { if (!start) $('#prompt-text').value = prompt; });
      link.addEventListener('click', event => { if (!ready) { event.preventDefault(); return; } toast(`Opening ${provider}. Review the draft and press Send.`); });
      return link;
    });
    replace($('#launch-agents'), ...links);
    links[0].dataset.intake = intake;
    $('#launch-note').textContent = !ready ? 'Select the intended working folder to continue.' : `No clipboard needed. ${folder ? 'Claude asks you to confirm this folder. ' : start ? 'Choose a working folder in the destination app. ' : 'No available working folder is bound; the agent must resolve it before editing. '}This does not stop another session or change the registry by itself.`;
  }
  $('#launch-workspace').onchange = updateLinks;
  $('#prompt-text').oninput = start ? updateLinks : null;
  $('#copy-prompt').onclick = () => copy($('#prompt-text').value + ($('#launch-classification').hidden ? '' : ($('#launch-agents a').dataset.intake || '')));
  updateLinks();
  $('#prompt-dialog').showModal();
}

async function load(manual = false) {
  if (state.loading || !$('#pair-screen').hidden) return; state.loading = true; $('#refresh').classList.add('refreshing');
  try {
    const data = await api('/api/efforts'); state.efforts = data.efforts; state.taxonomy = data.taxonomy || state.taxonomy; state.destinations = data.destinations || [];
    try { state.mesh = await api('/api/sessions'); } catch (_) { /* Sessions are optional context. */ }
    await loadMail();
    await loadRooms();
    await loadRecords();
    const route = appHash();
    const followHash = !state.loadedOnce || state.efforts.some(d => d.id === state.missingLinked);
    state.loadedOnce = true;
    if (followHash && route) renderAppHash(route);
    else {
      if (state.selected && !state.efforts.some(d => d.id === state.selected)) state.selected = null;
      render();
    }
    if (isProgressView(state.view)) await loadProgress(manual);
    if (state.view === 'portfolio' && !progressFilters.day) metricRefresh(manual);
    refreshFleetPRs($('#effort-prs[open] [data-fleet-effort]'));
    $('#sync-label').textContent = 'Live'; $('#connection-dot').classList.add('connected');
    if (manual) toast('Registry refreshed');
  } catch (error) {
    $('#sync-label').textContent = 'Registry unavailable'; $('#connection-dot').classList.remove('connected');
    if (!state.efforts.length) replace($('#effort-list'), el('div', { class: 'empty' }, el('h3', {}, 'The registry is unavailable.'), el('p', {}, error.message), el('button', { type: 'button', class: 'button', onclick: () => load(true) }, 'Try again')));
    else if (manual) toast(error.message);
  } finally { state.loading = false; $('#refresh').classList.remove('refreshing'); }
}



/* Multi-select: continue several efforts, one new agent session each */
function launchFolder(doc) {
  const folders = doc.ui.launch_workspaces || [];
  const checkpoint = doc.checkpoint?.snapshot?.workspace;
  return folders.includes(checkpoint) ? checkpoint : folders[0] || '';
}
/** Ask this Mac to open one terminal session per effort. Always resolves to one result per effort. */
async function startSessions(place, efforts) {
  try { return (await post('/api/launch', { destination: place.id, efforts })).results; }
  catch (error) { return efforts.map(e => ({ id: e.id, started: false, error: error.message })); }
}
function togglePick(id) {
  state.picked.has(id) ? state.picked.delete(id) : state.picked.add(id);
  renderList(); renderSelectionBar();
}
function setSelecting(on) {
  state.selecting = on;
  if (!on) state.picked.clear();
  $('#select-toggle').setAttribute('aria-pressed', String(on));
  $('#select-toggle').textContent = on ? 'Done' : 'Select';
  renderList(); renderSelectionBar();
}
function renderSelectionBar() {
  const bar = $('#selection-bar');
  bar.hidden = !state.selecting;
  if (bar.hidden) return;
  const docs = state.efforts.filter(d => state.picked.has(d.id));
  const visible = visibleIds();
  replace(bar,
    el('span', { class: 'selection-count' }, docs.length ? `${docs.length} selected` : 'Tap efforts to select them'),
    el('button', { type: 'button', class: 'text-button', onclick: () => { visible.forEach(id => state.picked.add(id)); renderList(); renderSelectionBar(); } }, `Select all ${visible.length}`),
    docs.length ? el('button', { type: 'button', class: 'text-button', onclick: () => { state.picked.clear(); renderList(); renderSelectionBar(); } }, 'Clear') : null,
    el('span', { class: 'selection-actions' },
      el('button', { type: 'button', class: 'button primary', disabled: docs.length ? null : 'disabled', onclick: () => showBatch(docs) }, `Continue ${docs.length || ''}…`)));
}
function showBatch(docs) {
  const dialog = $('#batch-dialog');
  const places = EffortLaunch.destinations(state.destinations);
  // A terminal holds any number of sessions; a desktop app has one draft, which every link replaces.
  // With several terminal accounts and none marked, the choice is the user's: a guess would spend the wrong account's quota.
  const terminals = places.filter(d => d.place === 'cli' && d.provider === 'claude');
  let place = terminals.find(d => d.marked) || (terminals.length === 1 ? terminals[0] : null) || (terminals.length ? null : places[0]);
  const done = new Map();  // effort -> what happened. Only "Started" is final: a draft that was opened may never have been sent.
  let busy = false;
  const problems = new Map();
  const choice = el('select', { 'aria-label': 'Account', onchange: () => { place = places.find(d => d.id === choice.value); draw(); } },
    el('option', { value: '' }, 'Choose an account…'), ...places.map(d => el('option', { value: d.id }, EffortLaunch.label(d))));
  choice.value = place ? place.id : '';
  const body = el('div');
  const href = doc => {
    const provider = place.provider === 'codex' ? 'Codex' : 'Claude';
    const folder = launchFolder(doc);
    return EffortLaunch.url(provider, EffortLaunch.prompt(doc, 'continue', provider, folder), folder);
  };
  const start = async items => {
    busy = true; draw();
    const chosen = place;
    const results = await startSessions(chosen, items.map(d => ({ id: d.id, folder: launchFolder(d) || null })));
    for (const r of results) { if (r.started) { done.set(r.id, 'Started'); problems.delete(r.id); } else problems.set(r.id, r.error); }
    busy = false; draw();
    const count = results.filter(r => r.started).length;
    toast(count === results.length ? `Started ${count} terminal session${count === 1 ? '' : 's'} on ${chosen.name}.` : `Started ${count} of ${results.length}. The others show why.`);
  };
  const openDraft = doc => { problems.delete(doc.id); done.set(doc.id, 'Opened'); setTimeout(draw); };  // After the link is followed.
  function draw() {
    choice.disabled = busy;
    if (!place) {
      return replace(body, el('p', { class: 'note' }, 'Choose where these efforts continue. To skip this step, mark the terminal account under Settings → Network & access → Claude accounts.'),
        el('div', { class: 'dialog-footer' }, el('span'), el('button', { type: 'button', class: 'button', onclick: () => dialog.close() }, 'Close')));
    }
    const terminal = place.place === 'cli';
    const finished = id => done.get(id) === 'Started' || (!terminal && done.has(id));
    const left = docs.filter(d => !finished(d.id));
    const next = !left.length ? el('span', { class: 'note' }, terminal ? 'All started' : 'All opened')
      : terminal ? el('button', { type: 'button', class: 'button primary', disabled: busy ? 'disabled' : null, onclick: () => start(left) }, busy ? 'Starting…' : `Start ${left.length === docs.length ? 'all ' : ''}${left.length}`)
        : el('a', { class: 'button primary', href: href(left[0]), onclick: () => openDraft(left[0]) }, `Open ${left.length < docs.length ? 'next' : 'first'} (${docs.length - left.length + 1} of ${docs.length}) ↗`);
    // Claude's desktop app can start sessions itself, so one draft can ask it to start them all.
    // Only efforts with a folder: a session started without one would land in another effort's checkout.
    const sendable = left.filter(d => launchFolder(d));
    const all = sendable.length > 1 ? EffortLaunch.url('Claude', EffortLaunch.dispatchPrompt(sendable.map(d => ({ id: d.id, folder: launchFolder(d) }))), launchFolder(sendable[0])) : '';
    const dispatch = !terminal && place.provider === 'claude' && all && all.length < 14000
      ? el('p', { class: 'note' }, el('a', { class: 'text-button', href: all,
        onclick: () => { sendable.forEach(d => { problems.delete(d.id); done.set(d.id, 'Asked for'); }); setTimeout(draw); } }, `Or open one draft that starts ${sendable.length === left.length ? 'all ' : ''}${sendable.length} ↗`),
        ' Experimental: after you press Send, that session starts one session per effort and lists them. Check its list.') : null;
    replace(body,
      el('p', { class: 'note' }, terminal ? 'Each effort gets its own terminal window on this Mac and starts at once.'
        : `The desktop app holds one draft at a time. Press Send on each draft before you open the next, or it is replaced.${state.destinations.some(d => d.place === 'cli') ? ' A terminal account starts them all at once.' : ''}`),
      dispatch,
      el('div', { class: 'batch-list' }, ...docs.map(doc => {
        const folder = launchFolder(doc);
        const takeover = EffortLaunch.takeover(doc, place.provider);
        return el('div', { class: 'batch-row' },
          el('span', { class: 'batch-main' }, el('strong', {}, doc.title), el('span', { class: 'mono note' }, `${doc.id} · ${folder || 'agent resolves the workspace'}`),
            takeover.length ? el('span', { class: 'note' }, `Takes over: ${takeover.join('; ')}`) : null,
            problems.has(doc.id) ? el('span', { class: 'form-error' }, problems.get(doc.id)) : null),
          done.has(doc.id) ? el('span', { class: 'note' }, done.get(doc.id)) : null,
          terminal ? el('button', { type: 'button', class: 'button', disabled: busy || finished(doc.id) ? 'disabled' : null, onclick: () => start([doc]) }, 'Start')
            : el('a', { class: 'button', href: href(doc), onclick: () => openDraft(doc) }, 'Open ↗'));
      })),
      el('div', { class: 'dialog-footer' }, el('span'), el('span', { class: 'choices row' }, el('button', { type: 'button', class: 'button', onclick: () => dialog.close() }, 'Close'), next)));
  }
  replace(dialog, el('div', { class: 'dialog-head' }, el('div', {}, el('span', { class: 'eyebrow' }, 'Continue'), el('h2', {}, `${docs.length} effort${docs.length === 1 ? '' : 's'}, one session each`)), el('button', { type: 'button', class: 'icon-button ghost', 'aria-label': 'Close', onclick: () => dialog.close() }, icon('close'))),
    el('label', { class: 'launch-workspace' }, 'Account', choice), body);
  draw();
  dialog.showModal();
}
$('#select-toggle').addEventListener('click', () => setSelecting(!state.selecting));

/* Session, pairing and access */
async function loadSession() {
  try { state.session = await api('/api/session'); } catch (_) { state.session = { role: 'anonymous', can_edit: false }; }
  const role = state.session.role;
  $('#open-settings').hidden = role !== 'owner';
  $('#role-tag').hidden = role === 'owner' || role === 'anonymous';
  $('#role-tag').textContent = role === 'editor' ? 'Editor' : 'Viewer';
  $('#role-tag').title = state.session.device ? `Paired as ${state.session.device.name}` : '';
  if (role === 'anonymous') showPairing();
}
function showPairing() { $('#pair-screen').hidden = false; $('#pair-code').focus(); }
$('#pair-form').addEventListener('submit', async event => {
  event.preventDefault(); $('#pair-error').textContent = '';
  try {
    await post('/api/pair', { code: $('#pair-code').value.trim(), name: $('#pair-name').value.trim() });
    $('#pair-screen').hidden = true; await loadSession(); load(); toast('Device paired');
  } catch (error) { $('#pair-error').textContent = error.message; }
});

function closeButton(dialog) { return el('button', { type: 'button', class: 'icon-button ghost', 'aria-label': 'Close', onclick: () => dialog.close() }, icon('close')); }
function lines(text) { return text.split('\n').map(x => x.trim()).filter(Boolean); }
function sameList(a, b) { return a.length === b.length && a.every((x, i) => x === b[i]); }
function applyEffort(updated) {
  const index = state.efforts.findIndex(d => d.id === updated.id);
  if (index >= 0) {
    const { ui, classification } = state.efforts[index];
    state.efforts[index] = { ...updated, ui, classification };
    touchRecords();
  }
  state.detailKey = null; render();
}
function staleMessage(error) { return error.status === 409 ? 'Someone (or an agent) changed this effort since you opened it. Close, review the latest revision, and try again.' : error.message; }

function field(label, control, extra) { return el('label', { class: `field ${extra || ''}` }, label, control); }
function area(value, rows = 3) { const t = el('textarea', { rows: String(rows) }); t.value = value; return t; }
function input(value) { const i = el('input', { type: 'text' }); i.value = value; return i; }

function showEdit(doc) {
  const dialog = $('#edit-dialog');
  const f = {
    title: input(doc.title), status: el('select', {}, ...['active', 'handoff', 'complete'].map(v => el('option', { value: v }, v[0].toUpperCase() + v.slice(1)))),
    next: area(doc.next, 3), outcome: area(doc.outcome, 2), work: area(doc.work.join('\n'), 4), blockers: area(doc.blockers.join('\n'), 3),
    processes: area(doc.processes.join('\n'), 2), constraints: area(doc.constraints.join('\n'), 3), exclusions: area(doc.exclusions.join('\n'), 2),
    reason: area('', 2)
  };
  f.status.value = doc.status;
  f.reason.placeholder = 'Recorded in the revision history so agents see why it changed on resume';
  const crit = doc.criteria.map(c => {
    const text = input(c.text); text.setAttribute('aria-label', `Criterion ${c.id}`); text.disabled = c.status === 'retired';
    const retire = el('input', { type: 'checkbox' }); retire.checked = c.status === 'retired'; retire.disabled = c.status === 'retired';
    const row = el('div', { class: `crit-edit ${c.status === 'retired' ? 'retired' : ''}` }, el('span', { class: 'mono' }, c.id), text, el('label', {}, retire, c.status === 'retired' ? 'Retired' : 'Retire'));
    retire.addEventListener('change', () => row.classList.toggle('retired', retire.checked));
    return { c, text, retire, row };
  });
  const added = el('div', { class: 'form-stack' }); added.style.marginTop = '0'; added.style.maxHeight = 'none';
  const addButton = el('button', { type: 'button', class: 'text-button', onclick: () => { const i = input(''); i.placeholder = 'New acceptance criterion'; i.className = 'new-crit'; added.append(el('div', { class: 'crit-edit' }, el('span', { class: 'mono' }, 'new'), i, el('span'))); i.focus(); } }, '+ Add criterion');
  const error = el('p', { class: 'form-error', role: 'alert' });
  const save = el('button', { type: 'submit', class: 'button primary' }, `Save revision ${doc.revision + 1}`);
  const form = el('form', { method: 'dialog' },
    el('div', { class: 'dialog-head' }, el('div', {}, el('span', { class: 'eyebrow' }, `Edit · ${doc.id} · r${doc.revision}`), el('h2', { id: 'edit-title' }, 'Edit effort')), closeButton(dialog)),
    doc.ui.execution?.state === 'running' ? el('p', { class: 'warn' }, `${EffortView.providerLabel(doc)} has an active turn on this effort. Saving bumps the revision; the agent must reconcile on its next update.`) : null,
    el('div', { class: 'form-stack' },
      field('Title', f.title),
      el('div', { class: 'form-grid' }, field('Status', f.status), el('span')),
      field('Next action', f.next, 'accent'),
      field('Outcome', f.outcome),
      el('fieldset', { class: 'group' }, el('legend', {}, 'Acceptance criteria'), el('p', { class: 'note' }, 'Changing a criterion’s text resets it to open and clears its evidence, as a recorded scope change.'), ...crit.map(x => x.row), added, addButton),
      el('div', { class: 'form-grid' }, field(el('span', {}, 'Remaining work ', el('span', { class: 'hint' }, 'one per line')), f.work), field(el('span', {}, 'Blockers ', el('span', { class: 'hint' }, 'one per line')), f.blockers)),
      el('div', { class: 'form-grid' }, field(el('span', {}, 'Constraints ', el('span', { class: 'hint' }, 'one per line')), f.constraints), field(el('span', {}, 'Exclusions ', el('span', { class: 'hint' }, 'one per line')), f.exclusions)),
      field(el('span', {}, 'Recorded processes ', el('span', { class: 'hint' }, 'one per line')), f.processes),
      field('Why are you changing this?', f.reason)),
    error,
    el('div', { class: 'dialog-footer' }, el('span', {}, 'Saved as you, via the dashboard. Agents see it on their next resume.'), el('span', { class: 'choices row' }, el('button', { type: 'button', class: 'button', onclick: () => dialog.close() }, 'Cancel'), save)));
  form.addEventListener('submit', async event => {
    event.preventDefault(); error.textContent = '';
    const data = {};
    if (f.title.value.trim() !== doc.title) data.title = f.title.value.trim();
    if (f.status.value !== doc.status) data.status = f.status.value;
    if (f.next.value.trim() !== doc.next) data.next = f.next.value.trim();
    if (f.outcome.value.trim() !== doc.outcome) data.outcome = f.outcome.value.trim();
    for (const key of ['work', 'blockers', 'processes', 'constraints', 'exclusions']) if (!sameList(lines(f[key].value), doc[key])) data[key] = lines(f[key].value);
    const edits = {}; const retire = [];
    for (const x of crit) {
      if (x.c.status === 'retired') continue;
      if (x.retire.checked) retire.push(x.c.id);
      else if (x.text.value.trim() !== x.c.text) edits[x.c.id] = x.text.value.trim();
    }
    const add = [...added.querySelectorAll('input')].map(i => i.value.trim()).filter(Boolean);
    if (Object.keys(edits).length) data.edit = edits;
    if (retire.length) data.retire = retire;
    if (add.length) data.add = add;
    if (!Object.keys(data).length) { error.textContent = 'Nothing has changed.'; return; }
    if (!f.reason.value.trim()) { error.textContent = 'Add a short reason; it is kept in the history.'; f.reason.focus(); return; }
    data.reason = f.reason.value.trim();
    save.disabled = true;
    try { const result = await post(`/api/efforts/${doc.id}/edit`, { op: opId(), revision: doc.revision, data }); dialog.close(); applyEffort(result.effort); toast(`Saved revision ${result.effort.revision}`); }
    catch (e) { error.textContent = staleMessage(e); }
    finally { save.disabled = false; }
  });
  replace(dialog, form);
  dialog.showModal(); f.title.focus();
}

function showRemove(doc) {
  const dialog = $('#remove-dialog');
  const archived = Boolean(doc.archived);
  const keep = el('input', { type: 'radio', name: 'remove-mode', value: archived ? 'restore' : 'archive' }); keep.checked = true;
  const purge = el('input', { type: 'radio', name: 'remove-mode', value: 'delete' });
  const reason = area('', 2); reason.placeholder = 'Kept in the history (and in the deletion log for permanent deletes)';
  const confirm = el('input', { type: 'text', autocomplete: 'off', spellcheck: 'false', placeholder: doc.id });
  const confirmField = field('Type the effort ID to confirm permanent deletion', confirm); confirmField.hidden = true;
  const error = el('p', { class: 'form-error', role: 'alert' });
  const go = el('button', { type: 'submit', class: 'button primary' }, archived ? 'Restore effort' : 'Archive effort');
  const sync = () => { const del = purge.checked; confirmField.hidden = !del; go.className = `button ${del ? 'danger' : 'primary'}`; go.textContent = del ? 'Delete permanently' : archived ? 'Restore effort' : 'Archive effort'; };
  keep.addEventListener('change', sync); purge.addEventListener('change', sync);
  const form = el('form', { method: 'dialog' },
    el('div', { class: 'dialog-head' }, el('div', {}, el('span', { class: 'eyebrow' }, doc.id), el('h2', { id: 'remove-title' }, archived ? 'Restore or delete this effort?' : 'Remove this effort?')), closeButton(dialog)),
    el('p', { class: 'note' }, `“${doc.title}”`),
    el('div', { class: 'choices', role: 'radiogroup' },
      el('label', { class: 'choice' }, keep, el('span', {}, el('b', {}, archived ? 'Restore' : 'Archive'), el('span', {}, archived ? 'Bring it back into every view and into agents’ workspace lookup.' : 'Hide it from every view, `effort status` and workspace lookup. Restorable from the Archived filter.'))),
      el('label', { class: 'choice danger' }, purge, el('span', {}, el('b', {}, 'Delete permanently'), el('span', {}, `Removes the record, its ${doc.revision} revisions and evidence logs. A full registry backup is written first, which can take about a minute. Cannot be undone from the dashboard.`)))),
    field('Reason', reason), confirmField, error,
    el('div', { class: 'dialog-footer' }, el('span'), el('span', { class: 'choices row' }, el('button', { type: 'button', class: 'button', onclick: () => dialog.close() }, 'Cancel'), go)));
  form.addEventListener('submit', async event => {
    event.preventDefault(); error.textContent = '';
    const mode = purge.checked ? 'delete' : keep.value;
    if (!reason.value.trim()) { error.textContent = 'Add a short reason.'; reason.focus(); return; }
    if (mode === 'delete' && confirm.value.trim() !== doc.id) { error.textContent = `Type ${doc.id} exactly to confirm.`; confirm.focus(); return; }
    go.disabled = true;
    if (mode === 'delete') go.textContent = 'Backing up, then deleting…';
    try {
      const data = mode === 'delete' ? { reason: reason.value.trim(), confirm: confirm.value.trim() } : { reason: reason.value.trim() };
      const result = await post(`/api/efforts/${doc.id}/${mode}`, { op: opId(), revision: doc.revision, data });
      dialog.close();
      if (mode === 'delete') {
        state.efforts = state.efforts.filter(d => d.id !== doc.id);
        state.asks = state.asks.filter(a => a.effort !== doc.id);
        state.selected = null; state.detailKey = null; history.replaceState(null, '', location.pathname);
        touchRecords(); render(); toast(`${doc.id} permanently deleted`);
      }
      else { applyEffort(result.effort); toast(mode === 'archive' ? 'Archived' : 'Restored'); }
    } catch (e) { error.textContent = staleMessage(e); }
    finally { go.disabled = false; sync(); }
  });
  replace(dialog, form);
  sync(); dialog.showModal(); reason.focus();
}

async function moveTo(id, column) {
  const doc = state.efforts.find(d => d.id === id);
  if (!doc || ['attention', 'stale'].includes(column) || doc.status === column) return;
  const label = { active: 'Active', handoff: 'Handoff', complete: 'Complete' }[column];
  if (column === 'complete' && !window.confirm(`Mark “${doc.title}” complete? This skips the agent completion gates and is recorded as your decision.`)) return;
  try {
    const result = await post(`/api/efforts/${doc.id}/edit`, { op: opId(), revision: doc.revision, data: { status: column, reason: `Moved to ${label} on the board` } });
    applyEffort(result.effort); toast(`Moved to ${label}`);
  } catch (e) { toast(staleMessage(e)); load(); }
}

/* Settings: standing instructions, paths, secrets, network */
const SETTINGS_TABS = [['instructions', 'Instructions'], ['paths', 'Paths'], ['secrets', 'Secrets'], ['network', 'Network & access']];
async function showSettings(tab = 'instructions') {
  const dialog = $('#settings-dialog');
  const pane = el('div', { class: 'settings-pane' });
  const tabs = el('div', { class: 'tabs', role: 'tablist' }, ...SETTINGS_TABS.map(([key, label]) => el('button', {
    type: 'button', role: 'tab', class: 'tab', 'aria-selected': String(key === tab), onclick: () => showSettings(key)
  }, label)));
  replace(dialog, el('div', { class: 'dialog-head' }, el('div', {}, el('span', { class: 'eyebrow' }, 'Settings'), el('h2', { id: 'settings-title' }, 'Settings')), closeButton(dialog)), tabs, pane);
  replace(pane, el('div', { class: 'empty' }, el('span', { class: 'spinner' })));
  if (!dialog.open) dialog.showModal();
  if (tab === 'network') return renderNetwork(pane, dialog);
  let data;
  try { data = await api('/api/standing'); } catch (e) { replace(pane, el('p', { class: 'form-error' }, e.message)); return; }
  if (tab === 'instructions') renderInstructions(pane, data);
  if (tab === 'paths') renderPaths(pane, data);
  if (tab === 'secrets') renderSecrets(pane, data);
}
function projectNames() { return [...new Set(state.efforts.map(d => d.ui.project))].sort(); }
function scopePicker(scope) {
  const mode = el('select', { 'aria-label': 'Applies to' }, el('option', { value: 'all' }, 'All projects'), el('option', { value: 'some' }, 'Only some projects'));
  const boxes = projectNames().map(name => { const c = el('input', { type: 'checkbox', value: name }); c.checked = Array.isArray(scope) && scope.includes(name); return { name, c }; });
  const list = el('div', { class: 'scope-list' }, ...boxes.map(b => el('label', {}, b.c, b.name)));
  mode.value = scope === 'all' ? 'all' : 'some';
  const sync = () => { list.hidden = mode.value === 'all'; };
  mode.addEventListener('change', sync); sync();
  return { node: el('div', { class: 'scope' }, mode, list), value: () => mode.value === 'all' ? 'all' : boxes.filter(b => b.c.checked).map(b => b.name) };
}
function categorySelect(categories, value) {
  const s = el('select', { 'aria-label': 'Category' }, ...Object.entries(categories).map(([k, v]) => el('option', { value: k }, v)));
  s.value = value; return s;
}
function lastChange(data, file) {
  const change = (data.changes || []).find(c => c.file === file);
  return change ? el('p', { class: 'note' }, `Last changed ${dateLabel(change.at)} from ${change.source}: ${change.summary}.`) : null;
}
function preview(text) {
  return el('details', { class: 'fold' }, el('summary', {}, icon('chevron'), 'What agents receive'), el('div', { class: 'fold-body' }, el('pre', { class: 'standing-preview' }, text || 'Nothing yet.')));
}

// Starting points for pasted notes; the user reviews both before saving.
function guessCategory(text) {
  const t = text.toLowerCase();
  const rules = [['models', /\b(lower|cheaper|smaller) models?\b|\bhaiku\b|\bsonnet\b|token usage/], ['reporting', /status page|who owns|progress can/], ['workflow', /\bci\/cd\b|\bcommits?\b|\bpull request|\bprs?\b|\bmerge\b|fast lane|review/],
    ['quality', /band-?aid|root cause|\bgat(e|ing)\b|watchdog|cruft|clean up/],
    ['storage', /\/tmp\b|\brepo(s|sitory)?\b|\bclone\b|\/volumes\/|\bdir(ectory)?\b|ssh key/]];
  return (rules.find(([, re]) => re.test(t)) || ['general'])[0];
}
function guessTitle(text) {
  const first = text.split(/(?<=[.!?:])\s|\n/)[0].replace(/[.:!?]+$/, '').trim();
  return first.length > 60 ? first.slice(0, 57).replace(/\s+\S*$/, '') + '…' : first;
}
function renderInstructions(pane, data) {
  const cards = el('div', { class: 'form-stack flat' });
  const rows = [];
  const addCard = (block, focus = false) => {
    const title = input(block.title || ''); title.placeholder = 'Short title, e.g. CI/CD workflow';
    const category = categorySelect(data.categories, block.category || 'general');
    const enabled = el('input', { type: 'checkbox' }); enabled.checked = block.enabled !== false;
    const text = area(block.text || '', 6);
    const scope = scopePicker(block.scope || 'all');
    const row = { id: block.id, title, category, enabled, text, scope };
    const card = el('div', { class: 'block-card' },
      el('div', { class: 'block-top' }, title, category,
        el('label', { class: 'toggle' }, enabled, 'On'),
        el('button', { type: 'button', class: 'icon-button ghost', 'aria-label': 'Move up', title: 'Move up', onclick: () => move(-1) }, '↑'),
        el('button', { type: 'button', class: 'icon-button ghost', 'aria-label': 'Move down', title: 'Move down', onclick: () => move(1) }, '↓'),
        el('button', { type: 'button', class: 'icon-button ghost danger', 'aria-label': 'Remove block', title: 'Remove', onclick: () => { rows.splice(rows.indexOf(row), 1); card.remove(); } }, icon('trash'))),
      text, el('div', { class: 'block-scope' }, el('span', { class: 'note' }, 'Applies to'), scope.node));
    row.card = card;
    const move = delta => { const i = rows.indexOf(row); const j = i + delta; if (j < 0 || j >= rows.length) return; rows.splice(i, 1); rows.splice(j, 0, row); replace(cards, ...rows.map(r => r.card)); };
    rows.push(row); cards.append(card); if (focus) title.focus();
  };
  data.instructions.forEach(b => addCard(b));
  const paste = area('', 4); paste.placeholder = 'Paste your notes here. Each paragraph separated by a blank line becomes its own block; adjust titles and categories after.';
  const error = el('p', { class: 'form-error', role: 'alert' });
  const save = el('button', { type: 'submit', class: 'button primary' }, 'Save instructions');
  const form = el('form', { method: 'dialog' },
    el('p', { class: 'note' }, 'Added to every agent session: the end of `effort resume`, `effort instructions`, and every prompt this dashboard opens. Only this Mac can change them. Keep secret values out of here; use Secrets.'),
    el('details', { class: 'fold' }, el('summary', {}, icon('chevron'), 'Paste from notes'), el('div', { class: 'fold-body' }, paste,
      el('button', { type: 'button', class: 'button', onclick: () => {
        const parts = paste.value.split(/\n\s*\n/).map(x => x.trim()).filter(Boolean);
        parts.forEach(text => addCard({ title: guessTitle(text), text, category: guessCategory(text) }));
        paste.value = ''; if (parts.length) toast(`Added ${parts.length} block${parts.length === 1 ? '' : 's'}; review and save`);
      } }, 'Split into blocks'))),
    lastChange(data, 'instructions.json'),
    cards,
    el('button', { type: 'button', class: 'text-button', onclick: () => addCard({}, true) }, '+ Add block'),
    preview(data.text), error,
    el('div', { class: 'dialog-footer' }, el('span', {}, `${data.instructions.length} saved block${data.instructions.length === 1 ? '' : 's'}`), save));
  form.addEventListener('submit', async event => {
    event.preventDefault(); error.textContent = '';
    const blocks = rows.map(r => ({ ...(r.id ? { id: r.id } : {}), title: r.title.value.trim(), category: r.category.value, text: r.text.value.trim(), scope: r.scope.value(), enabled: r.enabled.checked }));
    save.disabled = true;
    try { const result = await post('/api/standing/instructions', { blocks }); toast('Instructions saved'); renderInstructions(pane, result); }
    catch (e) { error.textContent = e.message; } finally { save.disabled = false; }
  });
  replace(pane, form);
}

function renderPaths(pane, data) {
  const list = el('div', { class: 'form-stack flat' });
  const rows = [];
  const addRow = (entry, focus = false) => {
    const name = input(entry.name || ''); name.placeholder = 'name, e.g. workspaces';
    const path = input(entry.path || ''); path.placeholder = '/path/to/workspace'; path.className = 'mono';
    const description = input(entry.description || ''); description.placeholder = 'What it is for';
    const enabled = el('input', { type: 'checkbox' }); enabled.checked = entry.enabled !== false;
    const scope = scopePicker(entry.scope || 'all');
    const row = { name, path, description, enabled, scope };
    const card = el('div', { class: 'block-card' },
      el('div', { class: 'block-top' }, name, el('label', { class: 'toggle' }, enabled, 'On'),
        el('button', { type: 'button', class: 'icon-button ghost danger', 'aria-label': 'Remove path', onclick: () => { rows.splice(rows.indexOf(row), 1); card.remove(); } }, icon('trash'))),
      path, description, el('div', { class: 'block-scope' }, el('span', { class: 'note' }, 'Applies to'), scope.node));
    rows.push(row); list.append(card); if (focus) name.focus();
  };
  data.paths.forEach(p => addRow(p));
  const error = el('p', { class: 'form-error', role: 'alert' });
  const form = el('form', { method: 'dialog' },
    el('p', { class: 'note' }, 'Named locations agents should know about: workspaces, status pages, token files, key folders. Shown in full to agents; put secret values under Secrets.'),
    lastChange(data, 'paths.json'), list, el('button', { type: 'button', class: 'text-button', onclick: () => addRow({}, true) }, '+ Add path'),
    preview(data.text), error,
    el('div', { class: 'dialog-footer' }, el('span'), el('button', { type: 'submit', class: 'button primary' }, 'Save paths')));
  form.addEventListener('submit', async event => {
    event.preventDefault(); error.textContent = '';
    const paths = rows.map(r => ({ name: r.name.value.trim(), path: r.path.value.trim(), description: r.description.value.trim(), scope: r.scope.value(), enabled: r.enabled.checked }));
    try { const result = await post('/api/standing/paths', { paths }); toast('Paths saved'); renderPaths(pane, result); }
    catch (e) { error.textContent = e.message; }
  });
  replace(pane, form);
}

function renderSecrets(pane, data) {
  const editor = (secret = {}) => {
    const isNew = !secret.name;
    const name = input(secret.name || ''); name.placeholder = 'name, e.g. forgejo-token'; name.disabled = !isNew;
    const category = categorySelect(data.secret_categories, secret.category || 'repo');
    const kind = el('select', { 'aria-label': 'Kind' }, el('option', { value: 'value' }, 'Value in Keychain'), el('option', { value: 'file' }, 'Key file on disk')); kind.value = secret.kind || 'value';
    const value = el('input', { type: 'password', autocomplete: 'new-password', spellcheck: 'false', placeholder: isNew ? 'Paste the value' : (secret.has_value ? 'Stored · leave blank to keep' : 'No value stored yet') });
    const path = input(secret.path || ''); path.placeholder = '~/code/plurx-agent/.ssh-deploy-key'; path.className = 'mono';
    const env = input(secret.env || ''); env.placeholder = 'Optional env var, e.g. FORGEJO_TOKEN';
    const description = input(secret.description || ''); description.placeholder = 'What it unlocks and when to use it';
    const enabled = el('input', { type: 'checkbox' }); enabled.checked = secret.enabled !== false;
    const scope = scopePicker(secret.scope || 'all');
    const valueField = field('Value (write-only)', value); const pathField = field('Key file path', path);
    const sync = () => { valueField.hidden = kind.value !== 'value'; pathField.hidden = kind.value !== 'file'; };
    kind.addEventListener('change', sync); sync();
    const error = el('p', { class: 'form-error', role: 'alert' });
    const form = el('form', { class: 'block-card', method: 'dialog' },
      el('div', { class: 'form-grid' }, field('Name', name), field('Category', category)),
      el('div', { class: 'form-grid' }, field('Kind', kind), field('Environment variable', env)),
      valueField, pathField, field('Description', description),
      el('div', { class: 'block-scope' }, el('label', { class: 'toggle' }, enabled, 'On'), el('span', { class: 'note' }, 'Applies to'), scope.node),
      error,
      el('div', { class: 'choices row' }, el('button', { type: 'button', class: 'button', onclick: () => renderSecrets(pane, data) }, 'Cancel'), el('button', { type: 'submit', class: 'button primary' }, isNew ? 'Add secret' : 'Save')));
    form.addEventListener('submit', async event => {
      event.preventDefault(); error.textContent = '';
      const body = { name: name.value.trim(), category: category.value, kind: kind.value, env: env.value.trim() || null, description: description.value.trim(), scope: scope.value(), enabled: enabled.checked };
      if (kind.value === 'file') body.path = path.value.trim(); else if (value.value) body.value = value.value;
      if (isNew && kind.value === 'value' && !body.value) { error.textContent = 'Paste the value to store.'; return; }
      try { const result = await post('/api/standing/secrets', body); value.value = ''; toast(`${body.name} saved`); renderSecrets(pane, result); }
      catch (e) { error.textContent = e.message; }
    });
    return form;
  };
  const rows = data.secrets.map(s => el('div', { class: 'secret-row' },
    el('span', {}, el('b', { class: 'mono' }, s.name), el('span', { class: 'note' }, ` · ${data.secret_categories[s.category]}${s.env ? ' · $' + s.env : ''}${s.enabled === false ? ' · off' : ''}`),
      el('span', { class: 'secret-desc' }, s.description || '')),
    el('span', { class: `pill ${s.has_value ? 'met' : 'attention'}` }, s.kind === 'file' ? (s.has_value ? 'file found' : 'file missing') : (s.has_value ? 'value stored' : 'no value')),
    el('span', { class: 'choices row' },
      el('button', { type: 'button', class: 'text-button', onclick: e => { e.currentTarget.closest('.secret-row').replaceWith(editor(s)); } }, 'Edit'),
      el('button', { type: 'button', class: 'text-button', onclick: async () => {
        if (!window.confirm(`Delete ${s.name}${s.kind === 'value' ? ' and its stored value' : ''}? Agents will no longer be told about it.`)) return;
        try { renderSecrets(pane, await post(`/api/standing/secrets/${s.name}/delete`, {})); toast(`${s.name} deleted`); } catch (err) { toast(err.message); }
      } }, 'Delete'))));
  const addSlot = el('div');
  replace(pane, el('div', { class: 'form-stack flat' },
    el('p', { class: 'note' }, 'Values are kept in your macOS login Keychain and are never shown, sent to other devices, or put in prompts. Agents are told each secret’s name and purpose and pass it to programs through the environment (`effort secret run --env VAR=NAME -- command`) or stdin, never as a command-line argument. SSH keys and other key files stay where they are; register their path. Values are limited to 2048 bytes.'),
    lastChange(data, 'secrets.json'),
    ...(rows.length ? rows : [el('p', { class: 'note' }, 'No secrets yet.')]),
    addSlot,
    el('button', { type: 'button', class: 'text-button', onclick: () => replace(addSlot, editor()) }, '+ Add secret'),
    preview(data.text)));
}

function ciFleetSettings(connected, lastSeen) {
  const controls = el('div');
  const issued = el('div', { role: 'status' });
  const keyAction = async (action, button) => {
    if ((connected || action === 'revoke') &&
        !window.confirm(action === 'revoke' ? 'Revoke the CI Fleet integration key?' : 'Replace the current CI Fleet integration key?')) return;
    button.disabled = true;
    try {
      const result = await post(`/api/integrations/ci-fleet/${action}`, {});
      connected = result.configured;
      lastSeen = null;
      replace(issued);
      if (result.token) issued.append(el('div', {},
        el('p', { class: 'note' }, 'Save this key in the CI Fleet collector token file. Effort shows it once.'),
        el('input', { type: 'text', value: result.token, readonly: true, 'aria-label': 'CI Fleet integration key' }),
        el('button', { type: 'button', class: 'text-button', onclick: () => copy(result.token) }, 'Copy key')));
      renderControls();
    } catch (error) {
      toast(error.message);
      button.disabled = false;
    }
  };
  const renderControls = () => replace(controls, el('div', { class: 'choices row' },
    el('span', { class: 'note' }, lastSeen ? `Last report ${dateLabel(lastSeen)}` : connected ? 'Key issued' : 'No key issued'),
    el('button', { type: 'button', class: 'button', onclick: event => keyAction('rotate', event.currentTarget) }, connected ? 'Replace key' : 'Create key'),
    connected ? el('button', { type: 'button', class: 'text-button', onclick: event => keyAction('revoke', event.currentTarget) }, 'Revoke key') : null));
  renderControls();
  return el('fieldset', { class: 'group' }, el('legend', {}, 'CI Fleet'),
    el('p', { class: 'note' }, 'This key grants CI Fleet read access to PR effort associations. People still pair their devices to view effort details.'),
    controls, issued);
}

async function renderNetwork(pane, dialog) {
  let view;
  try { view = await api('/api/settings'); } catch (e) { replace(pane, el('p', { class: 'form-error' }, e.message)); return; }
  const saved = view.saved;
  const loop = el('input', { type: 'radio', name: 'net-mode', value: 'loopback' }); loop.checked = saved.mode === 'loopback';
  const lan = el('input', { type: 'radio', name: 'net-mode', value: 'lan' }); lan.checked = saved.mode === 'lan';
  const port = el('input', { type: 'number', min: '1024', max: '65535' }); port.value = saved.port;
  const staleHours = el('input', { type: 'number', min: '0.25', max: '720', step: '0.25' }); staleHours.value = view.registry?.stale_hours ?? 3;
  const accountSelect = (accounts, value, none) => {
    const select = el('select', {}, el('option', { value: '' }, none), ...accounts.map(a => el('option', { value: a.account }, a.name)));
    select.value = value || '';
    return select;
  };
  const desktopAccount = accountSelect(view.accounts, view.registry.claude_desktop_account, 'Not marked');
  // The marked account stays listed while its profile is signed out, so saving something else does not clear it.
  const cliAccount = accountSelect(view.accounts.filter(a => a.terminal || a.account === view.registry.claude_cli_account), view.registry.claude_cli_account, 'Not marked');
  const nets = input(saved.allowed_networks.join(', ')); nets.placeholder = 'Empty = any private address (e.g. 192.168.1.0/24)';
  const names = input(saved.hostnames.join(', ')); names.placeholder = 'Optional extra names, e.g. studio.lan';
  const error = el('p', { class: 'form-error', role: 'alert' });
  const role = el('select', {}, el('option', { value: 'viewer' }, 'Viewer · read only'), el('option', { value: 'editor' }, 'Editor · can edit and delete'));
  const codeBox = el('div');
  const devices = el('div');
  const renderDevices = list => replace(devices, ...(list.length ? list.map(d => {
    const sel = el('select', { 'aria-label': `Role for ${d.name}` }, el('option', { value: 'viewer' }, 'Viewer'), el('option', { value: 'editor' }, 'Editor')); sel.value = d.role;
    sel.addEventListener('change', async () => { try { renderDevices((await post(`/api/devices/${d.id}/role`, { role: sel.value })).devices); toast('Role updated'); } catch (e) { toast(e.message); } });
    return el('div', { class: 'device-row' }, el('span', {}, el('b', {}, d.name), el('span', { class: 'mono' }, `paired ${dateLabel(d.created_at)} · seen ${dateLabel(d.last_seen)}`)), sel,
      el('button', { type: 'button', class: 'text-button', onclick: async () => { if (!window.confirm(`Revoke ${d.name}? It will need a new code to reconnect.`)) return; try { renderDevices((await post(`/api/devices/${d.id}/revoke`, {})).devices); toast('Device revoked'); } catch (e) { toast(e.message); } } }, 'Revoke'));
  }) : [el('p', { class: 'note' }, 'No devices paired yet.')]));
  renderDevices(view.devices);
  const running = view.running;
  const form = el('form', { method: 'dialog' },
    el('div', { class: 'form-stack' },
      el('fieldset', { class: 'group' }, el('legend', {}, 'Registry'),
        field(el('span', {}, 'Stale after (hours) ', el('span', { class: 'hint' }, 'active or handoff efforts with no registry write for this long show as Stale')), staleHours)),
      el('fieldset', { class: 'group' }, el('legend', {}, 'Claude accounts'),
        el('p', { class: 'note' }, 'Continue uses these to open the right app for an account. Marking an account does not sign it in.'),
        el('div', { class: 'form-grid' }, field('Claude desktop app', desktopAccount), field('Claude Code in a terminal', cliAccount))),
      el('fieldset', { class: 'group' }, el('legend', {}, 'Listen on'),
        el('div', { class: 'choices row' },
          el('label', { class: 'choice' }, loop, el('span', {}, el('b', {}, 'This Mac only'), el('span', { class: 'mono' }, '127.0.0.1'))),
          el('label', { class: 'choice' }, lan, el('span', {}, el('b', {}, 'Local network'), el('span', { class: 'mono' }, `all interfaces · ${view.addresses.join(', ') || 'no LAN address found'}`)))),
        el('div', { class: 'form-grid' }, field('Port', port), field('Allowed networks (CIDR, comma-separated)', nets)),
        field('Extra host names', names),
        running.mode === 'lan' && view.urls.length ? el('div', {}, el('div', { class: 'eyebrow' }, 'Reachable at'), el('div', { class: 'url-list' }, ...view.urls.map(u => el('button', { type: 'button', class: 'ev', onclick: () => copy(u) }, u)))) : null,
        el('p', { class: 'warn' }, 'LAN traffic is plain HTTP: device tokens and registry content cross your network unencrypted. Use only on a network you trust. This Mac (127.0.0.1) is always the owner and never needs pairing.')),
      el('fieldset', { class: 'group' }, el('legend', {}, 'Paired devices'),
        el('p', { class: 'note' }, 'Other devices enter a one-time code (valid 5 minutes, 5 attempts) and receive a revocable token.'),
        el('div', { class: 'choices row' }, field('New device role', role), el('span', {}, el('button', { type: 'button', class: 'button', onclick: async () => {
          try { const c = await post('/api/pairing', { role: role.value }); replace(codeBox, el('div', { class: 'code-box' }, el('span', { class: 'code' }, c.code), el('span', { class: 'note' }, `Enter on the other device within 5 minutes. Role: ${c.role}.`))); }
          catch (e) { toast(e.message); }
        } }, 'Pair a device'))),
        codeBox, devices),
      ciFleetSettings(view.ci_fleet_configured, view.ci_fleet_last_seen)),
    error,
    el('div', { class: 'dialog-footer' }, el('span', {}, `Running: ${running.mode === 'lan' ? 'local network' : 'this Mac only'} on port ${running.port}`), el('span', { class: 'choices row' }, el('button', { type: 'button', class: 'button', onclick: () => dialog.close() }, 'Close'), el('button', { type: 'submit', class: 'button primary' }, 'Save'))));
  form.addEventListener('submit', async event => {
    event.preventDefault(); error.textContent = '';
    const body = { mode: lan.checked ? 'lan' : 'loopback', port: Number(port.value), allowed_networks: nets.value.split(',').map(x => x.trim()).filter(Boolean), hostnames: names.value.split(',').map(x => x.trim()).filter(Boolean) };
    try {
      const hours = Number(staleHours.value);
      const changes = {};
      if (hours !== view.registry.stale_hours) changes.stale_hours = hours;
      if (desktopAccount.value !== (view.registry.claude_desktop_account || '')) changes.claude_desktop_account = desktopAccount.value;
      if (cliAccount.value !== (view.registry.claude_cli_account || '')) changes.claude_cli_account = cliAccount.value;
      if (Object.keys(changes).length) { await post('/api/config', changes); load(); }
      const result = await post('/api/settings', body);
      if (result.restart) {
        replace(dialog, el('div', { class: 'empty' }, el('span', { class: 'spinner' }), el('h2', {}, 'Restarting the dashboard…'), el('p', {}, `Reconnecting at ${result.url}`)));
        const until = Date.now() + 20000;
        const poll = async () => { try { const r = await fetch(result.url + 'api/session', { cache: 'no-store' }); if (r.ok) { location.href = result.url; return; } } catch (_) { /* Not up yet. */ } if (Date.now() < until) setTimeout(poll, 700); else replace(dialog, el('p', { class: 'form-error' }, `The dashboard did not come back at ${result.url}. Check the service log on the external drive.`)); };
        setTimeout(poll, 1200);
      } else { toast('Settings saved'); dialog.close(); }
    } catch (e) { error.textContent = e.message; }
  });
  replace(pane, form);
}
$('#open-settings').addEventListener('click', () => showSettings());

/* Asks, groups and effort links */
const ASK_KINDS = { decision: 'Decision', approval: 'Approval', action: 'Action', info: 'Info' };
const ACTION_CHOICES = [
  { id: 'done', label: 'Done', consequence: 'I carry on as if it is finished.' },
  { id: 'wont', label: 'Won’t do', consequence: 'I drop it and plan without it.' },
  { id: 'agent', label: 'You do it', consequence: 'I do it myself after all.' }
];
const LINK_WORDS = { blocks: ['Blocks', 'Blocked by'], 'slice-of': ['Slice of', 'Has slice'], follows: ['Follows', 'Followed by'], related: ['Related to', 'Related to'] };
const askPending = a => a.status === 'open' || a.status === 'defaulted';
const askBlocksWork = a => a.status === 'open' && a.blocking;
const askIsNotice = a => !askBlocksWork(a) && (askPending(a) || (a.status === 'answered' && !a.acknowledged && !a.closed_with_effort));
function liveAsks() {
  const active = new Set(state.efforts.filter(doc => doc.status !== 'complete' && !doc.archived).map(doc => doc.id));
  return state.asks.filter(a => active.has(a.effort) && a.effort_status !== 'complete');
}
function who(x) { return !x ? 'agent' : typeof x === 'string' ? x : x.label || x.provider || 'agent'; }
function ago(date, now = Date.now()) { const a = age(date, now); return a === 'now' ? 'just now' : `${a} ago`; }
function pluralize(n, word) { return `${n} ${word}${n === 1 ? '' : 's'}`; }

function touchRecords() {
  const sig = JSON.stringify([state.asks, state.groups, state.groupLinks]);
  if (sig !== state.recordsSig) { state.recordsSig = sig; state.recordsVer++; }
  const waiting = liveAsks().filter(askBlocksWork);
  const badge = $('#asks-count');
  badge.hidden = !waiting.length; badge.textContent = String(waiting.length);
  badge.title = `${pluralize(waiting.length, 'blocking ask')}`;
  document.title = waiting.length ? `(${waiting.length}) Effort registry` : 'Effort registry';
}
function applyGroups(data) {
  state.groups = data.groups; state.groupLinks = data.links; state.linkKinds = data.link_kinds || state.linkKinds;
  state.hierarchy = EffortView.hierarchy(data.links);
  state.linksLoaded = true;
  touchRecords();
}
async function loadRecords() {
  try { state.asks = (await api('/api/asks')).asks; } catch (_) { /* Asks are optional context. */ }
  try { applyGroups(await api('/api/groups')); } catch (_) { touchRecords(); }
}
async function refreshRecords() { await loadRecords(); render(); load(); }
function goToEffort(id) {
  const doc = state.efforts.find(d => d.id === id);
  state.view = 'list'; prefs.set('view', 'list'); resetFilters(); state.filter = doc?.archived ? 'archived' : 'all';
  render(); select(id, true);
}
function openRelative(doc) {
  if (state.view !== 'list' || !filtered().some(d => d.id === doc.id)) {
    state.view = 'list'; prefs.set('view', 'list'); resetFilters();
    state.filter = doc.archived ? 'archived' : 'all';
  }
  if (state.group === 'parent') {
    const parents = state.hierarchy.parents.get(doc.id) || [];
    for (const id of [doc.id, ...parents.map(link => link.target)]) state.collapsed.delete(`parent:${id}`);
  } else if (state.group !== 'none') {
    state.collapsed.delete(`${state.group}:${groupDocs([doc])[0].key}`);
  }
  prefs.set('collapsed', [...state.collapsed]);
  state.selected = doc.id;
  renderNavigation();
  renderList();
  renderSelectionBar();
  select(doc.id, true);
  const detail = $('#detail');
  detail.scrollTop = 0;
  detail.focus({ preventScroll: true });
  if (window.innerWidth > 900) document.querySelector(`#effort-list [data-id="${doc.id}"]`)?.scrollIntoView({ block: 'nearest' });
}
function openGroup(id) { state.view = 'groups'; prefs.set('view', 'groups'); state.expandedGroups.add(id); state.uiVer++; render(); document.querySelector(`[data-group="${id}"]`)?.scrollIntoView({ block: 'nearest' }); }
function writeError(error) { return error.status === 409 ? 'This changed since it was loaded. The latest version is now shown; check it and try again.' : error.message; }
function asksFlag(d) {
  const n = d.status === 'complete' || d.archived ? 0 : d.ui?.asks?.blocking;
  return n ? el('span', { class: 'ask-flag blocking' }, pluralize(n, 'blocking ask')) : null;
}

/* Ask component, shared by the Asks view and the effort pane */
function choicesFor(a) {
  if (a.kind === 'action') return ACTION_CHOICES.map(c => ({ ...c, consequence: a.options?.find(o => o.id === c.id)?.consequence || c.consequence }));
  return a.options || [];
}
function optionLabel(a, id) { return choicesFor(a).find(c => c.id === id)?.label || id; }
function recommendedPath(a, choice = a.recommendation) {
  return choice && (choice.path || optionLabel(a, choice.option));
}
const askDeadlineFormat = new Intl.DateTimeFormat('en-US', {
  month: 'short', day: 'numeric', hour: 'numeric', minute: '2-digit', timeZoneName: 'short'
});
function deadlineText(a) {
  return a.status === 'open' && a.expires_at
    ? `Recommendation takes effect ${askDeadlineFormat.format(new Date(a.expires_at))}`
    : null;
}
function answerSummary(a) {
  if (!a.answer) return null;
  return el('p', { class: 'ask-answer' }, el('b', {}, a.answer.option ? optionLabel(a, a.answer.option) : 'Answered'), a.answer.overrides ? pill('Overrides the default', 'handoff') : null,
    a.answer.text ? ` · ${a.answer.text}` : '', el('span', { class: 'note' }, ` · ${who(a.answer.by)} · ${dateLabel(a.answer.at)}${a.acknowledged ? ' · picked up' : ' · not picked up yet'}`));
}
function askForm(a) {
  const n = ++askForm.count;
  const draft = state.askDrafts[a.id] || (state.askDrafts[a.id] = {});
  const info = a.kind === 'info';
  const choices = info ? [] : choicesFor(a);
  if (!info && draft.option === undefined && a.status === 'defaulted' && a.decided) draft.option = a.decided.option;
  const error = el('p', { class: 'form-error', role: 'alert' });
  const go = el('button', { type: 'submit', class: 'button primary' }, 'Answer');
  const sync = () => {
    go.textContent = !info && a.status === 'defaulted' && draft.option ? (draft.option === a.decided?.option ? 'Answer — confirm decision' : 'Answer — override decision') : 'Answer';
  };
  const radios = choices.map(c => {
    const radio = el('input', { type: 'radio', name: `ask-${n}`, value: c.id }); radio.checked = draft.option === c.id;
    radio.addEventListener('change', () => { draft.option = c.id; sync(); });
    const recommended = a.recommendation?.option === c.id;
    return el('label', { class: 'ask-choice' }, radio, el('span', { class: 'ask-choice-body' },
      el('span', { class: 'ask-choice-label' }, el('b', {}, c.label), recommended ? pill('Recommended', 'met') : null, a.status === 'defaulted' && a.decided?.option === c.id ? pill('Selected') : null),
      c.consequence ? el('span', { class: 'ask-consequence' }, c.consequence) : null,
      recommended && a.recommendation.why ? el('span', { class: 'ask-why' }, `Why: ${a.recommendation.why}`) : null));
  });
  const text = el('textarea', { rows: info ? '3' : '2', placeholder: info ? 'Type the answer' : 'Add a note for the agent (optional)', 'aria-label': info ? 'Your answer' : 'Note (optional)' });
  text.value = draft.text || '';
  text.addEventListener('input', () => { draft.text = text.value; });
  const form = el('form', { class: 'ask-form' },
    radios.length ? el('div', { class: 'ask-choices', role: 'radiogroup', 'aria-label': 'Options' }, ...radios) : null,
    el('label', { class: 'field' }, info ? 'Your answer' : 'Note (optional)', text), error,
    el('div', { class: 'ask-submit' }, go));
  form.addEventListener('submit', async event => {
    event.preventDefault(); error.textContent = '';
    const data = {};
    if (info) { if (!text.value.trim()) { error.textContent = 'Type an answer first.'; text.focus(); return; } data.text = text.value.trim(); }
    else { if (!draft.option) { error.textContent = 'Choose an option first.'; return; } data.option = draft.option; if (text.value.trim()) data.text = text.value.trim(); }
    go.disabled = true;
    try { await post(`/api/asks/${a.id}/answer`, { op: opId(), revision: a.revision, data }); delete state.askDrafts[a.id]; toast('Answer sent'); await refreshRecords(); }
    catch (e) { error.textContent = writeError(e); if (e.status === 409) { toast(writeError(e)); await refreshRecords(); } }
    finally { go.disabled = false; }
  });
  sync();
  return form;
}
askForm.count = 0;
function askStatusPill(a) {
  return { open: null, defaulted: pill(a.decided?.source === 'expiry' ? 'Recommendation selected' : 'Decided'), answered: pill(a.acknowledged ? 'Answered' : 'Answered · not picked up', 'met'), withdrawn: pill('Withdrawn'), superseded: pill('Superseded') }[a.status];
}
function askNode(a, { showEffort = true, titleInSummary = false } = {}) {
  const pending = askPending(a);
  const optionsReadOnly = () => el('ul', { class: 'ask-readonly' }, ...choicesFor(a).map(c => el('li', {}, el('b', {}, c.label), a.recommendation?.option === c.id ? pill('Recommended', 'met') : null, c.consequence ? ` — ${c.consequence}` : '')));
  return el('article', { class: `ask ${a.status === 'open' && a.blocking ? 'blocking' : ''}`, 'data-ask': a.id, id: showEffort || titleInSummary ? null : `ask-${a.id}`, tabindex: showEffort || titleInSummary ? null : '-1' },
    el('div', { class: 'ask-meta' },
      pill(ASK_KINDS[a.kind] || a.kind), a.status === 'open' && a.blocking ? pill('Blocking', 'attention') : null, titleInSummary ? null : askStatusPill(a),
      showEffort ? el('button', { type: 'button', class: 'ask-effort', title: 'Open this effort in the list', onclick: () => goToEffort(a.effort) }, el('span', { class: 'mono' }, a.effort), a.effort_title) : null,
      el('span', { class: 'age', title: dateLabel(a.asked_at) }, `asked ${ago(a.asked_at)}`)),
    titleInSummary ? null : el('h4', { class: 'ask-question' }, a.question),
    a.status === 'defaulted' && a.decided ? el('p', { class: 'ask-decided' }, el('b', {}, recommendedPath(a, a.decided)), a.decided.why ? ` — ${a.decided.why}` : '', el('span', { class: 'note' }, ` · ${who(a.decided.by)} · ${dateLabel(a.decided.at)}`)) : null,
    a.kind === 'action' && a.done_when ? el('p', { class: 'ask-done-when' }, el('span', { class: 'eyebrow' }, 'Done when'), ' ', a.done_when) : null,
    a.context ? el('p', { class: 'ask-context prose' }, a.context) : null,
    a.references?.length ? el('ul', { class: 'ask-refs' }, ...a.references.map(r => el('li', {}, el('button', { type: 'button', class: 'ref', title: 'Copy reference', onclick: () => copy(r) }, r)))) : null,
    a.status === 'open' && a.recommendation ? el('p', { class: 'ask-deadline note' },
      el('strong', {}, 'Recommended path '), recommendedPath(a), deadlineText(a) ? ' · ' + deadlineText(a) : '') : null,
    pending ? (state.session.can_edit ? askForm(a) : el('div', {}, a.kind === 'info' ? null : optionsReadOnly(), el('p', { class: 'note' }, 'This device can read asks but not answer them.'))) : answerSummary(a),
    a.asked_by?.label ? el('p', { class: 'note ask-by' }, `Asked by ${a.asked_by.label}${a.asked_by.provider ? ` (${a.asked_by.provider})` : ''}`) : null);
}

/* Asks view */
function noticeNode(a, { showEffort = true, opened = false } = {}) {
  const key = `notice:${a.id}`;
  const node = el('details', { class: 'ask-notice', id: showEffort ? null : `ask-${a.id}`, tabindex: showEffort ? null : '-1',
    open: opened || state.askSections[key] ? 'open' : null },
  el('summary', {}, icon('chevron'), el('strong', {}, a.question), askStatusPill(a)),
  askNode(a, { showEffort, titleInSummary: true }));
  node.addEventListener('toggle', () => { state.askSections[key] = node.open; });
  return node;
}

function asksViewNode() {
  const notices = state.askTab === 'notices';
  const items = liveAsks().filter(notices ? askIsNotice : askBlocksWork).sort((x, y) =>
    notices ? y.updated_at.localeCompare(x.updated_at) : x.asked_at.localeCompare(y.asked_at));
  const tabs = el('nav', { class: 'segmented', 'aria-label': 'Asks views' },
    ...[['blocking', 'Needs you'], ['notices', 'Notices']].map(([value, label]) =>
      el('button', { type: 'button', 'aria-pressed': String(state.askTab === value), 'data-ask-tab': value,
        onclick: () => {
          state.askTab = value;
          renderRecordView(true);
          document.querySelector(`[data-ask-tab="${value}"]`)?.focus();
        } }, label)));
  const wrap = el('div', { class: 'asks-view' }, el('div', { class: 'view-toolbar' }, tabs));
  if (!items.length) {
    wrap.append(el('div', { class: 'empty compact' }, el('h3', {}, notices ? 'No notices.' : 'No work is waiting on you.')));
    return wrap;
  }
  const grouped = new Map();
  for (const ask of items) {
    const key = EffortView.groupKey(ask);
    if (!grouped.has(key)) grouped.set(key, { key, title: EffortView.groupTitle(ask), asks: [] });
    grouped.get(key).asks.push(ask);
  }
  for (const group of EffortView.orderGroups([...grouped.values()])) {
    wrap.append(el('section', { class: 'ask-subgroup' }, el('h2', {class: 'ask-subhead'}, group.title),
      ...group.asks.map(ask => notices ? noticeNode(ask) : askNode(ask))));
  }
  return wrap;
}

/* Groups view */
async function changeMembers(group, action, ids) {
  try {
    const result = await post(`/api/groups/${group.id}/${action}`, { op: opId(), revision: group.revision, data: { efforts: ids } });
    applyGroups(result); render(); toast(action === 'add' ? 'Added to group' : 'Removed from group'); load();
  } catch (e) { toast(writeError(e)); await refreshRecords(); }
}
function showChildren(parent) {
  const dialog = $('#children-dialog');
  const links = state.hierarchy.children.get(parent.id) || [];
  const selected = new Set(links.map(link => link.source));
  const excluded = EffortView.ancestors(parent.id, state.hierarchy.parents);
  const byId = new Map(state.efforts.map(d => [d.id, d]));
  const available = state.efforts.filter(d => !d.archived && !excluded.has(d.id) && !selected.has(d.id))
    .sort((a, b) => a.title.localeCompare(b.title));
  const candidates = [...links.map(link => byId.get(link.source) || { id: link.source, title: link.source }), ...available];
  const picks = candidates.map(d => {
    const input = el('input', { type: 'checkbox', value: d.id, checked: selected.has(d.id) ? 'checked' : null });
    const label = el('label', { class: 'child-picker' }, input,
      el('span', {}, d.title, el('small', { class: 'mono' }, d.id)), d.status ? pill(statusLabel(d), d.status) : null);
    return { input, label, words: `${d.title} ${d.id}`.toLocaleLowerCase() };
  });
  const empty = el('p', { class: 'note', hidden: picks.length ? 'hidden' : null }, picks.length ? 'No matching efforts.' : 'No eligible efforts.');
  const search = available.length ? el('input', { class: 'child-search', type: 'search', placeholder: 'Find an effort…', 'aria-label': 'Find an effort' }) : null;
  search?.addEventListener('input', () => {
    const query = search.value.trim().toLocaleLowerCase();
    for (const pick of picks) pick.label.hidden = !pick.words.includes(query);
    empty.hidden = picks.some(pick => !pick.label.hidden);
  });

  const error = el('p', { class: 'form-error', role: 'alert' });
  const close = closeButton(dialog);
  const cancel = el('button', { type: 'button', class: 'button', onclick: () => dialog.close() }, 'Cancel');
  const save = el('button', { type: 'submit', class: 'button primary', disabled: !picks.length ? 'disabled' : null }, 'Save links');
  const form = el('form', { method: 'dialog' },
    el('div', { class: 'dialog-head' }, el('div', {}, el('span', { class: 'eyebrow' }, parent.title),
      el('h2', { id: 'children-title' }, 'Manage child efforts')), close),
    el('p', { class: 'note' }, 'Choose which efforts belong under this parent. Removing a link keeps the effort in the registry.'),
    search, el('div', { class: 'child-picker-list' }, ...picks.map(p => p.label), empty), error,
    el('div', { class: 'dialog-footer' }, cancel, save));
  form.addEventListener('submit', async event => {
    event.preventDefault();
    if (save.disabled) return;
    error.textContent = '';
    save.disabled = cancel.disabled = close.disabled = true;
    dialog.dataset.saving = 'true';
    try {
      applyGroups(await post(`/api/effort-children/${parent.id}`, {
        expected_links: links.map(link => link.id),
        children: picks.filter(p => p.input.checked).map(p => p.input.value)
      }));
      dialog.close();
      render();
      toast('Child links saved');
    } catch (e) {
      error.textContent = e.message;
      if (e.status === 409) await refreshRecords();
    } finally {
      delete dialog.dataset.saving;
      save.disabled = cancel.disabled = close.disabled = false;
    }
  });
  replace(dialog, form);
  dialog.showModal();
  dialog.focus();
}
$('#children-dialog').addEventListener('cancel', event => { if (event.currentTarget.dataset.saving) event.preventDefault(); });

function showGroupForm(group) {
  const dialog = $('#edit-dialog');
  const title = input(group?.title || ''); const goal = area(group?.goal || '', 2); const notes = area((group?.notes || []).join('\n'), 4);
  const error = el('p', { class: 'form-error', role: 'alert' });
  const save = el('button', { type: 'submit', class: 'button primary' }, group ? 'Save group' : 'Create group');
  const form = el('form', { method: 'dialog' },
    el('div', { class: 'dialog-head' }, el('div', {}, el('span', { class: 'eyebrow' }, group ? `Edit · ${group.id} · r${group.revision}` : 'New group'), el('h2', { id: 'edit-title' }, group ? 'Edit group' : 'Create a group')), closeButton(dialog)),
    el('div', { class: 'form-stack' }, field('Title', title), field('Goal', goal),
      field(el('span', {}, 'Standing notes ', el('span', { class: 'hint' }, 'one per line; shown to every member’s agent on resume')), notes)),
    error, el('div', { class: 'dialog-footer' }, el('span', {}, group ? '' : 'Add members from the group once it exists.'), el('span', { class: 'choices row' }, el('button', { type: 'button', class: 'button', onclick: () => dialog.close() }, 'Cancel'), save)));
  form.addEventListener('submit', async event => {
    event.preventDefault(); error.textContent = '';
    if (!title.value.trim() || !goal.value.trim()) { error.textContent = 'A title and a goal are required.'; return; }
    const data = {};
    if (group) {
      if (title.value.trim() !== group.title) data.title = title.value.trim();
      if (goal.value.trim() !== group.goal) data.goal = goal.value.trim();
      if (!sameList(lines(notes.value), group.notes)) data.notes = lines(notes.value);
      if (!Object.keys(data).length) { error.textContent = 'Nothing has changed.'; return; }
    } else { data.title = title.value.trim(); data.goal = goal.value.trim(); if (lines(notes.value).length) data.notes = lines(notes.value); }
    save.disabled = true;
    try {
      const result = await post(group ? `/api/groups/${group.id}/edit` : '/api/groups', { op: opId(), ...(group ? { revision: group.revision } : {}), data });
      dialog.close(); state.expandedGroups.add(result.group.id); state.uiVer++; applyGroups(result); render(); toast(group ? 'Group saved' : 'Group created'); load();
    } catch (e) { error.textContent = writeError(e); } finally { save.disabled = false; }
  });
  replace(dialog, form); dialog.showModal(); title.focus();
}
function showGroupArchive(group) {
  const dialog = $('#remove-dialog'); const restoring = group.status !== 'active';
  const reason = area('', 2); reason.placeholder = 'Kept in the group’s history';
  const error = el('p', { class: 'form-error', role: 'alert' });
  const go = el('button', { type: 'submit', class: 'button primary' }, restoring ? 'Restore group' : 'Archive group');
  const form = el('form', { method: 'dialog' },
    el('div', { class: 'dialog-head' }, el('div', {}, el('span', { class: 'eyebrow' }, group.id), el('h2', { id: 'remove-title' }, restoring ? 'Restore this group?' : 'Archive this group?')), closeButton(dialog)),
    el('p', { class: 'note' }, `“${group.title}”. ${restoring ? 'It returns to listings.' : 'It is hidden from listings; its members are not changed.'}`),
    field('Reason', reason), error,
    el('div', { class: 'dialog-footer' }, el('span'), el('span', { class: 'choices row' }, el('button', { type: 'button', class: 'button', onclick: () => dialog.close() }, 'Cancel'), go)));
  form.addEventListener('submit', async event => {
    event.preventDefault(); error.textContent = '';
    if (!reason.value.trim()) { error.textContent = 'Add a short reason.'; reason.focus(); return; }
    go.disabled = true;
    try { applyGroups(await post(`/api/groups/${group.id}/${restoring ? 'restore' : 'archive'}`, { op: opId(), revision: group.revision, data: { reason: reason.value.trim() } })); dialog.close(); render(); toast(restoring ? 'Group restored' : 'Group archived'); load(); }
    catch (e) { error.textContent = writeError(e); } finally { go.disabled = false; }
  });
  replace(dialog, form); dialog.showModal(); reason.focus();
}
function memberRow(group, m, editable) {
  const flags = [m.stale ? pill('Stale', 'stale') : null, m.archived ? pill('Archived') : null,
    m.asks_blocking ? el('span', { class: 'ask-flag blocking' }, pluralize(m.asks_blocking, 'blocking ask')) : null,
    m.pull_requests.length ? el('span', { class: 'note' }, pluralize(m.pull_requests.length, 'PR')) : null];
  return el('div', { class: 'member-row' },
    el('button', { type: 'button', class: 'member-main', title: 'Open this effort in the list', onclick: () => goToEffort(m.id) },
      el('span', { class: 'mono' }, m.id), el('span', { class: 'member-title' }, m.title), pill(m.status[0].toUpperCase() + m.status.slice(1), m.status),
      el('span', { class: 'mono member-criteria', title: 'Criteria met' }, `${m.criteria_met}/${m.criteria_total}`), el('span', { class: 'member-flags' }, ...flags)),
    editable ? el('button', { type: 'button', class: 'text-button', 'aria-label': `Remove ${m.id} from ${group.title}`, onclick: () => changeMembers(group, 'remove', [m.id]) }, 'Remove') : null);
}
function groupItem(g) {
  const open = state.expandedGroups.has(g.id);
  const editable = state.session.can_edit && g.status === 'active';
  const counts = [el('span', {}, `${g.complete}/${g.total} complete`), el('span', {}, `${g.criteria_met}/${g.criteria_total} criteria`),
    g.stale ? pill(`${g.stale} stale`, 'stale') : null,
    g.asks_blocking ? el('span', { class: 'ask-flag blocking' }, pluralize(g.asks_blocking, 'blocking ask')) : null,
    g.pull_requests.length ? el('span', {}, pluralize(g.pull_requests.length, 'PR')) : null];
  const head = el('button', { type: 'button', class: 'group-item-head', 'aria-expanded': String(open), onclick: () => { open ? state.expandedGroups.delete(g.id) : state.expandedGroups.add(g.id); state.uiVer++; renderList(true); } },
    icon('chevron'), el('span', { class: 'gi-main' }, el('span', { class: 'gi-title' }, el('strong', {}, g.title), g.status !== 'active' ? pill('Archived') : null), el('span', { class: 'gi-goal' }, g.goal)),
    el('span', { class: 'gi-counts' }, ...counts));
  const item = el('section', { class: 'group-item', 'data-group': g.id }, head);
  if (!open) return item;
  const body = el('div', { class: 'group-body' });
  if (g.notes.length) body.append(el('div', {}, el('div', { class: 'eyebrow' }, 'Standing notes'), listNode(g.notes)));
  body.append(el('div', {}, el('div', { class: 'eyebrow' }, `Members · ${g.total}`), ...(g.members.length ? g.members.map(m => memberRow(g, m, editable)) : [el('p', { class: 'note' }, 'No members yet.')])));
  if (editable) {
    const mine = new Set(g.members.map(m => m.id));
    const candidates = state.efforts.filter(d => !d.archived && !mine.has(d.id)).sort((a, b) => a.title.localeCompare(b.title));
    const pick = el('select', { 'aria-label': 'Effort to add' }, el('option', { value: '' }, 'Add an effort…'), ...candidates.map(d => el('option', { value: d.id }, `${d.title} · ${d.id}`)));
    const add = el('button', { type: 'button', class: 'button', onclick: () => { if (pick.value) changeMembers(g, 'add', [pick.value]); } }, 'Add');
    body.append(el('div', { class: 'member-add' }, pick, add));
  }
  if (state.session.can_edit) body.append(el('div', { class: 'group-actions' },
    g.status === 'active' ? el('button', { type: 'button', class: 'button', onclick: () => showGroupForm(g) }, icon('pencil'), 'Edit') : null,
    el('button', { type: 'button', class: 'button', onclick: () => showGroupArchive(g) }, g.status === 'active' ? 'Archive' : 'Restore'),
    el('span', { class: 'note' }, `${g.id} · r${g.revision}`)));
  item.append(body);
  return item;
}
function groupsViewNode() {
  const wrap = el('div', { class: 'groups-view' });
  const archived = state.groups.filter(g => g.status !== 'active').length;
  const toggle = el('input', { type: 'checkbox' }); toggle.checked = state.showArchivedGroups;
  toggle.addEventListener('change', () => { state.showArchivedGroups = toggle.checked; prefs.set('showArchivedGroups', toggle.checked); state.uiVer++; renderList(true); });
  wrap.append(el('div', { class: 'view-toolbar' }, el('p', { class: 'note' }, 'Named sets of related efforts with a shared goal and standing notes. An effort can belong to several groups.'),
    el('span', { class: 'toolbar-actions' }, archived ? el('label', { class: 'toggle' }, toggle, `Show archived (${archived})`) : null,
      state.session.can_edit ? el('button', { type: 'button', class: 'button primary', onclick: () => showGroupForm(null) }, icon('plus'), 'New group') : null)));
  const shown = state.groups.filter(g => state.showArchivedGroups || g.status === 'active').sort((a, b) => a.title.localeCompare(b.title));
  if (!shown.length) wrap.append(el('div', { class: 'empty compact' }, el('h3', {}, 'No groups yet.'), el('p', {}, state.session.can_edit ? 'Create one to track related efforts together.' : 'Groups appear here once someone creates them.')));
  wrap.append(...shown.map(groupItem));
  return wrap;
}
function renderRecordView(force) {
  const pane = $('#effort-list');
  const notices = state.askTab === 'notices';
  const items = liveAsks().filter(notices ? askIsNotice : askBlocksWork);
  const key = `${state.view}/${state.askTab}/${state.recordsVer}/${state.uiVer}/${state.session.can_edit}/${state.efforts.length}/${items.map(a => a.id).join(',')}`;
  $('#result-count').textContent = state.view === 'asks' ? pluralize(items.length, notices ? 'notice' : 'blocking ask') : `${pluralize(state.groups.filter(g => g.status === 'active').length, 'group')}`;
  if (!force && pane.dataset.key === key) return;
  const focused = document.activeElement;
  const ask = focused?.closest('[data-ask]');
  if (!force && pane.contains(focused) && ['INPUT', 'TEXTAREA', 'SELECT'].includes(focused.tagName)
      && (!ask || items.some(a => a.id === ask.dataset.ask))) return;  // Keep a draft while its ask is still visible.
  const scroll = pane.parentElement.scrollTop;
  replace(pane, state.view === 'asks' ? asksViewNode() : groupsViewNode());
  pane.dataset.key = key; pane.parentElement.scrollTop = scroll;
}

/* Effort pane: groups, asks, links */
function groupsLine(doc) {
  const known = state.groups.length || !doc.ui.groups;
  const mine = known ? state.groups.filter(g => g.status === 'active' && g.members.some(m => m.id === doc.id)) : doc.ui.groups;
  const editable = state.session.can_edit && known;
  const options = state.groups.filter(g => g.status === 'active' && !mine.some(m => m.id === g.id));
  const add = editable && options.length ? el('select', { class: 'inline-select', 'aria-label': 'Add to group', onchange: event => { const g = options.find(x => x.id === event.target.value); if (g) changeMembers(g, 'add', [doc.id]); } },
    el('option', { value: '' }, '+ Add to group'), ...options.map(g => el('option', { value: g.id }, g.title))) : null;
  return el('div', { class: 'groups-line' }, el('span', { class: 'eyebrow' }, 'Groups'),
    ...mine.map(g => el('span', { class: 'group-chip' }, el('button', { type: 'button', class: 'chip-link', title: 'Open in Groups view', onclick: () => openGroup(g.id) }, g.title),
      editable ? el('button', { type: 'button', class: 'chip-x', 'aria-label': `Remove from ${g.title}`, title: 'Remove from group', onclick: () => changeMembers(state.groups.find(x => x.id === g.id), 'remove', [doc.id]) }, '×') : null)),
    mine.length ? null : el('span', { class: 'note' }, 'None'), add);
}
function effortAsksSection(doc) {
  const mine = liveAsks().filter(a => a.effort === doc.id).sort((x, y) => y.asked_at.localeCompare(x.asked_at));
  if (!mine.length) return null;
  const pending = mine.filter(askBlocksWork), notices = mine.filter(askIsNotice), done = mine.filter(a => !askPending(a) && !askIsNotice(a));
  const targetedEarlierAsk = state.detailTarget?.section === 'ask' && done.some(a => a.id === state.detailTarget.ref);
  const targetedNotice = state.detailTarget?.section === 'ask' ? state.detailTarget.ref : null;
  const section = el('section', { class: 'effort-asks' }, sectionHead('Asks', pending.length ? `${pending.length} blocking` : undefined));
  section.append(...pending.map(a => askNode(a, { showEffort: false })));
  if (notices.length) section.append(fold('Notices', notices.length, body => body.append(...notices.map(a =>
    noticeNode(a, { showEffort: false, opened: a.id === targetedNotice }))), notices.some(a => a.id === targetedNotice)));
  if (done.length) section.append(fold('Earlier asks', done.length, b => b.append(...done.map(a => el('div', { class: 'ask-compact', id: `ask-${a.id}`, tabindex: '-1' },
    el('div', { class: 'ask-meta' }, pill(ASK_KINDS[a.kind] || a.kind), askStatusPill(a), el('span', { class: 'age', title: dateLabel(a.asked_at) }, ago(a.asked_at))),
    el('p', { class: 'ask-question small' }, a.question), answerSummary(a)))), targetedEarlierAsk || (!pending.length && done.length <= 3)));
  return section;
}
function linkPhraseFor(link, me) { const words = LINK_WORDS[link.kind] || [link.kind, link.kind]; return link.source === me ? words[0] : words[1]; }
function linksSection(doc, manage) {
  const mine = state.groupLinks.filter(l => l.source === doc.id || l.target === doc.id);
  const section = el('section', { class: 'effort-links' }, sectionHead('Links', mine.length, manage));
  const titleOf = id => { const d = state.efforts.find(x => x.id === id); return d ? d.title : ''; };
  for (const l of mine) {
    const other = l.source === doc.id ? l.target : l.source;
    section.append(el('div', { class: 'link-line' }, el('span', { class: 'link-kind' }, linkPhraseFor(l, doc.id)),
      el('button', { type: 'button', class: 'link-other', title: 'Open this effort in the list', onclick: () => goToEffort(other) }, el('span', { class: 'mono' }, other), titleOf(other)),
      l.note ? el('span', { class: 'note link-note' }, l.note) : null,
      state.session.can_edit ? el('button', { type: 'button', class: 'text-button', 'aria-label': `Remove link to ${other}`, onclick: async () => {
        try { applyGroups(await post(`/api/effort-links/${l.id}/delete`, {})); render(); toast('Link removed'); } catch (e) { toast(e.message); }
      } }, 'Remove') : null));
  }
  if (!mine.length) section.append(el('p', { class: 'note' }, 'No links to other efforts.'));
  if (state.session.can_edit) {
    const kinds = (state.linkKinds.length ? state.linkKinds : Object.keys(LINK_WORDS)).filter(k => LINK_WORDS[k]);
    const kind = el('select', { 'aria-label': 'Link kind' }, ...kinds.flatMap(k => k === 'related' ? [el('option', { value: 'related:out' }, 'Related to')] : [el('option', { value: `${k}:out` }, LINK_WORDS[k][0]), el('option', { value: `${k}:in` }, LINK_WORDS[k][1])]));
    const others = state.efforts.filter(d => d.id !== doc.id && !d.archived).sort((a, b) => a.title.localeCompare(b.title));
    const target = el('select', { 'aria-label': 'Other effort' }, el('option', { value: '' }, 'Choose an effort…'), ...others.map(d => el('option', { value: d.id }, `${d.title} · ${d.id}`)));
    const note = el('input', { type: 'text', placeholder: 'Note (optional)', maxlength: '500', 'aria-label': 'Link note' });
    const error = el('p', { class: 'form-error', role: 'alert' });
    const form = el('form', { class: 'link-form compact' }, el('div', { class: 'link-form-row' }, kind, target), el('div', { class: 'link-form-row' }, note, el('button', { type: 'submit', class: 'button' }, 'Add link')), error);
    form.addEventListener('submit', async event => {
      event.preventDefault(); error.textContent = '';
      if (!target.value) { error.textContent = 'Choose the other effort.'; return; }
      const [k, direction] = kind.value.split(':');
      const body = direction === 'in' ? { source: target.value, target: doc.id, kind: k } : { source: doc.id, target: target.value, kind: k };
      if (note.value.trim()) body.note = note.value.trim();
      try { applyGroups(await post('/api/effort-links', body)); render(); toast('Link added'); } catch (e) { error.textContent = e.message; }
    });
    section.append(form);
  }
  return section;
}

/* Theme controls */
function syncThemeControls() {
  const { theme, scheme } = document.documentElement.dataset;
  const dark = theme === 'dark';
  replace($('#theme-toggle'), icon(dark ? 'sun' : 'moon'));
  $('#theme-toggle').setAttribute('aria-label', `Switch to ${dark ? 'light' : 'dark'} mode`);
  for (const b of document.querySelectorAll('#scheme-switch button')) b.setAttribute('aria-pressed', String(b.dataset.scheme === scheme));
}
$('#theme-toggle').addEventListener('click', () => { EffortTheme.set(document.documentElement.dataset.theme === 'dark' ? 'light' : 'dark'); syncThemeControls(); });
for (const b of document.querySelectorAll('#scheme-switch button')) b.addEventListener('click', () => { EffortTheme.setScheme(b.dataset.scheme); syncThemeControls(); });
syncThemeControls();

/* Controls */
for (const button of document.querySelectorAll('#view-switch button')) button.addEventListener('click', () => {
  const view = button.dataset.view;
  prefs.set('view', view);
  if (isProgressView(view)) {
    if (state.selecting) setSelecting(false);
    if (location.hash === `#${view}`) { loadProgress(true); if (view === 'portfolio') metricRefresh(true); }
    else location.hash = view;
    return;
  }
  if (isProgressView(state.view)) history.replaceState(null, '', location.pathname + location.search);
  state.view = view;
  if (view !== 'list' && view !== 'sessions' && state.selecting) setSelecting(false);
  render();
  if (view === 'messages') loadMail().then(render);
  if (view === 'rooms') loadRooms().then(render);
});
$('#sort').value = state.sort; $('#group-by').value = state.group;
$('#filters-toggle').addEventListener('click', () => {
  const open = $('.filterbar').classList.toggle('open');
  $('#filters-toggle').setAttribute('aria-expanded', String(open));
});
$('#search').addEventListener('input', event => { state.query = event.target.value; renderList(); renderDetail(); });
$('#sort').addEventListener('change', event => { state.sort = event.target.value; prefs.set('sort', state.sort); renderList(); });
$('#group-by').addEventListener('change', event => { state.group = event.target.value; prefs.set('group', state.group); renderList(); });
for (const [id, field] of [['provider-filter', 'provider'], ['activity-filter', 'activity']]) $('#' + id).addEventListener('change', event => { state[field] = event.target.value; render(); });
$('#project-filter').addEventListener('change', event => { state.subsystem = ''; setFilter(state.filter, event.target.value || null); });
$('#subsystem-filter').addEventListener('change', event => { state.subsystem = event.target.value; render(); });
$('#work-type-filter').addEventListener('change', event => { state.workType = event.target.value; render(); });
$('#secondary-filter').addEventListener('change', event => { state.includeSecondary = event.target.checked; render(); });
$('#refresh').addEventListener('click', () => load(true));
$('#new-effort').addEventListener('click', () => showPrompt(null, 'start'));
$('#dialog-close').addEventListener('click', () => $('#prompt-dialog').close());
$('#open-prs').addEventListener('click', showPRAudit);
$('#pr-close').addEventListener('click', () => $('#pr-dialog').close());
$('#source-close').addEventListener('click', () => $('#source-dialog').close());
$('#copy-source').addEventListener('click', () => copy($('#source-path').textContent));
for (const dialog of document.querySelectorAll('dialog')) dialog.addEventListener('click', event => { if (event.target === dialog && !dialog.dataset.saving) { const r = dialog.getBoundingClientRect(); if (event.clientX < r.left || event.clientX > r.right || event.clientY < r.top || event.clientY > r.bottom) dialog.close(); } });
document.addEventListener('keydown', event => {
  if (['INPUT', 'TEXTAREA', 'SELECT'].includes(document.activeElement.tagName) || document.querySelector('dialog[open]') || event.metaKey || event.ctrlKey || event.altKey) return;
  if (event.key === '/' && !isProgressView(state.view)) { event.preventDefault(); $('#search').focus(); return; }
  if (event.key === 'x' && state.view === 'list' && state.selected) { if (!state.selecting) setSelecting(true); togglePick(state.selected); return; }
  if (event.key === 'Escape' && state.selecting) { setSelecting(false); return; }
  if (['j', 'k', 'ArrowDown', 'ArrowUp'].includes(event.key) && ['list', 'messages'].includes(state.view)) {
    const mail = state.view === 'messages';
    const ids = mail ? conversationIds() : visibleIds(); if (!ids.length) return;
    event.preventDefault();
    const i = ids.indexOf(mail ? state.mail.selected : state.selected); const next = ids[Math.max(0, Math.min(ids.length - 1, i + (['j', 'ArrowDown'].includes(event.key) ? 1 : -1)))];
    if (mail) { selectConversation(next); [...document.querySelectorAll('#effort-list [data-conversation]')].find(n => n.dataset.conversation === next)?.scrollIntoView({ block: 'nearest' }); return; }
    select(next); document.querySelector(`#effort-list [data-id="${next}"]`)?.scrollIntoView({ block: 'nearest' });
  }
});
function appHash() {
  const hash = location.hash;
  if (hash === '#attention') return { view: 'attention' };
  const portfolio = /^#portfolio(?:\/(\d{4}-\d{2}-\d{2}))?$/.exec(hash);
  if (portfolio) return { view: 'portfolio', day: portfolio[1] || '' };
  const effort = /^#(E-[0-9A-F]{10})(?:\/(acceptance|ask\/(A-[0-9A-F]{8})|checkpoint\/([1-9][0-9]{0,17})))?$/.exec(hash);
  if (!effort) return null;
  const [, id, section, ask, revision] = effort;
  return { id, target: section ? { section: section.split('/')[0], ref: ask || revision || '' } : null };
}
function renderAppHash(route) {
  if (route.view) { openProgress(route); return; }
  const { id, target } = route;
  const doc = state.efforts.find(d => d.id === id);
  const pending = state.missingLinked === id;
  state.selected = doc ? id : null;
  state.detailTarget = target;
  state.missingLinked = doc ? null : id;
  resetFilters();
  state.view = 'list';
  state.filter = doc?.archived ? 'archived' : doc?.status === 'complete' ? 'complete' : 'open';
  state.detailKey = null;
  render();
  if (doc && target) {
    revealProgressTarget(target);
    if (target.section === 'acceptance') state.detailTarget = null;
  }
  else if ((!pending || doc) && window.innerWidth <= 900) $('#detail').scrollIntoView({ block: 'start' });
}
window.addEventListener('hashchange', () => {
  if (!state.loadedOnce) return;
  const route = appHash();
  if (route) renderAppHash(route);
  else if (!location.hash && isProgressView(state.view)) {
    state.view = 'list';
    render();
  }
});
document.addEventListener('visibilitychange', () => { if (!document.hidden) load(); });
setInterval(() => { if (!document.hidden && document.activeElement?.tagName !== 'SELECT' && !document.querySelector('dialog[open]')) load(); }, 10000);
loadSession().then(() => load());

async function loadQuota() {
  const body = $('#quota-content');
  try {
    const data = await api('/api/quota');
    if (data.error) throw new Error(data.error);
    const auto = data.automatic || {};
    replace(body, el('div', {}, el('p', {}, el('strong', {}, auto.enabled ? 'Auto-resume on' : 'Auto-resume off'),
      auto.enabled ? ' · Checks new quota handoffs every two minutes. The receiving agent must verify its account.' : ''),
      data.accounts.length ? null : el('p', {}, 'Waiting for the first usage report.'),
      data.accounts.map(a => {
        const old = Date.now() / 1000 - a.observed_at > (auto.max_age || 3600);
        return el('section', {class:'quota-account'},
          el('strong', {}, a.name), ' · ', old ? 'Last known usage' : a.state,
          auto.enabled ? el('div', {}, !auto.configured.includes(a.account) ? 'No launch profile' :
            auto.ready.includes(a.account) ? 'CLI signed in' : 'CLI sign-in unverified') : null,
          a.windows.map(w => el('div', {class:'quota-window'},
            el('span', {}, w.name), el('progress', {max:100, value:w.used_percent, 'aria-label':w.name + ' used'}),
            el('span', {}, w.used_percent + '% used'),
            el('small', {}, w.cleared ? 'Reset since reading' : w.resets_at ? 'Resets ' + dateLabel(w.resets_at * 1000) : 'Reset time unavailable'))),
          el('small', {}, a.source, ' · ', dateLabel(a.observed_at * 1000), old ? ' · Too old for auto-resume' : ''));
      }),
      auto.recent?.length ? el('h3', {}, 'Recent launches') : null,
      (auto.recent || []).map(r => el('p', {}, r.effort, ' · ', r.state, ' · ', dateLabel(r.at * 1000)))));
  } catch (err) { replace(body, el('p', {class:'warn'}, err.message)); }
}
$('#open-quota').addEventListener('click', () => { $('#quota-dialog').showModal(); loadQuota(); });
$('#quota-refresh').addEventListener('click', loadQuota);
setInterval(() => { if (!document.hidden && $('#quota-dialog').open) loadQuota(); }, 30000);
