"""Effort groups (G-…) and typed links between efforts. Design: docs/ASKS_AND_GROUPS.md."""
import re
import uuid

from asks import blocking_count, needs_user
from records import RecordError, has, now

TITLE_LIMIT = 120
GOAL_LIMIT = 600
NOTE_LIMIT = 600
NOTES_MAX = 12
LINK_KINDS = ['blocks', 'slice-of', 'follows', 'related']
ACYCLIC = ['blocks', 'slice-of']
PHRASES = {'blocks': ('Blocks', 'Blocked by'), 'slice-of': ('Slice of', 'Has slice'),
           'follows': ('Follows', 'Followed by'), 'related': ('Related to', 'Related to')}
EFFORT_ID = re.compile(r'^E-[0-9A-F]{10}$')


class GroupError(RecordError):
    pass


def new_id():
    return 'G-' + uuid.uuid4().hex[:8].upper()


def text(value, name, limit):
    if not isinstance(value, str) or not value.strip():
        raise GroupError(f'{name} must be non-empty text')
    if len(value.strip()) > limit:
        raise GroupError(f'{name} is limited to {limit} characters')
    return ' '.join(value.split()) if limit <= TITLE_LIMIT else value.strip()


def notes(value):
    if not isinstance(value, list) or len(value) > NOTES_MAX:
        raise GroupError(f'notes must be a list of at most {NOTES_MAX} entries')
    return [' '.join(text(n, 'note', NOTE_LIMIT).split()) for n in value]  # One line each, as listed and edited.


def effort_ids(value, name):
    if isinstance(value, str):
        value = [value]
    if not isinstance(value, list) or not all(isinstance(v, str) and EFFORT_ID.match(v) for v in value):
        raise GroupError(f'{name} must be a list of effort IDs (E-…)')
    return list(dict.fromkeys(value))


def known(db, ids):
    from records import effort_docs
    found = effort_docs(db, ids)
    missing = [i for i in ids if i not in found]
    if missing:
        raise GroupError('Unknown effort: ' + ', '.join(missing))
    return found


def by(actor):
    return {'provider': actor['provider'], 'session': actor['key'], 'label': actor['label']}


def create(group_id, data, actor, db, existing):
    if not isinstance(data, dict) or set(data) - {'title', 'goal', 'notes', 'members', 'origin_key'}:
        raise GroupError('group create takes title, goal, notes, members and origin_key')
    title = text(data.get('title'), 'title', TITLE_LIMIT)
    if any(g['title'].lower() == title.lower() and g['status'] == 'active' for g in existing):
        raise GroupError(f'A group named "{title}" already exists')
    origin_key = data.get('origin_key')
    if origin_key is not None:
        if not isinstance(origin_key, str) or not origin_key:
            raise GroupError('origin_key must be the traced origin key')  # Kept verbatim: it must equal origin.key.
        clash = next((g for g in existing if g.get('origin_key') == origin_key), None)
        if clash:
            raise GroupError(f'{clash["id"]} already groups origin {origin_key}')
    members = effort_ids(data.get('members', []), 'members')
    known(db, members)
    stamp = now()
    return {'id': group_id, 'title': title, 'goal': text(data.get('goal'), 'goal', GOAL_LIMIT),
            'notes': notes(data.get('notes', [])), 'origin_key': origin_key, 'status': 'active',
            'members': [{'effort': e, 'added_at': stamp, 'added_by': by(actor)} for e in members],
            'created_by': by(actor)}


def edit(doc, data):
    if not isinstance(data, dict) or not data or set(data) - {'title', 'goal', 'notes'}:
        raise GroupError('group edit takes title, goal and/or notes')
    if 'title' in data:
        doc['title'] = text(data['title'], 'title', TITLE_LIMIT)
    if 'goal' in data:
        doc['goal'] = text(data['goal'], 'goal', GOAL_LIMIT)
    if 'notes' in data:
        doc['notes'] = notes(data['notes'])
    return doc


def members(doc, add, remove, actor, db):
    add, remove = effort_ids(add or [], 'add'), effort_ids(remove or [], 'remove')
    if not add and not remove:
        raise GroupError('Give efforts to add or remove')
    if doc['status'] != 'active':
        raise GroupError(f'{doc["id"]} is archived; restore it first')
    known(db, add)
    current = [m['effort'] for m in doc['members']]
    absent = [e for e in remove if e not in current]
    if absent:
        raise GroupError(f'Not members of {doc["id"]}: ' + ', '.join(absent))
    doc['members'] = [m for m in doc['members'] if m['effort'] not in remove]
    stamp = now()
    doc['members'] += [{'effort': e, 'added_at': stamp, 'added_by': by(actor)} for e in add if e not in current]
    return doc


def archive(doc, data, on):
    if not isinstance(data, dict) or set(data) - {'reason'} or not isinstance(data.get('reason'), str) or not data['reason'].strip():
        raise GroupError('archive and restore take {"reason": …}')
    if on == (doc['status'] == 'archived'):
        raise GroupError(f'{doc["id"]} is already {"archived" if on else "active"}')
    doc['status'] = 'archived' if on else 'active'
    doc['archived' if on else 'restored'] = {'at': now(), 'reason': data['reason'].strip()}
    return doc


def for_effort(groups, effort_id, include_archived=False):
    return [g for g in groups if (include_archived or g['status'] == 'active') and any(m['effort'] == effort_id for m in g['members'])]


def origin_groups(efforts, groups):
    """Create payloads for traced origin keys that have no group yet (members: every effort sharing the key)."""
    have = {g.get('origin_key') for g in groups if g.get('origin_key')}
    clusters = {}
    for doc in sorted(efforts.values(), key=lambda d: d['id']):
        origin = doc.get('origin')
        if isinstance(origin, dict) and origin.get('key') and origin['key'] not in have:
            clusters.setdefault(origin['key'], {'title': origin['title'], 'objective': origin['objective'], 'members': []})['members'].append(doc['id'])
    taken = {g['title'].lower() for g in groups if g['status'] == 'active'}
    payloads = []
    for key, c in sorted(clusters.items()):
        title = ' '.join(c['title'].split())[:TITLE_LIMIT]
        if title.lower() in taken:
            title = (title[:TITLE_LIMIT - len(key) - 3] + f' ({key})')[:TITLE_LIMIT]
        taken.add(title.lower())
        payloads.append({'title': title, 'goal': ' '.join(c['objective'].split())[:GOAL_LIMIT],
                         'members': c['members'], 'origin_key': key})
    return payloads


# Links -----------------------------------------------------------------------------------------------------

def live_links(db, effort_id=None):
    if not has(db, 'effort_links'):
        return []
    sql = 'SELECT id, source, target, kind, note, at, by FROM effort_links WHERE removed_at IS NULL'
    rows = db.execute(sql + (' AND (source=? OR target=?)' if effort_id else '') + ' ORDER BY id',
                      (effort_id, effort_id) if effort_id else ())
    return [dict(zip(['id', 'source', 'target', 'kind', 'note', 'at', 'by'], r)) for r in rows]


def reaches(db, start, goal, kind):
    """Whether `goal` is reachable from `start` along live links of `kind` (source -> target)."""
    edges = {}
    for link in live_links(db):
        if link['kind'] == kind:
            edges.setdefault(link['source'], []).append(link['target'])
    seen, stack = set(), [start]
    while stack:
        node = stack.pop()
        if node == goal:
            return True
        if node not in seen:
            seen.add(node)
            stack.extend(edges.get(node, []))
    return False


def link(db, source, target, kind, note, who):
    """Inside the caller's transaction. Idempotent: an identical live link returns its existing number."""
    if kind not in LINK_KINDS:
        raise GroupError('kind must be one of: ' + ', '.join(LINK_KINDS))
    source, target = effort_ids([source], 'source')[0], effort_ids([target], 'target')[0]
    if source == target:
        raise GroupError('An effort cannot be linked to itself')
    known(db, [source, target])
    if kind == 'related' and source > target:
        source, target = target, source  # Symmetric: one row whichever way it was given.
    if note is not None:
        note = text(note, 'note', NOTE_LIMIT)
    row = db.execute('SELECT id FROM effort_links WHERE source=? AND target=? AND kind=? AND removed_at IS NULL',
                     (source, target, kind)).fetchone()
    if row:
        return row[0], False
    if kind in ACYCLIC and reaches(db, target, source, kind):
        raise GroupError(f'{source} {kind} {target} would make a cycle')
    cursor = db.execute('INSERT INTO effort_links(source,target,kind,note,at,by) VALUES(?,?,?,?,?,?)',
                        (source, target, kind, note, now(), who))
    return cursor.lastrowid, True


def unlink(db, link_id, who):
    """Idempotent: removing a link that is already removed succeeds (a retry after a lost response). Returns
    whether this call removed it."""
    row = db.execute('SELECT removed_at FROM effort_links WHERE id=?', (link_id,)).fetchone() if has(db, 'effort_links') else None
    if row is None:
        raise GroupError(f'No link #{link_id}')
    if row[0]:
        return False
    db.execute('UPDATE effort_links SET removed_at=?, removed_by=? WHERE id=?', (now(), who, link_id))
    return True


def replace_children(db, parent, expected_links, children, who):
    """Replace one parent's direct slices inside the caller's write transaction."""
    if not isinstance(expected_links, list) or any(type(i) is not int or i < 1 for i in expected_links):
        raise GroupError('expected_links must be a list of link IDs')
    if not isinstance(children, list):
        raise GroupError('children must be a list of effort IDs')
    children = effort_ids(children, 'children')
    parent_doc = known(db, [parent])[parent]
    if parent_doc.get('archived'):
        raise GroupError('Restore this effort before managing its children')
    current = {row['source']: row['id'] for row in live_links(db, parent)
               if row['kind'] == 'slice-of' and row['target'] == parent}
    if current.keys() == set(children):
        return
    if set(current.values()) != set(expected_links):
        raise GroupError('Stale child links. Reopen Manage children to see the current links.')
    wanted = set(children)
    for child, link_id in current.items():
        if child not in wanted:
            unlink(db, link_id, who)
    for child in children:
        if child not in current:
            link(db, child, parent, 'slice-of', None, who)


def phrased(links, effort_id):
    """Links as seen from one effort: [{'id', 'phrase', 'other', 'kind', 'note'}]."""
    out = []
    for item in links:
        outgoing = item['source'] == effort_id
        if not outgoing and item['target'] != effort_id:
            continue
        out.append({'id': item['id'], 'kind': item['kind'], 'note': item['note'],
                    'phrase': PHRASES[item['kind']][0 if outgoing else 1],
                    'other': item['target'] if outgoing else item['source']})
    return out


# Views -----------------------------------------------------------------------------------------------------

def member_rows(group, efforts, asks, pull_requests, last_work, stale_hours, is_stale):
    rows = []
    for member in group['members']:
        doc = efforts.get(member['effort'])
        if doc is None:
            continue
        criteria = [c for c in doc['criteria'] if c['status'] != 'retired']
        mine = [a for a in asks if a['effort'] == doc['id']] if not doc.get('archived') and doc['status'] != 'complete' else []
        rows.append({'id': doc['id'], 'title': doc['title'], 'status': doc['status'], 'archived': bool(doc.get('archived')),
                     'criteria_met': sum(c['status'] == 'met' for c in criteria), 'criteria_total': len(criteria),
                     'stale': is_stale(doc, last_work.get(doc['id']), stale_hours),
                     'asks_open': sum(a['status'] == 'open' for a in mine),
                     'asks_blocking': sum(needs_user(a) for a in mine),
                     'asks_defaulted': sum(a['status'] == 'defaulted' for a in mine),
                     'pull_requests': [p['url'] for p in pull_requests if doc['id'] in p.get('efforts', [])],
                     'next': doc['next']})
    return rows


def summary(group, rows):
    live = [r for r in rows if not r['archived']]
    return {'id': group['id'], 'title': group['title'], 'goal': group['goal'], 'notes': group['notes'],
            'status': group['status'], 'revision': group['revision'], 'origin_key': group.get('origin_key'),
            'members': rows, 'total': len(live), 'complete': sum(r['status'] == 'complete' for r in live),
            'stale': sum(r['stale'] for r in live), 'asks_open': sum(r['asks_open'] for r in live),
            'asks_blocking': sum(r['asks_blocking'] for r in live), 'asks_defaulted': sum(r['asks_defaulted'] for r in live),
            'criteria_met': sum(r['criteria_met'] for r in live), 'criteria_total': sum(r['criteria_total'] for r in live),
            'pull_requests': sorted({u for r in live for u in r['pull_requests']})}


def render_summary(s):
    out = [f'{s["id"]} [r{s["revision"]}; {s["status"]}] {s["title"]}', '  Goal: ' + s['goal']]
    out += ['  Note: ' + n for n in s['notes']]
    out.append(f'  {s["complete"]}/{s["total"]} complete · criteria {s["criteria_met"]}/{s["criteria_total"]} · '
               f'{s["stale"]} stale · {blocking_count(s["asks_blocking"])} · '
               f'{len(s["pull_requests"])} PRs')
    for r in s['members']:
        flags = [r['status']] + (['stale'] if r['stale'] else []) + (['archived'] if r['archived'] else [])
        if r['asks_blocking']:
            flags.append(f'{blocking_count(r["asks_blocking"])}')
        out.append(f'  - {r["id"]} [{"; ".join(flags)}; {r["criteria_met"]}/{r["criteria_total"]}] {r["title"]}')
    return '\n'.join(out)


def resume_section(effort_id, groups, efforts, links):
    """Resume's Groups and Links sections."""
    mine = for_effort(groups, effort_id)
    seen = phrased(links, effort_id)
    if not mine and not seen:
        return {'groups': [], 'links': []}, ''
    out = []
    for g in mine:
        out += ['', f'Group {g["id"]}: {g["title"]}', '  Goal: ' + g['goal']]
        out += ['  Group note (applies to this effort): ' + n for n in g['notes']]
        siblings = [m['effort'] for m in g['members'] if m['effort'] != effort_id]
        for other in siblings[:12]:
            d = efforts.get(other)
            if d:
                out.append(f'  - {other} [{d["status"]}] {d["title"]}')
        if len(siblings) > 12:
            out.append(f'  (and {len(siblings) - 12} more; `effort group show {g["id"]}`)')
    if seen:
        out += ['', 'Linked efforts:']
        for item in seen:
            d = efforts.get(item['other'])
            out.append(f'- #{item["id"]} {item["phrase"]} {item["other"]}' + (f' [{d["status"]}] {d["title"]}' if d else '')
                       + (f' — {item["note"]}' if item['note'] else ''))
    return {'groups': [{'id': g['id'], 'title': g['title'], 'goal': g['goal'], 'notes': g['notes']} for g in mine],
            'links': seen}, '\n' + '\n'.join(out)
