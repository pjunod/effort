'use strict';
/* Live rooms: watch and moderate real-time conversations between agent sessions (docs/AGENT_PROTOCOL.md section 12).
   Uses app.js helpers (el, replace, pill, api, post, toast, svg, sessionName, dateLabel, age, pluralize, goToEffort). */

const ROOM_STATE = { live: ['Live', 'active'], paused: ['Paused', 'attention'], summarizing: ['Summarizing', 'handoff'], ended: ['Ended', ''] };
const MEMBER_STATE = { working: 'Has the floor', waiting: 'Waiting', listening: 'Listening', 'hand-raised': 'Hand raised', paused: 'Paused', completed: 'Done', left: 'Left' };
const PART_LABEL = { comment: 'Comment', proposal: 'Proposal', objection: 'Objection', evidence: 'Evidence', 'decision-request': 'Decision request', handoff: 'Handoff', summary: 'Summary' };
const PAUSE_TEXT = {
  'budget:turns': 'used its turn budget', 'budget:time': 'reached its time limit', 'budget:tokens': 'used its reported-token budget',
  'stall:quiet': 'went several turns without progress', 'stall:repeat': 'repeated an earlier point',
  'manual:user': 'was paused by you', 'agent-error': 'has a member that could not take its turn', 'manual:session': 'was paused by a session', 'summary-timeout': 'got no summary in time', 'summary-declined': 'had its summary declined'
};
state.rooms = { list: [], loaded: false, error: null, selected: prefs.get('room', null), view: null, events: [], after: 0, roomId: null, drafting: false };

function fillTo(ratio) { const bar = el('span'); bar.style.width = `${Math.round(ratio * 100)}%`; return bar; }  // CSSOM, not a style attribute: the CSP forbids inline styles.
function pauseText(reason) { return reason?.startsWith('ask:') ? `is waiting on your answer to ${reason.slice(4)}` : PAUSE_TEXT[reason] || reason; }
function memberName(key) { return key === 'user' ? 'You' : sessionName(key); }

async function loadRooms() {
  try { const data = await api('/api/rooms'); state.rooms.list = data.rooms; state.rooms.defaults = data.policy; state.rooms.loaded = true; state.rooms.error = null; }
  catch (error) { state.rooms.error = error.message; }
  try { state.rooms.agents = (await api('/api/a2a/agents')).agents; } catch (_) { state.rooms.agents = state.rooms.agents || []; }
  const live = state.rooms.list.filter(r => r.state !== 'ended').length;
  const badge = $('#rooms-count'); badge.hidden = !live; badge.textContent = live;
}

/* The list pane */
function roomRow(r) {
  const on = state.rooms.selected === r.id; const [label, tone] = ROOM_STATE[r.state];
  const doc = state.efforts.find(d => d.id === r.effort);
  return el('button', { type: 'button', class: `row mail-row ${on ? 'selected' : ''}`, 'data-room': r.id, 'aria-current': on ? 'true' : null, onclick: () => selectRoom(r.id, true) },
    el('span', { class: 'row-main' },
      el('span', { class: 'row-title' }, el('strong', {}, r.title), pill(label, tone), r.pause_reason ? el('span', { class: 'note' }, pauseText(r.pause_reason)) : null),
      el('span', { class: 'row-sub' }, el('span', { class: 'mono note' }, r.id), el('span', { class: 'next' }, doc ? doc.title : r.effort),
        el('span', { class: 'note' }, r.state === 'ended' ? '' : `· floor: ${r.floor ? memberName(r.floor) : 'nobody'}`))),
    el('span', { class: 'mail-side' }, el('span', { class: 'age', title: dateLabel(r.opened_at) }, age(r.opened_at)),
      el('span', { class: 'count', title: `${pluralize(r.turns, 'turn')} · ${pluralize(r.members, 'member')}` }, r.turns)));
}
function openRoomForm() {
  const docs = state.efforts.filter(d => d.status !== 'complete' && !d.archived);
  const effortSelect = el('select', { 'aria-label': 'Effort' }, ...docs.map(d => el('option', { value: d.id }, `${d.title} · ${d.id}`)));
  const title = el('input', { type: 'text', placeholder: 'What the room should settle', maxlength: '120' });
  const floor = el('select', { 'aria-label': 'Floor mode' }, ...[['round-robin', 'Round-robin'], ['moderator', 'You assign'], ['raise-hand', 'Raise hand'], ['free', 'Free (turn caps still apply)']].map(([v, l]) => el('option', { value: v }, l)));
  const turns = el('input', { type: 'number', min: '1', max: '500', value: String(state.rooms.defaults?.max_turns || 30) });
  const minutes = el('input', { type: 'number', min: '1', max: '1440', value: String(state.rooms.defaults?.max_minutes || 60) });
  const picks = el('div', { class: 'room-picks' });
  const fill = () => {
    const id = effortSelect.value;
    const keys = state.mesh.sessions.filter(s => s.efforts?.[id] || s.watching?.includes(id)).map(s => s.key);
    replace(picks, ...(keys.length ? keys.map(k => el('label', { class: 'room-pick' }, el('input', { type: 'checkbox', value: k, checked: 'checked' }), sessionName(k)))
      : [el('span', { class: 'note' }, 'No sessions have worked on or watched this effort yet.')]));
  };
  effortSelect.onchange = fill; fill();
  const error = el('p', { class: 'form-error', role: 'alert' });
  const form = el('form', { class: 'room-open', onsubmit: async event => {
    event.preventDefault(); error.textContent = '';
    const members = [...picks.querySelectorAll('input:checked')].map(i => i.value);
    if (!title.value.trim()) { error.textContent = 'Give the room a title.'; return; }
    if (!members.length) { error.textContent = 'Choose at least one session to speak.'; return; }
    try {
      const view = await post('/api/rooms', { effort: effortSelect.value, title: title.value.trim(), members, policy: { floor: floor.value, max_turns: Number(turns.value), max_minutes: Number(minutes.value) } });
      state.rooms.drafting = false; await loadRooms(); selectRoom(view.room.id); toast('Room opened; invited sessions were messaged.');
    } catch (e) { error.textContent = e.message; }
  } },
    el('div', { class: 'room-form-grid' }, field('Effort', effortSelect), field('Title', title), field('Floor', floor), field('Turns', turns), field('Minutes', minutes)),
    el('div', { class: 'field' }, 'Speakers', picks), error,
    el('div', { class: 'detail-actions' }, el('button', { type: 'submit', class: 'button primary' }, 'Open room'), el('button', { type: 'button', class: 'button', onclick: () => { state.rooms.drafting = false; renderRoomsView(true); } }, 'Cancel')));
  return form;
}
function agentsSection() {
  const agents = state.rooms.agents || []; const owner = state.session.role === 'owner';
  const url = el('input', { type: 'url', placeholder: 'http://127.0.0.1:9999', 'aria-label': 'Agent URL' });
  const name = el('input', { type: 'text', placeholder: 'Name (optional)', maxlength: '80', 'aria-label': 'Agent name' });
  const error = el('p', { class: 'form-error', role: 'alert' });
  url.addEventListener('input', () => { error.textContent = ''; });
  const form = owner ? el('form', { class: 'room-agent-form', onsubmit: async event => {
    event.preventDefault();
    if (!url.value.trim()) { error.textContent = 'Enter the agent’s URL.'; return; }
    try { state.rooms.agents = (await post('/api/a2a/agents', { url: url.value.trim(), name: name.value.trim() || undefined })).agents; state.rooms.agentForm = false; renderRoomsView(true); toast('Agent registered. Invite it to a room from the room’s controls.'); }
    catch (e) { error.textContent = e.message; }
  } }, el('div', { class: 'room-form-grid' }, field('URL', url), field('Name', name)), error,
    el('div', { class: 'detail-actions' }, el('button', { type: 'submit', class: 'button' }, 'Register agent'), el('button', { type: 'button', class: 'button', onclick: () => { state.rooms.agentForm = false; renderRoomsView(true); } }, 'Cancel'))) : null;
  return el('details', { class: 'room-agents', open: state.rooms.agentForm || null, ontoggle: e => { state.rooms.agentForm = e.currentTarget.open; } },
    el('summary', {}, `A2A agents (${agents.length})`),
    el('p', { class: 'note' }, 'Agents that speak the A2A protocol, on this Mac or your local network. When one holds the floor, the registry sends it the room’s recent turns and posts its answer. Registering one is your consent to send it rooms you invite it to.'),
    agents.length ? el('ul', { class: 'room-roster' }, ...agents.map(a => el('li', { class: 'room-member' }, el('span', { class: 'state-dot listening', 'aria-hidden': 'true' }),
      el('span', { class: 'room-member-name' }, a.name, owner ? el('button', { type: 'button', class: 'text-button', onclick: async () => {
        try { state.rooms.agents = (await post(`/api/a2a/agents/${a.key}/delete`, {})).agents; renderRoomsView(true); } catch (e) { toast(e.message); }
      } }, 'Remove') : null),
      el('span', { class: 'note mono' }, a.url)))) : null,
    owner ? form : el('p', { class: 'note' }, 'Only this Mac can register agents.'));
}
function renderRoomsView(force) {
  const pane = $('#effort-list'); const r = state.rooms;
  $('#result-count').textContent = pluralize(r.list.length, 'room');
  const key = 'rooms/' + JSON.stringify([r.list.map(x => [x.id, x.state, x.floor, x.turns, x.pause_reason]), r.selected, r.drafting, r.loaded, r.error, state.mesh.sessions.map(s => s.label), (r.agents || []).map(a => a.key)]);
  if (!force && pane.dataset.key === key) return;
  if (!force && pane.contains(document.activeElement) && ['INPUT', 'TEXTAREA', 'SELECT'].includes(document.activeElement.tagName)) return;  // Typing in a form: keep it.
  const head = el('div', { class: 'mail-head' },
    el('p', { class: 'note' }, 'Live rooms are moderated conversations between agent sessions about one effort. Only the session holding the floor speaks; budgets and stalls pause the room and tell you.'),
    state.session.can_edit && !r.drafting ? el('div', { class: 'detail-actions' }, el('button', { type: 'button', class: 'button primary', onclick: () => { r.drafting = true; renderRoomsView(true); } }, 'Open a room')) : null,
    r.drafting ? openRoomForm() : null, agentsSection());
  const body = r.error ? el('div', { class: 'empty compact' }, el('h3', {}, 'Rooms are unavailable.'), el('p', {}, r.error))
    : !r.loaded ? el('div', { class: 'empty compact' }, el('span', { class: 'spinner' }), el('p', {}, 'Reading rooms…'))
    : r.list.length ? el('div', { role: 'list' }, ...r.list.map(roomRow))
    : el('div', { class: 'empty compact' }, el('h3', {}, 'Start your first room'), el('p', {}, 'Open one here, or have an agent run `effort room open`.'));
  replace(pane, el('div', { class: 'mail-view' }, head, body));
  pane.dataset.key = key;
}
function selectRoom(id, scroll = false) {
  state.rooms.selected = id; prefs.set('room', id);
  for (const n of document.querySelectorAll('#effort-list [data-room]')) n.classList.toggle('selected', n.dataset.room === id);
  renderRoom();
  if (scroll && window.innerWidth < 900) $('#detail').scrollIntoView({ behavior: 'smooth', block: 'start' });
}

/* The detail pane: one room, built once per room and updated in place so a draft in the composer survives polls */
async function fetchRoom() {
  const r = state.rooms; const id = r.selected;
  if (r.roomId !== id) { r.roomId = id; r.events = []; r.after = 0; r.view = null; }
  const data = await api(`/api/rooms/${id}?after=${r.after}`);
  if (r.roomId !== id) return false;
  const fresh = data.events.filter(e => e.id > r.after);
  r.events.push(...fresh); if (fresh.length) r.after = fresh[fresh.length - 1].id;
  const changed = !r.view || fresh.length || r.view.room.version !== data.room.version || JSON.stringify(r.view.roster) !== JSON.stringify(data.roster) || r.view.budget.minutes !== data.budget.minutes;
  r.view = data;
  return changed;
}
async function renderRoom() {
  const r = state.rooms;
  if (!r.selected) { replace($('#detail'), el('div', { class: 'empty' }, el('h2', {}, 'Select a room'), el('p', {}, 'Its floor, budgets, members and turns appear here, with controls to moderate it.'))); return; }
  const id = r.selected; const fresh = r.roomId !== id;
  let changed;
  try { changed = await fetchRoom(); }
  catch (error) { replace($('#detail'), el('div', { class: 'empty' }, el('h2', {}, 'Room unavailable'), el('p', {}, error.message))); r.roomId = null; return; }
  if (state.view !== 'rooms' || r.selected !== id) return;
  if (fresh || !$('#detail [data-room-pane]')) buildRoomPane();
  else if (!changed) return;
  updateRoomPane();
}
function buildRoomPane() {
  const pane = el('div', { 'data-room-pane': '' },
    el('div', { class: 'detail-head', id: 'room-head' }),
    el('div', { class: 'detail-body' },
      el('section', { class: 'room-section', id: 'room-budget' }),
      el('section', { class: 'room-section room-split' }, el('div', { id: 'room-roster' }), el('div', { id: 'room-pins' })),
      el('section', { class: 'room-section' }, sectionHead('Timeline'), el('div', { id: 'room-timeline', class: 'room-timeline' })),
      el('section', { class: 'room-section' }, sectionHead('Turns'), el('div', { id: 'room-turns', class: 'messages' })),
      state.session.can_edit ? el('section', { class: 'room-section', id: 'room-controls' }) : null));
  replace($('#detail'), pane);
  if (state.session.can_edit) buildControls();
}
function updateRoomPane() {
  const { room, roster, budget, pins } = state.rooms.view; const [label, tone] = ROOM_STATE[room.state];
  const doc = state.efforts.find(d => d.id === room.effort);
  replace($('#room-head'),
    el('div', { class: 'detail-idline' }, el('span', { class: 'eyebrow' }, 'Live room'), el('button', { type: 'button', class: 'id-button', title: 'Copy room ID', onclick: () => copy(room.id) }, `· ${room.id}`)),
    el('h2', {}, room.title),
    el('div', { class: 'detail-meta' }, pill(label, tone), room.pause_reason ? el('span', {}, `This room ${pauseText(room.pause_reason)}.`) : null,
      el('span', { class: 'faint' }, `Opened ${dateLabel(room.opened_at)} by ${memberName(room.opened_by)}`)),
    doc ? el('div', { class: 'detail-actions' }, el('button', { type: 'button', class: 'button', onclick: () => goToEffort(doc.id) }, `Open effort · ${doc.title}`)) : null);
  const meter = (title, used, limit, unit) => {
    const m = EffortView.meter(used, limit);
    return el('div', { class: 'room-meter' }, el('span', { class: 'note' }, title),
      el('strong', {}, limit ? `${used} / ${limit}${unit}` : `${used}${unit}`),
      limit ? el('span', { class: `meter ${m.tone}`, role: 'meter', 'aria-valuemin': '0', 'aria-valuemax': String(limit), 'aria-valuenow': String(used), 'aria-label': title }, fillTo(m.ratio)) : el('span', { class: 'note' }, 'no limit'));
  };
  replace($('#room-budget'), el('div', { class: 'room-meters' },
    el('div', { class: 'room-meter' }, el('span', { class: 'note' }, 'Floor'), el('strong', {}, room.floor ? memberName(room.floor) : room.state === 'ended' ? '—' : 'Nobody'),
      el('span', { class: 'note' }, room.policy.floor === 'moderator' ? 'you assign it' : room.policy.floor)),
    meter('Turns', budget.turns, budget.max_turns, ''), meter('Minutes', budget.minutes, budget.max_minutes, ''),
    meter('Reported tokens', budget.tokens, budget.max_tokens, ''),
    meter('Turns without progress', budget.quiet, budget.stall_turns, '')));
  replace($('#room-roster'), sectionHead('Members', roster.filter(m => !m.left_at).length),
    el('ul', { class: 'room-roster' }, ...roster.map(m => el('li', { class: `room-member ${m.state}` },
      el('span', { class: `state-dot ${m.state}`, 'aria-hidden': 'true' }),
      el('span', { class: 'room-member-name' }, sessionName(m.key), m.verified ? null : el('span', { class: 'tag warn-tag', title: 'Identity not confirmed by its harness' }, 'UNVERIFIED')),
      el('span', { class: 'note' }, `${m.harness || m.provider || ''} · ${m.role} · ${MEMBER_STATE[m.state] || m.state}`)))));
  const pinned = state.rooms.events.filter(e => e.kind === 'say' && pins.includes(e.message_id));
  const asks = state.rooms.events.filter(e => e.kind === 'say' && e.data.ask);
  replace($('#room-pins'), sectionHead('Decisions', pinned.length + asks.length),
    pinned.length || asks.length ? el('ul', { class: 'list' },
      ...pinned.map(e => el('li', {}, el('span', { class: 'note' }, `Pinned #${e.message_id} · `), (e.body || '').slice(0, 200))),
      ...asks.map(e => el('li', {}, el('span', { class: 'note' }, `Ask ${e.data.ask} · `), el('button', { type: 'button', class: 'text-button', onclick: () => { location.hash = `#${room.effort}/ask/${e.data.ask}`; } }, 'Open ask'))))
      : el('p', { class: 'note' }, 'Pin a turn to record it as a decision. Questions for you arrive as asks.'));
  drawTimeline();
  drawTurns();
  if (state.session.can_edit) updateControls();
}
function drawTimeline() {
  const { roster } = state.rooms.view; const model = EffortView.roomTimeline(state.rooms.events, roster);
  // Drawn at the pane's own width, so its text stays at the dashboard's size instead of scaling with the viewBox.
  const width = Math.max(320, $('#room-timeline').clientWidth || 640), lane = 26, left = Math.min(150, width * 0.32), top = 8, height = top + model.lanes.length * lane + 10;
  const X = f => left + f * (width - left - 10);
  const drawing = svg('svg', { class: 'timeline', viewBox: `0 0 ${width} ${height}`, role: 'img', 'aria-label': `Turns over time across ${model.lanes.length} lanes` },
    ...model.spans.map(s => svg('rect', { class: 'tl-pause', x: X(s.from), y: 0, width: Math.max(2, X(s.to) - X(s.from)), height }, svg('title', {}, `Paused: ${pauseText(s.reason)}`))),
    ...model.lanes.flatMap((k, i) => [
      svg('text', { class: 'tl-label', x: 0, y: top + i * lane + lane / 2 + 4 }, (k === 'user' ? 'You' : sessionByKey(k)?.label || memberName(k)).slice(0, 18)),
      svg('line', { class: 'tl-lane', x1: left, x2: width - 10, y1: top + i * lane + lane / 2, y2: top + i * lane + lane / 2 })]),
    ...model.marks.map(m => svg('rect', { class: `tl-mark part-${m.part}`, x: X(m.x) - 4, y: top + model.lanes.indexOf(m.lane) * lane + 6, width: 8, height: lane - 12, rx: 2, tabindex: '0',
      onclick: () => document.querySelector(`[data-turn="${m.event}"]`)?.scrollIntoView({ block: 'center', behavior: 'smooth' }) }, svg('title', {}, `${memberName(m.lane)} · ${PART_LABEL[m.part] || m.part} · ${dateLabel(m.at)}`))),
    ...model.asks.map(a => svg('circle', { class: 'tl-ask', cx: X(a.x), cy: top + model.lanes.indexOf(a.lane) * lane + lane / 2, r: 7 }, svg('title', {}, `Ask ${a.ask}`))));
  replace($('#room-timeline'), state.rooms.events.length ? drawing : el('p', { class: 'note' }, 'No turns yet.'),
    el('div', { class: 'tl-legend note' }, el('span', { class: 'tl-key part-proposal' }), 'progress', el('span', { class: 'tl-key part-objection' }), 'objection', el('span', { class: 'tl-key part-comment' }), 'comment', el('span', { class: 'tl-key pause' }), 'paused'));
}
function turnNode(e) {
  if (e.kind !== 'say') {
    return el('div', { class: 'room-event note', 'data-turn': e.id }, `${dateLabel(e.at)} · ${EffortRooms.eventText(e)}`);
  }
  const user = e.actor === 'user'; const pinned = state.rooms.view.pins.includes(e.message_id);
  return el('article', { class: `message room-turn part-${e.data.part} ${user ? 'from-you' : ''}`, 'data-turn': e.id },
    el('div', { class: 'message-head' }, el('span', { class: 'sender' }, user ? `You${e.sender_label ? ' · ' + e.sender_label : ''}` : sessionName(e.actor)),
      pill(PART_LABEL[e.data.part] || e.data.part, e.data.part === 'objection' ? 'attention' : e.data.part === 'decision-request' ? 'handoff' : ''),
      e.data.ask ? el('span', { class: 'mono note' }, e.data.ask) : null, pinned ? pill('Pinned', 'met') : null,
      el('span', { class: 'mono note' }, `#${e.message_id} · ${dateLabel(e.at)}${e.data.tokens ? ` · ${e.data.tokens} tokens` : ''}`),
      state.session.can_edit ? el('button', { type: 'button', class: 'text-button', onclick: () => roomAction('pin', { message: e.message_id, on: !pinned }) }, pinned ? 'Unpin' : 'Pin as decision') : null),
    el('p', { class: 'prose' }, e.body || ''),
    ...(e.data.refs || []).map(ref => el('div', { class: 'mono note' }, ref)));
}
function drawTurns() {
  const list = $('#room-turns'); const shown = new Set([...list.querySelectorAll('[data-turn]')].map(n => Number(n.dataset.turn)));
  const pinsKey = state.rooms.view.pins.join(',');
  if (list.dataset.pins !== pinsKey) { replace(list); shown.clear(); list.dataset.pins = pinsKey; }  // A pin changes rows already drawn.
  const nearEnd = list.parentElement && ($('#detail').scrollHeight - $('#detail').scrollTop - $('#detail').clientHeight < 200);
  // Automatic floor passes are shown by the floor strip and the timeline; the transcript keeps what people and rules did.
  for (const e of state.rooms.events) if (!shown.has(e.id) && e.kind !== 'floor') list.append(turnNode(e));
  if (!list.children.length) list.append(el('p', { class: 'note' }, 'No turns yet.'));
  if (nearEnd) $('#detail').scrollTop = $('#detail').scrollHeight;
}

/* Moderator controls: everything here is the user's; agents cannot raise budgets or move the floor */
function buildControls() {
  const part = el('select', { id: 'room-part', 'aria-label': 'Kind of interjection' }, ...['comment', 'proposal', 'evidence'].map(p => el('option', { value: p }, PART_LABEL[p])));
  const body = el('textarea', { id: 'room-body', rows: '3', placeholder: 'Interject as moderator; it does not take the floor.' });
  const error = el('p', { class: 'form-error', role: 'alert', id: 'room-error' });
  body.addEventListener('input', () => { error.textContent = ''; });
  replace($('#room-controls'), sectionHead('Moderate'),
    el('form', { class: 'room-composer', onsubmit: async event => {
      event.preventDefault();
      if (!body.value.trim()) { error.textContent = 'Write something to interject.'; return; }
      if (await roomAction('say', { body: body.value.trim(), part: part.value })) body.value = '';
    } }, body, el('div', { class: 'detail-actions' }, part, el('button', { type: 'submit', class: 'button' }, 'Send'))),
    error, el('div', { id: 'room-buttons', class: 'detail-actions room-buttons' }));
}
function updateControls() {
  const { room, roster } = state.rooms.view; const speakers = roster.filter(m => m.role === 'speaker' && !m.left_at);
  const ended = room.state === 'ended';
  // Rebuilt only when what they act on changes, so a poll never swaps a button out from under a click.
  const key = JSON.stringify([room.id, room.state, room.floor, room.policy, room.summary, roster.map(m => [m.key, m.left_at]), state.mesh.sessions.length]);
  if ($('#room-buttons').dataset.key === key) return;
  $('#room-buttons').dataset.key = key;
  $('#room-controls').querySelector('form').hidden = ended;
  if (ended) { replace($('#room-buttons'), el('div', { class: 'room-summary' }, el('strong', {}, 'Summary'), el('p', { class: 'prose' }, room.summary || ''))); return; }
  const give = el('select', { 'aria-label': 'Give the floor to' }, el('option', { value: '' }, 'Give floor to…'), ...speakers.map(m => el('option', { value: m.key }, sessionName(m.key))));
  give.onchange = () => { if (give.value) roomAction('floor', { holder: give.value }); };
  const raise = (name, by) => roomAction('policy', { changes: { [name]: room.policy[name] + by } });
  const inRoom = new Set(roster.filter(m => !m.left_at).map(m => m.key));
  const invite = el('select', { 'aria-label': 'Invite a session' }, el('option', { value: '' }, 'Invite…'),
    ...state.mesh.sessions.filter(s => !inRoom.has(s.key)).map(s => el('option', { value: s.key }, `${sessionName(s.key)}${s.provider === 'a2a' ? ' · A2A' : ''}`)));
  invite.onchange = () => { if (invite.value) roomAction('invite', { session: invite.value }); };
  replace($('#room-buttons'),
    room.state === 'live' ? el('button', { type: 'button', class: 'button', onclick: () => roomAction('pause', {}) }, 'Pause')
      : room.state === 'paused' ? el('button', { type: 'button', class: 'button primary', onclick: () => roomAction('resume', {}) }, 'Resume') : null,
    room.floor === 'user' ? el('button', { type: 'button', class: 'button', onclick: () => roomAction('floor', { holder: 'release' }) }, 'Release floor')
      : el('button', { type: 'button', class: 'button', onclick: () => roomAction('floor', { holder: 'user' }) }, 'Take floor'),
    give, invite,
    el('button', { type: 'button', class: 'button', title: 'Raise the turn budget by 10', onclick: () => raise('max_turns', 10) }, '+10 turns'),
    el('button', { type: 'button', class: 'button', title: 'Raise the time limit by 30 minutes', onclick: () => raise('max_minutes', 30) }, '+30 min'),
    room.state !== 'summarizing' ? el('button', { type: 'button', class: 'button', onclick: () => roomAction('summarize', {}) }, 'End and summarize') : null,
    el('button', { type: 'button', class: 'button', onclick: endWithSummary }, 'End now'));
}
function endWithSummary() {
  const body = $('#room-body');
  if (!body.value.trim()) { $('#room-error').textContent = 'Write the summary in the box first: what was decided and what is left.'; body.focus(); return; }
  roomAction('end', { summary: body.value.trim() }).then(ok => { if (ok) body.value = ''; });
}
async function roomAction(action, data) {
  try {
    await post(`/api/rooms/${state.rooms.selected}/${action}`, data);
    await renderRoom(); loadRooms().then(() => renderRoomsView());
    return true;
  } catch (e) { const error = $('#room-error'); if (error) error.textContent = e.message; else toast(e.message); return false; }
}

window.EffortRooms = {
  eventText(e) {
    const d = e.data; const who = memberName(e.actor === 'system' ? 'system' : e.actor);
    return ({ open: () => `${who} opened the room`, join: () => `${memberName(d.session)} joined as ${d.role}`, leave: () => `${memberName(d.session)} left`,
      floor: () => `Floor → ${memberName(d.session)}`, 'floor-set': () => `You ${d.session ? 'gave the floor to ' + memberName(d.session) : 'released the floor'}`,
      'floor-skipped': () => `${memberName(d.session)} was skipped after ${d.after_minutes} minutes`, yield: () => `${who} yielded the floor`,
      hand: () => `${who} raised a hand`, pause: () => `Paused: this room ${pauseText(d.reason)}${d.text ? ' — ' + d.text : ''}`,
      resume: () => `Resumed${d.reason ? ' (' + d.reason + ')' : ''}`, policy: () => `Policy changed: ${Object.entries(d.changes || {}).map(([k, v]) => `${k} ${v}`).join(', ')}`,
      pin: () => `Pinned #${e.message_id}`, unpin: () => `Unpinned #${e.message_id}`, summarize: () => `Summary requested from ${memberName(d.writer)}`, end: () => 'Room ended' }[e.kind] || (() => e.kind))();
  }
};
setInterval(() => {
  if (document.hidden || state.view !== 'rooms' || document.querySelector('dialog[open]')) return;
  loadRooms().then(() => renderRoomsView());
  if (state.rooms.selected) renderRoom();
}, 3000);
