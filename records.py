"""Storage for registry records that live beside efforts: asks (A-…) and groups (G-…), plus effort links.

Each record has its own revision and event log. Writes take the same lock and use the same operations table as
effort writes, but never write the effort row, so they cannot bump an effort's revision or take over a handed-off
effort (the rule reviews follow; see reviews.mutate). Tables are created on first write, so a reader of an older
registry sees them as empty.
"""
import datetime as dt
import hashlib
import json

TABLES = ('asks', 'groups')
SCHEMA = '''
CREATE TABLE IF NOT EXISTS asks (
    id TEXT PRIMARY KEY, revision INTEGER NOT NULL, effort TEXT, status TEXT NOT NULL, document TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS asks_effort ON asks(effort);
CREATE TABLE IF NOT EXISTS groups (
    id TEXT PRIMARY KEY, revision INTEGER NOT NULL, effort TEXT, status TEXT NOT NULL, document TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS record_events (
    sequence INTEGER PRIMARY KEY AUTOINCREMENT, record TEXT NOT NULL, revision INTEGER NOT NULL,
    kind TEXT NOT NULL, at TEXT NOT NULL, agent TEXT NOT NULL, session TEXT NOT NULL, document TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS record_events_record ON record_events(record);
CREATE TABLE IF NOT EXISTS effort_links (
    id INTEGER PRIMARY KEY, source TEXT NOT NULL, target TEXT NOT NULL, kind TEXT NOT NULL, note TEXT,
    at TEXT NOT NULL, by TEXT NOT NULL, removed_at TEXT, removed_by TEXT
);
CREATE UNIQUE INDEX IF NOT EXISTS effort_links_live ON effort_links(source, target, kind) WHERE removed_at IS NULL;
'''


class RecordError(Exception):
    pass


def now():
    return dt.datetime.now(dt.timezone.utc).isoformat(timespec='seconds')


def encoded(value):
    return json.dumps(value, sort_keys=True, separators=(',', ':'))


def ensure(db):
    """Inside the caller's transaction (executescript would commit it), create the tables statement by statement."""
    for statement in [s for s in SCHEMA.split(';') if s.strip()]:
        db.execute(statement)


def has(db, table):
    return db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name=?", (table,)).fetchone() is not None


def load(db, table, record_id):
    assert table in TABLES
    if not has(db, table):
        return None
    row = db.execute(f'SELECT document FROM {table} WHERE id=?', (record_id,)).fetchone()
    return json.loads(row[0]) if row else None


def get(db, table, record_id):
    doc = load(db, table, record_id)
    if doc is None:
        raise RecordError(f'Unknown {table[:-1]}: {record_id}')
    return doc


def listing(db, table, effort=None):
    assert table in TABLES
    if not has(db, table):
        return []
    if effort is None:
        rows = db.execute(f'SELECT document FROM {table} ORDER BY id')
    else:
        rows = db.execute(f'SELECT document FROM {table} WHERE effort=? ORDER BY id', (effort,))
    return [json.loads(r[0]) for r in rows]


def write(db, table, doc, kind, actor, stamp, revision=None):
    """Inside a transaction: store doc at its next revision and append an event. Returns the stored doc."""
    assert table in TABLES
    doc['revision'] = (doc.get('revision') or 0) + 1 if revision is None else revision
    doc['updated_at'] = stamp
    doc.setdefault('created_at', stamp)
    body = encoded(doc)
    db.execute(f'INSERT INTO {table} VALUES(?,?,?,?,?) ON CONFLICT(id) DO UPDATE SET revision=excluded.revision, '
               'effort=excluded.effort, status=excluded.status, document=excluded.document',
               (doc['id'], doc['revision'], doc.get('effort'), doc['status'], body))
    db.execute('INSERT INTO record_events(record,revision,kind,at,agent,session,document) VALUES(?,?,?,?,?,?,?)',
               (doc['id'], doc['revision'], kind, stamp, actor['provider'], actor['label'], body))
    return doc


def mutate(reg, table, record_id, kind, data, expected, operation, actor, change):
    """One record write under the registry lock; idempotent on `operation`.

    `change(doc, db)` gets a copy of the current document (None when creating) and returns the new document, or
    (document, [(table, other_document, kind), ...]) to update other records in the same transaction. A replay
    returns the original receipt: the caller must not repeat side effects from it.
    """
    if not isinstance(operation, str) or not operation.strip():
        raise RecordError('operation ID must be non-empty text')
    request = hashlib.sha256(encoded({'record': record_id, 'table': table, 'kind': kind, 'data': data,
                                      'expected': expected, 'actor': actor}).encode()).hexdigest()
    db = reg.db
    db.execute('BEGIN IMMEDIATE')
    try:
        ensure(db)
        previous = db.execute('SELECT * FROM operations WHERE id=?', (operation,)).fetchone()
        if previous:
            if previous['request_hash'] != request:
                raise RecordError('Operation ID already used with different input')
            db.rollback()
            return json.loads(previous['result']), True
        if record_id is None:
            if expected is not None:
                raise RecordError(f'{kind} does not take a revision')
            doc = None
        else:
            doc = get(db, table, record_id)
            if expected is None or expected != doc['revision']:
                raise RecordError(f'Stale {table[:-1]} revision: expected {expected}, current {doc["revision"]}. '
                                  f'Show {record_id} again and reconcile.')
        changed = change(json.loads(json.dumps(doc)) if doc is not None else None, db)
        doc, others = changed if isinstance(changed, tuple) else (changed, [])
        if record_id is None and load(db, table, doc['id']) is not None:
            raise RecordError(f'{doc["id"]} already exists (ID collision); retry with a new operation ID')
        stamp = now()
        doc = write(db, table, doc, kind, actor, stamp)
        for other_table, other, other_kind in others:
            write(db, other_table, other, other_kind, actor, stamp)
        result = {table[:-1]: doc, 'operation_id': operation}
        db.execute('INSERT INTO operations VALUES(?,?,?)', (operation, request, encoded(result)))
        db.commit()
    except BaseException:
        db.rollback()
        raise
    return result, False


def effort_docs(db, ids=None):
    """Effort documents by ID (all, or only `ids`), read in the caller's connection."""
    if ids is None:
        rows = db.execute('SELECT document FROM efforts')
    else:
        ids = list(ids)
        rows = db.execute(f'SELECT document FROM efforts WHERE id IN ({",".join("?" * len(ids))})', ids) if ids else []
    return {d['id']: d for d in (json.loads(r[0]) for r in rows)}


def delete_for_effort(db, effort_id, actor, stamp):
    """Inside the caller's (delete) transaction: drop the effort's asks and links, and its group memberships."""
    if has(db, 'asks'):
        ids = [r[0] for r in db.execute('SELECT id FROM asks WHERE effort=?', (effort_id,))]
        for ask_id in ids:
            db.execute('DELETE FROM record_events WHERE record=?', (ask_id,))
        db.execute('DELETE FROM asks WHERE effort=?', (effort_id,))
    if has(db, 'effort_links'):
        db.execute('DELETE FROM effort_links WHERE source=? OR target=?', (effort_id, effort_id))
    if has(db, 'groups'):
        for group in listing(db, 'groups'):
            members = [m for m in group['members'] if m['effort'] != effort_id]
            if len(members) != len(group['members']):
                group['members'] = members
                write(db, 'groups', group, 'member-deleted', actor, stamp)
