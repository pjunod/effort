"""Cache markers, the build floor, the janitor front end and low-space registry behaviour."""
from collections import namedtuple
import contextlib
import io
import json
import os
from pathlib import Path
import sqlite3
import subprocess
import sys
import tempfile
import unittest
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import caches
import effort
os.environ['CODEX_HOME'] = str(effort.ROOT / 'claude/effort-registry-tests-no-codex')  # Never the real Codex logs.

SCRATCH = effort.ROOT / 'claude/effort-registry-redesign-tests'
GIB = 1024 ** 3
Usage = namedtuple('Usage', 'total used free')

FAKE_STORAGE = '''import json, sys
from pathlib import Path
log = Path(sys.argv[1])
args = sys.argv[2:]
with log.open('a') as f:
    f.write(json.dumps(args) + '\\n')
if args[0] == 'sweep':
    root = log.parent
    plan = root / 'plan.json'
    items = json.loads(plan.read_text()) if plan.exists() else [
        {'path': str(root / 'cache' / 'old'), 'bytes': 2 * 1024 ** 3, 'reason': 'idle cache expiry'},
        {'path': '/elsewhere/x', 'bytes': 1, 'reason': 'completed clean recoverable clone'}]
    print(json.dumps({'apply': '--apply' in args, 'candidates': items,
                      'removed': items if '--apply' in args else [],
                      'preserved': [{'path': str(root / 'cache' / 'busy'), 'reason': 'open file handle'}],
                      'alerts': [], 'free_bytes_before': 1, 'free_bytes': 2}))
'''


class CacheBase(unittest.TestCase):
    def setUp(self):
        SCRATCH.mkdir(parents=True, exist_ok=True)
        self.temp = tempfile.TemporaryDirectory(dir=SCRATCH)
        self.root = Path(self.temp.name)
        self.cache = self.root / 'cache'
        self.cache.mkdir()
        self.workspace = self.root / 'ws'
        self.workspace.mkdir()
        subprocess.run(['git', 'init', '-q', str(self.workspace)], check=True)
        self.log = self.root / 'storage.log'
        fake = self.root / 'fake_storage.py'
        fake.write_text(FAKE_STORAGE)
        self.config = self.root / 'storage-config.json'
        self.config.write_text(json.dumps({'policy': {'build_floor_gib': 40, 'low_free_gib': 100}}))
        env = {'EFFORT_CACHE_ROOT': str(self.cache), 'AGENT_STORAGE_CONFIG': str(self.config),
               'AGENT_STORAGE_HOME': str(self.root / 'storage-state'),
               'EFFORT_STORAGE_CLI': f'{sys.executable} {fake} {self.log}'}
        patcher = mock.patch.dict(os.environ, env)
        patcher.start()
        self.addCleanup(patcher.stop)

    def tearDown(self):
        self.temp.cleanup()

    def calls(self):
        return [json.loads(line) for line in self.log.read_text().splitlines()] if self.log.exists() else []

    def free(self, gib):
        return mock.patch.object(caches.shutil, 'disk_usage', return_value=Usage(1000 * GIB, 0, int(gib * GIB)))


class Markers(CacheBase):
    def test_claim_writes_marker_and_hands_private_cache_to_janitor(self):
        data = caches.claim(self.cache / 'slot', effort='E-1', workspace=self.workspace,
                            provider='claude', session='s1', label='lab', purpose='cargo target')
        marker = json.loads((self.cache / 'slot' / caches.MARKER).read_text())
        self.assertEqual(marker['kind'], 'private')
        self.assertTrue(marker['regenerable'])
        self.assertEqual(marker['owner']['effort'], 'E-1')
        self.assertEqual(marker['owner']['workspace'], str(self.workspace.resolve()))
        self.assertTrue(data['janitor']['registered'])
        self.assertEqual(self.calls(), [['register', '--path', str(self.workspace.resolve()), '--owner', 'effort',
                                         '--kind', 'clone', '--cache', str(self.cache / 'slot')]])

    def test_shared_and_non_regenerable_caches_never_reach_the_janitor(self):
        caches.claim(self.cache / 'rustup', shared=True)
        data = caches.claim(self.cache / 'fixtures', effort='E-1', workspace=self.workspace, regenerable=False)
        self.assertFalse(data['janitor']['registered'])
        self.assertEqual(self.calls(), [])

    def test_private_cache_needs_effort_and_workspace(self):
        with self.assertRaises(caches.CacheError):
            caches.claim(self.cache / 'slot', workspace=self.workspace)
        with self.assertRaises(caches.CacheError):
            caches.claim(self.cache / 'slot', effort='E-1')

    def test_another_effort_cannot_take_a_private_cache_without_replace(self):
        caches.claim(self.cache / 'slot', effort='E-1', workspace=self.workspace)
        with self.assertRaises(caches.CacheError):
            caches.claim(self.cache / 'slot', effort='E-2', workspace=self.workspace)
        data = caches.claim(self.cache / 'slot', effort='E-2', workspace=self.workspace, replace=True)
        self.assertEqual(data['owner']['effort'], 'E-2')

    def test_reclaim_keeps_creation_time(self):
        first = caches.claim(self.cache / 'slot', effort='E-1', workspace=self.workspace)
        again = caches.claim(self.cache / 'slot', effort='E-1', workspace=self.workspace)
        self.assertEqual(first['created_at'], again['created_at'])

    def test_touch_refreshes_last_use_and_requires_a_marker(self):
        with self.assertRaises(caches.CacheError):
            caches.touch(self.cache / 'slot')
        caches.claim(self.cache / 'slot', effort='E-1', workspace=self.workspace)
        marker = self.cache / 'slot' / caches.MARKER
        os.utime(marker, (0, 0))
        with mock.patch.object(caches, 'stamp', return_value='2030-01-01T00:00:00Z'):
            data = caches.touch(self.cache / 'slot', provider='codex', session='t', label='l')
        self.assertEqual(data['last_use_at'], '2030-01-01T00:00:00Z')
        self.assertEqual(data['last_use_by']['provider'], 'codex')
        self.assertGreater(marker.stat().st_mtime, 0)  # The janitor's idle test reads tree mtimes.

    def test_only_direct_children_of_the_cache_root_are_caches(self):
        for bad in [self.cache, self.cache / 'a' / 'b', self.root / 'elsewhere', self.cache / '.hidden']:
            with self.assertRaises(caches.CacheError, msg=str(bad)):
                caches.cache_path(bad)
        (self.cache / 'link').symlink_to(self.workspace)
        with self.assertRaises(caches.CacheError):
            caches.cache_path(self.cache / 'link')

    def test_janitor_registration_failure_keeps_the_marker(self):
        os.environ['EFFORT_STORAGE_CLI'] = f'{sys.executable} -c "import sys; sys.exit(\'denied\')"'
        data = caches.claim(self.cache / 'slot', effort='E-1', workspace=self.workspace)
        self.assertFalse(data['janitor']['registered'])
        self.assertIn('effort cache sync', data['janitor']['reason'])
        self.assertTrue((self.cache / 'slot' / caches.MARKER).is_file())

    def test_inventory_reports_owner_state_unclaimed_and_stray_files(self):
        caches.claim(self.cache / 'mine', effort='E-1', workspace=self.workspace)
        (self.cache / 'stray').mkdir()
        (self.cache / 'bad').mkdir()
        (self.cache / 'bad' / caches.MARKER).write_text('{not json')
        (self.cache / 'tarball.tar.gz').write_text('x')
        state = self.root / 'storage-state'
        state.mkdir()
        db = sqlite3.connect(state / 'registry.sqlite3')
        db.execute('CREATE TABLE resources (path TEXT, category TEXT, data TEXT)')
        db.execute("INSERT INTO resources VALUES (?, 'cache', '{}')", (str(self.cache / 'mine'),))
        db.commit()
        db.close()
        rows = {r['name']: r for r in caches.inventory({'E-1': {'id': 'E-1', 'status': 'complete'}})}
        self.assertEqual(rows['mine']['state'], 'private')
        self.assertEqual(rows['mine']['effort_status'], 'complete')
        self.assertEqual(rows['mine']['janitor'], 'registered')
        self.assertEqual(rows['stray']['state'], 'unclaimed')
        self.assertEqual(rows['tarball.tar.gz']['state'], 'not-a-cache')
        self.assertIn('2 entries have no owner marker', caches.inventory_text(list(rows.values())))
        self.assertEqual(rows['bad']['state'], 'invalid-marker')

    def test_sync_reregisters_claimed_private_caches(self):
        caches.claim(self.cache / 'slot', effort='E-1', workspace=self.workspace)
        caches.claim(self.cache / 'shared', shared=True)
        self.log.unlink()
        bound = {'E-1': {'id': 'E-1', 'workspaces': [str(self.workspace)]}}
        self.assertEqual([r['registered'] for r in caches.sync(bound)], [True])
        self.assertEqual(len(self.calls()), 1)
        # A marker naming a workspace its effort does not own is never registered.
        unbound = caches.sync({'E-1': {'id': 'E-1', 'workspaces': ['/somewhere/else']}})
        self.assertFalse(unbound[0]['registered'])
        self.assertEqual(len(self.calls()), 1)


class MarkerSafety(CacheBase):
    def janitor_holds(self, name):
        state = self.root / 'storage-state'
        state.mkdir(exist_ok=True)
        db = sqlite3.connect(state / 'registry.sqlite3')
        db.execute('CREATE TABLE IF NOT EXISTS resources (path TEXT, category TEXT, data TEXT)')
        db.execute("INSERT INTO resources VALUES (?, 'cache', '{}')", (str(self.cache / name),))
        db.commit()
        db.close()

    def test_kind_or_regenerable_changes_need_replace(self):
        caches.claim(self.cache / 'tools', shared=True)
        with self.assertRaisesRegex(caches.CacheError, 'marked shared'):
            caches.claim(self.cache / 'tools', effort='E-1', workspace=self.workspace)
        caches.claim(self.cache / 'slot', effort='E-1', workspace=self.workspace)
        for change in [dict(shared=True), dict(effort='E-1', workspace=self.workspace, regenerable=False)]:
            with self.assertRaisesRegex(caches.CacheError, '--replace'):
                caches.claim(self.cache / 'slot', **change)

    def test_damaged_marker_needs_replace(self):
        (self.cache / 'slot').mkdir()
        (self.cache / 'slot' / caches.MARKER).write_text('{"kind": "private"')
        with self.assertRaisesRegex(caches.CacheError, 'damaged'):
            caches.claim(self.cache / 'slot', effort='E-2', workspace=self.workspace)
        with self.assertRaises(caches.CacheError):
            caches.touch(self.cache / 'slot')
        self.assertEqual(caches.claim(self.cache / 'slot', effort='E-2', workspace=self.workspace,
                                      replace=True)['owner']['effort'], 'E-2')

    def test_a_cache_the_janitor_holds_cannot_become_shared_or_irreplaceable(self):
        caches.claim(self.cache / 'slot', effort='E-1', workspace=self.workspace)
        self.janitor_holds('slot')
        for change in [dict(shared=True), dict(effort='E-1', workspace=self.workspace, regenerable=False)]:
            with self.assertRaisesRegex(caches.CacheError, 'cannot forget'):
                caches.claim(self.cache / 'slot', replace=True, **change)
        self.assertEqual(json.loads((self.cache / 'slot' / caches.MARKER).read_text())['kind'], 'private')

    def test_workspace_is_the_git_top_level(self):
        sub = self.workspace / 'clients' / 'apple'
        sub.mkdir(parents=True)
        data = caches.claim(self.cache / 'slot', effort='E-1', workspace=sub)
        self.assertEqual(data['owner']['workspace'], str(self.workspace.resolve()))
        with self.assertRaisesRegex(caches.CacheError, 'Git checkout'):
            caches.claim(self.cache / 'other', effort='E-1', workspace=self.root)

    def test_registration_keeps_the_janitors_workspace_kind(self):
        state = self.root / 'storage-state'
        state.mkdir()
        db = sqlite3.connect(state / 'registry.sqlite3')
        db.execute('CREATE TABLE resources (path TEXT, category TEXT, data TEXT)')
        db.execute("INSERT INTO resources VALUES (?, 'workspace', ?)",
                   (str(self.workspace.resolve()), json.dumps({'kind': 'managed'})))
        db.commit()
        db.close()
        caches.claim(self.cache / 'slot', effort='E-1', workspace=self.workspace)
        self.assertIn('managed', self.calls()[0])

    def test_touch_and_build_refuse_another_efforts_private_cache(self):
        caches.claim(self.cache / 'slot', effort='E-1', workspace=self.workspace)
        with self.assertRaisesRegex(caches.CacheError, 'owned by E-1'):
            caches.touch(self.cache / 'slot', effort='E-2')
        with self.free(500), self.assertRaisesRegex(caches.CacheError, 'owned by E-1'):
            caches.build(self.cache / 'slot', [sys.executable, '-c', 'pass'],
                         claim_args={'effort': 'E-2', 'workspace': self.workspace})

    def test_failed_marker_write_leaves_no_temporary_file(self):
        (self.cache / 'slot').mkdir()
        with mock.patch.object(caches.os, 'replace', side_effect=OSError(28, 'No space left on device')):
            with self.assertRaises(OSError):
                caches.write_marker(self.cache / 'slot', {'kind': 'private'})
        self.assertEqual([p.name for p in (self.cache / 'slot').iterdir()], [])


class Floor(CacheBase):
    def test_floor_and_need_come_from_the_janitor_policy(self):
        with self.free(70):
            self.assertTrue(caches.space(self.root).get('ok'))
            report = caches.space(self.root, need_gib=50)
        self.assertFalse(report['ok'])
        self.assertEqual(report['required_gib'], 90)
        self.assertTrue(report['pressure'])
        self.assertTrue(caches.space_text(report).startswith('STOP:'))

    def test_missing_or_invalid_policy_uses_defaults(self):
        self.config.write_text(json.dumps({'policy': {'build_floor_gib': 'lots'}}))
        self.assertEqual(caches.policy()['build_floor_gib'], caches.DEFAULT_FLOOR_GIB)
        self.config.unlink()
        self.assertEqual(caches.policy(), {'build_floor_gib': 40, 'low_free_gib': 100})

    def test_space_measures_the_nearest_existing_parent(self):
        with self.free(500):
            self.assertEqual(caches.space(self.cache / 'not' / 'yet')['path'], str(self.cache))

    def test_low_space_warning_only_below_the_floor(self):
        with self.free(500):
            self.assertIsNone(caches.low_space_warning(self.root))
        with self.free(10):
            self.assertIn('STOP', caches.low_space_warning(self.root))

    def test_build_refuses_below_the_floor_without_running(self):
        flag = self.root / 'ran'
        with self.free(10), contextlib.redirect_stderr(io.StringIO()) as err:
            code = caches.build(self.cache / 'slot', ['touch', str(flag)],
                                claim_args={'effort': 'E-1', 'workspace': self.workspace})
        self.assertEqual(code, caches.FLOOR_EXIT)
        self.assertFalse(flag.exists())
        self.assertFalse((self.cache / 'slot').exists())
        self.assertIn('Do not start the build', err.getvalue())

    def test_missing_drive_is_an_error_not_a_fallback(self):
        with mock.patch.object(caches, 'AGENT_ROOT', self.root / 'unmounted' / 'agent'):
            with self.assertRaisesRegex(caches.CacheError, 'not mounted'):
                caches.space(self.root / 'unmounted' / 'agent' / 'cache')
            self.assertIn('STOP', caches.low_space_warning())

    def test_build_reports_a_missing_command(self):
        with self.free(500), contextlib.redirect_stderr(io.StringIO()):
            code = caches.build(self.cache / 'slot', ['no-such-build-tool-xyz'],
                                claim_args={'effort': 'E-1', 'workspace': self.workspace})
        self.assertEqual(code, 127)

    def test_build_claims_runs_and_returns_the_exit_code(self):
        flag = self.root / 'ran'
        with self.free(500):
            code = caches.build(self.cache / 'slot', [sys.executable, '-c', f'open({str(flag)!r}, "w"); raise SystemExit(7)'],
                                claim_args={'effort': 'E-1', 'workspace': self.workspace})
        self.assertEqual(code, 7)
        self.assertTrue(flag.exists())
        self.assertEqual(json.loads((self.cache / 'slot' / caches.MARKER).read_text())['owner']['effort'], 'E-1')


class Evict(CacheBase):
    def plan(self, *names, foreign=False):
        items = [{'path': str(self.cache / n), 'bytes': GIB, 'reason': 'idle cache expiry'} for n in names]
        if foreign:
            items.append({'path': '/elsewhere/x', 'bytes': 1, 'reason': 'completed clean recoverable clone'})
        (self.root / 'plan.json').write_text(json.dumps(items))

    def test_dry_run_is_the_default_and_flags_what_apply_would_refuse(self):
        report = caches.evict()
        self.assertEqual(self.calls(), [['sweep']])
        self.assertEqual(len(report['candidates']), 2)
        self.assertEqual(len(report['foreign']), 2)  # an unclaimed cache and a clone elsewhere
        self.assertEqual(report['removed'], [])
        text = caches.evict_text(report)
        self.assertIn('Would remove 2', text)
        self.assertIn('open file handle', text)
        self.assertIn('would refuse', text)

    def test_apply_refuses_unless_every_deletion_is_a_claimed_private_cache(self):
        caches.claim(self.cache / 'mine', effort='E-1', workspace=self.workspace)
        (self.cache / 'stray').mkdir()
        caches.claim(self.cache / 'tools', shared=True)
        for names, foreign in [(['mine', 'stray'], False), (['mine', 'tools'], False), (['mine'], True)]:
            self.plan(*names, foreign=foreign)
            with self.assertRaisesRegex(caches.CacheError, 'Not applying'):
                caches.evict(apply=True)
        self.assertNotIn(['sweep', '--apply'], self.calls())
        self.plan('mine')
        report = caches.evict(apply=True)
        self.assertEqual(self.calls()[-2:], [['sweep'], ['sweep', '--apply']])
        self.assertEqual([i['path'] for i in report['removed']], [str(self.cache / 'mine')])
        self.assertIn('Removed 1', caches.evict_text(report))

    def test_janitor_failure_is_reported_not_ignored(self):
        os.environ['EFFORT_STORAGE_CLI'] = f'{sys.executable} -c "import sys; sys.exit(\'lsof timed out\')"'
        with self.assertRaisesRegex(caches.CacheError, 'lsof timed out'):
            caches.evict()


class Cli(CacheBase):
    def cli(self, *args):
        out, err = io.StringIO(), io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            code = effort.main(['--store', str(self.root / 'store'), *args])
        return code, out.getvalue(), err.getvalue()

    def test_space_check_exit_codes(self):
        with self.free(500):
            self.assertEqual(self.cli('space', 'check')[0], 0)
        with self.free(30):
            code, out, _ = self.cli('space', 'check', '--json')
        self.assertEqual(code, 3)
        self.assertFalse(json.loads(out)['ok'])

    def test_cache_build_accepts_a_command(self):
        with self.free(500):
            code, _, _ = self.cli('cache', 'build', str(self.cache / 'slot'), '--effort', 'E-1',
                                  '--workspace', str(self.workspace), '--', sys.executable, '-c', 'pass')
        # E-1 is not in this empty registry: claiming must name a real effort.
        self.assertEqual(code, 2)
        self.assertFalse((self.cache / 'slot').exists())

    def create_effort(self):
        subprocess.run(['git', '-C', str(self.workspace), '-c', 'user.name=t', '-c', 'user.email=t@t',
                        'commit', '-q', '--allow-empty', '-m', 'init'], check=True)
        data = self.root / 'create.json'
        data.write_text(json.dumps({'title': 'Cache test', 'request': 'r', 'outcome': 'o', 'constraints': [],
                                    'exclusions': [], 'criteria': ['c'], 'work': ['w'], 'next': 'n'}))
        code, out, err = self.cli('create', '--workspace', str(self.workspace), '--agent', 'claude', '--session', 's',
                                  '--op-id', 'create-cache-test', '--json', '--data', str(data))
        self.assertEqual(code, 0, err)
        return json.loads(out)['effort']['id']

    def test_cache_build_claims_for_the_bound_effort_and_refuses_unbound_workspaces(self):
        effort_id = self.create_effort()
        flag = self.root / 'built'
        with self.free(500):
            code, _, err = self.cli('cache', 'build', str(self.cache / 'slot'), '--workspace', str(self.workspace),
                                    '--', sys.executable, '-c', f'open({str(flag)!r}, "w")')
        self.assertEqual(code, 0, err)
        self.assertTrue(flag.exists())
        marker = json.loads((self.cache / 'slot' / caches.MARKER).read_text())
        self.assertEqual(marker['owner']['effort'], effort_id)
        other = self.root / 'other'
        subprocess.run(['git', 'init', '-q', str(other)], check=True)
        code, _, err = self.cli('cache', 'claim', str(self.cache / 'x'), '--effort', effort_id, '--workspace', str(other))
        self.assertEqual(code, 2)
        self.assertIn('not bound', err)
        with self.free(10):
            code, _, _ = self.cli('cache', 'build', str(self.cache / 'slot'), '--', sys.executable, '-c', 'pass')
        self.assertEqual(code, caches.FLOOR_EXIT)

    def test_cache_shared_claim_and_list(self):
        code, out, _ = self.cli('cache', 'claim', str(self.cache / 'rustup'), '--shared', '--purpose', 'toolchains')
        self.assertEqual(code, 0)
        self.assertIn('shared cache of all efforts', out)
        code, out, _ = self.cli('cache', 'list', '--json')
        self.assertEqual(json.loads(out)[0]['state'], 'shared')


class RegistryBackups(unittest.TestCase):
    def test_automatic_backup_waits_when_the_drive_is_nearly_full(self):
        SCRATCH.mkdir(parents=True, exist_ok=True)
        with tempfile.TemporaryDirectory(dir=SCRATCH) as temp:
            reg = effort.Registry(Path(temp) / 'store')
            try:
                with mock.patch.object(effort.shutil, 'disk_usage', return_value=Usage(1, 0, 1024 ** 3)), \
                        contextlib.redirect_stderr(io.StringIO()) as err:
                    self.assertIsNone(reg.backup_if_due())
                self.assertIn('backup skipped', err.getvalue())
                self.assertFalse(list((Path(temp) / 'store' / 'backups').glob('*.sqlite3')))
                self.assertIsNotNone(reg.backup_if_due())
            finally:
                reg.db.close()


if __name__ == '__main__':
    unittest.main()


class StateVolume(unittest.TestCase):
    """The registry may live on its reserved volume, reached through a state/efforts link."""

    def setUp(self):
        SCRATCH.mkdir(parents=True, exist_ok=True)
        self.temp = tempfile.TemporaryDirectory(dir=SCRATCH)
        base = Path(self.temp.name)
        self.drive, self.volume = base / 'drive', base / 'AgentState'
        (self.drive / 'state').mkdir(parents=True)
        (self.drive / '.agent-volume-id').write_text('DRIVE-ID\n')
        (self.volume / 'efforts').mkdir(parents=True)
        (self.drive / 'state' / 'efforts').symlink_to(self.volume / 'efforts')
        for name, value in [('ROOT', self.drive), ('STATE_VOLUME', self.volume)]:
            patcher = mock.patch.object(effort, name, value)
            patcher.start()
            self.addCleanup(patcher.stop)

    def tearDown(self):
        self.temp.cleanup()

    def test_volume_counts_only_with_the_drive_identity(self):
        store = (self.drive / 'state' / 'efforts').resolve()
        self.assertFalse(effort.on_agent_drive(store))
        with self.assertRaises(effort.RegistryError):
            effort.Registry(self.drive / 'state' / 'efforts')
        (self.volume / effort.STATE_VOLUME_MARKER).write_text('OTHER-DRIVE\n')
        self.assertFalse(effort.on_agent_drive(store))
        (self.volume / effort.STATE_VOLUME_MARKER).write_text('DRIVE-ID\n')
        self.assertTrue(effort.on_agent_drive(store))
        self.assertFalse(effort.on_agent_drive(Path('/somewhere/else')))

    def test_registry_opens_through_the_link_and_writes_on_the_volume(self):
        (self.volume / effort.STATE_VOLUME_MARKER).write_text('DRIVE-ID\n')
        with self.assertRaisesRegex(effort.RegistryError, 'No registry'):
            effort.Registry(self.drive / 'state' / 'efforts')  # the volume never starts an empty registry
        sqlite3.connect(self.volume / 'efforts' / 'registry.sqlite3').close()
        reg = effort.Registry(self.drive / 'state' / 'efforts')
        try:
            self.assertEqual(reg.directory, (self.volume / 'efforts').resolve())
            self.assertTrue((self.volume / 'efforts' / 'registry.sqlite3').is_file())
        finally:
            reg.db.close()

    def test_a_dangling_link_fails_instead_of_creating_a_new_registry(self):
        (self.volume / effort.STATE_VOLUME_MARKER).write_text('DRIVE-ID\n')
        (self.volume / 'efforts').rmdir()
        for path in [self.drive / 'state' / 'efforts', self.volume / 'efforts']:  # the link, or already resolved
            with self.assertRaises(effort.RegistryError):
                effort.Registry(path)
        self.assertFalse((self.volume / 'efforts').exists())

    def test_secrets_keep_their_keychain_scope_after_the_move(self):
        import hashlib
        import standing
        with mock.patch.object(standing, 'SHARED_STORE', self.drive / 'state' / 'efforts'), \
                mock.patch.object(standing, 'Keychain') as keychain:
            standing.Standing(self.drive / 'state' / 'efforts')
            standing.Standing(self.volume / 'efforts')
            other = Path(self.temp.name) / 'preview'
            other.mkdir()
            standing.Standing(other)
        scopes = [c.args[0] for c in keychain.call_args_list]
        shared = hashlib.sha256(str(self.drive / 'state' / 'efforts').encode()).hexdigest()[:10]
        self.assertEqual(scopes[:2], [shared, shared])
        self.assertNotEqual(scopes[2], shared)
