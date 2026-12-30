"""HTTP integration tests against an isolated external-drive registry."""
from contextlib import closing
import datetime as dt
import hashlib
import os
import time
import http.client
import json
from pathlib import Path
import sys
import tempfile
import threading
import unittest
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import effort
os.environ['CODEX_HOME'] = str(effort.ROOT / 'claude/effort-registry-tests-no-codex')  # Never the real Codex logs.
import ui_server
import pr_index
import records


class DashboardTest(unittest.TestCase):
    def setUp(self):
        scratch = effort.ROOT / 'gpt/effort-registry-ui-20261117'
        scratch.mkdir(parents=True, exist_ok=True)
        self.temp = tempfile.TemporaryDirectory(dir=scratch)
        self.root = Path(self.temp.name)
        self.store = self.root / 'store'
        self.registry = effort.Registry(self.store)
        data = {'title': 'Library import <script>alert(1)</script>', 'request': 'Keep imports resumable',
                'outcome': 'Reliable recovery', 'criteria': ['Resume after interruption'],
                'work': ['Implement recovery'], 'next': 'Reproduce interruption'}
        result, _ = self.registry.mutate(None, 'create', data, None, 'create', 'claude', 'working-session',
                                         lambda _: effort.create_document(data, self.root))
        self.doc = result['effort']
        self.sources = self.root / 'sources'
        self.sources.mkdir()
        raw = '# Preserved handoff\nNo fresh acceptance is claimed.\n'
        self.key = hashlib.sha256(raw.encode()).hexdigest()
        self.snapshot = self.sources / (self.key + '.md')
        self.snapshot.write_text(raw)
        self.manifest = self.sources / 'manifest.json'
        self.manifest.write_text(json.dumps({'canonical_source': str(self.root / 'original.md'), 'sources': [
            {'path': str(self.root / 'original.md'), 'preserved_snapshot': str(self.snapshot), 'sha256': self.key, 'title': '# Preserved handoff'}]}))
        def link(d):
            d['decisions'].append('Preserved handoff/source inventory: ' + str(self.manifest) + '. Historical only.')
            return d
        self.registry.mutate(self.doc['id'], 'source-import', {}, 1, 'source-import', 'codex', 'inventory', link)
        self.patch = patch.object(ui_server, 'SOURCE_INDEX_ROOT', self.sources)
        self.patch.start()
        self.server = ui_server.Server(ui_server.Reader(self.store), 0)
        self.thread = threading.Thread(target=self.server.serve_forever, daemon=True)
        self.thread.start()

    def tearDown(self):
        self.server.shutdown()
        self.server.server_close()
        self.thread.join(timeout=2)
        self.patch.stop()
        self.registry.db.close()
        self.temp.cleanup()

    def request(self, path, method='GET', headers=None, body=None):
        connection = http.client.HTTPConnection('127.0.0.1', self.server.server_port, timeout=3)
        try:
            connection.request(method, path, body=body, headers=headers or {})
            response = connection.getresponse()
            return response.status, dict(response.getheaders()), response.read()
        finally:
            connection.close()

    def test_live_reads_and_source_import_does_not_take_over_owner(self):
        code, _, body = self.request('/api/efforts')
        self.assertEqual(code, 200)
        d = json.loads(body)['efforts'][0]
        self.assertEqual(d['ui']['owner'], 'Claude')
        self.assertEqual(d['ui']['project'], 'Unclassified')
        self.assertEqual(d['ui']['launch_workspaces'], [str(self.root)])
        self.assertIn('<script>', d['title'])  # UI inserts data using textContent; CSP blocks inline scripts.
        def advance(doc):
            doc['next'] = 'Implement actual recovery'
            return doc
        self.registry.mutate(d['id'], 'checkpoint', {}, 2, 'progress', 'claude', 'working-session', advance)
        self.assertEqual(json.loads(self.request('/api/efforts')[2])['efforts'][0]['next'], 'Implement actual recovery')

    def test_classification_writes_update_readers_without_taking_over(self):
        effort_id = self.doc['id']
        status, headers, _ = self.request('/api/efforts')
        self.assertEqual(status, 200)
        update = {'effort': effort_id, 'revision': 0,
                  'classification': {'project': 'cinema', 'subsystem': 'library', 'work_type': 'break-fix'},
                  'reason': 'Restore library import'}
        payload = json.dumps({'op': 'ui-classification0', 'updates': [update]})
        status, _, response = self.request('/api/classification', 'POST',
                                           {'Content-Type': 'application/json', 'X-Effort-Request': '1'}, payload)
        self.assertEqual(status, 200, response)
        self.assertEqual(json.loads(response)['classifications'][0]['revision'], 1)
        status, _, body = self.request('/api/efforts', headers={'If-None-Match': headers['ETag']})
        self.assertEqual(status, 200)
        doc = json.loads(body)['efforts'][0]
        self.assertEqual((doc['revision'], doc['ui']['owner']), (2, 'Claude'))
        self.assertEqual(doc['ui']['project'], 'Cinema')
        _, _, body = self.request('/api/progress/metrics?project=cinema')
        self.assertEqual(json.loads(body)['rows'][0]['work_type'], 'break-fix')
        _, _, body = self.request(f'/api/efforts/{effort_id}/classification')
        self.assertEqual(json.loads(body)['events'][0]['reason'], 'Restore library import')

    def test_worker_selects_due_recommendation_and_updates_attention(self):
        actor = {'provider': 'codex', 'key': None, 'label': 'fixture'}
        start = dt.datetime(2030, 1, 1, 12, tzinfo=dt.timezone.utc)
        deadline = start + dt.timedelta(minutes=1)
        data = {'kind': 'info', 'question': 'Which import source should I check?',
                'context': 'Recovery can start after source discovery.',
                'recommendation': {'path': 'Inspect local snapshots.', 'why': 'They preserve imports.'},
                'expires_at': deadline.isoformat(), 'blocking': True, 'only_you': 'user-only'}
        with patch.object(effort.asks, 'utc_now', return_value=start), self.registry.db:
            records.ensure(self.registry.db)
            fields = effort.asks.validate(data)
            ask, _ = effort.asks.create('A-12345678', self.doc, actor, fields, [])
            records.write(self.registry.db, 'asks', ask, 'create', actor, start.isoformat())
        with patch.object(effort.asks, 'utc_now', return_value=start):
            attention = json.loads(self.request('/api/progress/attention')[2])
            self.assertEqual([row['id'] for row in attention['asks']], [ask['id']])
        with patch.object(effort.asks, 'utc_now', return_value=deadline):
            self.server.room_tick()
        saved = records.get(self.registry.db, 'asks', ask['id'])
        self.assertEqual(saved['status'], 'defaulted')
        self.assertEqual(saved['decided']['path'], data['recommendation']['path'])
        self.assertIsNone(saved['answer'])
        self.assertEqual(json.loads(self.request('/api/progress/attention')[2])['asks'], [])
        self.assertEqual(json.loads(self.request('/api/asks')[2])['asks'][0]['status'], 'defaulted')

    def test_browsing_and_write_methods_leave_database_unchanged(self):
        db = self.store / 'registry.sqlite3'
        before = hashlib.sha256(db.read_bytes()).hexdigest()
        self.assertEqual(self.request('/')[0], 200)
        self.assertEqual(self.request('/app.js')[0], 200)
        self.assertEqual(self.request('/style.css')[0], 200)
        for asset in ['/launch.js', '/theme.js', '/themes.css', '/view.js']:
            self.assertEqual(self.request(asset)[0], 200)
        self.assertEqual(self.request('/api/efforts')[0], 200)
        self.assertEqual(json.loads(self.request('/api/pull-requests')[2])['pull_requests'], [])
        self.assertEqual(self.request('/api/efforts', 'POST')[0], 405)
        self.assertEqual(self.request('/api/efforts', 'DELETE')[0], 405)
        self.assertEqual(before, hashlib.sha256(db.read_bytes()).hexdigest())

    def test_a_handed_off_effort_names_its_target_for_the_launcher(self):
        key = 'claude:bbbbbbbb-1111-2222-3333-444444444444'
        doc = {'status': 'handoff', 'checkpoint': {'to_provider': 'claude', 'to_account': key}}
        target = ui_server.handoff_target(doc, {key: 'personal'}, {key: {'state': 'exhausted', 'available_at': 5, 'peak_percent': 100}})
        self.assertEqual(target, {'provider': 'Claude', 'account': key, 'name': 'claude (personal)',
                                  'state': 'exhausted', 'available_at': 5, 'nearly_full': True})
        for peak, full in ((89.9, False), (90, True), (None, False)):
            item = {'state': 'ok', 'available_at': None, 'peak_percent': peak}
            self.assertIs(ui_server.handoff_target(doc, {}, {key: item})['nearly_full'], full)
        self.assertEqual(ui_server.handoff_target({'status': 'handoff', 'checkpoint': {'to_provider': 'codex'}}, {}, None),
                         {'provider': 'Codex', 'account': None, 'name': None, 'state': None, 'available_at': None, 'nearly_full': False})
        self.assertIsNone(ui_server.handoff_target({'status': 'active', 'checkpoint': doc['checkpoint']}, {}, None))

    def test_quota_api_lists_accounts_and_the_best_target(self):
        import quota
        with closing(quota.Store(self.store)) as store:
            store.record('claude:aaaaaaaa-1111', [quota.clean_window('5h', 100, time.time() + 3600, 300)], 'test')
            store.record('claude:bbbbbbbb-2222', [quota.clean_window('5h', 12, time.time() + 3600, 300)], 'test')
        with patch.dict(os.environ, {'CODEX_HOME': str(self.root / 'no-codex')}):
            code, _, body = self.request('/api/quota')
        self.assertEqual(code, 200)
        report = json.loads(body)
        self.assertEqual([a['state'] for a in report['accounts']], ['exhausted', 'ok'])
        self.assertEqual((report['current'], report['suggested']), (None, 'claude:bbbbbbbb-2222'))
        self.assertEqual(report['accounts'][1]['name'], 'claude (account bbbbbbbb)')

    def test_quota_tick_runs_the_watcher_over_every_effort(self):
        with patch.object(effort, 'quota_watch', return_value={'error': None, 'sent': []}) as watch:
            self.server.quota_tick()
        directory, docs = watch.call_args.args
        self.assertEqual((directory, [d['id'] for d in docs]), (self.server.reader.directory, [self.doc['id']]))

    def test_dashboard_serves_its_favicon(self):
        code, _, page = self.request('/')
        self.assertEqual(code, 200)
        self.assertIn(b'<link rel="icon" type="image/png" sizes="32x32" href="/favicon.png">', page)
        code, headers, icon = self.request('/favicon.png')
        self.assertEqual(code, 200)
        self.assertEqual(headers['Content-Type'], 'image/png')
        self.assertTrue(icon.startswith(b'\x89PNG\r\n\x1a\n'))

    def test_trace_does_not_take_ownership_or_replace_recent_work_date(self):
        initial = json.loads(self.request('/api/efforts')[2])['efforts'][0]
        def attach(doc):
            doc['origin'] = {'title': 'Original broad programme'}
            doc['last_trace'] = {'reason': 'Historical lineage reviewed'}
            return doc
        self.registry.mutate(self.doc['id'], 'trace', {}, 2, 'trace', 'human', 'auditor', attach)
        result = json.loads(self.request('/api/efforts')[2])['efforts'][0]
        self.assertEqual(result['ui']['owner'], 'Claude')
        self.assertEqual(result['ui']['execution']['provider'], 'claude')
        self.assertEqual(result['ui']['activity_at'], initial['ui']['activity_at'])
        self.assertEqual(result['checkpoint'], initial['checkpoint'])

    def test_unavailable_workspaces_are_not_offered_for_launch(self):
        def bind_missing(doc):
            doc['workspaces'].append(str(self.root / 'missing-worktree'))
            return doc
        self.registry.mutate(self.doc['id'], 'bind', {}, 2, 'missing', 'codex', 'test', bind_missing)
        doc = json.loads(self.request('/api/efforts')[2])['efforts'][0]
        self.assertEqual(doc['ui']['launch_workspaces'], [str(self.root)])
        self.assertIn(str(self.root / 'missing-worktree'), doc['workspaces'])

    def test_host_boundary_and_response_headers(self):
        self.assertEqual(self.request('/api/efforts', headers={'Host': 'evil.example'})[0], 403)
        code, headers, _ = self.request('/')
        self.assertEqual(code, 200)
        self.assertEqual(headers['X-Frame-Options'], 'DENY')
        self.assertEqual(headers['Cache-Control'], 'no-store')
        self.assertIn("script-src 'self'", headers['Content-Security-Policy'])
        self.assertNotIn('Access-Control-Allow-Origin', headers)

    @patch.dict(os.environ, {"EFFORT_FORGE_HOST": "forge.example.org"})
    def test_fleet_key_exports_only_associations_and_is_revocable(self):
        path = '/api/integrations/ci-fleet'
        owner = {'Content-Type': 'application/json', 'X-Effort-Request': '1'}
        code, _, raw = self.request(path + '/rotate', 'POST', owner, '{}')
        self.assertEqual(code, 200)
        key = json.loads(raw)['token']
        self.assertNotIn(key.encode(), self.request('/api/settings')[2])
        eid = self.doc['id']
        url = 'https://forge.example.org/example/ci-fleet/pulls/17'
        pr_index.install(self.registry, {'observed_at': '2026-11-29T19:00:00+00:00', 'coverage': [],
                         'pull_requests': [{'url': url, 'confidence': 'mapped', 'efforts': [eid],
                                            'title': 'Private', 'repository': 'example/ci-fleet',
                                            'role': 'task', 'reason': 'Audited'}]})
        self.assertEqual(self.request(path + '/v1')[0], 401)
        self.assertEqual(self.request(path + '/v1', headers={'Authorization': 'Bearer incorrect'})[0], 401)
        fleet = {'Authorization': f'Bearer {key}', 'Content-Type': 'application/json'}
        self.assertEqual(self.request(path + '/v1', headers={**fleet, 'Host': 'other.example'})[0], 403)
        reported = {'url': url, 'state': 'running', 'efforts': [eid]}
        body = json.dumps({'efforts': [eid, 'E-FFFFFFFFFF'], 'pr_states': [reported]})
        code, _, raw = self.request(path + '/v1', 'POST', fleet, body)
        view = json.loads(raw)
        self.assertEqual(code, 200)
        self.assertEqual(view['verified_efforts'], [eid])
        self.assertEqual(view['pull_requests'], [{'url': url, 'confidence': 'mapped', 'efforts': [eid]}])
        state_path = f'/api/efforts/{eid}/ci-fleet'
        states = json.loads(self.request(state_path)[2])
        self.assertEqual(states['pull_requests'], [{**reported, 'repository': 'example/ci-fleet', 'number': 17}])
        audit = json.loads(self.request('/api/pull-requests')[2])
        self.assertNotIn('state', audit['pull_requests'][0])
        with patch.object(ui_server, 'FLEET_REPORT_TTL', -1):
            self.assertEqual(json.loads(self.request(state_path)[2]), {'pull_requests': []})
        with patch.object(ui_server.Handler, 'principal', return_value=('anonymous', None)):
            self.assertEqual(self.request(state_path, headers=fleet)[0], 401)
            self.assertEqual(self.request('/api/efforts', headers=fleet)[0], 401)
            self.assertEqual(self.request(path + '/rotate', 'POST', {**fleet, **owner}, '{}')[0], 403)
        self.assertEqual(self.request(path + '/revoke', 'POST', owner, '{}')[0], 200)
        self.assertEqual(self.request(path + '/v1', headers=fleet)[0], 401)
        self.assertEqual(json.loads(self.request(state_path)[2]), {'pull_requests': []})

    def test_history_and_unknown_ids(self):
        eid = self.doc['id']
        code, _, raw = self.request(f'/api/efforts/{eid}/history')
        self.assertEqual(code, 200)
        events = json.loads(raw)['events']
        self.assertEqual([e['kind'] for e in events], ['source-import', 'create'])
        self.assertEqual(self.request('/api/efforts/E-absent/history')[0], 404)

    def test_progress_routes_and_targeted_checkpoint_history(self):
        eid = self.doc['id']
        history_path = f'/api/efforts/{eid}/history'
        acceptance_path = f'/api/efforts/{eid}/acceptance'
        with patch.object(ui_server.Handler, 'principal', return_value=('viewer', None)):
            page = self.request('/')[2]
            self.assertLess(page.index(b'src="/progress.js"'), page.index(b'src="/app.js"'))
            self.assertEqual(self.request('/progress.js')[0], 200)
            code, _, body = self.request(acceptance_path)
            self.assertEqual(code, 200)
            self.assertEqual([event['revision'] for event in json.loads(body)['events']], [1])
            code, _, body = self.request(history_path + '?revision=1')
            self.assertEqual(code, 200)
            self.assertEqual([event['revision'] for event in json.loads(body)['events']], [1])
            self.assertEqual(self.request(history_path + '?revision=10')[0], 404)
            self.assertEqual(self.request(history_path + '?revision=invalid')[0], 400)
            self.assertEqual(self.request('/api/progress/attention')[0], 200)
            self.assertEqual(self.request('/api/progress/portfolio')[0], 200)
        with patch.object(ui_server.Handler, 'principal', return_value=('anonymous', None)):
            self.assertEqual(self.request(acceptance_path)[0], 401)
            self.assertEqual(self.request('/api/progress/attention')[0], 401)
            self.assertEqual(self.request('/api/progress/portfolio')[0], 401)

    def test_preserved_sources_are_allowlisted_and_bounded(self):
        eid = self.doc['id']
        code, _, raw = self.request(f'/api/efforts/{eid}/sources')
        self.assertEqual(code, 200)
        self.assertTrue(json.loads(raw)['sources'][0]['canonical'])
        result = json.loads(self.request(f'/api/efforts/{eid}/source?key={self.key}')[2])
        self.assertIn('No fresh acceptance', result['text'])
        self.assertEqual(self.request(f'/api/efforts/{eid}/source?key=../../etc/passwd')[0], 404)
        self.assertEqual(self.request('/../../etc/passwd')[0], 404)
        self.snapshot.write_text('a' * (ui_server.MAX_TEXT + 10))
        result = json.loads(self.request(f'/api/efforts/{eid}/source?key={self.key}')[2])
        self.assertTrue(result['truncated'])
        self.assertEqual(len(result['text']), ui_server.MAX_TEXT)

    def test_source_symlink_cannot_escape_allowlist(self):
        external = self.root / 'unrelated.md'
        external.write_text('not an indexed source')
        self.snapshot.unlink()
        self.snapshot.symlink_to(external)
        self.assertEqual(json.loads(self.request(f'/api/efforts/{self.doc["id"]}/sources')[2])['sources'], [])

    def test_database_missing_does_not_create_an_empty_replacement(self):
        self.registry.db.close()
        self.registry.db = __import__('sqlite3').connect(':memory:')
        path = self.store / 'registry.sqlite3'
        path.rename(self.store / 'preserved.sqlite3')
        self.assertEqual(self.request('/api/efforts')[0], 503)
        self.assertFalse(path.exists())

    def test_the_health_check_answers_without_listing_the_registry(self):
        with patch.object(ui_server.Reader, 'all', side_effect=AssertionError('listed the registry')):
            status, _, body = self.request('/healthz')
        self.assertEqual(status, 200)
        self.assertEqual(json.loads(body)['registry'], str(self.store.resolve()))
        self.registry.db.close()
        self.registry.db = __import__('sqlite3').connect(':memory:')
        (self.store / 'registry.sqlite3').rename(self.store / 'preserved.sqlite3')
        self.assertEqual(self.request('/healthz')[0], 503)
        self.assertFalse((self.store / 'registry.sqlite3').exists())

    def test_the_service_runs_at_an_apps_priority_not_a_background_jobs(self):
        import install_ui
        self.assertEqual(install_ui.configuration('/usr/bin/python3')['ProcessType'], 'Interactive')

    def test_the_installer_waits_for_a_slow_start_and_says_what_it_last_saw(self):
        import install_ui
        url = f'http://127.0.0.1:{self.server.server_port}/'
        registry = str(self.store.resolve())
        calls = []
        real = ui_server.Reader.check
        def slow(reader):
            calls.append(1)
            if len(calls) < 3:
                raise OSError('still starting')
            time.sleep(1.2)  # A busy dashboard answers slowly; half a second is not enough.
            return real(reader)
        with patch.object(ui_server.Reader, 'check', slow):
            self.assertEqual(install_ui.wait_healthy(url, registry, wait=10, pause=0.05), (True, None))
        self.assertEqual(len(calls), 3)
        self.assertEqual(install_ui.wait_healthy(url, '/some/other/registry', wait=0.3, pause=0.05),
                         (False, 'another application or registry answered on that port'))
        with patch.object(ui_server.Reader, 'check', side_effect=OSError('gone')):
            self.assertEqual(install_ui.wait_healthy(url, registry, wait=0.3, pause=0.05), (False, 'it answered HTTP 503'))
        healthy, problem = install_ui.wait_healthy('http://127.0.0.1:9/', registry, wait=0.3, pause=0.05)
        self.assertFalse(healthy)
        self.assertRegex(problem, '^no answer: .*[Rr]efused')
        # Something that is not HTTP at all is a problem to report, not a crash.
        import socket
        listener = socket.socket()
        listener.bind(('127.0.0.1', 0))
        listener.listen(5)
        def garbage():
            try:
                while True:
                    peer, _ = listener.accept()
                    peer.sendall(b'not http\r\n\r\n')
                    peer.close()
            except OSError:
                pass
        threading.Thread(target=garbage, daemon=True).start()
        try:
            healthy, problem = install_ui.wait_healthy(f'http://127.0.0.1:{listener.getsockname()[1]}/', registry, wait=0.3, pause=0.05)
        finally:
            listener.close()
        self.assertFalse(healthy)
        self.assertTrue(problem.startswith('no answer'))

    def test_dashboard_does_not_run_workspace_commands(self):
        with patch.object(effort, 'snapshot', side_effect=AssertionError('No background source hashing')):
            self.assertEqual(self.request('/api/efforts')[0], 200)
            self.assertEqual(self.request(f'/api/efforts/{self.doc["id"]}/history')[0], 200)
        self.assertEqual(self.server.server_address[0], '127.0.0.1')

    def test_service_log_records_startup_failures_on_external_drive(self):
        log = self.root / 'ui/server.log'
        result = ui_server.run(self.root / 'missing-store', open_browser=False, log_file=log)
        self.assertEqual(result, 2)
        self.assertIn('effort ui:', log.read_text())
        self.assertFalse((self.root / 'missing-store').exists())


if __name__ == '__main__':
    unittest.main()
