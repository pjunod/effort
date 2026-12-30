"""Usage read from `codex app-server`: the exchange, the account, hits, failures and an idle account's freshness."""
import datetime as dt
import json
import sys
import time
from types import SimpleNamespace
from unittest.mock import patch

from test_quota import CODEX, Base
import auto_resume
import claude_usage
import codex_usage
import quota
import ui_server

SERVER = '''#!{python}
import json, sys
assert sys.argv[1:] == ['app-server']
ask = lambda: json.loads(sys.stdin.readline())
first = ask()
assert first['method'] == 'initialize' and first['params']['clientInfo']['name']
print('not json'); print(json.dumps({{'method': 'note', 'params': {{}}}})); print(json.dumps({{'id': 1, 'result': {{}}}}), flush=True)
assert ask() == {{'method': 'initialized'}}
assert ask() == {{'id': 2, 'method': 'account/rateLimits/read'}}
{reply}
'''


def result(used=61, account=CODEX[6:], **extra):
    window = {'usedPercent': used, 'windowDurationMins': 10080, 'resetsAt': int(time.time()) + 90000}
    return {'accountId': account, 'rateLimits': {'primary': window, 'secondary': None, 'planType': 'pro',
                                                 'rateLimitReachedType': None}, **extra}


class CodexUsage(Base):
    def reply(self, message):
        code = f'print({json.dumps(json.dumps(message))}, flush=True); sys.stdin.read()' if message else 'sys.exit(1)'
        return self.server(code)

    def server(self, code):
        path = self.root / 'codex'
        path.write_text(SERVER.format(python=sys.executable, reply=code))
        path.chmod(0o700)
        return patch('auto_resume.executable', return_value=str(path))

    def item(self):
        return {r['account']: quota.assess(r) for r in self.store.rows()}[CODEX]

    def test_reading_makes_an_idle_account_available_again(self):
        self.store.record(CODEX, [quota.clean_window(None, 50, int(time.time()) + 90000, 10080)], 'codex session log',
                          observed_at=time.time() - 86400)
        self.assertFalse(auto_resume.fresh(self.item(), time.time()))
        with self.reply({'id': 2, 'result': result()}):
            self.assertEqual(codex_usage.read(self.store, None), CODEX)
        item = self.item()
        self.assertTrue(auto_resume.fresh(item, time.time()))
        self.assertEqual((item['state'], [(w['name'], w['used_percent']) for w in item['windows']]), ('ok', [('7d', 61.0)]))

    def test_limit_reached_is_a_hit_and_room_clears_it(self):
        reached = result()
        reached['rateLimits']['rateLimitReachedType'] = 'rate_limit_reached'
        for blocked in (reached, result(ordinaryUsageAllowed=False)):
            with self.reply({'id': 2, 'result': blocked}):
                codex_usage.read(self.store, None)
            self.assertEqual(self.item()['state'], 'exhausted')
            with self.reply({'id': 2, 'result': result()}):
                codex_usage.read(self.store, None)
            self.assertEqual(self.item()['state'], 'ok')

    def test_an_old_log_does_not_bring_back_a_limit_a_newer_reading_cleared(self):
        old = time.time() - 7200
        log = {'primary': {'used_percent': 100, 'window_minutes': 10080, 'resets_at': int(old) + 3600},
               'rate_limit_reached_type': 'rate_limit_reached'}
        stamp = dt.datetime.fromtimestamp(old, dt.timezone.utc).isoformat()
        with patch('quota.rollout_files', return_value=[self.root]), patch('quota.rollout_limits', return_value=(log, stamp)), \
                patch('quota.rollout_meta', return_value={'creator_account_id': CODEX[6:]}):
            quota.scan_codex(self.store)
            self.assertIsNotNone(self.store.rows()[0]['hit_at'])
            with self.reply({'id': 2, 'result': result()}):
                codex_usage.read(self.store, None)
            quota.scan_codex(self.store)
        self.assertEqual((self.item()['state'], self.item()['limit_hit']), ('ok', None))

    def test_a_lasting_limit_keeps_when_it_began(self):
        with self.reply({'id': 2, 'result': result(ordinaryUsageAllowed=False)}):
            codex_usage.read(self.store, None)
            first = self.item()['limit_hit']['at']
            codex_usage.read(self.store, None)
        self.assertEqual(self.item()['limit_hit']['at'], first)

    def test_unusable_answers_store_nothing(self):
        broken = result()
        broken['rateLimits']['primary']['usedPercent'] = None
        for message in (None, {'id': 2, 'error': {'code': -32600}}, {'id': 2, 'result': {'accountId': CODEX[6:]}},
                        {'id': 2, 'result': broken},
                        {'id': 2, 'result': result(account=None)}):
            with self.subTest(message), self.reply(message), self.assertRaises(codex_usage.UsageError):
                codex_usage.read(self.store, None)
        self.assertEqual(self.store.rows(), [])

    def test_a_silent_server_is_stopped(self):
        # A child that outlives its wrapper keeps the pipe open, so the whole group has to go.
        with self.server('import subprocess; subprocess.run(["sleep", "30"])'), patch('codex_usage.TIMEOUT', 1), self.assertRaises(codex_usage.UsageError):
            codex_usage.read(self.store, None)

    def test_service_reads_only_configured_homes_and_reports_a_problem_once(self):
        server = SimpleNamespace(reader=SimpleNamespace(directory=self.store_dir),
                                 codex_usage=claude_usage.Poller(codex_usage.read_home))
        with patch('ui_server.effort.DEFAULT_STORE', self.store_dir), patch('builtins.print') as say:
            with patch('codex_usage.ask') as ask:
                ui_server.Server.codex_usage_tick(server)
                ask.assert_not_called()
            ui_server.effort.save_config(self.store_dir, codex_profiles=[str(self.root)])
            with self.reply(None):
                ui_server.Server.codex_usage_tick(server)
                ui_server.Server.codex_usage_tick(server)
            self.assertEqual(say.call_count, 1)
            with self.reply({'id': 2, 'result': result()}):
                ui_server.Server.codex_usage_tick(server)
        self.assertEqual(self.item()['source'], codex_usage.SOURCE)
        with patch('codex_usage.ask') as ask:  # Another store's dashboard, a test one for instance, never runs Codex.
            ui_server.Server.codex_usage_tick(server)
        ask.assert_not_called()
