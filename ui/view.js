'use strict';
window.EffortView = {
  originKey: d => d.origin?.key || d.id,
  originTitle: d => d.origin?.title || d.title,
  provider: d => d.ui.execution?.provider || 'unknown',
  providerLabel(d) { return {codex:'GPT / Codex',claude:'Claude',unknown:'Unknown'}[this.provider(d)] || 'Unknown'; },
  activity: d => d.ui.activity_at || d.updated_at,
  // Effort groups: an effort or ask is filed under the first group it belongs to.
  firstGroup: x => (x.ui?.groups || x.groups || [])[0] || null,
  groupKey(d) { return this.firstGroup(d)?.id || '__ungrouped'; },
  groupTitle(d) { return this.firstGroup(d)?.title || 'Ungrouped'; },
  orderGroups(list) { return [...list].sort((a,b) => (a.key === '__ungrouped') - (b.key === '__ungrouped') || a.title.localeCompare(b.title)); },
  hierarchy(links) {
    const parents = new Map(), children = new Map();
    for (const link of links) {
      if (link.kind !== 'slice-of') continue;
      if (!parents.has(link.source)) parents.set(link.source, []);
      if (!children.has(link.target)) children.set(link.target, []);
      parents.get(link.source).push(link);
      children.get(link.target).push(link);
    }
    return { parents, children };
  },
  parentGroups(docs, all, hierarchy) {
    const byId = new Map(all.map(d => [d.id, d]));
    const groups = new Map(), standalone = [];
    const group = parent => {
      if (!groups.has(parent.id)) groups.set(parent.id, { parent, row: null, children: [] });
      return groups.get(parent.id);
    };
    for (const doc of docs) {
      const parents = (hierarchy.parents.get(doc.id) || []).map(link => byId.get(link.target)).filter(Boolean);
      for (const parent of parents) group(parent).children.push(doc);
      if (hierarchy.children.has(doc.id)) group(doc).row = doc;
      else if (!parents.length) standalone.push(doc);
    }
    return { groups: [...groups.values()], standalone, byId };
  },
  ancestors(id, parents) {
    const seen = new Set([id]), pending = [id];
    while (pending.length) {
      for (const link of parents.get(pending.pop()) || []) {
        if (seen.has(link.target)) continue;
        seen.add(link.target);
        pending.push(link.target);
      }
    }
    return seen;
  },
  select(docs, state, attention) {
    const words = state.query.toLocaleLowerCase().split(/\s+/).filter(Boolean);
    return docs.filter(d => {
      if (state.filter === 'archived' ? !d.archived : d.archived) return false;
      const match = state.filter === 'all' || state.filter === 'archived' || (state.filter === 'open' && d.status !== 'complete') || (state.filter === 'attention' && attention(d)) || (state.filter === 'stale' && Boolean(d.ui?.stale)) || state.filter === d.status;
      const tags = d.classification;
      const areaMatches = area => (!state.project || (area.project || 'unclassified') === state.project)
        && (!state.subsystem || (area.subsystem || 'unclassified') === state.subsystem);
      const classified = tags
        ? (areaMatches(tags) || (state.includeSecondary && tags.secondary.some(areaMatches)))
          && (!state.workType || (tags.work_type || 'unclassified') === state.workType)
        : !state.project || d.ui.project === state.project;
      return match && classified &&
        (!state.provider || this.provider(d) === state.provider) &&
        (!state.activity || (d.ui.execution?.state || 'unknown') === state.activity) &&
        words.every(word => JSON.stringify(d).toLocaleLowerCase().includes(word));
    }).sort((a,b) => {
      const primary = state.sort === 'title' ? a.title.localeCompare(b.title) :
        state.sort === 'origin' ? this.originTitle(a).localeCompare(this.originTitle(b)) :
        state.sort === 'provider' ? this.providerLabel(a).localeCompare(this.providerLabel(b)) :
        state.sort === 'attention' ? Number(attention(b)) - Number(attention(a)) : 0;
      return primary || this.activity(b).localeCompare(this.activity(a)) || a.id.localeCompare(b.id);
    });
  },
  // Messages map. Positions depend only on the set of nodes and flows, never on their order, their counts, a random
  // draw or the clock, so an unchanged mailbox redraws identically and a busier pair moves nothing.
  MAP_BOX: { w: 136, h: 40, gap: 16, pad: 24 },
  byId: (x, y) => x < y ? -1 : x > y ? 1 : 0,
  // One link per pair of nodes per conversation; the two directions merge so a reply does not draw a second line. A pair
  // with several conversations gets one lane per conversation (centred on 0, by conversation id) so no line hides another.
  mapLinks(flows) {
    const links = new Map();
    for (const f of flows) {
      const [a, b] = f.source < f.target ? [f.source, f.target] : [f.target, f.source]; const key = JSON.stringify([f.conversation, a, b]);
      if (!links.has(key)) links.set(key, { a, b, conversation: f.conversation, kind: f.kind, count: 0, ab: 0, ba: 0, unacknowledged: 0, gone: 0, last_at: '' });
      const l = links.get(key);
      l.count += f.count; l[f.source === a ? 'ab' : 'ba'] += f.count; l.unacknowledged += f.unacknowledged; l.gone += f.gone; if (f.last_at > l.last_at) l.last_at = f.last_at;
    }
    const sorted = [...links.values()].sort((x, y) => this.byId(x.a, y.a) || this.byId(x.b, y.b) || this.byId(x.conversation, y.conversation));
    const pairs = new Map();
    for (const l of sorted) { const key = JSON.stringify([l.a, l.b]); if (!pairs.has(key)) pairs.set(key, []); pairs.get(key).push(l); }
    // Logarithmic width so 1 and 500 messages both stay visible without the busiest pair swallowing the drawing.
    return sorted.map(l => { const lane = pairs.get(JSON.stringify([l.a, l.b])); return { ...l, width: Math.min(12, 1.5 + 2.2 * Math.log2(l.count)), lane: lane.indexOf(l) - (lane.length - 1) / 2 }; });
  },
  // The map filters flows with the List's filter names, so the strip, chips and session chip mean the same in both layouts.
  MAP_ONLY: { direct: f => f.kind === 'direct', effort: f => f.kind === 'effort', room: f => f.kind === 'room', broadcast: f => f.kind === 'broadcast', user: f => f.source === 'user' || f.target === 'user',
    unacknowledged: f => f.unacknowledged > 0, gone: f => f.gone > 0, 'no-effort': f => f.kind !== 'effort' && f.kind !== 'room' },
  // What the map draws from the endpoint payload: the filtered flows among the `cap` busiest nodes (all of them with `all`)
  // and the hubs those touch. `total` counts the nodes after filters and `hidden` the lines left undrawn.
  mapModel(map, { only, session, all, cap }) {
    const kinds = new Map(map.nodes.map(n => [n.id, n]));
    const flows = map.flows.filter(f => (!only || this.MAP_ONLY[only](f)) && (!session || f.source === session || f.target === session));
    const volume = new Map();
    for (const f of flows) for (const id of [f.source, f.target]) volume.set(id, (volume.get(id) || 0) + f.count);
    const ranked = [...volume.keys()].sort((a, b) => volume.get(b) - volume.get(a) || this.byId(a, b));
    const capped = !all && ranked.length > cap;
    const busiest = new Set(ranked.slice(0, capped ? cap : ranked.length)); const shown = new Set(busiest);
    for (const f of flows) for (const [from, to] of [[f.source, f.target], [f.target, f.source]]) if (busiest.has(from) && kinds.get(to).kind !== 'session') shown.add(to);  // A drawn session's hubs come with it.
    const drawn = flows.filter(f => shown.has(f.source) && shown.has(f.target));
    const ends = [...new Set(drawn.flatMap(f => [f.source, f.target]))];  // A box without a line says nothing and only takes room.
    return { flows: drawn, nodes: ends.map(id => kinds.get(id)), total: ranked.length, capped, hidden: this.mapLinks(flows).length - this.mapLinks(drawn).length };
  },
  // Cut in the middle, keeping both ends: names that share a prefix usually differ at the end. Exactly `length` visible
  // characters for a length of 2 or more; counted in graphemes so an accent or a joined emoji is never split from its base.
  fit(text, length) { const chars = [...new Intl.Segmenter().segment(text)].map(s => s.segment); if (chars.length <= length) return text; const head = Math.ceil((length - 1) / 2); return chars.slice(0, head).join('') + '…' + chars.slice(chars.length - (length - 1 - head)).join(''); },
  // What a 136-pixel box holds, measured in the browser: 19 bold characters of a real session name ran to 132 px of the 116
  // available, and a 21-character note ending in an id to 121.
  MAP_LABEL: { name: 16, note: 20 },
  // A box's two lines, fitted. Session boxes whose names still come out the same get the last 8 characters of their session
  // id on the second line. The last, not the first: time-ordered ids (UUIDv7) share their start when sessions begin together,
  // and it is exactly a batch started together that shares a name. `tag` is those characters, or null.
  mapLabels(boxes) {
    const { name, note } = this.MAP_LABEL; const seen = new Map();
    for (const b of boxes) if (b.kind === 'session') { const label = this.fit(b.name, name); seen.set(label, (seen.get(label) || 0) + 1); }
    return new Map(boxes.map(b => {
      const label = this.fit(b.name, name); const tag = b.kind === 'session' && seen.get(label) > 1 ? b.id.slice(b.id.indexOf(':') + 1).slice(-8) : null;
      return [b.id, { name: label, note: tag ? `${this.fit(b.note, note - tag.length - 3)} · ${tag}` : this.fit(b.note, note), tag }];
    }));
  },
  // The rings are superellipses, |x/a|^p + |y/b|^p = 1 with b = aspect * a: rounded rectangles whose long straight sides
  // let boxes stack, which an ellipse never does (at 136x40 an ellipse inside 3000x2000 seats at most 77 boxes). One fixed
  // p for every ring size, so the shape does not change as sessions come and go; p 6 and 0.7 drew the smallest big maps.
  MAP_RING: { p: 6, aspect: 0.7 },
  // A ring of n boxes on the rounded ring, clockwise from the top. Each box sits at the smallest step that clears the one
  // before: side by side along the top and bottom a box needs w + gap across, stacked down the sides only h + gap, so equal
  // angles would waste most of the ring. The ring is the smallest one, no smaller than `floor` (its half-width), on
  // which the last box also clears the first and every box clears `around`; the slack is spread evenly so the ring has
  // no single large gap. Positions depend only on n, `floor` and `around`: a box's place is a function of the ring's size
  // and its index. `t` is the box's parameter angle, which runs the same way round as its direction from the centre.
  mapRing(n, floor = 0, around = []) {
    const { w, h, gap } = this.MAP_BOX; const { p, aspect } = this.MAP_RING; const { cos, sin, abs, sign, round, PI } = Math;  // Bound once: the walk calls them ~10^5 times.
    const top = -PI / 2, end = top + 2 * PI, q = 2 / p; const X = t => { const c = cos(t); return sign(c) * abs(c) ** q; }, Y = t => { const v = sin(t); return aspect * sign(v) * abs(v) ** q; };
    const point = (rx, t) => ({ t, cx: round(rx * X(t)), cy: round(rx * Y(t)) });
    // One pixel more than a box needs, so rounding to whole pixels can never bring two neighbours closer than that.
    const apart = (rx, s, t) => abs(rx * (X(t) - X(s))) >= w + gap + 1 || abs(rx * (Y(t) - Y(s))) >= h + gap + 1;
    // The least step from angle s that clears the box there, or Infinity when none within the rest of the ring does.
    const step = (rx, s) => {
      let lo = 0, hi = 0;
      while (!apart(rx, s, s + hi)) { lo = hi; hi += PI / 1024; if (s + hi > end) return Infinity; }
      for (let k = 0; k < 16; k++) { const mid = (lo + hi) / 2; if (apart(rx, s, s + mid)) hi = mid; else lo = mid; }
      return hi;
    };
    // Every step is the least that clears the box before plus `extra`; null when the last box does not clear the first.
    const walk = (rx, extra) => {
      const t = [top];
      for (let i = 1; i < n; i++) { t.push(t[i - 1] + step(rx, t[i - 1]) + extra); if (!(t[i] < end)) return null; }
      return n === 1 || end - t[n - 1] >= step(rx, t[n - 1]) + extra ? t.map(x => point(rx, x)) : null;
    };
    const fits = (rx, extra = 0) => { const boxes = walk(rx, extra); return boxes && this.mapClear([...around, ...boxes]) ? boxes : null; };
    if (n === 0) return [];
    let rx = floor, boxes = fits(rx);
    if (!boxes) {
      let lo = rx; rx = Math.max(floor, w);
      while (!(boxes = fits(rx))) { lo = rx; rx *= 1.25; }
      for (let k = 0; k < 16; k++) { const mid = (lo + rx) / 2; const found = fits(mid); if (found) { rx = mid; boxes = found; } else lo = mid; }
    }
    // Spread the slack: the largest equal extra on every step, closing gap included, that still closes and clears. Scanned
    // from the top down before refining, since on a small ring an extra can land a box on a hub that a larger one clears.
    let less = 0, more = 2 * PI / n;
    for (let k = 1; k <= 32 && n > 1; k++) { const extra = 2 * PI / n * (1 - k / 32); const found = fits(rx, extra); if (found) { less = extra; more = extra + 2 * PI / n / 32; boxes = found; break; } }
    for (let k = 0; k < 12 && n > 1; k++) { const mid = (less + more) / 2; const found = fits(rx, mid); if (found) { less = mid; boxes = found; } else more = mid; }
    return boxes;
  },
  // No two boxes closer than w + gap across and h + gap down. A sweep by x compares only boxes within a box's width.
  mapClear(boxes) {
    const { w, h, gap } = this.MAP_BOX; const byX = [...boxes].sort((p, q) => p.cx - q.cx);
    for (let i = 0; i < byX.length; i++) for (let j = i + 1; j < byX.length && byX[j].cx - byX[i].cx < w + gap; j++) if (Math.abs(byX[j].cy - byX[i].cy) < h + gap) return false;
    return true;
  },
  // Sessions on an outer rounded ring in id order, so a box keeps its place in the ring as traffic changes. Hubs (you, all
  // sessions, effort threads) on an inner one, each at the free slot nearest the mean angle of the sessions it links
  // to, so it faces them and its lines stay short; a single hub sits in the centre. The session ring lies a box beyond
  // the hub ring. The drawing is never scaled down here: the view fits it to the pane or shows it at full size.
  mapLayout(nodes, flows) {
    const { w, h, gap, pad } = this.MAP_BOX; const links = this.mapLinks(flows);
    const ring = nodes.filter(n => n.kind === 'session').map(n => n.id).sort(this.byId);
    const hubs = nodes.filter(n => n.kind !== 'session').map(n => n.id).sort(this.byId);
    const slots = hubs.length > 1 ? this.mapRing(hubs.length) : hubs.map(() => ({ t: null, cx: 0, cy: 0 }));
    // The session ring starts a box beyond the hub ring both across and down, so no hub blocks the sessions' way round.
    const beyond = slots.length ? Math.max(Math.max(...slots.map(s => Math.abs(s.cx))) + w + gap, (Math.max(...slots.map(s => Math.abs(s.cy))) + h + gap) / this.MAP_RING.aspect) : 0;
    const sessions = this.mapRing(ring.length, beyond, slots);
    const slot = new Map(ring.map((id, i) => [id, sessions[i].t]));
    const mean = new Map(hubs.map(id => {
      const seen = [...new Set(links.filter(l => l.a === id || l.b === id).map(l => l.a === id ? l.b : l.a).filter(x => slot.has(x)))];
      return [id, seen.length ? Math.atan2(seen.reduce((s, x) => s + Math.sin(slot.get(x)), 0), seen.reduce((s, x) => s + Math.cos(slot.get(x)), 0)) : null];
    }));
    const apart = (x, y) => { const d = Math.abs(x - y) % (2 * Math.PI); return Math.min(d, 2 * Math.PI - d); };
    const choices = hubs.flatMap(id => slots.map((s, k) => ({ id, k, d: mean.get(id) === null || s.t === null ? Infinity : apart(mean.get(id), s.t) })))
      .sort((x, y) => x.d - y.d || this.byId(x.id, y.id) || x.k - y.k);
    const seat = new Map(); const taken = new Set();
    for (const c of choices) if (!seat.has(c.id) && !taken.has(c.k)) { seat.set(c.id, c.k); taken.add(c.k); }
    const boxes = [...hubs.map(id => ({ id, ...slots[seat.get(id)] })), ...ring.map((id, i) => ({ id, ...sessions[i] }))];
    // Framed on the rings' centre: a walked ring is not symmetric, and the hubs must still sit in the middle of the drawing.
    const left = Math.max(0, ...boxes.map(b => Math.abs(b.cx))) + w / 2 + pad, top = Math.max(0, ...boxes.map(b => Math.abs(b.cy))) + h / 2 + pad;
    return { width: 2 * left, height: 2 * top, nodes: boxes.map(b => ({ id: b.id, x: b.cx - w / 2 + left, y: b.cy - h / 2 + top, w, h })), links };
  },
  // Live rooms: a swimlane of turns in order. One lane per member (the user last), turns as marks, pauses as spans.
  // Spaced by sequence, not clock time: turns often come seconds apart in a room that runs for an hour.
  roomTimeline(events, roster) {
    const lanes = [...roster.map(m => m.key), 'user'];
    const steps = events.filter(e => ['say', 'pause', 'resume', 'end'].includes(e.kind));
    const x = e => (steps.indexOf(e) + 0.5) / Math.max(1, steps.length);
    const marks = []; const spans = []; const asks = []; let paused = null;
    for (const e of steps) {
      if (e.kind === 'say') {
        const lane = e.actor === 'user' ? 'user' : e.actor;
        if (!lanes.includes(lane)) lanes.splice(lanes.length - 1, 0, lane);
        marks.push({ lane, x: x(e), part: e.data.part, id: e.message_id, event: e.id, at: e.at });
        if (e.data.ask) asks.push({ lane, x: x(e), ask: e.data.ask });
      } else if (e.kind === 'pause' && paused === null) paused = { from: x(e), reason: e.data.reason };
      else if ((e.kind === 'resume' || e.kind === 'end') && paused) { spans.push({ ...paused, to: x(e) }); paused = null; }
    }
    if (paused) spans.push({ ...paused, to: 1 });
    return { lanes, marks, spans, asks, steps: steps.length };
  },
  // A budget meter's fill and tone: warn from 75%, full at 100%.
  meter(used, limit) {
    if (!limit) return { ratio: 0, tone: 'none' };
    const ratio = Math.max(0, Math.min(1, used / limit));
    return { ratio, tone: ratio >= 1 ? 'full' : ratio >= 0.75 ? 'warn' : 'ok' };
  }
};
