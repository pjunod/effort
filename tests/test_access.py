"""Dashboard writes, archive/delete, LAN pairing and request protection against an isolated registry."""
import http.client
import json
from pathlib import Path
import sys
import tempfile
import threading
import unittest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import access
import os
import effort
os.environ['CODEX_HOME'] = str(effort.ROOT / 'claude/effort-registry-tests-no-codex')  # Never the real Codex logs.
import ui_server

SCRATCH = effort.ROOT / 'claude/effort-registry-redesign-tests'
HEADERS = {'Content-Type': 'application/json', 'X-Effort-Request': '1'}


class Base(unittest.TestCase):
    settings = None

    def setUp(self):
        SCRATCH.mkdir(parents=True, exist_ok=True)
        self.temp = tempfile.TemporaryDirectory(dir=SCRATCH)
        self.root = Path(self.temp.name)
        self.store = self.root / 'store'
        self.registry = effort.Registry(self.store)
        data = {'title': 'Reliable import', 'request': 'Keep imports resumable', 'outcome': 'Reliable recovery',
                'criteria': ['Resume after interruption', 'Report progress'], 'work': ['Implement recovery'],
                'next': 'Reproduce interruption'}
        result, _ = self.registry.mutate(None, 'create', data, None, 'create', 'claude', 's',
                                         lambda _: effort.create_document(data, self.root))
        self.doc = result['effort']
        self.restarts = []
        settings = self.settings or dict(access.DEFAULT_SETTINGS)
        host = access.bind_address(settings)
        self.server = ui_server.Server(ui_server.Reader(self.store), 0, host, settings, restart=lambda: self.restarts.append(1))
        self.server.settings['port'] = self.server.server_port
        self.thread = threading.Thread(target=self.server.serve_forever, daemon=True)
        self.thread.start()

    def tearDown(self):
        self.server.shutdown()
        self.server.server_close()
        self.thread.join(timeout=2)
        self.registry.db.close()
        self.temp.cleanup()

    def request(self, path, method='GET', body=None, headers=None, address='127.0.0.1'):
        connection = http.client.HTTPConnection(address, self.server.server_port, timeout=5)
        try:
            raw = json.dumps(body).encode() if body is not None else None
            sent = dict(headers if headers is not None else (HEADERS if method == 'POST' else {}))
            connection.request(method, path, body=raw, headers=sent)
            response = connection.getresponse()
            data = response.read()
            try:
                data = json.loads(data)
            except ValueError:
                pass
            return response.status, dict(response.getheaders()), data
        finally:
            connection.close()

    def write(self, action, data, revision=None, op='ui-0123456789ab', **kw):
        return self.request(f'/api/efforts/{self.doc["id"]}/{action}', 'POST',
                            {'op': op, 'revision': self.doc['revision'] if revision is None else revision, 'data': data}, **kw)

    def current(self):
        return self.registry.get(self.doc['id'])


class OwnerWrites(Base):
    def test_manage_children_saves_atomically_and_preserves_other_links(self):
        parent = self.doc['id']

        def new_effort(title):
            data = {'title': title, 'request': title, 'outcome': title, 'next': title, 'criteria': [title]}
            result, _ = self.registry.mutate(None, 'create', data, None, title, 'codex', 'test',
                                             lambda _: effort.create_document(data, self.root))
            return result['effort']['id']

        child, other, ancestor = map(new_effort, ['Child', 'Other child', 'Ancestor'])
        old, _ = effort.write_link(self.registry, child, parent, 'slice-of', 'Keep this note', 'test')
        effort.write_link(self.registry, parent, ancestor, 'slice-of', None, 'test')
        effort.write_link(self.registry, child, ancestor, 'slice-of', None, 'test')
        effort.write_link(self.registry, child, parent, 'related', None, 'test')
        path = f'/api/effort-children/{parent}'

        def save(expected, children):
            return self.request(path, 'POST', {'expected_links': expected, 'children': children})

        # A cycle midway through a save must roll back both a removal and an addition.
        before = self.request('/api/groups')[2]
        self.assertEqual(save([old], [other, ancestor])[0], 400)
        self.assertEqual(self.request('/api/groups')[2], before)
        status, _, saved = save([old], [child, other])
        self.assertEqual(status, 200, saved)
        self.assertIn(before['links'][0], saved['links'])
        self.assertEqual(save([old], [child, other])[0], 200)  # Lost response retry.
        self.assertEqual(save([old], [])[0], 409)
        child_links = [l['id'] for l in saved['links'] if l['target'] == parent and l['kind'] == 'slice-of']
        status, _, saved = save(child_links, [other])
        self.assertEqual(status, 200, saved)
        refreshed = self.request('/api/groups')[2]
        self.assertEqual(refreshed, saved)
        self.assertEqual([l for l in refreshed['links'] if l['id'] != child_links[-1]], before['links'][1:])
        self.assertEqual(self.registry.get(child)['id'], child)
        self.assertEqual(self.current()['revision'], self.doc['revision'])

    def test_edit_records_an_audited_human_revision(self):
        status, _, result = self.write('edit', {'reason': 'Narrowed', 'next': 'Write the fixture', 'blockers': ['Need sample library'],
                                                'edit': {'AC-2': 'Report progress every minute'}, 'add': ['Document recovery']})
        self.assertEqual(status, 200, result)
        doc = self.current()
        self.assertEqual(doc['revision'], self.doc['revision'] + 1)
        self.assertEqual(doc['next'], 'Write the fixture')
        self.assertEqual(doc['blockers'], ['Need sample library'])
        self.assertEqual([c['text'] for c in doc['criteria']][1:], ['Report progress every minute', 'Document recovery'])
        self.assertEqual(doc['last_edit']['reason'], 'Narrowed')
        self.assertIn('dashboard', doc['last_scope_change']['authorization'])
        event = self.registry.db.execute('SELECT kind, agent, session FROM events ORDER BY sequence DESC LIMIT 1').fetchone()
        self.assertEqual(tuple(event), ('edit', 'human', 'dashboard:this-mac'))
        history = self.request(f'/api/efforts/{self.doc["id"]}/history')[2]['events']
        self.assertEqual(history[0]['summary'], 'Edited in the dashboard: Narrowed')

    def test_dashboard_write_still_produces_a_backup_in_the_background(self):
        folder = self.store / 'backups'
        before = len(list(folder.glob('*.sqlite3')))
        self.assertEqual(self.write('edit', {'reason': 'r', 'title': 'Backed up'})[0], 200)
        for _ in range(100):
            if len(list(folder.glob('*.sqlite3'))) > before and not self.server.backup_lock.locked():
                break
            threading.Event().wait(0.05)
        self.assertGreater(len(list(folder.glob('*.sqlite3'))), before)

    def test_effort_list_revalidates_compresses_and_omits_raw_snapshots(self):
        import gzip as gz
        status, headers, _ = self.request('/api/efforts', headers={'Accept-Encoding': 'gzip'})
        self.assertEqual((status, headers.get('Content-Encoding')), (200, 'gzip'))
        etag = headers['ETag']
        self.assertEqual(self.request('/api/efforts', headers={'If-None-Match': etag})[0], 304)
        self.write('edit', {'reason': 'r', 'title': 'Changed'})
        self.assertEqual(self.request('/api/efforts', headers={'If-None-Match': etag})[0], 200)
        doc = {'checkpoint': {'summary': 's', 'snapshot': {'workspace': '/w', 'branch': 'b', 'head': 'h', 'dirty': True, 'status': 'M x\n' * 1000}},
               'evidence': [{'id': 'EV-1', 'status': 'passed', 'snapshot': {'status': 'big'}, 'after': {}}]}
        slim = ui_server.slim(doc)
        self.assertEqual(slim['checkpoint']['snapshot'], {'workspace': '/w', 'branch': 'b', 'head': 'h', 'dirty': True})
        self.assertEqual(slim['evidence'], [{'id': 'EV-1', 'status': 'passed'}])
        self.assertIn('status', doc['checkpoint']['snapshot'])  # The stored record is untouched.
        body = self.request('/api/efforts', headers={'Accept-Encoding': 'gzip'})[2]
        self.assertEqual(json.loads(gz.decompress(body))['efforts'][0]['title'], 'Changed')

    def test_retry_with_same_operation_replays_and_stale_revision_conflicts(self):
        body = {'reason': 'Retitle', 'title': 'Resumable import'}
        first = self.write('edit', body)
        again = self.write('edit', body)
        self.assertEqual(first[0], 200)
        self.assertTrue(again[2]['replayed'])
        self.assertEqual(self.current()['revision'], self.doc['revision'] + 1)
        stale = self.write('edit', {'reason': 'x', 'title': 'Other'}, op='ui-fedcba987654')
        self.assertEqual(stale[0], 409)

    def test_edit_requires_a_reason_and_a_change(self):
        self.assertEqual(self.write('edit', {'title': 'No reason'})[0], 400)
        self.assertEqual(self.write('edit', {'reason': 'nothing'})[0], 400)
        self.assertEqual(self.current()['revision'], self.doc['revision'])

    def test_user_can_complete_and_reopen_without_agent_gates(self):
        self.assertEqual(self.write('edit', {'reason': 'Done by hand', 'status': 'complete'})[0], 200)
        doc = self.current()
        self.assertEqual(doc['status'], 'complete')
        self.assertEqual(doc['completed_by_user']['reason'], 'Done by hand')
        self.assertEqual(self.write('edit', {'reason': 'More to do', 'status': 'active'}, revision=doc['revision'], op='ui-reopen00001')[0], 200)
        self.assertEqual(self.current()['reopened_reason'], 'More to do')

    def test_write_protection(self):
        before = self.current()['revision']
        body = {'op': 'ui-0123456789ab', 'revision': before, 'data': {'reason': 'x', 'title': 'y'}}
        path = f'/api/efforts/{self.doc["id"]}/edit'
        self.assertEqual(self.request(path, 'POST', body, headers={'Content-Type': 'application/json'})[0], 403)
        self.assertEqual(self.request(path, 'POST', body, headers={**HEADERS, 'Origin': 'http://evil.example'})[0], 403)
        self.assertEqual(self.request(path, 'POST', body, headers={'X-Effort-Request': '1', 'Content-Type': 'text/plain'})[0], 415)
        self.assertEqual(self.request(path, 'POST', body, headers={**HEADERS, 'Host': 'evil.example:1'})[0], 403)
        self.assertEqual(self.request(path, 'POST', {**body, 'op': 'not-ui'})[0], 400)
        self.assertEqual(self.request('/api/efforts', 'POST', body)[0], 405)
        self.assertEqual(self.request(path, 'DELETE')[0], 405)
        self.assertEqual(self.current()['revision'], before)

    def test_archive_hides_from_agents_and_restore_returns_it(self):
        self.assertEqual(self.write('archive', {'reason': 'Superseded'})[0], 200)
        doc = self.current()
        self.assertEqual(doc['archived']['reason'], 'Superseded')
        with self.assertRaises(effort.RegistryError):
            self.registry.resolve(None, str(self.root))
        with self.assertRaises(effort.RegistryError):
            effort.edit_document(doc, {'reason': 'x', 'title': 'y'})
        self.assertEqual(self.write('restore', {'reason': 'Needed again'}, revision=doc['revision'], op='ui-restore0001')[0], 200)
        self.assertNotIn('archived', self.current())
        self.assertEqual(self.registry.resolve(None, str(self.root))['id'], self.doc['id'])

    def test_permanent_delete_backs_up_and_leaves_a_content_free_tombstone(self):
        evidence = self.store / 'evidence' / self.doc['id']
        evidence.mkdir(parents=True)
        (evidence / 'x.log').write_text('log')
        self.assertEqual(self.write('delete', {'reason': 'Created by mistake', 'confirm': 'E-WRONG'})[0], 400)
        backups = len(list((self.store / 'backups').glob('*.sqlite3')))
        status, _, result = self.write('delete', {'reason': 'Created by mistake', 'confirm': self.doc['id']})
        self.assertEqual(status, 200, result)
        self.assertEqual(self.registry.db.execute('SELECT COUNT(*) FROM efforts').fetchone()[0], 0)
        self.assertEqual(self.registry.db.execute('SELECT COUNT(*) FROM events').fetchone()[0], 0)
        self.assertGreater(len(list((self.store / 'backups').glob('*.sqlite3'))), backups)
        tomb = json.loads((self.store / 'deleted.jsonl').read_text().splitlines()[-1])
        self.assertEqual((tomb['id'], tomb['reason'], tomb['agent']), (self.doc['id'], 'Created by mistake', 'human'))
        self.assertNotIn('request', tomb)
        self.assertFalse(evidence.exists())
        replay = self.write('delete', {'reason': 'Created by mistake', 'confirm': self.doc['id']})
        self.assertTrue(replay[2]['replayed'])

    def test_owner_session_settings_and_restart(self):
        session = self.request('/api/session')[2]
        self.assertEqual((session['role'], session['can_edit']), ('owner', True))
        self.assertEqual(self.request('/api/settings')[2]['saved']['mode'], 'loopback')
        self.assertEqual(self.request('/api/settings', 'POST', {'mode': 'lan', 'allowed_networks': ['bogus']})[0], 400)
        status, _, result = self.request('/api/settings', 'POST', {'mode': 'lan', 'allowed_networks': ['192.168.1.0/24']})
        self.assertEqual(status, 200, result)
        self.assertTrue(result['restart'])
        stored = json.loads((self.store / 'ui/settings.json').read_text())
        self.assertEqual(stored['allowed_networks'], ['192.168.1.0/24'])
        self.assertEqual((self.store / 'ui/settings.json').stat().st_mode & 0o777, 0o600)
        for _ in range(50):
            if self.restarts:
                break
            threading.Event().wait(0.02)
        self.assertEqual(self.restarts, [1])

    def test_cli_status_hides_archived_and_delete_command(self):
        self.write('archive', {'reason': 'Old'})
        self.registry.db.close()
        import io, contextlib
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            effort.main(['--store', str(self.store), 'status', '--json'])
        self.assertEqual(json.loads(out.getvalue()), [])
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            effort.main(['--store', str(self.store), 'status', '--json', '--all'])
        self.assertTrue(json.loads(out.getvalue())[0]['archived'])
        self.registry = effort.Registry(self.store)


class AccessUnits(unittest.TestCase):
    def test_settings_validation_and_safe_default(self):
        self.assertEqual(access.validate_settings({})['mode'], 'loopback')
        for bad in [{'mode': 'public'}, {'port': 80}, {'allowed_networks': ['x']}, {'hostnames': ['bad host']}, {'extra': 1}]:
            with self.assertRaises(access.AccessError):
                access.validate_settings(bad)
        self.assertEqual(access.bind_address(access.validate_settings({})), '127.0.0.1')

    def test_bonjour_name_is_an_accepted_host_and_advertised(self):
        from unittest.mock import patch, MagicMock
        with patch.object(access, 'bonjour_name', return_value='studio-mac'):
            self.assertIn('studio-mac.local', access.machine_names())
            with patch('shutil.which', return_value='/usr/bin/dns-sd'), patch('subprocess.Popen', return_value=MagicMock()) as popen:
                self.assertIsNotNone(access.advertise(8769))
        argv = popen.call_args[0][0]
        self.assertEqual(argv[:2], ['/usr/bin/dns-sd', '-R'])
        self.assertEqual(argv[3:6], ['_effort._tcp', 'local', '8769'])
        self.assertIn('host=studio-mac.local', argv)
        self.assertIn('port=8769', argv)
        with patch('shutil.which', return_value=None):
            self.assertIsNone(access.advertise(8769))

    def test_client_networks(self):
        lan = access.validate_settings({'mode': 'lan'})
        self.assertTrue(access.client_allowed('192.168.50.20', lan))
        self.assertFalse(access.client_allowed('8.8.8.8', lan))
        self.assertFalse(access.client_allowed('192.168.50.20', access.validate_settings({})))
        narrow = access.validate_settings({'mode': 'lan', 'allowed_networks': ['10.0.0.0/24']})
        self.assertTrue(access.client_allowed('10.0.0.9', narrow))
        self.assertFalse(access.client_allowed('192.168.50.20', narrow))
        self.assertTrue(access.client_allowed('127.0.0.1', narrow))

    def test_pairing_codes_are_single_use_and_rate_limited(self):
        SCRATCH.mkdir(parents=True, exist_ok=True)
        with tempfile.TemporaryDirectory(dir=SCRATCH) as folder:
            a = access.Access(folder)
            code = a.create_code('editor')['code']
            token, device = a.pair(code, 'iPad')
            self.assertEqual(device['role'], 'editor')
            self.assertEqual(a.device_for(token)['name'], 'iPad')
            self.assertNotIn(token, (Path(folder) / 'ui/devices.json').read_text())
            with self.assertRaises(access.AccessError):
                a.pair(code, 'again')
            code = a.create_code('viewer')['code']
            wrong = '000000' if code != '000000' else '111111'
            for _ in range(access.MAX_CODE_ATTEMPTS):
                with self.assertRaises(access.AccessError):
                    a.pair(wrong, 'guess')
            with self.assertRaises(access.AccessError):
                a.pair(code, 'too late')  # The code is burned after repeated wrong guesses.
            a.update_device(device['id'], revoke=True)
            self.assertIsNone(a.device_for(token))


ADDRESSES = access.local_addresses()


@unittest.skipUnless(ADDRESSES, 'No non-loopback IPv4 address to test LAN clients')
class LanClients(Base):
    settings = {**access.DEFAULT_SETTINGS, 'mode': 'lan', 'allowed_networks': []}

    def setUp(self):
        self.settings = access.validate_settings({'mode': 'lan', 'allowed_networks': [ADDRESSES[0] + '/32']})
        super().setUp()
        self.address = ADDRESSES[0]

    def remote(self, path, method='GET', body=None, cookie=None, extra=None):
        headers = dict(HEADERS if method == 'POST' else {})
        headers['Host'] = f'{self.address}:{self.server.server_port}'
        if cookie:
            headers['Cookie'] = cookie
        headers.update(extra or {})
        return self.request(path, method, body, headers=headers, address=self.address)

    def pair(self, role):
        code = self.server.access.create_code(role)['code']
        status, headers, result = self.remote('/api/pair', 'POST', {'code': code, 'name': role + ' device'})
        self.assertEqual(status, 200, result)
        cookie = headers['Set-Cookie']
        self.assertIn('HttpOnly', cookie)
        self.assertIn('SameSite=Strict', cookie)
        return cookie.split(';')[0]

    def test_unpaired_device_sees_only_the_pairing_screen(self):
        self.assertEqual(self.remote('/')[0], 200)
        self.assertEqual(self.remote('/api/session')[2]['role'], 'anonymous')
        self.assertEqual(self.remote('/api/efforts')[0], 401)
        self.assertEqual(self.remote('/healthz')[0], 401)
        self.assertEqual(self.remote('/api/efforts', extra={'Host': 'rebind.example:' + str(self.server.server_port)})[0], 403)

    def test_viewer_reads_but_cannot_write_and_editor_can(self):
        viewer = self.pair('viewer')
        self.assertEqual(self.remote('/api/efforts', cookie=viewer)[0], 200)
        body = {'op': 'ui-0123456789ab', 'revision': self.doc['revision'], 'data': {'reason': 'x', 'title': 'y'}}
        path = f'/api/efforts/{self.doc["id"]}/edit'
        self.assertEqual(self.remote(path, 'POST', body, cookie=viewer)[0], 403)
        self.assertEqual(self.remote('/api/settings', cookie=viewer)[0], 403)
        children_path = f'/api/effort-children/{self.doc["id"]}'
        links = {'expected_links': [], 'children': []}
        self.assertEqual(self.remote(children_path, 'POST', links, cookie=viewer)[0], 403)
        editor = self.pair('editor')
        status, _, result = self.remote(path, 'POST', body, cookie=editor)
        self.assertEqual(status, 200, result)
        event = self.registry.db.execute('SELECT session FROM events ORDER BY sequence DESC LIMIT 1').fetchone()
        self.assertEqual(event[0], 'dashboard:editor device')
        self.assertEqual(self.remote('/api/pairing', 'POST', {'role': 'editor'}, cookie=editor)[0], 403)
        self.assertEqual(self.remote(children_path, 'POST', links, cookie=editor)[0], 200)


if __name__ == '__main__':
    unittest.main()
