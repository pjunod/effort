"""Read-only progress views derived from recorded effort and ask events."""

from collections import defaultdict
import datetime as dt
from zoneinfo import ZoneInfo

from asks import needs_user
import classification
import history
import records

EASTERN = ZoneInfo('America/New_York')
ATTENTION_HOURS = 72
FLOW_DAYS = 7
FLOW_KINDS = {'create': 'created', 'finish': 'finished', 'reopen': 'reopened'}


def utc_now():
    return dt.datetime.now(dt.timezone.utc)


def instant(value):
    return dt.datetime.fromisoformat(value.replace('Z', '+00:00'))


def acceptance_events(conn, effort_id):
    """Yield scope and assessment transitions in revision order with their post-event totals."""
    prior = {}
    for event, doc in history.iter_documents(conn, effort_id):
        initial = not prior
        before = {c['id']: c for c in prior.get('criteria', [])}
        criteria = doc['criteria']
        changes = []
        for item in criteria:
            old = before.get(item['id'])
            status = item['status']
            if old is None:
                change = 'added'
            elif old['status'] != status:
                change = {'met': 'met', 'open': 'reopened', 'retired': 'retired'}[status]
            elif old['text'] != item['text']:
                change = 'edited'
            elif status == 'met' and (old.get('evidence') != item.get('evidence')
                                      or old.get('assessment') != item.get('assessment')):
                change = 'reassessed'
            else:
                continue
            changes.append({'kind': change, **item})
        scope = {field: doc[field] for field in ('outcome', 'constraints', 'exclusions')
                 if not initial and doc.get(field) != prior.get(field)}
        if initial or changes or scope:
            summary = None
            if event['kind'] in ('checkpoint', 'handoff'):
                summary = (doc.get('checkpoint') or {}).get('summary')
            elif event['kind'] == 'scope' or doc.get('last_scope_change') != prior.get('last_scope_change'):
                summary = (doc.get('last_scope_change') or {}).get('reason')
            yield {'revision': event['revision'], 'at': event['at'], 'initial': initial,
                   'summary': summary, 'scope': scope, 'changes': changes,
                   'met': sum(c['status'] == 'met' for c in criteria),
                   'eligible': sum(c['status'] != 'retired' for c in criteria)}
        prior = doc


def attention(conn, now):
    cutoff = now - dt.timedelta(hours=ATTENTION_HOURS)
    open_efforts = {}
    for doc in records.effort_docs(conn).values():
        if not doc.get('archived') and doc['status'] != 'complete':
            open_efforts[doc['id']] = doc
    asks = [{'id': ask['id'], 'question': ask['question'], 'kind': ask['kind'],
             'asked_at': ask['asked_at'], 'effort': ask['effort'], 'title': open_efforts[ask['effort']]['title']}
            for ask in records.listing(conn, 'asks')
            if needs_user(ask) and ask['effort'] in open_efforts]
    asks.sort(key=lambda row: (instant(row['asked_at']), row['id']))

    checkpoints = conn.execute("""
        SELECT effort, COUNT(*) AS count, MAX(revision) AS revision
        FROM events
        WHERE kind='checkpoint' AND julianday(at) BETWEEN julianday(?) AND julianday(?)
        GROUP BY effort
    """, (cutoff.isoformat(), now.isoformat()))
    stalled = []
    for effort_id, count, revision in checkpoints:
        doc = open_efforts.get(effort_id)
        if doc is None or instant(doc['created_at']) > cutoff:
            continue
        last_met = None
        for entry in acceptance_events(conn, effort_id):
            if any(c['status'] == 'met' and c['kind'] in ('met', 'added') for c in entry['changes']):
                last_met = entry['at']
        if last_met is None or instant(last_met) < cutoff:
            stalled.append({'effort': effort_id, 'title': doc['title'], 'created_at': doc['created_at'],
                            'checkpoints': count, 'revision': revision, 'last_met_at': last_met})
    stalled.sort(key=lambda row: (-row['checkpoints'], row['title'].casefold(), row['effort']))
    return {'observed_at': now.isoformat(), 'open_efforts': len(open_efforts),
            'blocked_efforts': len({row['effort'] for row in asks}), 'asks': asks,
            'window_hours': ATTENTION_HOURS, 'stalled': stalled}


def lifecycle(conn, start=None, stop=None):
    """Yield recorded transitions, including edits that complete or reopen an effort."""
    sql = "SELECT sequence, effort, kind, at, revision FROM events WHERE kind IN ('create','finish','reopen','edit')"
    parameters = []
    if start is not None:
        sql += ' AND julianday(at) >= julianday(?)'
        parameters.append(start.isoformat())
    if stop is not None:
        sql += ' AND julianday(at) < julianday(?)'
        parameters.append(stop.isoformat())
    rows = conn.execute(sql + ' ORDER BY julianday(at), sequence', parameters)
    for sequence, effort_id, kind, stamp, revision in rows:
        if kind == 'edit':
            # The dashboard can finish or reopen an effort in the same operation that edits it.
            previous = conn.execute('SELECT MAX(sequence) FROM events WHERE effort=? AND sequence<?',
                                    (effort_id, sequence)).fetchone()[0]
            if previous is None:
                continue
            before, after = [doc['status'] for _, doc in history.iter_documents(conn, effort_id, previous, sequence)]
            if before == after or 'complete' not in (before, after):
                continue
            kind = 'finish' if after == 'complete' else 'reopen'
        yield effort_id, kind, stamp, revision


def flow(conn, now):
    today = now.astimezone(EASTERN).date()
    first = today - dt.timedelta(days=FLOW_DAYS)
    days = {(first + dt.timedelta(days=i)).isoformat(): [] for i in range(FLOW_DAYS)}
    start = dt.datetime.combine(first, dt.time.min, EASTERN)
    stop = dt.datetime.combine(today, dt.time.min, EASTERN)
    membership = defaultdict(list)
    active_groups = []
    for group in records.listing(conn, 'groups'):
        if group['status'] == 'active':
            active_groups.append({'id': group['id'], 'title': group['title']})
            for item in group['members']:
                membership[item['effort']].append(group['id'])

    efforts = records.effort_docs(conn)
    classified = classification.listing(conn)
    projects = {eid: classification.project_label(classified.get(eid, {}).get('project')) for eid in efforts}
    for effort_id, kind, stamp, revision in lifecycle(conn, start, stop):
        if effort_id not in efforts:
            continue
        day = instant(stamp).astimezone(EASTERN).date().isoformat()
        days[day].append({'effort': effort_id, 'title': efforts[effort_id]['title'], 'kind': FLOW_KINDS[kind],
                          'at': stamp, 'revision': revision, 'project': projects[effort_id],
                          'groups': membership.get(effort_id, [])})
    return {'timezone': EASTERN.key, 'days': [{'date': day, 'events': events} for day, events in days.items()],
            'projects': sorted(set(projects.values())),
            'groups': sorted(active_groups, key=lambda group: (group['title'].casefold(), group['id']))}
