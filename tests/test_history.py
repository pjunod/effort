"""Compact history, migration and backup-contention tests; all material stays on the external drive."""
from contextlib import closing
import json
from pathlib import Path
import random
import sqlite3
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from unittest.mock import patch

SOURCE = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(SOURCE))
import os
import effort
os.environ['CODEX_HOME'] = str(effort.ROOT / 'claude/effort-registry-tests-no-codex')  # Never the real Codex logs.
import history
import ui_server

SCRATCH = effort.ROOT / 'claude/effort-registry-compact-tests'
SCRATCH.mkdir(parents=True, exist_ok=True)


def random_json(rng, depth=0):
    choice = rng.randrange(9 if depth < 3 else 6)
    if choice == 0:
        return rng.choice([True, False, None])
    if choice == 1:
        return rng.randrange(-3, 4)
    if choice == 2:
        return rng.choice([1.0, 0.5, -2.25])
    if choice in (3, 4):
        return rng.choice(['', 'a', 'é', 'x' * rng.randrange(300, 700)])
    if choice == 5:
        return 'line\n' * rng.randrange(60, 90)
    if choice in (6, 7):
        return {rng.choice('abcdef'): random_json(rng, depth + 1) for _ in range(rng.randrange(4))}
    return [random_json(rng, depth + 1) for _ in range(rng.randrange(4))]


def mutate_json(rng, value):
    if isinstance(value, dict) and value and rng.random() < .7:
        out = dict(value)
        key = rng.choice(list(out))
        if rng.random() < .2:
            del out[key]
        else:
            out[key] = mutate_json(rng, out[key])
        if rng.random() < .3:
            out[rng.choice('ghij')] = random_json(rng)
        return out
    if isinstance(value, list) and value and rng.random() < .7:
        out = list(value)
        index = rng.randrange(len(out))
        roll = rng.random()
        if roll < .2:
            del out[index]
        elif roll < .4:
            out.append(random_json(rng))
        else:
            out[index] = mutate_json(rng, out[index])
        return out
    if isinstance(value, str) and len(value) > 200 and rng.random() < .7:
        at = rng.randrange(len(value))
        return value[:at] + rng.choice(['', 'inserted', 'é\n']) + value[at + rng.randrange(3):]
    if value == 1 and rng.random() < .5:
        return rng.choice([True, 1.0])  # Values Python's == conflates must still be preserved.
    return random_json(rng)


class DeltaTest(unittest.TestCase):
    def test_random_documents_round_trip_exactly(self):
        rng = random.Random(20261121)
        for _ in range(3000):
            a = random_json(rng)
            b = mutate_json(rng, a)
            change = history.diff(a, b)
            if change is None:
                self.assertTrue(history.same(a, b))
                continue
            before = history.encoded(a)
            result = history.apply(a, json.loads(history.encoded(change)))
            self.assertEqual(history.encoded(result), history.encoded(b))
            self.assertTrue(history.same(result, b))
            self.assertEqual(history.encoded(a), before, 'apply must not modify its input')

    def test_long_string_change_is_a_small_splice(self):
        status = ''.join(f'?? file-{i:06}.txt\n' for i in range(20000))
        changed = status.replace('file-010000', 'file-010000-renamed')
        change = history.diff({'status': status}, {'status': changed})
        self.assertLess(len(history.encoded(change)), 200)
        self.assertEqual(history.apply({'status': status}, change)['status'], changed)
        # Separate edits far apart become separate splices, not one span covering everything between them.
        spread = status.replace('file-000100', 'a').replace('file-019900', 'b').replace('file-010000\n', '')
        change = history.diff(status, spread)
        self.assertLess(len(history.encoded(change)), 200)
        self.assertEqual(history.apply(status, change), spread)

    def test_compressed_columns_round_trip(self):
        for text in [None, 'short', 'é' * 5000]:
            self.assertEqual(history.unpack(history.pack(text)), text)
        self.assertIsInstance(history.pack('x' * 5000), bytes)


class Fixture:
    """A registry in a temporary external-drive store, optionally created with the schema-1 layout."""

    def __init__(self, legacy):
        self.temp = tempfile.TemporaryDirectory(dir=SCRATCH)
        self.root = Path(self.temp.name)
        self.store = self.root / 'store'
        self.store.mkdir()
        if legacy:
            with closing(sqlite3.connect(self.store / 'registry.sqlite3')) as c:
                c.executescript(effort.LEGACY_SCHEMA)
        self.registry = effort.Registry(self.store)
        self.number = 0

    def close(self):
        self.registry.db.close()
        self.temp.cleanup()

    def op(self):
        self.number += 1
        return f'op-{self.number}'

    def create(self, title):
        data = {'title': title, 'request': 'Keep history', 'outcome': 'History kept',
                'criteria': ['Every revision is preserved'], 'work': ['Write history'], 'next': 'Start'}
        result, _ = self.registry.mutate(None, 'create', data, None, self.op(), 'claude', 's',
                                         lambda _: effort.create_document(data, self.root))
        return result['effort']

    def change(self, effort_id, function, kind='checkpoint', operation=None):
        revision = self.registry.get(effort_id)['revision']
        return self.registry.mutate(effort_id, kind, {'n': self.number}, revision, operation or self.op(),
                                    'codex', 's', function)

    def cli(self, *args, expected=0):
        proc = subprocess.run([sys.executable, str(SOURCE / 'effort.py'), '--store', str(self.store), *args],
                              input='', capture_output=True, text=True, cwd=self.root,
                              env={'PYTHONDONTWRITEBYTECODE': '1', 'PATH': '/usr/bin:/bin'})
        assert proc.returncode == expected, proc.stderr + proc.stdout
        return proc.stdout

    def populate(self, rng, efforts=4, revisions=40):
        ids = [self.create(f'Effort {i}')['id'] for i in range(efforts)]
        status = ''.join(f'?? cache/blob-{i:06}.bin\n' for i in range(4000))
        for step in range(revisions):
            for effort_id in ids:
                def change(doc, step=step):
                    nonlocal status
                    if rng.random() < .5:
                        at = rng.randrange(len(status))
                        status = status[:at] + f'?? new-{step}.txt\n' + status[at:]
                    doc['checkpoint'] = {'at': f't{step}', 'kind': 'checkpoint', 'summary': f'step {step}',
                                         'snapshot': {'status': status, 'dirty': True, 'head': None}}
                    doc['evidence'].append({'id': f'EV-{step}', 'status': rng.choice(['passed', 'running']),
                                            'summary': 'x' * rng.randrange(10, 400)})
                    if doc['evidence'] and rng.random() < .3:
                        doc['evidence'][0]['status'] = rng.choice(['passed', 'failed', 1, True, 1.0])
                    if rng.random() < .2:
                        doc['work'] = doc['work'][1:]
                    doc['next'] = f'Step {step + 1} — é'
                    return doc
                self.change(effort_id, change, kind=rng.choice(['checkpoint', 'evidence', 'check-start', 'trace']))
        return ids

    def observable(self, ids, operations):
        """Everything a user can see of history and receipts, as text."""
        reader = ui_server.Reader(self.store)
        return {
            'cli': {i: self.cli('history', i, '--json', '--limit', '1000') for i in ids},
            'cli_default': {i: self.cli('history', i, '--json') for i in ids},
            'reader': {i: json.dumps(reader.history(i)) for i in ids},
            'replays': {op: json.dumps(self.registry.receipt(
                self.registry.db.execute('SELECT * FROM operations WHERE id=?', (op,)).fetchone()), sort_keys=False)
                for op in operations},
        }


class MigrationTest(unittest.TestCase):
    def setUp(self):
        self.fixture = Fixture(legacy=True)
        self.addCleanup(self.fixture.close)

    def test_migration_preserves_every_revision_and_receipt(self):
        f = self.fixture
        rng = random.Random(7)
        ids = f.populate(rng)
        doomed = f.create('Deleted before migration')
        f.registry.delete(doomed['id'], doomed['revision'], f.op(), 'human', 's', 'test deletion')
        highest = f.registry.db.execute("SELECT seq FROM sqlite_sequence WHERE name='events'").fetchone()[0]
        operations = [r[0] for r in f.registry.db.execute('SELECT id FROM operations')]
        before = f.observable(ids, operations)
        size_before = (f.store / 'registry.sqlite3').stat().st_size
        f.registry.db.close()

        dry = json.loads(f.cli('migrate', '--dry-run', '--json'))
        self.assertEqual(dry['schema_before'], 1)
        with closing(sqlite3.connect(f.store / 'registry.sqlite3')) as c:
            self.assertEqual(c.execute('PRAGMA user_version').fetchone()[0], 1, 'dry run must not write')

        report = json.loads(f.cli('migrate', '--json'))
        self.assertEqual(report['fingerprint'] if 'fingerprint' in report else report['verified'], dry['fingerprint'])
        self.assertEqual(report['integrity'], 'ok')
        self.assertEqual(report['journal_mode'], 'wal')
        self.assertFalse(report['warnings'])
        self.assertLess(report['bytes_after'], size_before / 5)
        backup = Path(report['pre_migration_backup'])
        with closing(sqlite3.connect(backup)) as c:
            self.assertEqual(c.execute('PRAGMA user_version').fetchone()[0], 1)
            self.assertEqual(c.execute('PRAGMA integrity_check').fetchone()[0], 'ok')
        self.assertTrue((backup.parent / (backup.stem + '-report.json')).is_file())

        f.registry = effort.Registry(f.store)
        self.assertEqual(f.registry.version, 2)
        self.assertGreater(f.registry.db.execute('SELECT COUNT(*) FROM events WHERE delta IS NOT NULL').fetchone()[0], 0)
        self.assertEqual(f.observable(ids, operations), before)

        # Replaying an old operation through the CLI still returns its original receipt.
        new = f.create('After migration')
        self.assertGreater(new['revision'], 0)
        first = f.registry.db.execute('SELECT sequence FROM events WHERE effort=?', (new['id'],)).fetchone()[0]
        self.assertGreater(first, highest, 'sequence numbers of deleted events must not be reused')
        self.assertEqual(json.loads(f.cli('migrate', '--json'))['result'], 'already compact')

        # A pre-migration CLI that re-runs its schema script afterwards resets user_version; it is repaired.
        f.registry.db.close()
        with closing(sqlite3.connect(f.store / 'registry.sqlite3')) as c:
            c.executescript(effort.LEGACY_SCHEMA)
        f.registry = effort.Registry(f.store)
        self.assertEqual(f.registry.version, history.SCHEMA)
        self.assertEqual(f.observable(ids, operations), before)

    def test_concurrent_writer_cannot_slip_in_while_migration_measures(self):
        f = self.fixture
        f.populate(random.Random(5), efforts=2, revisions=3)
        measure, attempts = history.fingerprint, []

        def fingerprint_then_write(conn):
            result = measure(conn)
            if not attempts:  # The live failure: another session's handoff landed after "before" was taken.
                other = sqlite3.connect(f.store / 'registry.sqlite3', timeout=0)
                try:
                    other.execute("INSERT INTO operations VALUES('intruder','x','{}')")
                    other.commit()
                    attempts.append('committed')
                except sqlite3.OperationalError as exc:
                    attempts.append(str(exc))
                finally:
                    other.close()
            return result
        with patch.object(history, 'fingerprint', fingerprint_then_write):
            report = effort.migrate(f.registry)
        self.assertEqual(attempts, ['database is locked'])
        self.assertEqual(report['integrity'], 'ok')
        self.assertEqual(f.registry.version, history.SCHEMA)

    def test_new_revisions_after_migration_stay_exact(self):
        f = self.fixture
        ids = f.populate(random.Random(3), efforts=2, revisions=5)
        f.registry.db.close()
        f.cli('migrate')
        f.registry = effort.Registry(f.store)
        rng = random.Random(11)
        for effort_id in [ids[0], f.create('Created after migration')['id']]:
            expected = [history.encoded(f.registry.get(effort_id))]
            for _ in range(150):  # More than MAX_DELTAS, so new snapshots are taken mid-chain.
                def change(doc):
                    changed = mutate_json(rng, doc)
                    changed = changed if isinstance(changed, dict) else {'value': changed}
                    return changed | {'id': doc['id'], 'revision': doc['revision']}
                result, _ = f.change(effort_id, change)
                expected.append(history.encoded(result['effort']))
            rows = history.events(f.registry.db, effort_id)
            self.assertEqual([r['document'] for r in rows][:151], expected[::-1])
            snapshots = f.registry.db.execute('SELECT COUNT(*) FROM events WHERE effort=? AND document IS NOT NULL',
                                              (effort_id,)).fetchone()[0]
            self.assertGreaterEqual(snapshots, 2)
            for limit in [1, 7, 64, 65, 200]:
                self.assertEqual(history.events(f.registry.db, effort_id, limit=limit), rows[:limit])


class ContentionTest(unittest.TestCase):
    def setUp(self):
        self.fixture = Fixture(legacy=False)
        self.addCleanup(self.fixture.close)
        root = str(self.fixture.root)
        for args in [['init', '-q'], ['-c', 'user.email=t@example.invalid', '-c', 'user.name=T',
                                      'commit', '-q', '--allow-empty', '-m', 'initial']]:
            subprocess.run(['git', '-C', root, *args], check=True, capture_output=True)
        self.doc = self.fixture.create('Contended')

    def test_new_registry_uses_wal_and_compact_schema(self):
        db = self.fixture.registry.db
        self.assertEqual(db.execute('PRAGMA journal_mode').fetchone()[0], 'wal')
        self.assertEqual(db.execute('PRAGMA user_version').fetchone()[0], history.SCHEMA)

    def test_open_never_writes_and_readers_proceed_during_a_write_transaction(self):
        writer = sqlite3.connect(self.fixture.store / 'registry.sqlite3', timeout=0)
        self.addCleanup(writer.close)
        writer.execute('BEGIN IMMEDIATE')
        writer.execute("UPDATE efforts SET document=document")
        started = time.monotonic()
        out = self.fixture.cli('resume', self.doc['id'], '--json')
        self.assertEqual(json.loads(out)['effort']['id'], self.doc['id'])
        self.fixture.cli('history', self.doc['id'], '--json')
        self.assertLess(time.monotonic() - started, 10)
        writer.rollback()

    def test_writers_commit_while_a_backup_holds_its_snapshot(self):
        f = self.fixture
        reader = sqlite3.connect(f.store / 'registry.sqlite3')
        self.addCleanup(reader.close)
        reader.execute('BEGIN')
        reader.execute('SELECT COUNT(*) FROM events').fetchone()  # What a backup holds for its whole duration.
        started = time.monotonic()
        out = f.cli('checkpoint', self.doc['id'], '--expect-revision', '1', '--op-id', 'during-backup',
                    '--agent', 'codex', '--session', 's', '--data', str(self.write_json(
                        {'summary': 'Committed during backup', 'next': 'Continue'})))
        self.assertIn('r2', out)
        self.assertLess(time.monotonic() - started, 10)
        reader.rollback()

    def test_real_backup_runs_concurrently_with_writes(self):
        f = self.fixture
        big = 'y' * 2_000_000
        for i in range(6):
            f.change(self.doc['id'], lambda d, i=i: d | {'next': f'{i}{big}'})
        errors = []
        done = threading.Event()

        def back_up():
            registry = effort.Registry(f.store)
            try:
                while not done.is_set():
                    registry.backup(folder=f.root / 'loop-backups', keep=2)
            except Exception as exc:  # noqa: BLE001 — surfaced below
                errors.append(exc)
            finally:
                registry.db.close()
        thread = threading.Thread(target=back_up)
        thread.start()
        try:
            for i in range(10):
                f.change(self.doc['id'], lambda d, i=i: d | {'next': f'write {i}'})
        finally:
            done.set()
            thread.join(timeout=60)
        self.assertFalse(errors)
        self.assertEqual(f.registry.get(self.doc['id'])['next'], 'write 9')
        for copy in (f.root / 'loop-backups').glob('*.sqlite3'):
            with closing(sqlite3.connect(copy)) as c:
                self.assertEqual(c.execute('PRAGMA integrity_check').fetchone()[0], 'ok')
        self.assertFalse(list((f.root / 'loop-backups').glob('*.partial')))

    def test_workspace_fingerprint_is_taken_before_the_write_lock(self):
        f = self.fixture
        real, calls, other_writes = effort._fingerprint, [], []

        def slow_fingerprint(path):
            calls.append(path)
            other = sqlite3.connect(f.store / 'registry.sqlite3', timeout=0)
            try:  # Another session writing while this workspace is being hashed.
                other.execute("INSERT INTO operations VALUES(?, 'x', '{}')", ('other-' + str(len(calls)),))
                other.commit()
                other_writes.append('ok')
            except sqlite3.OperationalError as exc:
                other_writes.append(str(exc))
            finally:
                other.close()
            return real(path)
        with patch.object(effort, '_fingerprint', slow_fingerprint):
            result, _ = f.registry.mutate(
                self.doc['id'], 'checkpoint', {'n': 1}, 1, 'prefetched', 'codex', 's',
                lambda d: effort.update_checkpoint(d, {'summary': 'Prefetched', 'next': 'Go'}, str(f.root), 'checkpoint'),
                prefetch=[str(f.root)])
        self.assertEqual(other_writes, ['ok'])
        self.assertEqual(len(calls), 1, 'the callback must reuse the prefetched fingerprint')
        self.assertNotIn('error', result['effort']['checkpoint']['snapshot'])
        self.assertIsNone(getattr(effort._prefetched, 'states', None), 'the cache must not outlive the mutation')

    def test_backup_is_a_single_self_contained_file(self):
        target = self.fixture.registry.backup(folder=self.fixture.root / 'single', keep=0)
        with closing(sqlite3.connect(f'file:{target}?mode=ro', uri=True)) as c:
            self.assertEqual(c.execute('PRAGMA journal_mode').fetchone()[0], 'delete')
            self.assertEqual(c.execute('PRAGMA integrity_check').fetchone()[0], 'ok')
        self.assertEqual(sorted(p.name for p in target.parent.iterdir()), [target.name])

    def test_backups_follow_a_cadence_not_every_mutation(self):
        f = self.fixture
        folder = f.store / 'backups'
        self.assertEqual(len(list(folder.glob('*.sqlite3'))), 1)  # The first write had no backup yet.
        for i in range(3):
            f.change(self.doc['id'], lambda d, i=i: d | {'next': str(i)})
        self.assertEqual(len(list(folder.glob('*.sqlite3'))), 1)
        with patch.object(effort, 'BACKUP_INTERVAL', 0):
            f.change(self.doc['id'], lambda d: d | {'next': 'due'})
        self.assertEqual(len(list(folder.glob('*.sqlite3'))), 2)

    def test_read_only_dashboard_reads_wal_store_with_no_open_writer(self):
        f = self.fixture
        f.change(self.doc['id'], lambda d: d | {'next': 'Visible'})
        f.registry.db.close()  # The last connection checkpoints and removes the WAL files.
        self.assertFalse((f.store / 'registry.sqlite3-shm').exists())
        reader = ui_server.Reader(f.store)
        self.assertEqual(reader.get(self.doc['id'])['next'], 'Visible')
        self.assertEqual(len(reader.history(self.doc['id'])), 2)
        f.registry = effort.Registry(f.store)

    def write_json(self, value):
        path = self.fixture.root / ('input-' + str(time.monotonic_ns()) + '.json')
        path.write_text(json.dumps(value))
        return path


if __name__ == '__main__':
    unittest.main()
