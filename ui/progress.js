'use strict';

const progressViews = {
  attention: { title: 'Attention', maxAge: 60_000, expires: 0, version: 0 },
  portfolio: { title: 'Portfolio flow', maxAge: 5 * 60_000, expires: 0, version: 0 }
};
const progressFilters = { day: '', project: '', group: '' };
const attentionSections = new Map();
const progressReads = new Map();
const flowKinds = [['created', 'Created'], ['finished', 'Finished'], ['reopened', 'Reopened']];
const easternDate = new Intl.DateTimeFormat('en-US', {
  timeZone: 'America/New_York', month: 'short', day: 'numeric', year: 'numeric'
});
const easternDay = new Intl.DateTimeFormat('en-US', { timeZone: 'America/New_York', month: 'short', day: 'numeric' });
const flowLabels = Object.fromEntries(flowKinds);
const easternTime = new Intl.DateTimeFormat('en-US', {
  timeZone: 'America/New_York', hour: 'numeric', minute: '2-digit'
});
const calendarDate = new Intl.DateTimeFormat('en-US', { timeZone: 'UTC', month: 'short', day: 'numeric', year: 'numeric' });
const weekday = new Intl.DateTimeFormat('en-US', { timeZone: 'UTC', weekday: 'short' });
const dayMonth = new Intl.DateTimeFormat('en-US', { timeZone: 'UTC', month: 'short', day: 'numeric' });

function isProgressView(view) { return Object.hasOwn(progressViews, view); }

function openProgress(route) {
  const changedView = state.view !== route.view;
  state.view = route.view;
  state.detailTarget = null;
  if (route.view === 'portfolio') progressFilters.day = route.day;
  render();
  if (changedView) $('#effort-list').parentElement.scrollTop = 0;
  loadProgress(changedView);
  if (route.view === 'portfolio' && !route.day) metricRefresh(changedView);
}

function progressSignature(view, now) {
  const byId = (a, b) => a[0].localeCompare(b[0]);
  if (view === 'attention') {
    const open = new Map(state.efforts.filter(doc => !doc.archived && doc.status !== 'complete')
      .map(doc => [doc.id, doc.revision]));
    const asks = state.asks.filter(ask => open.has(ask.effort) && ask.status === 'open' && ask.blocking)
      .map(ask => [ask.id, ask.revision]).sort(byId);
    return JSON.stringify([[...open].sort(byId), asks]);
  }
  // The in-progress day is outside the flow window. Titles, membership and the Eastern day can still change it.
  const efforts = state.efforts.map(doc => [doc.id, doc.title, doc.classification?.revision]).sort(byId);
  const groups = state.groups.filter(group => group.status === 'active')
    .map(group => [group.id, group.title, group.members.map(member => member.id).sort()]).sort(byId);
  return JSON.stringify([easternDate.format(now), efforts, groups]);
}

function progressDataKey(view, data) {
  if (view !== 'attention') return JSON.stringify(data);
  const { observed_at, ...display } = data;
  return JSON.stringify(display);
}

async function loadProgress(force = false) {
  const view = state.view;
  if (!isProgressView(view)) return;
  const record = progressViews[view];
  if (record.loading) return;
  const now = Date.now();
  const signature = progressSignature(view, now);
  if (!force && record.signature === signature && now < record.expires) return;
  record.loading = true;
  record.signature = signature;
  const priorError = record.error;
  renderProgressView();
  try {
    const data = await api(`/api/progress/${view}`);
    const key = progressDataKey(view, data);
    if (key !== record.dataKey) record.version++;
    record.data = data;
    record.dataKey = key;
    record.error = null;
  } catch (error) {
    record.error = error.message;
  } finally {
    if (record.error !== priorError) record.version++;
    record.expires = Date.now() + (record.error ? 30_000 : record.maxAge);
    record.loading = false;
    if (state.view === view) renderProgressView();
  }
}

function progressHeader(title, subtitle) {
  return el('header', { class: 'progress-head' }, el('h1', {}, title), subtitle ? el('p', { class: 'note' }, subtitle) : null);
}
function renderProgressView(force = false) {
  const pane = $('#effort-list');
  const record = progressViews[state.view];
  const key = JSON.stringify([state.view, record.version, ...Object.values(progressFilters)]);
  if (!force && pane.dataset.key === key) {
    pane.firstElementChild?.setAttribute('aria-busy', String(record.loading));
    if (state.view === 'attention' && record.data) refreshAttentionTimes(pane, record.data);
    return;
  }
  const focused = pane.contains(document.activeElement) ? document.activeElement.dataset.progressFocus : null;
  const warning = record.error ? el('div', { class: 'progress-error', role: 'alert' },
    el('p', {}, record.error), el('button', { type: 'button', class: 'button', onclick: () => loadProgress(true) }, 'Retry')) : null;
  const content = state.view === 'portfolio' ? portfolioMetrics(record.data)
    : record.data ? attentionView(record.data) : progressHeader(record.title, record.error ? null : 'Reading registry history…');
  replace(pane, el('div', { class: 'progress-view', 'aria-busy': String(record.loading) }, warning, content));
  pane.dataset.key = key;
  if (focused) [...pane.querySelectorAll('[data-progress-focus]')].find(node => node.dataset.progressFocus === focused)?.focus({ preventScroll: true });
}

function attentionFold(key, className, openByDefault, ...items) {
  const open = attentionSections.get(key) ?? openByDefault;
  const node = el('details', { class: className, open: open ? 'open' : null }, ...items);
  node.addEventListener('toggle', () => attentionSections.set(key, node.open));
  return node;
}
function attentionQueue(key, title, description, rows, empty) {
  return attentionFold(key, 'attention-queue', true,
    el('summary', { 'data-progress-focus': key }, icon('chevron'), title),
    el('div', { class: 'attention-items' }, el('p', { class: 'note' }, description),
      rows.length ? rows.slice(0, 3) : el('p', { class: 'note' }, empty),
      rows.length > 3 ? attentionFold(`${key}-more`, 'attention-more', false,
        el('summary', { 'data-progress-focus': `${key}-more` }, `Show ${rows.length - 3} more`), rows.slice(3)) : null));
}
function progressRow(href, title, measure, description) {
  return el('a', { href, class: 'progress-row', 'data-progress-focus': href }, el('strong', {}, title),
    el('span', { class: 'progress-measure' }, measure), el('small', {}, description));
}
function attentionObserved(data) {
  const observedAt = new Date(data.observed_at);
  return `${pluralize(data.open_efforts, 'open effort')} · ${easternDate.format(observedAt)} at ${easternTime.format(observedAt)} ET`;
}
function refreshAttentionTimes(pane, data) {
  const observed = pane.querySelector('[data-attention-observed]');
  const text = attentionObserved(data);
  if (observed && observed.textContent !== text) observed.textContent = text;
  const now = new Date(data.observed_at);
  for (const node of pane.querySelectorAll('[data-attention-age]')) {
    const label = attentionAgeLabel(node, now);
    if (node.textContent !== label) node.textContent = label;
  }
}
function attentionAgeLabel(node, now) {
  return node.hasAttribute('data-ago') ? ago(node.dataset.attentionAge, now) : age(node.dataset.attentionAge, now);
}
function attentionAge(at, now, withAgo = false) {
  const node = el('span', { 'data-attention-age': at, 'data-ago': withAgo ? '' : null });
  node.textContent = attentionAgeLabel(node, now);
  return node;
}
function attentionView(data) {
  const askTitle = `${pluralize(data.blocked_efforts, 'effort')} with open blocking asks`;
  const stalledTitle = `${pluralize(data.stalled.length, 'effort')} with checkpoints and no newly met criterion`;
  const now = new Date(data.observed_at);
  return el('section', { class: 'progress-panel' },
    progressHeader('Where a closer look could help', el('span', { 'data-attention-observed': '' }, attentionObserved(data))),
    attentionQueue('blocking', askTitle, `${pluralize(data.asks.length, 'blocking ask')}, oldest first.`, data.asks.map(ask =>
      progressRow(`#${ask.effort}/ask/${ask.id}`, ask.question, attentionAge(ask.asked_at, now), `${ASK_KINDS[ask.kind] || ask.kind} · ${ask.title} · ${ask.id}`)),
    'No open blocking asks on open efforts.'),
    attentionQueue('stalled', stalledTitle, `Past ${data.window_hours} hours · Efforts at least ${data.window_hours} hours old · Most checkpoints first`,
      data.stalled.map(row => progressRow(`#${row.effort}/checkpoint/${row.revision}`, row.title, pluralize(row.checkpoints, 'checkpoint'),
        [row.last_met_at ? 'Last criterion met ' : 'No criterion met since this effort was created ',
          attentionAge(row.last_met_at || row.created_at, now, true)])),
    'No open efforts meet these conditions.'));
}

function portfolioFilter(field, options, all) {
  const select = el('select', { 'data-progress-focus': field, onchange: event => {
    progressFilters[field] = event.target.value;
    renderProgressView();
  } }, el('option', { value: '' }, all), ...options.map(([id, title]) => el('option', { value: id }, title)));
  select.value = progressFilters[field];
  return el('label', { class: 'select' }, el('span', {}, field === 'project' ? 'Project' : 'Group'), select);
}
function flowCounts(events) {
  const result = { created: 0, finished: 0, reopened: 0 };
  for (const event of events) result[event.kind]++;
  return result;
}
function flowCountsLabel(counts) { return flowKinds.map(([kind]) => `${counts[kind]} ${kind}`).join(', '); }

function portfolioView(data) {
  if (!data.projects.includes(progressFilters.project)) progressFilters.project = '';
  if (!data.groups.some(group => group.id === progressFilters.group)) progressFilters.group = '';
  const visible = day => day.events.filter(event => (!progressFilters.project || event.project === progressFilters.project)
    && (!progressFilters.group || event.groups.includes(progressFilters.group)));
  const days = data.days.map(day => {
    const events = visible(day);
    return { date: day.date, events, counts: flowCounts(events) };
  });
  const last = days.at(-1);
  const selected = days.find(day => day.date === progressFilters.day) || last;
  const largest = Math.max(1, ...days.flatMap(day => Object.values(day.counts)));
  const totals = flowCounts(days.flatMap(day => day.events));
  return el('section', { class: 'progress-panel' },
    progressHeader('Work entering and leaving the registry',
      `${dayMonth.format(new Date(days[0].date))} – ${calendarDate.format(new Date(last.date))} · Eastern time`),
    el('div', { class: 'flow-filters' },
      portfolioFilter('project', data.projects.map(project => [project, project]), 'All projects'),
      portfolioFilter('group', data.groups.map(group => [group.id, group.title]), 'All groups')),
    el('div', { class: 'flow-legend', 'aria-label': 'Weekly totals' },
      ...flowKinds.map(([kind, label]) => el('span', {}, el('i', { class: `flow-${kind}`, 'aria-hidden': 'true' }), `${label} ${totals[kind]}`))),
    el('p', { class: 'note flow-note' }, 'An effort can finish more than once.'),
    el('div', { class: 'flow-chart', role: 'group', 'aria-label': 'Daily events, choose a day' }, ...days.map(day => {
      const stamp = new Date(day.date);
      return el('button', { type: 'button', class: 'flow-day', 'aria-pressed': String(selected === day),
        'aria-label': `${calendarDate.format(stamp)}, ${flowCountsLabel(day.counts)}`,
        title: flowCountsLabel(day.counts),
        'data-progress-focus': day.date, onclick: () => { location.hash = `portfolio/${day.date}`; } },
      el('span', { class: 'flow-bars', 'aria-hidden': 'true' }, ...flowKinds.map(([kind]) => {
        const count = day.counts[kind];
        const column = el('span', { class: 'flow-column' }, el('span', { class: 'flow-value' }, count),
          el('span', { class: `flow-bar flow-${kind}` }));
        column.style.setProperty('--height', `${count / largest * 100}%`);
        return column;
      })),
      el('span', { class: 'flow-date', 'aria-hidden': 'true' }, weekday.format(stamp), el('b', {}, stamp.getUTCDate())));
    })),
    el('section', { class: 'flow-drilldown', 'aria-label': 'Selected day' },
      sectionHead(calendarDate.format(new Date(selected.date)), pluralize(selected.events.length, 'event')),
      el('p', { class: 'note' }, `${flowCountsLabel(selected.counts)} · Eastern time`),
      selected.events.length ? [...selected.events].reverse().map(event =>
        progressRow(`#${event.effort}`, event.title, flowLabels[event.kind],
          `${easternTime.format(new Date(event.at))} · ${event.project} · ${event.effort} · r${event.revision}`))
        : el('p', { class: 'note' }, 'No events match on this day.')));
}

function focusProgressNode(target) {
  if (!target) return;
  for (let node = target.parentElement; node && node !== $('#detail'); node = node.parentElement) {
    if (node.tagName === 'DETAILS') node.open = true;
  }
  target.focus({ preventScroll: true });
  target.scrollIntoView({ block: 'nearest' });
}

function revealProgressTarget({ section, ref }) {
  const id = section === 'ask' ? `ask-${ref}` : section === 'checkpoint' ? 'effort-checkpoint' : 'effort-acceptance';
  const target = document.getElementById(id);
  if (section === 'acceptance' && target) target.open = true;
  if (target) focusProgressNode(section === 'acceptance' ? target.querySelector('summary') : target);
  else {
    toast('The linked record is unavailable.');
    focusProgressNode($('#detail'));
  }
}

function progressDetailRead(kind, key, path) {
  let record = progressReads.get(kind);
  if (record?.key !== key) {
    const promise = api(path);
    record = { key, promise };
    progressReads.set(kind, record);
    promise.catch(() => { if (progressReads.get(kind) === record) progressReads.delete(kind); });
  }
  return record.promise;
}

function checkpointSection(doc, revision) {
  const section = el('section', { id: 'effort-checkpoint', class: 'callout', tabindex: '-1' },
    sectionHead('Recorded checkpoint', `r${revision}`));
  const content = el('div', { class: 'checkpoint-progress' });
  section.append(content);
  async function showCheckpoint() {
    replace(content, el('p', { class: 'note' }, 'Reading checkpoint…'));
    try {
      const { events: [entry] } = await progressDetailRead('checkpoint', `${doc.id}/${revision}`,
        `/api/efforts/${doc.id}/history?revision=${revision}`);
      replace(content, el('p', { class: 'checkpoint-meta' }, `${dateLabel(entry.at)} · ${entry.agent}`), el('p', { class: 'prose' }, entry.summary),
        entry.evidence?.length ? el('div', { class: 'checkpoint-evidence' }, el('span', { class: 'note' }, 'Recent evidence at this revision'),
          entry.evidence.map(id => historyEvidence(doc, id))) : null,
        el('div', { class: 'checkpoint-evidence' },
          el('button', { type: 'button', class: 'text-button', onclick: () => focusProgressNode($('#effort-criteria')) }, 'Acceptance criteria'),
          el('a', { class: 'text-button', href: `#${doc.id}/acceptance` }, 'Acceptance history')));
    } catch (error) {
      replace(content, el('p', { class: 'note' }, error.message),
        el('button', { type: 'button', class: 'text-button', onclick: showCheckpoint }, 'Retry'));
    }
  }
  showCheckpoint();
  return section;
}

function acceptanceSection(doc) {
  const previous = $('#effort-acceptance');
  const requested = state.detailTarget?.section === 'acceptance';
  const open = requested || (previous?.dataset.effort === doc.id && previous.open);
  const section = fold('Acceptance history', undefined, body => showAcceptance(doc, body), open);
  section.id = 'effort-acceptance';
  section.dataset.effort = doc.id;
  return section;
}

function historyEvidence(doc, id) {
  const evidence = doc.evidence.find(entry => entry.id === id) || { id };
  return el('button', { type: 'button', class: 'ev', title: evidence.summary || 'Open recorded evidence',
    onclick: () => openEvidence(doc, evidence) }, id, evidence.status ? pill(evidence.status, evidence.status) : null);
}
const scopeLabels = { outcome: 'Outcome', constraints: 'Constraints', exclusions: 'Exclusions' };
const changeLabels = { added: 'Added', met: 'Met', retired: 'Retired', reopened: 'Reopened', edited: 'Edited', reassessed: 'Reassessed' };
function trajectoryLabel(event) {
  if (event.initial) return 'Original scope';
  const counts = new Map();
  for (const change of event.changes) counts.set(change.kind, (counts.get(change.kind) || 0) + 1);
  const labels = [...counts].map(([kind, count]) => `${count} ${changeLabels[kind].toLowerCase()}`);
  if (Object.keys(event.scope).length) labels.push('Scope updated');
  return labels.join(' · ');
}
function trajectoryRow(doc, event, largest) {
  const when = new Date(event.at);
  const strip = el('span', { class: 'trajectory-strip', 'aria-hidden': 'true' });
  strip.style.setProperty('--eligible', `${event.eligible / largest * 100}%`);
  strip.style.setProperty('--met', `${event.met / largest * 100}%`);
  return el('details', { class: 'trajectory-row' },
    el('summary', {}, el('time', { datetime: event.at, title: `r${event.revision} · ${easternDate.format(when)} ET` },
      easternDay.format(when), el('span', {}, easternTime.format(when))),
      el('strong', {}, trajectoryLabel(event)),
      strip,
      el('b', { class: 'progress-measure', 'aria-label': `${event.met} of ${event.eligible} criteria met` }, `${event.met}/${event.eligible}`)),
    el('div', { class: 'trajectory-changes' }, el('p', { class: 'note' }, `r${event.revision} · ${easternDate.format(when)} at ${easternTime.format(when)} ET`),
      event.summary ? el('p', { class: 'prose' }, event.summary) : null,
      Object.entries(event.scope).map(([field, value]) => el('div', { class: 'trajectory-change' },
        el('span', { class: 'note' }, scopeLabels[field]), Array.isArray(value)
          ? (value.length ? listNode(value) : el('p', {}, 'None')) : el('p', {}, value))),
      event.changes.map(change => el('div', { class: 'trajectory-change' },
        el('span', { class: 'note' }, `${change.id} · ${changeLabels[change.kind]}`),
        el('p', {}, change.text), change.assessment ? el('p', { class: 'note' }, change.assessment) : null,
        change.evidence?.length ? el('div', { class: 'checkpoint-evidence' }, change.evidence.map(id => historyEvidence(doc, id))) : null))));
}
async function showAcceptance(doc, content) {
  replace(content, el('p', { class: 'note' }, 'Reading acceptance history…'));
  try {
    const { events } = await progressDetailRead('acceptance', `${doc.id}/${doc.revision}`, `/api/efforts/${doc.id}/acceptance`);
    const largest = Math.max(1, ...events.map(event => event.eligible));
    const remaining = doc.criteria.filter(criterion => criterion.status === 'open');
    replace(content, el('p', { class: 'note' }, 'Criteria met / in scope · Eastern time'),
      events.length ? el('div', { class: 'trajectory-ledger' }, events.map(event => trajectoryRow(doc, event, largest)))
        : el('p', { class: 'note' }, 'No acceptance history recorded.'),
      el('div', { class: 'trajectory-remaining' }, sectionHead('Remaining criteria', remaining.length),
        remaining.length ? remaining.map(criterion => el('button', { type: 'button', class: 'text-button',
          onclick: () => focusProgressNode(document.getElementById(`criterion-${criterion.id}`)) }, `${criterion.id} · ${criterion.text}`))
          : el('p', { class: 'note' }, 'All in-scope criteria are met.')));
  } catch (error) {
    replace(content, el('p', { class: 'note' }, error.message),
      el('button', { type: 'button', class: 'text-button', onclick: () => showAcceptance(doc, content) }, 'Retry'));
  }
}
