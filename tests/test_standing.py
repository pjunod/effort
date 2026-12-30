"""Standing instructions, paths and secrets: store, composition, dashboard API roles, CLI, and list slimming."""
import base64
import contextlib
import gzip
import http.client
import io
import json
import os
from pathlib import Path
import signal
import stat
import subprocess
import sys
import tempfile
import unittest
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import effort
os.environ['CODEX_HOME'] = str(effort.ROOT / 'claude/effort-registry-tests-no-codex')  # Never the real Codex logs.
import standing
import ui_server
from tests import test_access as access_tests

ADDRESSES, Base, SCRATCH = access_tests.ADDRESSES, access_tests.Base, access_tests.SCRATCH

SECRET = 'S3cr3t-value-0001'


class StoreBase(unittest.TestCase):
    def setUp(self):
        SCRATCH.mkdir(parents=True, exist_ok=True)
        self.temp = tempfile.TemporaryDirectory(dir=SCRATCH)
        self.root = Path(self.temp.name)
        self.backend = standing.MemoryBackend()
        self.st = standing.Standing(self.root / 'store', self.backend)

    def tearDown(self):
        self.temp.cleanup()


class Instructions(StoreBase):
    def test_round_trip_assigns_ids(self):
        saved = self.st.save_instructions([{'title': 'T', 'text': 'Body'}])
        self.assertRegex(saved[0]['id'], r'^I-[a-f0-9]{8}$')
        self.assertEqual(saved[0]['category'], 'general')
        self.assertEqual(saved[0]['scope'], 'all')
        self.assertTrue(saved[0]['enabled'])
        self.assertEqual(self.st.instructions(), saved)
        again = self.st.save_instructions(saved)
        self.assertEqual(again[0]['id'], saved[0]['id'])

    def test_validation(self):
        bad = [
            [{'title': 'T', 'text': 'x', 'category': 'nope'}],
            [{'title': 'T', 'text': 'x', 'surprise': 1}],
            [{'title': 'T', 'text': '   '}],
            [{'title': 'T', 'text': ''}],
            [{'title': 'T'}],
            [{'title': 'T', 'text': 'x', 'id': 'bad'}],
            [{'title': 'T', 'text': 'x', 'id': 'I-ZZZZZZZZ'}],
            ['not an object'],
            'not a list',
        ]
        for blocks in bad:
            with self.assertRaises(standing.StandingError, msg=repr(blocks)):
                self.st.save_instructions(blocks)
        self.assertEqual(self.st.instructions(), [])


class Compose(StoreBase):
    def test_empty_is_blank(self):
        self.assertEqual(self.st.compose(), '')
        self.assertEqual(self.st.compose('Cinema'), '')

    def test_groups_by_category_order_and_filters(self):
        self.st.save_instructions([
            {'title': 'General note', 'text': 'general body text', 'category': 'general'},
            {'title': 'Flow', 'text': 'workflow body text', 'category': 'workflow'},
            {'title': 'Off', 'text': 'disabled body text', 'category': 'workflow', 'enabled': False},
            {'title': 'Other', 'text': 'other project body', 'category': 'quality', 'scope': ['Festival Link']},
            {'title': 'Mine', 'text': 'cinema project body', 'category': 'quality', 'scope': ['Cinema']},
        ])
        text = self.st.compose('Cinema')
        self.assertIn('workflow body text', text)
        self.assertIn('cinema project body', text)
        self.assertNotIn('disabled body text', text)
        self.assertNotIn('other project body', text)
        order = [text.index(standing.CATEGORIES[k]) for k in ('workflow', 'quality', 'general')]
        self.assertEqual(order, sorted(order))
        self.assertTrue(text.startswith('Standing instructions from the user'))

    def test_no_project_omits_project_scoped_items_and_notes_the_count(self):
        self.st.save_instructions([{'title': 'Scoped', 'text': 'scoped body text', 'scope': ['Festival Link']},
                                   {'title': 'Scoped two', 'text': 'second scoped text', 'scope': ['Cinema']},
                                   {'title': 'Global', 'text': 'global body text'},
                                   {'title': 'Off', 'text': 'disabled scoped text', 'scope': ['Cinema'], 'enabled': False}])
        self.st.save_paths([{'name': 'p', 'path': '/x', 'scope': ['Cinema']}])
        self.assertTrue(standing.applies({'scope': 'all'}, None))
        self.assertFalse(standing.applies({'scope': ['Cinema']}, None))
        text = self.st.compose(None)
        self.assertIn('global body text', text)
        self.assertNotIn('scoped body text', text)
        self.assertNotIn('second scoped text', text)
        self.assertNotIn('disabled scoped text', text)
        self.assertNotIn('### Paths', text)
        self.assertIn('(3 more item(s) apply only to specific projects;', text)  # Disabled items are not counted.
        self.assertIn('scoped body text', self.st.compose('Festival Link'))
        self.assertNotIn('scoped body text', self.st.compose('Cinema'))
        self.assertNotIn('more item(s)', self.st.compose('Cinema'))

    def test_only_scoped_items_without_project_yield_just_the_note(self):
        self.st.save_instructions([{'title': 'Scoped', 'text': 'scoped body text', 'scope': ['Festival Link']}])
        text = self.st.compose(None)
        self.assertNotIn('scoped body text', text)
        self.assertIn('(1 more item(s) apply only to specific projects;', text)

    def test_title_repetition(self):
        self.st.save_instructions([
            {'title': 'Always test', 'text': 'Always test before merging.'},
            {'title': 'Distinct heading', 'text': 'Something else entirely.'},
        ])
        text = self.st.compose()
        self.assertEqual(text.count('Always test'), 1)
        self.assertNotIn('**Always test**', text)
        self.assertIn('**Distinct heading**\nSomething else entirely.', text)

    def test_title_dedupe_is_case_insensitive_and_whole_word(self):
        cases = [('CI', 'CI/CD rules', False), ('CI', 'CIA notes', True), ('use ci', 'Use CI daily', False),
                 ('Always test', 'always TEST before merging', False), ('Always', 'Alwaysx more', True),
                 ('Title…', 'Title', False)]
        for title, body, shown in cases:
            block = standing._block({'title': title, 'text': body})
            self.assertEqual(block == f'**{title}**\n{body}', shown, (title, body, block))
            if not shown:
                self.assertEqual(block, body)


class Paths(StoreBase):
    def test_paths_validation_and_compose(self):
        saved = self.st.save_paths([{'name': 'Repo', 'path': '/Volumes/x/repo', 'description': 'Main checkout'},
                                    {'name': 'cache', 'path': '/Volumes/x/cache'}])
        self.assertEqual(saved[0]['name'], 'repo')
        text = self.st.compose()
        self.assertIn('### Paths', text)
        self.assertIn('- `repo`: /Volumes/x/repo — Main checkout', text)
        self.assertIn('- `cache`: /Volumes/x/cache', text)
        self.assertNotIn('`cache`: /Volumes/x/cache —', text)
        for bad in [[{'name': 'a', 'path': '/x'}, {'name': 'A', 'path': '/y'}], [{'name': 'a', 'path': '/x\n/y'}],
                    [{'name': 'bad name', 'path': '/x'}], [{'name': 'a', 'path': ''}], [{'name': 'a', 'path': '/x', 'zzz': 1}]]:
            with self.assertRaises(standing.StandingError, msg=repr(bad)):
                self.st.save_paths(bad)
        self.assertEqual(len(self.st.paths()), 2)  # Failed saves leave the stored list intact.


class Secrets(StoreBase):
    def test_value_secret_lives_only_in_backend(self):
        self.st.save_secret({'name': 'Token', 'category': 'repo', 'description': 'Forge', 'env': 'FORGE_TOKEN', 'value': SECRET})
        self.assertEqual(self.backend.values, {'token': SECRET})
        self.assertEqual(self.st.secret_value('token'), SECRET)
        self.assertTrue(self.st.secrets()[0]['has_value'])
        for path in (self.st.folder).iterdir():
            self.assertNotIn(SECRET, path.read_text(), path.name)
        self.assertNotIn('value', json.loads((self.st.folder / 'secrets.json').read_text())['secrets'][0])
        self.assertNotIn(SECRET, json.dumps(self.st.public()))

    def test_has_value_false_without_value(self):
        self.st.save_secret({'name': 'novalue'})
        self.assertFalse(self.st.secrets()[0]['has_value'])
        with self.assertRaises(standing.StandingError):
            self.st.secret_value('novalue')

    def test_file_secret(self):
        key = self.root / 'key.pem'
        key.write_text('KEYDATA\n')
        with self.assertRaises(standing.StandingError):
            self.st.save_secret({'name': 'deploykey', 'kind': 'file', 'path': str(key), 'value': 'nope'})
        self.assertEqual(self.st.secrets(), [])
        self.st.save_secret({'name': 'deploykey', 'kind': 'file', 'path': str(key), 'category': 'ssh'})
        self.assertEqual(self.st.secret_value('deploykey'), 'KEYDATA')
        self.assertTrue(self.st.secrets()[0]['has_value'])
        self.assertEqual(self.backend.values, {})
        key.unlink()
        self.assertFalse(self.st.secrets()[0]['has_value'])
        self.assertIn(f'key file `{key}`', self.st.compose())

    def test_validation(self):
        for bad in [{'name': 'x', 'env': 'lower'}, {'name': 'x', 'env': '1BAD'}, {'name': 'x', 'category': 'nope'},
                    {'name': 'x', 'kind': 'weird'}, {'name': 'Bad Name'}, {'name': 'x', 'extra': 1},
                    {'name': 'x', 'value': 'v' * (standing.MAX_VALUE + 1)}, {'name': 'x', 'kind': 'file'}]:
            with self.assertRaises(standing.StandingError, msg=repr(bad)):
                self.st.save_secret(bad)
        self.assertEqual(self.backend.values, {})
        self.st.save_secret({'name': 'ok', 'value': 'v' * standing.MAX_VALUE, 'env': 'GOOD_ENV_1'})

    def test_delete_removes_backend_value(self):
        self.st.save_secret({'name': 'gone', 'value': SECRET})
        self.st.delete_secret('gone')
        self.assertEqual(self.backend.values, {})
        self.assertEqual(self.st.secrets(), [])
        with self.assertRaises(standing.StandingError):
            self.st.delete_secret('gone')
        with self.assertRaises(standing.StandingError):
            self.st.secret_value('gone')

    def test_switching_value_secret_to_file_deletes_backend_value(self):
        key = self.root / 'key.pem'
        key.write_text('KEYDATA\n')
        self.st.save_secret({'name': 'swap', 'value': SECRET})
        self.assertEqual(self.backend.values, {'swap': SECRET})
        self.st.save_secret({'name': 'swap', 'kind': 'file', 'path': str(key)})
        self.assertEqual(self.backend.values, {})
        self.assertEqual(self.st.secret_value('swap'), 'KEYDATA')

    def test_memory_backend_enforces_byte_cap(self):
        backend = standing.MemoryBackend()
        backend.set('ok', 'a' * standing.MAX_VALUE)
        with self.assertRaises(standing.StandingError):
            backend.set('big', '\U0001F600' * 600)  # 2400 bytes in 600 characters.
        self.assertEqual(list(backend.values), ['ok'])
        with self.assertRaises(standing.StandingError):
            self.st.save_secret({'name': 'emoji', 'value': '\U0001F600' * 600})

    def test_compose_lists_credentials_without_values(self):
        self.st.save_secret({'name': 'forge', 'category': 'repo', 'description': 'Forgejo', 'env': 'FORGE_TOKEN', 'value': SECRET})
        self.st.save_secret({'name': 'plain', 'value': SECRET + 'b'})
        text = self.st.compose()
        self.assertIn('### Credentials', text)
        self.assertIn('`effort secret run --env FORGE_TOKEN=forge -- <command>` (the command reads $FORGE_TOKEN)', text)
        self.assertIn('`effort secret run --env VAR=plain -- <command>` (the command reads $VAR)', text)
        self.assertNotIn('$(effort secret get', text)
        self.assertIn('through its environment', text)
        self.assertIn('stdin', text)
        self.assertIn('Never put a value in a command-line argument', text)
        self.assertNotIn(SECRET, text)

    def test_files_are_private(self):
        self.st.save_instructions([{'title': 'T', 'text': 'x'}])
        self.st.save_paths([{'name': 'a', 'path': '/x'}])
        self.st.save_secret({'name': 's', 'value': 'v'})
        files = list(self.st.folder.glob('*.json'))
        self.assertEqual({f.name for f in files}, {'instructions.json', 'paths.json', 'secrets.json'})
        for f in files:
            self.assertEqual(stat.S_IMODE(f.stat().st_mode), 0o600, f.name)


class DamagedFiles(StoreBase):
    SHAPES = {'invalid json': '{not json', 'empty file': '', 'empty object': '{}', 'list': '[]', 'null': 'null',
              'rows not a list': '{"%s": {}}', 'row not an object': '{"%s": ["x"]}', 'row missing fields': '{"%s": [{"id": "I-00000000"}]}'}

    def damage(self, name, text):
        self.st.folder.mkdir(parents=True, exist_ok=True)
        (self.st.folder / name).write_text(text.replace('%s', standing.FILES[name]))

    def test_every_damaged_shape_is_reported(self):
        readers = {'instructions.json': self.st.instructions, 'paths.json': self.st.paths,
                   'secrets.json': lambda: self.st.secrets(with_status=False)}
        for name, read in readers.items():
            for label, text in self.SHAPES.items():
                self.damage(name, text)
                with self.assertRaises(standing.StandingError, msg=(name, label)) as caught:
                    read()
                self.assertIn(name, str(caught.exception))
            (self.st.folder / name).unlink()
            self.assertEqual(read(), [])  # Missing is simply empty.

    def test_damage_blocks_compose_and_saves_do_not_overwrite_it(self):
        self.damage('secrets.json', '{}')
        with self.assertRaises(standing.StandingError):
            self.st.compose()
        with self.assertRaises(standing.StandingError):
            self.st.save_secret({'name': 'x', 'value': 'v'})
        self.assertEqual((self.st.folder / 'secrets.json').read_text(), '{}')
        self.assertEqual(self.backend.values, {})


class KeychainClass(unittest.TestCase):
    def setUp(self):
        self.kc = standing.Keychain('suffix')

    def patched(self, **kwargs):
        defaults = {'returncode': 0, 'stdout': '', 'stderr': ''}
        defaults.update(kwargs)
        return mock.patch.object(standing.subprocess, 'run', return_value=subprocess.CompletedProcess([], **defaults))

    def test_set_sends_command_over_stdin_only(self):
        with self.patched() as run:
            self.kc.set('tok', SECRET)
        self.assertEqual(run.call_count, 1)
        args, kwargs = run.call_args
        self.assertEqual(args[0], ['security', '-i'])
        self.assertIn('add-generic-password', kwargs['input'])
        self.assertIn('-a tok@suffix', kwargs['input'])
        self.assertTrue(kwargs['input'].endswith('\n'))
        self.assertNotIn(SECRET, ''.join(args[0]))
        self.assertTrue(kwargs['capture_output'])
        self.assertTrue(kwargs['text'])
        self.assertTrue(kwargs['timeout'])

    def test_set_enforces_utf8_byte_cap(self):
        with self.patched() as run:
            self.kc.set('ok', 'a' * standing.MAX_VALUE)
            self.assertEqual(run.call_count, 1)
            with self.assertRaises(standing.StandingError):
                self.kc.set('big', '\U0001F600' * 600)  # 2400 bytes.
            with self.assertRaises(standing.StandingError):
                self.kc.set('big', 'a' * (standing.MAX_VALUE + 1))
            self.assertEqual(run.call_count, 1)  # Rejected before security ran.
            self.kc.set('emoji', '\U0001F600' * 512)  # Exactly 2048 bytes.
            self.assertEqual(run.call_count, 2)

    def test_set_errors_never_leak_value_or_security_output(self):
        encoded = standing.Keychain.PREFIX + base64.b64encode(SECRET.encode()).decode()
        leak = f'security: bad command: add-generic-password -w {encoded}'
        for kwargs in [{'returncode': 1, 'stderr': leak}, {'returncode': 0, 'stderr': leak},
                       {'returncode': 0, 'stdout': 'error: ' + leak}]:
            with self.patched(**kwargs):
                with self.assertRaises(standing.StandingError) as caught:
                    self.kc.set('tok', SECRET)
            message = str(caught.exception)
            self.assertNotIn(encoded, message)
            self.assertNotIn(base64.b64encode(SECRET.encode()).decode(), message)
            self.assertNotIn(SECRET, message)
            self.assertNotIn('security:', message)

    def test_subprocess_failures_become_standing_errors(self):
        for exc in (subprocess.TimeoutExpired('security', 20), OSError('missing')):
            with mock.patch.object(standing.subprocess, 'run', side_effect=exc):
                with self.assertRaises(standing.StandingError):
                    self.kc.set('tok', SECRET)
                with self.assertRaises(standing.StandingError):
                    self.kc.get('tok')

    def test_get_decodes_prefix_and_passes_plain_values_through(self):
        wrapped = standing.Keychain.PREFIX + base64.b64encode('p\u00e4ss \U0001F600'.encode()).decode()
        with self.patched(stdout=wrapped + '\n') as run:
            self.assertEqual(self.kc.get('tok'), 'p\u00e4ss \U0001F600')
        self.assertEqual(run.call_args[0][0][:2], ['security', 'find-generic-password'])
        self.assertIn('tok@suffix', run.call_args[0][0])
        with self.patched(stdout='plainvalue\n'):
            self.assertEqual(self.kc.get('tok'), 'plainvalue')
        with self.patched(returncode=44, stderr='could not be found'):
            with self.assertRaises(standing.StandingError) as caught:
                self.kc.get('tok')
        self.assertNotIn('could not be found', str(caught.exception))
        self.assertIn('No value stored', str(caught.exception))
        with self.patched(returncode=36, stderr='denied detail'):
            with self.assertRaises(standing.StandingError) as caught:
                self.kc.get('tok')
        self.assertIn('security exit 36', str(caught.exception))  # Unreadable is not the same as never stored.
        self.assertNotIn('No value stored', str(caught.exception))
        self.assertNotIn('denied detail', str(caught.exception))

    def test_has_and_delete(self):
        with self.patched(returncode=0):
            self.assertTrue(self.kc.has('tok'))
        with self.patched(returncode=44):
            self.assertFalse(self.kc.has('tok'))
        with mock.patch.object(standing.subprocess, 'run', side_effect=subprocess.TimeoutExpired('security', 20)):
            self.assertFalse(self.kc.has('tok'))
            self.kc.delete('tok')  # Quietly ignored.


class ChangeLog(StoreBase):
    def lines(self):
        return [json.loads(l) for l in (self.st.folder / 'changes.jsonl').read_text().splitlines()]

    def test_every_save_is_logged_and_previous_file_kept(self):
        self.st.save_instructions([{'title': 'T', 'text': 'first version'}])
        self.assertFalse((self.st.folder / 'history').exists())  # Nothing to keep yet.
        self.st.save_instructions([{'title': 'T', 'text': 'second version'}])
        self.st.save_paths([{'name': 'a', 'path': '/x'}])
        self.st.save_secret({'name': 's', 'value': SECRET})
        self.st.delete_secret('s')
        lines = self.lines()
        self.assertEqual([l['file'] for l in lines], ['instructions.json', 'instructions.json', 'paths.json', 'secrets.json', 'secrets.json'])
        for line in lines:
            self.assertEqual(set(line), {'at', 'file', 'source', 'summary'})
            self.assertEqual(line['source'], 'cli')
            self.assertRegex(line['at'], r'^\d{4}-\d\d-\d\dT\d\d:\d\d:\d\dZ$')
        self.assertIn('(new value)', lines[3]['summary'])
        kept = list((self.st.folder / 'history').glob('*-instructions.json'))
        self.assertEqual(len(kept), 1)
        self.assertIn('first version', kept[0].read_text())
        self.assertEqual(len(list((self.st.folder / 'history').glob('*-secrets.json'))), 1)

    def test_secret_value_never_reaches_log_or_history(self):
        self.st.save_secret({'name': 's', 'value': SECRET, 'description': 'd'})
        self.st.save_secret({'name': 's', 'value': SECRET + '2'})
        for path in self.st.folder.rglob('*'):
            if path.is_file():
                self.assertNotIn(SECRET, path.read_text(), str(path))
        self.assertNotIn(SECRET, json.dumps(self.st.public()))

    def test_public_includes_changes_newest_first_and_source_is_configurable(self):
        st = standing.Standing(self.root / 'other', self.backend, source='dashboard (this Mac)')
        st.save_paths([{'name': 'a', 'path': '/x'}])
        st.save_instructions([{'title': 'T', 'text': 'x'}])
        changes = st.public()['changes']
        self.assertEqual([c['file'] for c in changes], ['instructions.json', 'paths.json'])
        self.assertEqual({c['source'] for c in changes}, {'dashboard (this Mac)'})
        self.assertEqual(standing.Standing(self.root / 'none', self.backend).public()['changes'], [])


class ServerOwner(Base):
    def setUp(self):
        super().setUp()
        self.backend = standing.MemoryBackend()
        self.server.standing_backend = self.backend

    def test_get_and_writes(self):
        status, _, data = self.request('/api/standing')
        self.assertEqual(status, 200)
        for key in ('instructions', 'paths', 'secrets', 'text'):
            self.assertIn(key, data)
        status, _, data = self.request('/api/standing/instructions', 'POST',
                                       {'blocks': [{'title': 'Heading', 'text': 'Run the tests first.', 'category': 'quality'}]})
        self.assertEqual(status, 200, data)
        self.assertIn('Run the tests first.', data['text'])
        status, _, data = self.request('/api/standing/paths', 'POST', {'paths': [{'name': 'work', 'path': '/Volumes/x/work'}]})
        self.assertEqual(status, 200, data)
        self.assertEqual(data['paths'][0]['name'], 'work')
        status, _, data = self.request('/api/standing/secrets', 'POST',
                                       {'name': 'forge', 'category': 'repo', 'env': 'FORGE_TOKEN', 'value': SECRET})
        self.assertEqual(status, 200, data)
        self.assertNotIn(SECRET, json.dumps(data))
        self.assertEqual(self.backend.values, {'forge': SECRET})
        status, _, data = self.request('/api/standing')
        self.assertTrue(data['secrets'][0]['has_value'])
        self.assertNotIn(SECRET, json.dumps(data))
        self.assertIn('Run the tests first.', data['text'])
        self.assertIn('`work`', data['text'])
        self.assertIn('effort secret run --env FORGE_TOKEN=forge -- <command>', data['text'])
        self.assertNotIn('$(effort secret get', data['text'])
        status, _, data = self.request('/api/standing/secrets/forge/delete', 'POST', {})
        self.assertEqual(status, 200, data)
        self.assertEqual(self.backend.values, {})
        self.assertEqual(self.request('/api/standing')[2]['secrets'], [])

    def test_project_scoped_text(self):
        self.request('/api/standing/instructions', 'POST',
                     {'blocks': [{'title': 'Only', 'text': 'festival only body', 'scope': ['Festival Link']}]})
        self.assertNotIn('festival only body', self.request('/api/standing?project=Cinema')[2]['text'])
        self.assertIn('festival only body', self.request('/api/standing?project=Festival%20Link')[2]['text'])

    def test_writes_are_logged_as_dashboard_and_get_reports_damage(self):
        self.request('/api/standing/instructions', 'POST', {'blocks': [{'title': 'Heading', 'text': 'Body text here.'}]})
        self.request('/api/standing/secrets', 'POST', {'name': 'forge', 'value': SECRET})
        changes = self.request('/api/standing')[2]['changes']
        self.assertEqual([c['file'] for c in changes], ['secrets.json', 'instructions.json'])
        self.assertEqual({c['source'] for c in changes}, {'dashboard (this Mac)'})
        self.assertNotIn(SECRET, json.dumps(changes))
        for text in ['{broken', '{}', '[]', '{"secrets": [{"name": "x"}]}']:
            (self.store / 'standing' / 'secrets.json').write_text(text)
            status, _, data = self.request('/api/standing')
            self.assertEqual(status, 500, text)
            self.assertIn('secrets.json', data['error'])
            self.assertNotIn(SECRET, json.dumps(data))

    def test_requests_need_the_header(self):
        plain = {'Content-Type': 'application/json'}
        for path, body in [('/api/standing/instructions', {'blocks': []}), ('/api/standing/paths', {'paths': []}),
                           ('/api/standing/secrets', {'name': 'x'}), ('/api/standing/secrets/x/delete', {})]:
            self.assertEqual(self.request(path, 'POST', body, headers=plain)[0], 403, path)
        self.assertEqual(self.backend.values, {})

    def test_bad_payloads_are_400(self):
        for path, body in [('/api/standing/instructions', {'blocks': [{'title': 'x', 'text': ''}]}),
                           ('/api/standing/instructions', {'blocks': 'nope'}),
                           ('/api/standing/paths', {'paths': [{'name': 'Bad Name', 'path': '/x'}]}),
                           ('/api/standing/secrets', {'name': 'x', 'env': 'lower'}),
                           ('/api/standing/secrets', {'name': 'x', 'unknown': 1}),
                           ('/api/standing/secrets/missing/delete', {})]:
            status, _, data = self.request(path, 'POST', body)
            self.assertEqual(status, 400, (path, body, data))


@unittest.skipUnless(ADDRESSES, 'No non-loopback IPv4 address to test LAN clients')
class ServerLan(access_tests.LanClients):
    # Inherited tests already run in test_access; only the standing checks below belong here.
    test_unpaired_device_sees_only_the_pairing_screen = None
    test_viewer_reads_but_cannot_write_and_editor_can = None

    def setUp(self):
        super().setUp()
        self.backend = standing.MemoryBackend()
        self.server.standing_backend = self.backend

    def test_unpaired_cannot_read(self):
        self.assertEqual(self.remote('/api/standing')[0], 401)

    def test_editor_can_neither_read_nor_change_standing(self):
        editor = self.pair('editor')
        status, _, data = self.remote('/api/standing', cookie=editor)
        self.assertEqual(status, 403)
        self.assertNotIn('secrets', data)
        self.server.standing_backend.set('seed', SECRET)
        standing.Standing(self.server.reader.directory, self.backend).save_secret({'name': 'seed'})
        for path, body in [('/api/standing/instructions', {'blocks': [{'title': 't', 'text': 'x'}]}),
                           ('/api/standing/paths', {'paths': []}),
                           ('/api/standing/secrets', {'name': 'new', 'value': 'v'}),
                           ('/api/standing/secrets/seed/delete', {})]:
            self.assertEqual(self.remote(path, 'POST', body, cookie=editor)[0], 403, path)
        self.assertEqual(self.backend.values, {'seed': SECRET})
        self.assertEqual([s['name'] for s in standing.Standing(self.server.reader.directory, self.backend).secrets()], ['seed'])
        self.assertEqual(self.remote('/api/standing', cookie=editor)[0], 403)

    def test_non_owner_is_refused_before_the_body_is_read(self):
        editor = self.pair('editor')
        headers = {**access_tests.HEADERS, 'Host': f'{self.address}:{self.server.server_port}', 'Cookie': editor}
        for path in ['/api/standing/secrets', '/api/standing/instructions', '/api/standing/paths',
                     '/api/standing/secrets/x/delete', '/api/pairing', '/api/settings', '/api/devices/D-0123456789/revoke']:
            for raw, extra in [(b'{not json', {}), (b'\xff\xfe', {'Content-Type': 'text/plain'}), (b'', {})]:
                connection = http.client.HTTPConnection(self.address, self.server.server_port, timeout=5)
                try:
                    connection.request('POST', path, body=raw, headers={**headers, **extra})
                    response = connection.getresponse()
                    body = response.read()
                finally:
                    connection.close()
                self.assertEqual(response.status, 403, (path, raw, body))
        self.assertEqual(self.backend.values, {})

    def test_viewer_and_unpaired_cannot_write(self):
        viewer = self.pair('viewer')
        self.assertEqual(self.remote('/api/standing', cookie=viewer)[0], 403)
        self.assertEqual(self.remote('/api/standing/paths', 'POST', {'paths': []}, cookie=viewer)[0], 403)
        self.assertEqual(self.remote('/api/standing/paths', 'POST', {'paths': []})[0], 403)


class Cli(Base):
    def setUp(self):
        super().setUp()
        self.backend = standing.MemoryBackend()
        patcher = mock.patch.object(standing, 'Keychain', lambda suffix: self.backend)
        patcher.start()
        self.addCleanup(patcher.stop)

    def run_cli(self, *argv, stdin=''):
        out = io.StringIO()
        with contextlib.redirect_stdout(out), mock.patch('sys.stdin', io.StringIO(stdin)):
            code = effort.main(['--store', str(self.store), *argv])
        return code, out.getvalue()

    def set_secret(self):
        return self.run_cli('secret', 'set', 'forge-token', '--category', 'repo', '--description', 'Forge access',
                            '--env', 'FORGE_VALUE', stdin=SECRET + '\n')

    def test_set_list_get(self):
        code, out = self.set_secret()
        self.assertEqual(code, 0)
        self.assertNotIn(SECRET, out)
        self.assertEqual(self.backend.values, {'forge-token': SECRET})
        code, out = self.run_cli('secret', 'list', '--json')
        rows = json.loads(out)
        self.assertEqual((code, len(rows)), (0, 1))
        self.assertEqual((rows[0]['name'], rows[0]['env'], rows[0]['category'], rows[0]['has_value']),
                         ('forge-token', 'FORGE_VALUE', 'repo', True))
        self.assertNotIn('value', rows[0])
        self.assertNotIn(SECRET, out)
        self.assertEqual(self.run_cli('secret', 'get', 'forge-token'), (0, SECRET))
        code, out = self.run_cli('secret', 'list')
        self.assertNotIn(SECRET, out)

    def test_secret_run_exports_value(self):
        self.set_secret()
        script = f'import os,sys; sys.exit(0 if os.environ["VAR"] == {SECRET!r} else 3)'
        code, _ = self.run_cli('secret', 'run', '--env', 'VAR=forge-token', '--', sys.executable, '-c', script)
        self.assertEqual(code, 0)
        script = 'import os,sys; sys.exit(0 if os.environ["VAR"] == "wrong" else 3)'
        code, _ = self.run_cli('secret', 'run', '--env', 'VAR=forge-token', '--', sys.executable, '-c', script)
        self.assertEqual(code, 3)

    def test_secret_run_reports_signal_as_128_plus_n(self):
        self.set_secret()
        script = 'import os,signal; os.kill(os.getpid(), signal.SIGTERM)'
        code, _ = self.run_cli('secret', 'run', '--env', 'VAR=forge-token', '--', sys.executable, '-c', script)
        self.assertEqual(code, 128 + signal.SIGTERM)
        self.assertEqual(code, 143)
        code, _ = self.run_cli('secret', 'run', '--env', 'VAR=forge-token', '--', sys.executable, '-c', 'import sys; sys.exit(5)')
        self.assertEqual(code, 5)

    def test_no_value_keeps_existing_metadata(self):
        st = standing.Standing(self.store, self.backend)
        key = self.root / 'k.pem'
        key.write_text('KEY\n')
        st.save_secret({'name': 'disk', 'category': 'ssh', 'kind': 'file', 'path': str(key), 'enabled': False,
                        'description': 'Deploy key', 'env': 'KEY_PATH'})
        st.save_secret({'name': 'val', 'category': 'cicd', 'enabled': False, 'value': SECRET})
        self.assertEqual(self.run_cli('secret', 'set', 'disk', '--no-value')[0], 0)
        row = next(r for r in st.secrets(with_status=False) if r['name'] == 'disk')
        self.assertEqual((row['category'], row['enabled'], row['kind'], row['path'], row['description'], row['env']),
                         ('ssh', False, 'file', str(key), 'Deploy key', 'KEY_PATH'))
        self.assertEqual(self.run_cli('secret', 'set', 'val', '--no-value', '--description', 'New text')[0], 0)
        row = next(r for r in st.secrets(with_status=False) if r['name'] == 'val')
        self.assertEqual((row['category'], row['enabled'], row['kind'], row['description']), ('cicd', False, 'value', 'New text'))
        self.assertEqual(self.backend.values, {'val': SECRET})  # Value untouched.
        # With a new value and no --category the category and enabled flag still carry over.
        self.run_cli('secret', 'set', 'val', stdin='changed\n')
        row = next(r for r in st.secrets(with_status=False) if r['name'] == 'val')
        self.assertEqual((row['category'], row['enabled']), ('cicd', False))
        self.assertEqual(self.backend.values, {'val': 'changed'})

    def test_cli_changes_are_logged_with_source_cli(self):
        self.set_secret()
        lines = [json.loads(l) for l in (self.store / 'standing' / 'changes.jsonl').read_text().splitlines()]
        self.assertEqual([(l['file'], l['source']) for l in lines], [('secrets.json', 'cli')])
        self.assertNotIn(SECRET, json.dumps(lines))

    def test_unknown_secret_exits_2(self):
        err = io.StringIO()
        with contextlib.redirect_stderr(err):
            code, out = self.run_cli('secret', 'get', 'unknown')
        self.assertEqual(code, 2)
        self.assertEqual(out, '')

    def test_delete(self):
        self.set_secret()
        self.assertEqual(self.run_cli('secret', 'delete', 'forge-token')[0], 0)
        self.assertEqual(self.backend.values, {})
        self.assertEqual(json.loads(self.run_cli('secret', 'list', '--json')[1]), [])

    def test_instructions_command(self):
        self.assertIn('No standing instructions', self.run_cli('instructions')[1])
        standing.Standing(self.store, self.backend).save_instructions(
            [{'title': 'Heading', 'text': 'Cinema only guidance.', 'scope': ['Cinema']},
             {'title': 'Elsewhere', 'text': 'Festival only guidance.', 'scope': ['Festival Link']}])
        code, out = self.run_cli('instructions', '--project', 'Cinema')
        self.assertEqual(code, 0)
        self.assertIn('Cinema only guidance.', out)
        self.assertNotIn('Festival only guidance.', out)
        payload = json.loads(self.run_cli('instructions', '--project', 'Cinema', '--json')[1])
        self.assertEqual(payload['project'], 'Cinema')
        self.assertIn('Cinema only guidance.', payload['text'])
        by_effort = self.run_cli('instructions', self.doc['id'], '--json')[1]
        self.assertIn('Cinema only guidance.', json.loads(by_effort)['text'])

    def test_resume_includes_standing(self):
        standing.Standing(self.store, self.backend).save_instructions([{'title': 'Heading', 'text': 'Resume-visible guidance.'}])
        self.registry.db.close()
        try:
            code, out = self.run_cli('resume', self.doc['id'], '--json')
        finally:
            self.registry = effort.Registry(self.store)
        self.assertEqual(code, 0)
        view = json.loads(out)
        self.assertIn('standing', view)
        self.assertIn('Resume-visible guidance.', view['standing'])

    def test_resume_survives_damaged_standing_files(self):
        folder = self.store / 'standing'
        folder.mkdir(parents=True, exist_ok=True)
        for text in ['{broken', '{}', '[]', '{"blocks": [{"id": "I-00000000"}]}']:
            (folder / 'instructions.json').write_text(text)
            self.registry.db.close()
            try:
                code, out = self.run_cli('resume', self.doc['id'], '--json')
            finally:
                self.registry = effort.Registry(self.store)
            self.assertEqual(code, 0, text)
            self.assertTrue(json.loads(out)['standing'].startswith('(Standing instructions unavailable'), text)


class ListSlimming(Base):
    def test_slim_drops_bulk_but_keeps_identity(self):
        doc = {'checkpoint': {'summary': 's', 'snapshot': {'workspace': '/w', 'branch': 'b', 'head': 'h', 'dirty': True,
                                                           'status': 'M x\n' * 100}},
               'evidence': [{'id': 'EV-1', 'status': 'passed', 'snapshot': {'status': 'big'}, 'after': {'a': 1}}]}
        slim = ui_server.slim(doc)
        self.assertEqual(slim['checkpoint']['snapshot'], {'workspace': '/w', 'branch': 'b', 'head': 'h', 'dirty': True})
        self.assertNotIn('status', slim['checkpoint']['snapshot'])
        self.assertEqual(slim['evidence'], [{'id': 'EV-1', 'status': 'passed'}])
        self.assertIn('status', doc['checkpoint']['snapshot'])
        self.assertIn('snapshot', doc['evidence'][0])

    def test_etag_304_and_gzip(self):
        status, headers, _ = self.request('/api/efforts')
        self.assertEqual(status, 200)
        etag = headers['ETag']
        self.assertEqual(self.request('/api/efforts', headers={'If-None-Match': etag})[0], 304)
        status, headers, body = self.request('/api/efforts', headers={'Accept-Encoding': 'gzip'})
        self.assertEqual((status, headers.get('Content-Encoding')), (200, 'gzip'))
        self.assertEqual(json.loads(gzip.decompress(body))['efforts'][0]['title'], 'Reliable import')


if __name__ == '__main__':
    unittest.main()
