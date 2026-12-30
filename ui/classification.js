'use strict';

const unknownClassification = 'Unclassified';
const classificationKeys = ['project', 'subsystem', 'work_type', 'secondary'];

function classificationProject(project) {
  return state.taxonomy.projects[project]?.label || unknownClassification;
}
function classificationSubsystem(project, subsystem) {
  return state.taxonomy.projects[project]?.subsystems[subsystem] || unknownClassification;
}
function classificationType(workType) {
  return state.taxonomy.work_types[workType] || unknownClassification;
}
function classificationArea(project, subsystem) {
  if (!project) return unknownClassification;
  return `${classificationProject(project)} / ${classificationSubsystem(project, subsystem)}`;
}
function needsClassification(doc) {
  if (doc.status === 'complete') return false;
  const value = doc.classification;
  return !value?.project || !value.subsystem || !value.work_type || Boolean(value.suggestion);
}
function classificationValues(tags) {
  return Object.fromEntries(classificationKeys.map(key => [key, tags[key]]));
}
function classificationOptions(select, choices, empty, current) {
  replace(select, el('option', { value: '' }, empty), ...choices.map(([value, label]) => el('option', { value }, label)));
  select.value = current || '';
}
function classificationSubsystems(project) {
  const options = Object.entries(state.taxonomy.projects);
  if (project) return Object.entries(state.taxonomy.projects[project]?.subsystems || {});
  const all = new Map();
  for (const [, entry] of options) {
    for (const [key, label] of Object.entries(entry.subsystems)) {
      const common = key === 'ci' ? 'CI' : key.charAt(0).toUpperCase() + key.slice(1).replaceAll('-', ' ');
      all.set(key, all.has(key) ? `${common} (across projects)` : label);
    }
  }
  return [...all].sort((a, b) => a[1].localeCompare(b[1]));
}
function classificationProjectOptions() {
  return Object.entries(state.taxonomy.projects).map(([key, item]) => [key, item.label]);
}
function classificationFilters() {
  const unknown = ['unclassified', unknownClassification];
  classificationOptions($('#project-filter'), [...classificationProjectOptions(), unknown], 'All projects', state.project);
  classificationOptions($('#subsystem-filter'), [...classificationSubsystems(state.project), unknown], 'All subsystems', state.subsystem);
  classificationOptions($('#work-type-filter'), [...Object.entries(state.taxonomy.work_types), unknown], 'All types', state.workType);
  $('#secondary-filter').checked = state.includeSecondary;
  const count = state.efforts.filter(needsClassification).length;
  $('#classification-count').textContent = count || '';
  $('#classification-count').hidden = !count;
}

function classificationFields(initial, onchange, includeSecondary = true) {
  const project = el('select');
  const subsystem = el('select');
  const type = el('select');
  const secondary = [];
  const extras = el('div', { class: 'classification-secondary' });
  const values = () => ({ project: project.value || null, subsystem: subsystem.value || null,
    work_type: type.value || null, secondary: secondary.map(area => area.value) });
  function updateSecondary() {
    const selected = new Set(secondary.map(area => JSON.stringify(area.value)));
    const current = JSON.stringify({ project: project.value, subsystem: subsystem.value });
    const options = classificationProjectOptions().flatMap(([id, label]) =>
      classificationSubsystems(id).map(([key, sub]) => [JSON.stringify({ project: id, subsystem: key }), `${label} / ${sub}`]));
    const areaSelect = el('select', { 'aria-label': 'Secondary area' });
    classificationOptions(areaSelect, options.filter(([serialized]) => serialized !== current && !selected.has(serialized)), 'Choose another area', '');
    const chips = secondary.map((area, index) => el('button', {
      type: 'button', class: 'button', 'aria-label': `Remove ${classificationArea(area.value.project, area.value.subsystem)}`,
      onclick: () => { secondary.splice(index, 1); updateSecondary(); extras.querySelector('select')?.focus(); onchange?.(); }
    }, classificationArea(area.value.project, area.value.subsystem), ' ×'));
    areaSelect.onchange = () => {
      if (!areaSelect.value) return;
      secondary.push({value: JSON.parse(areaSelect.value)});
      updateSecondary();
      extras.querySelector('select')?.focus();
      onchange?.();
    };
    replace(extras, el('div', { class: 'classification-chips' }, chips), areaSelect);
  }
  function refreshSubsystems(selected) {
    classificationOptions(subsystem, project.value ? classificationSubsystems(project.value) : [], unknownClassification, selected);
    subsystem.disabled = !project.value;
  }
  function primaryChanged() {
    const index = secondary.findIndex(area => area.value.project === project.value && area.value.subsystem === subsystem.value);
    if (index >= 0) secondary.splice(index, 1);
    if (includeSecondary) updateSecondary();
    onchange?.();
  }
  classificationOptions(project, classificationProjectOptions(), unknownClassification, initial?.project);
  classificationOptions(type, Object.entries(state.taxonomy.work_types), unknownClassification, initial?.work_type);
  refreshSubsystems(initial?.subsystem);
  project.onchange = () => { refreshSubsystems(''); primaryChanged(); };
  subsystem.onchange = primaryChanged;
  type.onchange = onchange || null;
  secondary.push(...(initial?.secondary || []).map(value => ({value})));
  if (includeSecondary) updateSecondary();
  const fields = el('div', { class: 'classification-fields' },
    el('label', { class: 'field' }, 'Primary project', project),
    el('label', { class: 'field' }, 'Primary subsystem', subsystem),
    el('label', { class: 'field' }, 'Work type', type),
    includeSecondary ? el('fieldset', {}, el('legend', {}, 'Also touches'), extras) : null);
  return { fields, values };
}

function classificationDetails(doc) {
  const tag = doc.classification;
  if (!tag) return null;
  return el('section', { class: 'classification-box' },
    sectionHead('Classification', undefined, state.session.can_edit
      ? el('button', { class: 'button', type: 'button', onclick: () => editClassification(doc) }, 'Edit classification') : null),
    el('dl', {},
      ...[['Project', classificationProject(tag.project)],
        ['Subsystem', classificationSubsystem(tag.project, tag.subsystem)],
        ['Work type', classificationType(tag.work_type)]].map(([name, value]) => el('div', {}, el('dt', {}, name), el('dd', {}, value)))),
    tag.secondary.length ? el('div', { class: 'classification-chips' },
      el('span', { class: 'note' }, 'Also touches'), ...tag.secondary.map(area => pill(classificationArea(area.project, area.subsystem)))) : null,
    tag.reason ? el('p', { class: 'note' }, tag.reason) : null);
}
function classificationUpdate(doc, values, reason) {
  return { effort: doc.id, revision: doc.classification.revision, classification: values, reason };
}
function saveClassifications(updates, operation) {
  return post('/api/classification', { op: operation, updates });
}

function editClassification(doc) {
  const dialog = $('#classification-dialog');
  const suggested = doc.classification.suggestion;
  const edit = classificationFields(suggested || doc.classification);
  const error = el('p', { class: 'form-error', role: 'alert' });
  const reason = el('input', { type: 'text', maxlength: 1200, placeholder: 'Reason for this classification', required: 'required' });
  reason.value = suggested?.reason || '';
  const save = el('button', { type: 'submit', class: 'button primary' }, 'Save classification');
  const cancel = el('button', { type: 'button', class: 'button', onclick: () => dialog.close() }, 'Cancel');
  let priorRequest;
  let operation;
  const form = el('form', { onsubmit: async event => {
    event.preventDefault();
    if (save.disabled) return;
    const update = classificationUpdate(doc, edit.values(), reason.value);
    const serialized = JSON.stringify(update);
    if (priorRequest !== serialized) { priorRequest = serialized; operation = opId(); }
    dialog.dataset.saving = 'true';
    save.disabled = true; cancel.disabled = true; error.textContent = '';
    try {
      await saveClassifications([update], operation);
      dialog.close();
      await load(true);
    } catch (failure) {
      error.textContent = failure.status === 409 ? 'This classification changed. Close, refresh, then edit the current revision.' : failure.message;
    } finally { save.disabled = false; cancel.disabled = false; delete dialog.dataset.saving; }
  } }, edit.fields, el('label', { class: 'field' }, 'Reason', reason), error,
  el('div', { class: 'dialog-footer' }, el('span', { class: 'mono' }, `Classification r${doc.classification.revision}`), cancel, save));
  const audit = el('details', { class: 'fold' }, el('summary', {}, 'Classification history'));
  audit.addEventListener('toggle', async () => {
    if (!audit.open || audit.dataset.loaded) return;
    audit.dataset.loaded = 'true';
    const body = el('div', { class: 'fold-body' }, 'Reading classification history…');
    audit.append(body);
    try {
      const { events } = await api(`/api/efforts/${doc.id}/classification`);
      replace(body, ...(events.length ? events.map(item => el('p', { class: 'note' },
        `r${item.revision} · ${dateLabel(item.updated_at)} · ${item.agent} · ${classificationArea(item.project, item.subsystem)} · ${classificationType(item.work_type)} · ${item.suggestion?.reason || item.reason}`))
        : [el('p', { class: 'note' }, 'No classification changes yet.')]));
    } catch (failure) { body.textContent = failure.message; }
  });
  replace(dialog, el('div', { class: 'dialog-head' }, el('div', {}, el('h2', {}, 'Edit classification'), el('p', { class: 'note' }, doc.title))), form, audit);
  dialog.showModal();
}

const classificationReview = { chosen: new Set(), request: null, failed: '', key: '' };

function renderClassificationReview() {
  const pane = $('#effort-list');
  const pending = state.efforts.filter(needsClassification);
  const key = JSON.stringify([state.session.can_edit, pending.map(doc => [doc.id, doc.revision, doc.classification?.revision])]);
  if (pane.dataset.key === key) return;
  pane.dataset.key = key;
  const apply = el('button', { class: 'button primary', type: 'button', disabled: 'disabled' }, 'Apply selected');
  const error = el('p', { class: 'form-error', role: 'alert' }, classificationReview.failed);
  const items = [];
  const choiceKey = doc => `${doc.id}/${doc.classification.revision}`;
  const present = new Set(pending.filter(doc => doc.classification?.suggestion).map(choiceKey));
  for (const key of classificationReview.chosen) if (!present.has(key)) classificationReview.chosen.delete(key);
  const selected = () => items.filter(item => item.input.checked);
  function count() {
    const total = selected().length;
    apply.disabled = !total || Boolean(classificationReview.request);
    apply.textContent = total ? `Apply selected (${total})` : 'Apply selected';
  }
  apply.onclick = async () => {
    const proposed = selected().map(({doc}) => {
      const suggestion = doc.classification.suggestion;
      return classificationUpdate(doc, classificationValues(suggestion), suggestion.reason);
    });
    const key = JSON.stringify(proposed);
    if (classificationReview.key !== key) { classificationReview.key = key; classificationReview.operation = opId(); }
    classificationReview.request = key;
    classificationReview.failed = '';
    apply.disabled = true;
    error.textContent = '';
    try {
      await saveClassifications(proposed, classificationReview.operation);
      proposed.forEach(item => classificationReview.chosen.delete(`${item.effort}/${item.revision}`));
      await load(true);
    } catch (failure) { classificationReview.failed = failure.message; error.textContent = failure.message; }
    finally { classificationReview.request = null; if (state.view === 'classification') { delete pane.dataset.key; renderClassificationReview(); } }
  };
  const rows = pending.map(doc => {
    const value = doc.classification;
    const suggestion = value?.suggestion;
    const checkbox = state.session.can_edit && suggestion ? el('input', {
      type: 'checkbox', 'aria-label': `Accept suggestion for ${doc.title}`,
      checked: classificationReview.chosen.has(choiceKey(doc)) ? 'checked' : null,
      onchange: event => {
        if (event.target.checked) classificationReview.chosen.add(choiceKey(doc));
        else classificationReview.chosen.delete(choiceKey(doc));
        count();
      }
    }) : null;
    if (checkbox) items.push({doc, input: checkbox});
    return el('article', { class: 'classification-review-row' },
      el('div', {}, checkbox),
      el('div', {}, el('strong', {}, doc.title),
        el('div', { class: 'classification-chips' }, el('span', { class: 'mono' }, doc.id),
          pill(doc.archived ? 'Archived' : statusLabel(doc), doc.status))),
      el('div', {}, suggestion ? el('strong', {},
        `${classificationArea(suggestion.project, suggestion.subsystem)} · ${classificationType(suggestion.work_type)}`)
        : el('strong', {}, 'Needs classification'),
      el('p', { class: 'note' }, suggestion?.reason || value?.reason || doc.outcome)),
      el('button', { class: 'button', type: 'button', onclick: () => state.session.can_edit ? editClassification(doc) : goToEffort(doc.id) },
        state.session.can_edit ? 'Review' : 'Open effort'));
  });
  replace(pane, el('section', { class: 'progress-view' }, el('div', { class: 'progress-panel' },
    el('div', { class: 'classification-review-head' }, progressHeader('Review classifications', pluralize(pending.length, 'effort')),
      state.session.can_edit && items.length ? apply : null),
    error, rows.length ? rows : el('p', { class: 'note' }, 'All efforts have a classification.'))));
  count();
}
