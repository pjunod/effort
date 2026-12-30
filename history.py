"""Compact revision history for the effort registry.

Schema 1 stored the full effort document in every event and every operation
receipt, so a registry with a few large documents grew to gigabytes. Schema 2
stores each event as either a full JSON snapshot (`document`) or a structural
delta against the previous event of the same effort (`delta`), and stores an
operation receipt's effort document as a reference to the event it produced.

Reads reproduce the exact canonical text that schema 1 stored: a delta is only
written when re-applying it yields byte-identical canonical JSON, and anything
that is not canonical is kept as a verbatim snapshot.
"""

import datetime as dt
import difflib
import hashlib
import json
import sqlite3
import zlib


SCHEMA = 2
# A new snapshot is written once the deltas since the last one would outweigh it,
# or after this many deltas, so a read replays a bounded amount of data.
MAX_DELTAS = 64
LONG_TEXT = 256  # Strings at least this long are diffed as splices, not replaced.
COMPRESS_AT = 512  # Stored snapshots and deltas at least this long are zlib-compressed.
EVENT_COLUMNS = ['sequence', 'effort', 'revision', 'kind', 'at', 'agent', 'session']


def encoded(value):
    return json.dumps(value, sort_keys=True, ensure_ascii=False, separators=(',', ':'))


def same(a, b):
    """JSON equality that, unlike ==, distinguishes 1, 1.0 and True."""
    if type(a) is not type(b):
        return False
    if type(a) is dict:
        return a.keys() == b.keys() and all(same(a[k], b[k]) for k in a)
    if type(a) is list:
        return len(a) == len(b) and all(same(x, y) for x, y in zip(a, b))
    return a == b


def _common_prefix(a, b):
    low, high = 0, min(len(a), len(b))
    while low < high:  # Binary search over slice comparisons is far faster than a per-character loop.
        mid = (low + high + 1) // 2
        if a[:mid] == b[:mid]:
            low = mid
        else:
            high = mid - 1
    return low


def diff(a, b):
    """Return a delta turning a into b, or None when they are identical.

    ['=', value]                 replace
    ['{', set, remove, nested]   object: set keys, remove keys, recurse into keys
    ['[', length, nested, tail]  array: recurse into indexes, truncate/extend
    ['~', [[start, end, text]]]  long string: replace a[start:end] with text, per splice
    """
    if same(a, b):
        return None
    if type(a) is dict and type(b) is dict:
        assigned, nested = {}, {}
        for key, value in b.items():
            if key not in a:
                assigned[key] = value
                continue
            change = diff(a[key], value)
            if change is None:
                continue
            if change[0] == '=':
                assigned[key] = change[1]
            else:
                nested[key] = change
        return ['{', assigned, [k for k in a if k not in b], nested]
    if type(a) is list and type(b) is list:
        nested = {}
        for index in range(min(len(a), len(b))):
            change = diff(a[index], b[index])
            if change is not None:
                nested[str(index)] = change
        return ['[', len(b), nested, b[len(a):]]
    if type(a) is str and type(b) is str and min(len(a), len(b)) >= LONG_TEXT:
        return ['~', _splices(a, b)]
    return ['=', b]


def _splices(a, b):
    """[[start, end, text], ...] in ascending order: a[start:end] is replaced by text."""
    start = _common_prefix(a, b)
    limit = min(len(a), len(b)) - start
    suffix = _common_prefix(a[::-1][:limit], b[::-1][:limit])
    old, new = a[start:len(a) - suffix], b[start:len(b) - suffix]
    if len(old) + len(new) < 4096 or '\n' not in old or old.count('\n') > 500_000:
        return [[start, len(a) - suffix, new]]
    # Multi-line text such as `git status` output usually changes in several separate places.
    old_lines, new_lines = old.splitlines(keepends=True), new.splitlines(keepends=True)
    offsets = [start]
    for line in old_lines:
        offsets.append(offsets[-1] + len(line))
    matcher = difflib.SequenceMatcher(None, old_lines, new_lines, autojunk=False)
    return [[offsets[i1], offsets[i2], ''.join(new_lines[j1:j2])]
            for tag, i1, i2, j1, j2 in matcher.get_opcodes() if tag != 'equal']


def apply(a, change):
    """Apply a delta without modifying a; unchanged subtrees are shared."""
    op = change[0]
    if op == '=':
        return change[1]
    if op == '{':
        _, assigned, removed, nested = change
        result = dict(a)
        for key in removed:
            del result[key]
        for key, sub in nested.items():
            result[key] = apply(a[key], sub)
        result.update(assigned)
        return result
    if op == '[':
        _, length, nested, tail = change
        result = list(a[:length])
        for index, sub in nested.items():
            result[int(index)] = apply(a[int(index)], sub)
        result.extend(tail)
        return result
    if op == '~':
        parts, position = [], 0
        for start, end, text in change[1]:
            parts += [a[position:start], text]
            position = end
        parts.append(a[position:])
        return ''.join(parts)
    raise ValueError('Unknown history delta operation: ' + repr(op))


def compact_columns(previous, text, deltas, delta_bytes):
    """Choose how to store an event whose canonical document text is `text`.

    previous: the previous event's document (parsed), or None.
    deltas, delta_bytes: deltas stored since the previous snapshot.
    Returns (document, delta): exactly one is a string.
    """
    if previous is None or deltas >= MAX_DELTAS:
        return text, None
    document = json.loads(text)
    if encoded(document) != text:  # Not canonical: keep it verbatim.
        return text, None
    change = diff(previous, document)
    stored = encoded(change if change is not None else ['{', {}, [], {}])
    if delta_bytes + len(stored) >= len(text):
        return text, None
    if encoded(apply(previous, json.loads(stored))) != text:  # Belt and braces: never store an inexact delta.
        return text, None
    return None, stored


def pack(text):
    """Column value for a snapshot or delta: larger text is stored zlib-compressed as a BLOB."""
    if text is None or len(text) < COMPRESS_AT:
        return text
    return zlib.compress(text.encode(), 6)


def unpack(value):
    return zlib.decompress(value).decode() if isinstance(value, bytes) else value


def columns(conn, table):
    return [row[1] for row in conn.execute(f'PRAGMA table_info({table})')]


def is_compact(conn):
    return 'delta' in columns(conn, 'events')


def events(conn, effort_id, limit=None, before=None):
    """Newest-first events of one effort as schema-1 rows (document is canonical text).

    limit: maximum number of events; before: only events with sequence <= before.
    """
    compact = is_compact(conn)
    bound = '' if before is None else ' AND sequence<=?'
    params = (effort_id,) + (() if before is None else (before,))
    wanted = [row[0] for row in conn.execute(
        f'SELECT sequence FROM events WHERE effort=?{bound} ORDER BY sequence DESC LIMIT ?',
        params + (-1 if limit is None else limit,))]
    if not wanted:
        return []
    oldest, newest = wanted[-1], wanted[0]
    result = [{**row, 'document': value if isinstance(value, str) else encoded(value)}
              for row, value in _replay(conn, effort_id, oldest, newest, compact)]
    result.reverse()
    return result


def _replay(conn, effort_id, oldest, newest, compact, parsed=False):
    start = oldest
    if compact and oldest:
        start = conn.execute('SELECT MAX(sequence) FROM events WHERE effort=? AND sequence<=? AND document IS NOT NULL',
                             (effort_id, oldest)).fetchone()[0]
        if start is None:
            raise sqlite3.DatabaseError(f'History for {effort_id} has no base snapshot')
    delta = 'delta' if compact else 'NULL'
    end = ' AND sequence<=?' if newest is not None else ''
    args = (effort_id, start) if newest is None else (effort_id, start, newest)
    rows = conn.execute(f'SELECT {",".join(EVENT_COLUMNS)},document,{delta} FROM events '
                        f'WHERE effort=? AND sequence>=?{end} ORDER BY sequence', args)
    current = None
    for row in rows:
        row = tuple(row)
        text = unpack(row[7])
        if text is not None:
            current = json.loads(text) if parsed else text
        else:
            if isinstance(current, str):
                current = json.loads(current)
            current = apply(current, json.loads(unpack(row[8])))
        if row[0] >= oldest:
            yield dict(zip(EVENT_COLUMNS, row[:7])), current


def iter_documents(conn, effort_id, first=0, last=None):
    """Yield (event metadata, effort document) in revision order without serializing snapshots."""
    yield from _replay(conn, effort_id, first, last, is_compact(conn), parsed=True)


def document_at(conn, effort_id, sequence):
    rows = events(conn, effort_id, limit=1, before=sequence)
    if not rows or rows[0]['sequence'] != sequence:
        return None
    return rows[0]['document']


def chain_state(conn, effort_id):
    """(previous document, deltas since snapshot, their bytes) for the next event of an effort."""
    latest = events(conn, effort_id, limit=1)
    if not latest:
        return None, 0, 0
    base = conn.execute('SELECT MAX(sequence) FROM events WHERE effort=? AND document IS NOT NULL',
                        (effort_id,)).fetchone()[0]
    deltas = [unpack(row[0]) for row in conn.execute('SELECT delta FROM events WHERE effort=? AND sequence>?',
                                                    (effort_id, base))]
    return json.loads(latest[0]['document']), len(deltas), sum(len(d) for d in deltas)


# Operation receipts -------------------------------------------------------

def receipt_text(result, sequence):
    """Store a receipt with its effort document replaced by a reference to the event that holds it."""
    if 'effort' not in result:
        return encoded(result)
    stored = {k: v for k, v in result.items() if k != 'effort'}
    stored['$effort_event'] = [result['effort']['id'], sequence]
    return encoded(stored)


def receipt(conn, text):
    """The receipt as schema 1 stored it (canonical JSON text)."""
    stored = json.loads(text)
    reference = stored.pop('$effort_event', None)
    if reference is None:
        return text
    document = document_at(conn, reference[0], reference[1])
    if document is None:
        raise sqlite3.DatabaseError(f'Operation receipt references missing event {reference[1]} of {reference[0]}')
    stored['effort'] = json.loads(document)
    return encoded(stored)


# Migration ----------------------------------------------------------------

def fingerprint(conn):
    """Digest of every event row and receipt exactly as schema 1 exposes them."""
    events_hash, receipts_hash = hashlib.sha256(), hashlib.sha256()
    total = 0
    for (effort_id,) in conn.execute('SELECT DISTINCT effort FROM events ORDER BY effort'):
        for event in reversed(events(conn, effort_id)):
            events_hash.update(encoded(event).encode() + b'\n')
            total += 1
    compact = is_compact(conn)
    count = 0
    for op_id, request_hash, text in conn.execute('SELECT id, request_hash, result FROM operations ORDER BY id'):
        receipts_hash.update(encoded([op_id, request_hash, receipt(conn, text) if compact else text]).encode() + b'\n')
        count += 1
    return {'events': total, 'events_sha256': events_hash.hexdigest(),
            'operations': count, 'operations_sha256': receipts_hash.hexdigest()}


def _plan(conn):
    """Yield (sequence, document, delta) for every event, in sequence order per effort."""
    for (effort_id,) in list(conn.execute('SELECT DISTINCT effort FROM events ORDER BY effort')):
        previous, deltas, size = None, 0, 0
        for sequence, text in conn.execute('SELECT sequence, document FROM events WHERE effort=? ORDER BY sequence',
                                           (effort_id,)):
            document, change = compact_columns(previous, text, deltas, size)
            if document is None:
                deltas, size = deltas + 1, size + len(change)
            else:
                deltas, size = 0, 0
            previous = json.loads(text)
            yield effort_id, sequence, document, change


def _receipt_plan(conn, events_by_revision):
    for op_id, text in conn.execute('SELECT id, result FROM operations ORDER BY id'):
        result = json.loads(text)
        effort_doc = result.get('effort') if isinstance(result, dict) else None
        key = (effort_doc.get('id'), effort_doc.get('revision')) if isinstance(effort_doc, dict) else None
        sequence = events_by_revision.get(key)
        if sequence is not None and encoded(result) == text:
            stored = conn.execute('SELECT document FROM events WHERE sequence=?', (sequence,)).fetchone()[0]
            if stored != encoded(effort_doc):
                sequence = None
        if sequence is None or encoded(result) != text:
            yield op_id, text, False  # Deleted effort, unmatched or non-canonical: keep verbatim.
            continue
        yield op_id, receipt_text(result, sequence), True


V2_EVENTS = '''
    CREATE TABLE events (
        sequence INTEGER PRIMARY KEY AUTOINCREMENT, effort TEXT NOT NULL,
        revision INTEGER NOT NULL, kind TEXT NOT NULL, at TEXT NOT NULL,
        agent TEXT NOT NULL, session TEXT NOT NULL, document TEXT, delta TEXT,
        CHECK ((document IS NULL) <> (delta IS NULL))
    )'''
V2_INDEX = 'CREATE INDEX IF NOT EXISTS events_effort ON events(effort, sequence)'


def dry_run(conn):
    """Measure a migration without writing. Returns a report."""
    snapshots = deltas = snapshot_bytes = delta_bytes = stored_bytes = 0
    for _, _, document, change in _plan(conn):
        if document is None:
            deltas, delta_bytes = deltas + 1, delta_bytes + len(change)
        else:
            snapshots, snapshot_bytes = snapshots + 1, snapshot_bytes + len(document)
        stored_bytes += len(pack(document if document is not None else change))
    raw_events = conn.execute('SELECT COALESCE(SUM(LENGTH(document)),0) FROM events').fetchone()[0]
    revisions = _revision_index(conn)
    kept = compacted = receipt_bytes = 0
    for _, text, ok in _receipt_plan(conn, revisions):
        compacted, kept = compacted + ok, kept + (not ok)
        receipt_bytes += len(text)
    raw_receipts = conn.execute('SELECT COALESCE(SUM(LENGTH(result)),0) FROM operations').fetchone()[0]
    return {'snapshots': snapshots, 'deltas': deltas, 'event_bytes_before': raw_events,
            'event_bytes_after': snapshot_bytes + delta_bytes, 'event_bytes_stored': stored_bytes,
            'receipts_compacted': compacted,
            'receipts_verbatim': kept, 'receipt_bytes_before': raw_receipts, 'receipt_bytes_after': receipt_bytes}


def _revision_index(conn):
    index = {}
    for effort_id, revision, sequence in conn.execute('SELECT effort, revision, sequence FROM events ORDER BY sequence'):
        index[(effort_id, revision)] = sequence  # The latest event of a revision is the one a mutation produced.
    return index


def migrate(conn):
    """Rewrite a schema-1 database as schema 2 inside one transaction; verify before committing.

    The caller takes the backup first and runs VACUUM afterwards (outside the transaction).
    """
    # Everything, including the "before" fingerprint, happens under the write lock so a concurrent
    # write cannot land between measuring and converting.
    conn.execute('BEGIN IMMEDIATE')
    try:
        before = fingerprint(conn)
        report = {'snapshots': 0, 'deltas': 0, 'event_bytes_stored': 0, 'receipts_compacted': 0, 'receipts_verbatim': 0,
                  'event_bytes_before': conn.execute('SELECT COALESCE(SUM(LENGTH(document)),0) FROM events').fetchone()[0],
                  'receipt_bytes_before': conn.execute('SELECT COALESCE(SUM(LENGTH(result)),0) FROM operations').fetchone()[0]}
        revisions = _revision_index(conn)
        sequence_seed = conn.execute("SELECT seq FROM sqlite_sequence WHERE name='events'").fetchone()
        conn.execute(V2_EVENTS.replace('CREATE TABLE events', 'CREATE TABLE events_v2'))
        for effort_id, sequence, document, change in _plan(conn):
            stored = pack(document), pack(change)
            report['snapshots' if document is not None else 'deltas'] += 1
            report['event_bytes_stored'] += len(stored[0] if document is not None else stored[1])
            conn.execute(f'INSERT INTO events_v2 SELECT {",".join(EVENT_COLUMNS)}, ?, ? FROM events WHERE sequence=?',
                         (*stored, sequence))
        receipts = list(_receipt_plan(conn, revisions))
        for _, text, ok in receipts:
            report['receipts_compacted' if ok else 'receipts_verbatim'] += 1
        report['receipt_bytes_after'] = sum(len(text) for _, text, _ in receipts)
        conn.execute('DROP TABLE events')
        conn.execute('ALTER TABLE events_v2 RENAME TO events')
        conn.execute(V2_INDEX)
        if sequence_seed is not None:  # Never reuse sequence numbers of deleted events.
            conn.execute("UPDATE sqlite_sequence SET seq=MAX(seq, ?) WHERE name='events'", (sequence_seed[0],))
        for op_id, text, _ in receipts:
            conn.execute('UPDATE operations SET result=? WHERE id=?', (text, op_id))
        conn.execute(f'PRAGMA user_version={SCHEMA}')
        after = fingerprint(conn)
        if after != before:
            raise sqlite3.DatabaseError(f'Migration verification failed: before {before}, after {after}')
        conn.commit()
    except BaseException:
        conn.rollback()
        raise
    report.update(verified=before, migrated_at=dt.datetime.now(dt.timezone.utc).isoformat(timespec='seconds'))
    return report
