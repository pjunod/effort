'use strict';

const metrics = {
  tab: 'mix', first: '', last: '', project: '', subsystem: '', type: '', picked: null, more: false,
  draftFirst: null, draftLast: null, data: null, error: null, key: '', requested: '', req: 0
};
const metricTabs = { mix:'Work mix', open:'Open work', elapsed:'Elapsed time', reopens:'Reopens', daily:'Daily flow' };
const typeColors = {
  feature:'--p1', enhancement:'--p5', 'break-fix':'--attn', maintenance:'--p8',
  operations:'--p4', research:'--p3', unclassified:'--text-3'
};
const metricDay = new Intl.DateTimeFormat('en-US', { month: 'short', day: 'numeric', year: 'numeric', timeZone: 'UTC' });
const metricEventDate = new Intl.DateTimeFormat('en-US', {
  month: 'short', day: 'numeric', year: 'numeric', timeZone: 'America/New_York'
});
const metricMonth = new Intl.DateTimeFormat('en-US', { month: 'short', year: '2-digit', timeZone: 'UTC' });
const metricNum = new Intl.NumberFormat('en-US', { maximumFractionDigits: 1 });
const metricPercent = (n, total) => total ? Math.round(n * 100 / total) + '%' : '—';
const metricDays = n => n == null ? '—' : metricNum.format(n) + (n === 1 ? ' day' : ' days');
const areaKey = row => JSON.stringify([row.project, row.subsystem]);
function groupMetrics(rows, key) {
  const groups = new Map();
  for (const row of rows) {
    const value = key(row);
    if (!groups.has(value)) groups.set(value, []);
    groups.get(value).push(row);
  }
  return groups;
}
function sortedAreas(rows) {
  return [...groupMetrics(rows, areaKey)].sort((a, b) => b[1].length - a[1].length ||
    classificationArea(...JSON.parse(a[0])).localeCompare(classificationArea(...JSON.parse(b[0]))));
}
function metricMedian(rows) {
  const sorted = rows.map(row => row.elapsed_days).sort((a, b) => a - b);
  if (!sorted.length) return null;
  const mid = Math.floor(sorted.length / 2);
  return sorted.length % 2 ? sorted[mid] : (sorted[mid - 1] + sorted[mid]) / 2;
}

function metricRefresh(force = false) {
  if (state.view !== 'portfolio' || metrics.tab === 'daily') return;
  const type = metrics.tab === 'reopens' ? 'break-fix' : metrics.type;
  const params = new URLSearchParams();
  for (const [key, value] of [['from',metrics.first],['through',metrics.last],['project',metrics.project],
    ['subsystem',metrics.subsystem],['work_type',type]]) if (value) params.set(key, value);
  const freshness = state.efforts.map(doc => [doc.id, doc.revision, doc.classification?.revision]);
  const key = JSON.stringify([String(params), freshness, easternDate.format(Date.now()), Math.floor(Date.now() / 60_000)]);
  if (!force && (key === metrics.key || key === metrics.requested)) return;
  metrics.requested = key;
  const request = ++metrics.req;
  api('/api/progress/metrics?' + params).then(result => {
    if (request !== metrics.req) return;
    metrics.data = result;
    metrics.error = null;
    metrics.key = key;
  }).catch(error => {
    if (request !== metrics.req) return;
    metrics.data = null;
    metrics.error = error.message;
    metrics.key = key;
  }).finally(() => {
    if (request !== metrics.req) return;
    metrics.requested = '';
    if (state.view === 'portfolio' && metrics.tab !== 'daily') renderProgressView(true);
  });
}
function metricFocus(key) {
  const node = [...document.querySelectorAll('#effort-list [data-progress-focus]')]
    .find(element => element.dataset.progressFocus === key);
  if (node) focusProgressNode(node);
}
function metricChange(change, { reload = false, focus = null } = {}) {
  Object.assign(metrics, change, { picked: null, more: false });
  if (reload) {
    metrics.data = null;
    metrics.error = null;
    metrics.key = '';
    metricRefresh();
  }
  renderProgressView(true);
  if (focus) metricFocus(focus);
}
function metricSelector(kind, name, options, placeholder) {
  const select = el('select', { 'data-progress-focus': 'metric-' + kind });
  classificationOptions(select, options, placeholder, metrics[kind]);
  select.onchange = () => metricChange({ [kind]: select.value, ...(kind === 'project' ? {subsystem: ''} : {}) },
    { reload: true, focus: 'metric-' + kind });
  return el('label', { class: 'select' }, el('span', {}, name), select);
}
function metricFilters() {
  const unknown = ['unclassified', unknownClassification];
  const startDate = el('input', { type: 'date', 'data-progress-focus': 'metric-from',
    value: metrics.draftFirst ?? (metrics.first || metrics.data?.from || ''),
    oninput: event => { metrics.draftFirst = event.target.value; } });
  const stopDate = el('input', { type: 'date', 'data-progress-focus': 'metric-through',
    value: metrics.draftLast ?? (metrics.last || metrics.data?.through || ''),
    oninput: event => { metrics.draftLast = event.target.value; } });
  const dateError = el('p', { class: 'form-error', role: 'alert' });
  const defaultDates = !metrics.first && !metrics.last;
  const setDates = () => {
    if (!startDate.value || !stopDate.value || startDate.value > stopDate.value) {
      dateError.textContent = 'Choose a start date on or before the end date.';
      return;
    }
    metricChange({ first: startDate.value, last: stopDate.value, draftFirst: null, draftLast: null }, {reload: true, focus: 'metric-apply'});
  };
  const scope = el('div', { class: 'flow-filters metric-filters' },
    metricSelector('project', 'Project', [...classificationProjectOptions(), unknown], 'All projects'),
    metricSelector('subsystem', 'Subsystem', [...classificationSubsystems(metrics.project), unknown], 'All subsystems'),
    metrics.tab === 'reopens' ? el('span', { class: 'note' }, 'Work type · Break-fix')
      : metricSelector('type', 'Work type', [...Object.entries(state.taxonomy.work_types), unknown], 'All types'));
  return el('div', { class: 'metric-controls' }, metrics.tab === 'open' ? null
    : el('div', { class: 'metric-period' },
      el('label', { class: 'field' }, 'From', startDate), el('label', { class: 'field' }, 'Through', stopDate),
      el('button', { type: 'button', class: 'button', 'data-progress-focus': 'metric-apply', onclick: setDates }, 'Apply period'),
      defaultDates ? null : el('button', { type: 'button', class: 'text-button',
        onclick: () => metricChange({ first: '', last: '', draftFirst: null, draftLast: null }, { reload: true, focus: 'metric-apply' }) }, 'Last 3 full months')),
    dateError, scope);
}
function metricStat(label, value, context) {
  return el('div', { class: 'metric-stat' }, el('span', { class: 'note' }, label), el('strong', {}, value),
    el('span', { class: 'note' }, context));
}
function metricStats(...items) {
  return el('div', { class: 'metric-stats' }, ...items);
}
function metricPanel(title, note, ...children) {
  return el('section', { class: 'metric-panel' }, sectionHead(title, note), ...children);
}
function emptyMetric(text) {
  return el('p', { class: 'note metric-empty' }, text);
}
function metricBar(slices) {
  const marks = slices.map(({ width, color }) => {
    const fill = el('i');
    fill.style.width = Math.max(0, width) + '%';
    fill.style.background = `var(${color})`;
    return fill;
  });
  return el('span', { class: 'metric-bar', 'aria-hidden': 'true' }, ...marks);
}
function metricChoose(pick) {
  metrics.picked = metrics.picked?.key === pick.key ? null : pick;
  metrics.more = false;
  renderProgressView(true);
  metricFocus(pick.key);
}

function metricRank(pick, value, slices, context) {
  return el('button', { class: 'metric-rank', type: 'button', 'data-progress-focus': pick.key,
    'aria-pressed': String(metrics.picked?.key === pick.key), onclick: () => metricChoose(pick) },
  el('span', { class: 'metric-rank-title' }, el('span', {}, pick.label), el('strong', {}, value)),
  metricBar(slices), context ? el('span', { class: 'note' }, context) : null);
}
function metricColor(type) { return typeColors[type || 'unclassified']; }
function metricLegend(items) {
  return el('div', { class: 'flow-legend' }, ...items.map(([label, color]) => {
    const swatch = el('i', { 'aria-hidden': 'true' });
    swatch.style.background = `var(${color})`;
    return el('span', {}, swatch, label);
  }));
}
function metricPeriods(data) {
  const first = new Date(data.from + 'T00:00:00Z');
  const stop = new Date(data.through + 'T00:00:00Z');
  const longRange = (stop.getUTCFullYear() - first.getUTCFullYear()) * 12 + stop.getUTCMonth() - first.getUTCMonth() >= 12;
  const cursor = new Date(Date.UTC(first.getUTCFullYear(), longRange ? 0 : first.getUTCMonth(), 1));
  const periods = [];
  while (cursor <= stop) {
    const key = cursor.toISOString().slice(0, longRange ? 4 : 7);
    periods.push([key, longRange ? key : metricMonth.format(cursor)]);
    if (longRange) cursor.setUTCFullYear(cursor.getUTCFullYear() + 1);
    else cursor.setUTCMonth(cursor.getUTCMonth() + 1);
  }
  return periods;
}

function completionChart(data, rows) {
  const periods = metricPeriods(data);
  const groups = groupMetrics(rows, row => row.month.slice(0, periods[0][0].length));
  const types = [...Object.keys(state.taxonomy.work_types), ''];
  const max = Math.max(3, Math.ceil(Math.max(0, ...[...groups.values()].map(items => items.length)) / 3) * 3);
  const axis = el('div', { class: 'metric-axis', 'aria-hidden': 'true' },
    ...[max, max * 2 / 3, max / 3, 0].map(value => el('span', {}, value)));
  const chart = el('div', { class: 'metric-columns', role: 'group', 'aria-label': 'First completions by period and work type' });
  chart.style.gridTemplateColumns = `repeat(${periods.length}, minmax(0,1fr))`;
  for (const [key, label] of periods) {
    const items = groups.get(key) || [];
    const counts = groupMetrics(items, row => row.work_type || '');
    const pick = {key:'period-' + key, label, test: row => row.month?.startsWith(key)};
    const stack = el('span', { class: 'metric-stack' });
    stack.style.height = `${items.length / max * 100}%`;
    for (const type of types) {
      const n = counts.get(type)?.length || 0;
      if (!n) continue;
      const segment = el('i');
      segment.style.height = `${n / items.length * 100}%`;
      segment.style.background = `var(${metricColor(type)})`;
      stack.append(segment);
    }
    const total = el('b', {}, items.length);
    total.style.bottom = `${items.length / max * 100}%`;
    chart.append(el('button', { class: 'metric-column', type: 'button', 'data-progress-focus': pick.key,
      'aria-pressed': String(metrics.picked?.key === pick.key),
      'aria-label': [label, pluralize(items.length,'first completion'), ...types.filter(type => counts.has(type))
        .map(type => `${classificationType(type)}: ${counts.get(type).length}`)].join(', '),
      onclick: () => metricChoose(pick) }, el('span', {'aria-hidden':'true'}, total, stack), el('small', {}, label)));
  }
  return el('div', {}, el('div', { class: 'metric-chart' }, axis, chart),
    metricLegend(types.filter(type => rows.some(row => (row.work_type || '') === type))
      .map(type => [classificationType(type), metricColor(type)])));
}

function metricMix(data, rows) {
  const done = rows.filter(row => row.in_period).sort((a,b) => b.first_completion.localeCompare(a.first_completion));
  const typed = done.filter(row => row.work_type);
  const classified = done.filter(row => row.classified);
  const fixes = done.filter(row => row.work_type === 'break-fix');
  const areas = sortedAreas(fixes).slice(0, 5);
  const max = areas[0]?.[1].length || 1;
  const typedByArea = groupMetrics(typed, areaKey);
  const ranks = areas.map(([key, items]) => metricRank({
    key:'fix-' + key, label:classificationArea(...JSON.parse(key)),
    test: row => row.work_type === 'break-fix' && areaKey(row) === key
  }, pluralize(items.length,'effort'), [{width:items.length / max * 100,color:metricColor('break-fix')}],
  metricPercent(items.length, typedByArea.get(key)?.length) + ' of completions with a work type'));
  return {
    rows: done, title: 'First completions',
    panels: [metricStats(metricStat('First completions', done.length, 'Distinct efforts'),
      metricStat('Break-fix share', metricPercent(fixes.length, typed.length), `${fixes.length} of ${typed.length} with a work type`),
      metricStat('Classification coverage', metricPercent(classified.length, done.length),
        pluralize(done.length - classified.length,'effort') + ' missing one or more fields')),
    el('div', { class: 'metric-panels' },
      metricPanel('Completions by work type', 'First completion', done.length ? completionChart(data, done) : emptyMetric('No first completions in this period.')),
      metricPanel('Break-fix by subsystem', 'Top 5 by effort count', ranks.length ? ranks : emptyMetric('No break-fix completions match.')))]
  };
}
function metricOpen(rows) {
  const open = rows.filter(row => row.is_open).sort((a, b) => (b.open_age_days ?? -1) - (a.open_age_days ?? -1));
  const active = open.filter(row => row.status === 'active').length;
  const aged = [
    ['0–7 days', row => row.open_age_days != null && row.open_age_days < 8],
    ['8–30 days', row => row.open_age_days >= 8 && row.open_age_days < 31],
    ['31+ days', row => row.open_age_days >= 31],
    ['Unknown age', row => row.open_age_days == null]
  ].map(([label,test]) => ({ key:'age-' + label, label, test, count:open.filter(test).length }));
  const buckets = aged.filter(item => item.count || item.label !== 'Unknown age');
  const peak = Math.max(1, ...buckets.map(item => item.count));
  const ages = buckets.map(item => metricRank(item, pluralize(item.count, 'effort'),
    [{width: item.count / peak * 100, color: '--accent'}]));
  const areas = sortedAreas(open).slice(0, 8);
  const max = areas[0]?.[1].length || 1;
  const ranks = areas.map(([key, items]) => {
    const handoff = items.filter(row => row.status === 'handoff').length;
    const inProgress = items.length - handoff;
    return metricRank({key:'open-' + key,label:classificationArea(...JSON.parse(key)), test:row => areaKey(row) === key},
      pluralize(items.length, 'effort'), [{width:inProgress / max * 100,color:'--active'},{width:handoff / max * 100,color:'--handoff'}],
      `${inProgress} active · ${handoff} handoff`);
  });
  return { rows:open,title:'Open efforts',panels:[
    metricStats(metricStat('Active',active,'Registry status'), metricStat('Handoff',open.length - active,'Registry status'),
      metricStat('Oldest open',metricDays(open[0]?.open_age_days),'Elapsed since recorded creation')),
    el('div',{class:'metric-panels'},
      metricPanel('Open work by subsystem','Top 8 by effort count',
        ranks.length ? ranks : emptyMetric('No open efforts match.'),
        ranks.length ? metricLegend([['Active','--active'],['Handoff','--handoff']]) : null),
      metricPanel('Age of open efforts','Elapsed days', ages))] };
}
function metricElapsed(rows) {
  const done = rows.filter(row => row.in_period);
  const reliable = done.filter(row => row.elapsed_days != null).sort((a,b) => b.elapsed_days - a.elapsed_days);
  const byType = [...groupMetrics(reliable, row => row.work_type)].map(([type, items]) => [type, items.length, metricMedian(items)])
    .sort((a,b) => b[2] - a[2]);
  const max = byType[0]?.[2] || 1;
  const ranks = byType.map(([type, count, median]) => metricRank({
    key:'elapsed-' + type,label:classificationType(type),test:row => row.work_type === type
  }, metricDays(median),[{width:median / max * 100,color:metricColor(type)}],pluralize(count,'effort') + ' with reliable dates'));
  return { rows:reliable,title:'Efforts with reliable dates',panels:[
    metricStats(metricStat('Median elapsed time',metricDays(metricMedian(reliable)),'Recorded creation → first completion'),
      metricStat('Reliable dates',reliable.length,'Efforts used in the median'),
      metricStat('Uncertain dates',done.length - reliable.length,'Excluded from elapsed time')),
    metricPanel('Median elapsed days by work type','First-completion cohort',
      ranks.length ? ranks : emptyMetric('No first completions with reliable dates match.'))] };
}
function metricReopens(rows) {
  const fixes = rows.filter(row => row.in_period && row.work_type === 'break-fix');
  const eligible = fixes.filter(row => row.reopen_eligible);
  const reopened = eligible.filter(row => row.reopened_within_30);
  eligible.sort((a,b) => Number(b.reopened_within_30) - Number(a.reopened_within_30)
    || (b.first_reopen || b.first_completion).localeCompare(a.first_reopen || a.first_completion));
  const ranked = sortedAreas(eligible).slice(0, 8).map(([key, items]) => {
    const count = items.filter(row => row.reopened_within_30).length;
    return metricRank({key:'reopen-' + key,label:classificationArea(...JSON.parse(key)),test:row => areaKey(row) === key},
      metricPercent(count, items.length), [{width:count / items.length * 100,color:metricColor('break-fix')}],
      `${count} of ${items.length} eligible`);
  });
  const repeated = rows.filter(row => row.work_type === 'break-fix').reduce((total, row) => total + row.repeat_completions, 0);
  return {rows:eligible,title:'Eligible break-fix efforts',panels:[
    metricStats(metricStat('Reopened within 30 days',metricPercent(reopened.length, eligible.length),
      `${reopened.length} of ${eligible.length} eligible fixes`),
      metricStat('Eligible break-fix efforts',eligible.length,'Full 30 days of follow-up'),
      metricStat('Still in observation',fixes.length - eligible.length,'First completion less than 30 days ago')),
    metricPanel('30-day reopen rate by subsystem','Top 8 by eligible fixes',
      ranked.length ? ranked : emptyMetric('No eligible break-fix completions match.'),
      el('p',{class:'note'},pluralize(repeated,'repeat completion') + ' in this period'))]};
}
function saveMetricCSV(rows) {
  const fields = ['id','title','project','subsystem','work_type','status','archived','first_completion',
    'elapsed_days','open_age_days','reopen_eligible','reopened_within_30','first_reopen','repeat_completions'];
  const quote = value => '"' + String(value ?? '').replaceAll('"','""') + '"';
  const formula = /^[\s]*[=+@-]|^[\t\r\n]/;
  const encoded = [fields.join(','), ...rows.map(row => fields.map(field => quote(
    field === 'title' && formula.test(row.title) ? "'" + row.title : row[field])).join(','))].join('\r\n');
  const url = URL.createObjectURL(new Blob([encoded], {type:'text/csv;charset=utf-8'}));
  const link = el('a', { href:url, download:'effort-portfolio.csv' });
  document.body.append(link);
  link.click();
  link.remove();
  setTimeout(() => URL.revokeObjectURL(url), 1000);
}
function metricDrilldown(result) {
  const pick = metrics.picked;
  const rows = (pick ? result.rows.filter(pick.test) : result.rows);
  const title = pick?.label || result.title;
  const show = metrics.more ? rows : rows.slice(0, 5);
  function rowValue(row) {
    if (metrics.tab === 'open') return row.open_age_days == null ? 'Unknown age' : metricDays(row.open_age_days);
    if (metrics.tab === 'elapsed') return metricDays(row.elapsed_days);
    if (metrics.tab === 'reopens') return row.reopened_within_30
      ? 'Reopened ' + metricEventDate.format(new Date(row.first_reopen))
      : 'Did not reopen within 30 days';
    return metricEventDate.format(new Date(row.first_completion));
  }
  return el('section',{ class:'metric-panel metric-drilldown' },
    el('div',{class:'metric-drill-head'},sectionHead(title,pluralize(rows.length,'effort')),
      pick ? el('button',{ class:'button',type:'button',onclick:() => metricChange({}, {focus:pick.key}) },'Clear selection') : null,
      rows.length ? el('button',{ class:'button',type:'button',onclick:() => saveMetricCSV(rows) },'Export CSV') : null),
    show.length ? show.map(row => progressRow('#' + row.id,row.title,rowValue(row),
      `${row.id} · ${classificationArea(row.project,row.subsystem)} · ${classificationType(row.work_type)}`)) : emptyMetric('No efforts in this selection.'),
    rows.length > 5 ? el('button',{type:'button',class:'text-button','data-progress-focus':'metric-more',
      onclick:() => { metrics.more = !metrics.more; renderProgressView(true); metricFocus('metric-more'); }},
    metrics.more ? 'Show fewer' : `Show all ${rows.length} efforts`) : null);
}
function portfolioNavigation(daily) {
  const tab = daily ? 'daily' : metrics.tab;
  const buttons = Object.entries(metricTabs).map(([key,label]) => el('button',{
    type:'button','data-progress-focus':'metric-tab-' + key,'aria-pressed':String(tab === key),
    onclick:() => {
      if (key !== 'daily' && progressFilters.day) history.replaceState(null,'','#portfolio');
      progressFilters.day = '';
      metricChange({tab:key}, {reload:key !== 'daily',focus:'metric-tab-' + key});
    }
  },label));
  return el('nav',{class:'segmented metric-tabs','aria-label':'Portfolio views'},...buttons);
}
function portfolioMetrics(dailyData) {
  const daily = metrics.tab === 'daily' || Boolean(progressFilters.day);
  const tabs = portfolioNavigation(daily);
  if (daily) return el('div',{},tabs,dailyData ? portfolioView(dailyData) : emptyMetric('Reading daily flow…'));
  const data = metrics.data;
  const subtitle = data
    ? metrics.tab === 'open'
      ? `As of ${easternDate.format(new Date(data.as_of))} · Eastern time`
      : `${metricDay.format(new Date(data.from + 'T00:00:00Z'))} through ${metricDay.format(new Date(data.through + 'T00:00:00Z'))} · Eastern time`
    : null;
  const rows = data?.rows || [];
  const report = data ? metrics.tab === 'open' ? metricOpen(rows) : metrics.tab === 'elapsed' ? metricElapsed(rows)
    : metrics.tab === 'reopens' ? metricReopens(rows) : metricMix(data, rows) : null;
  return el('section',{class:'portfolio-metrics'},progressHeader('Portfolio metrics',subtitle),tabs,metricFilters(),
    metrics.error ? el('div',{class:'progress-error',role:'alert'},metrics.error,
      el('button',{type:'button',class:'button',onclick:() => metricRefresh(true)},'Retry')) : null,
    report ? [...report.panels,metricDrilldown(report)] : !metrics.error ? emptyMetric('Reading portfolio metrics…') : null);
}
