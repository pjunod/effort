"""Usage read from Claude CLI profiles: parsing, the account it is stored under, hits, configuration and polling."""
import json
import os
import sqlite3
import subprocess
import time
from types import SimpleNamespace
from unittest.mock import patch

from test_quota import A, B, Base
import claude_usage
import effort
import quota
import ui_server

RESET = '2099-12-19T17:00:00+00:00'


def output(*limits):
    lines = [{'type': 'system', 'subtype': 'init'}, {'type': 'assistant', 'usage_report': {'rate_limits': {'limits': [
        {'kind': k, 'percent': p, 'resets_at': RESET, 'scope': s} for k, p, s in limits]}}}, {'type': 'result'}]
    return ('not json\n' + '\n'.join(json.dumps(x) for x in lines)).encode()


MODEL = {'model': {'display_name': 'Fable'}}
HEALTHY = output(('session', 30, None), ('weekly_all', 16, None), ('weekly_scoped', 93, MODEL))
FULL = output(('weekly_all', 100, None))


class Usage(Base):
    def setUp(self):
        super().setUp()
        self.profile = self.sign_in('one', A)

    def sign_in(self, name, account):
        path = self.root / name
        path.mkdir(exist_ok=True)
        (path / '.claude.json').write_text(json.dumps({'oauthAccount': {'accountUuid': account[7:]}} if account else {}))
        return str(path)

    def answer(self, stdout):
        return patch('claude_usage.subprocess.run', return_value=subprocess.CompletedProcess([], 0, stdout))

    def rows(self):
        return {r['account']: quota.assess(r) for r in self.store.rows()}

    def test_windows_resets_and_command(self):
        with self.answer(HEALTHY) as run:
            self.assertEqual(claude_usage.read(self.store, self.profile), A)
        item = self.rows()[A]
        self.assertEqual([(w['name'], w['used_percent'], w['resets_at']) for w in item['windows']],
                         [('5h', 30.0, claude_usage.epoch(RESET)), ('7d', 16.0, claude_usage.epoch(RESET))])
        self.assertEqual(item['state'], 'ok')
        self.assertEqual(run.call_args.kwargs['env']['CLAUDE_CONFIG_DIR'], self.profile)
        for flag in ('--safe-mode', '--no-session-persistence'):
            self.assertIn(flag, run.call_args.args[0])

    def test_caller_sign_in_does_not_leak_into_the_reading(self):
        with patch.dict(os.environ, {'CLAUDE_CODE_OAUTH_TOKEN': 'x', 'ANTHROPIC_API_KEY': 'x', 'CLAUDE_CODE_ACCOUNT_UUID': B[7:]}):
            with self.answer(HEALTHY) as run:
                self.assertEqual(claude_usage.read(self.store, self.profile), A)
        self.assertFalse({'CLAUDE_CODE_OAUTH_TOKEN', 'ANTHROPIC_API_KEY', 'CLAUDE_CODE_ACCOUNT_UUID'} & set(run.call_args.kwargs['env']))

    def test_full_week_lasts_until_its_reset_not_five_hours(self):
        self.store.record_hit(A, 'weekly limit')
        with self.answer(FULL):
            claude_usage.read(self.store, self.profile)
        item = self.rows()[A]
        self.assertEqual((item['state'], item['available_at']), ('exhausted', claude_usage.epoch(RESET)))

    def test_hit_clears_only_when_nothing_is_full(self):
        self.store.record_hit(A, 'model limit')
        with self.answer(output(('session', 3, None), ('weekly_all', 16, None), ('weekly_scoped', 100, MODEL))):
            claude_usage.read(self.store, self.profile)
        self.assertEqual(self.rows()[A]['state'], 'exhausted')
        with self.answer(HEALTHY):
            claude_usage.read(self.store, self.profile)
        self.assertEqual(self.rows()[A]['state'], 'ok')

    def test_incomplete_reading_never_hides_a_full_week(self):
        with self.answer(FULL):
            claude_usage.read(self.store, self.profile)
        self.store.record_hit(A, 'weekly limit')
        for stdout in (output(('session', 3, None), ('weekly_all', None, None)), output(('session', 3, None)),
                       output(('session', None, None), ('weekly_all', 3, None))):
            with self.subTest(stdout), self.answer(stdout), self.assertRaises(claude_usage.UsageError):
                claude_usage.read(self.store, self.profile)
            self.assertEqual(self.rows()[A]['state'], 'exhausted')

    def test_hit_stays_while_any_limit_is_full_or_unknown(self):
        self.store.record_hit(A, 'limit')
        for extra in (('monthly_all', 100, None), ('monthly_all', None, None), None):
            rows = [('weekly_all', 16, None)] + ([('session', 3, None), extra] if extra else [])
            with self.subTest(extra), self.answer(output(*rows)):
                claude_usage.read(self.store, self.profile)
            self.assertIsNotNone(self.rows()[A]['limit_hit'])

    def test_old_hit_clears_without_an_open_five_hour_window(self):
        week = output(('weekly_all', 20, None))
        for age, kept in ((60, True), (5 * 3600 + 60, False)):
            self.store.record(A, [quota.clean_window('7d', 97, time.time() + 86400, 10080)], 'test', observed_at=1)
            self.store.record_hit(A, '5-hour limit', at=time.time() - age)
            with self.subTest(age), self.answer(week):
                claude_usage.read(self.store, self.profile)
            self.assertEqual(self.rows()[A]['limit_hit'] is not None, kept)

    def test_hit_during_a_reading_is_kept(self):
        def hit(*args, **kwargs):
            self.assertEqual((kwargs['timeout'], kwargs['stdin']), (claude_usage.TIMEOUT, subprocess.DEVNULL))
            self.store.record_hit(A, 'just now')
            self.store.record(A, [quota.clean_window('5h', 100, None, 300)], 'claude status line')
            return subprocess.CompletedProcess([], 0, HEALTHY)
        with patch('claude_usage.subprocess.run', side_effect=hit):
            claude_usage.read(self.store, self.profile)
        item = self.rows()[A]
        self.assertEqual((item['limit_hit']['detail'], item['peak_percent']), ('just now', 100.0))

    def test_store_trouble_is_reported_not_raised(self):
        with self.answer(HEALTHY), patch('claude_usage.quota.Store.record', side_effect=sqlite3.OperationalError('database is locked')):
            self.assertEqual(claude_usage.Poller().tick(self.store_dir, [self.profile]), ['one: database is locked'])

    def test_desktop_sample_yields_to_a_recent_reading(self):
        home = self.root / 'desktop'
        (home / 'claude-code-sessions' / A[7:] / 'org').mkdir(parents=True)
        (home / 'claude-code-sessions' / A[7:] / 'org' / 'local_session.json').touch()
        with self.answer(HEALTHY):
            claude_usage.read(self.store, self.profile)
        for later, source in ((60, claude_usage.SOURCE), (quota.DESKTOP_YIELD_SECONDS + 60, 'Claude Desktop')):
            now = time.time() + later
            (home / 'plan-usage-history.json').write_text(json.dumps({'version': 2, 'samples': [
                {'t': int(now * 1000), 'org': 'org', 'u': {'fh': 50, 'sd': 20}}]}))
            quota.scan_desktop(self.store, home, now + 1)
            self.assertEqual(self.store.rows()[0]['source'], source)

    def test_dashboard_reads_the_configured_profiles(self):
        effort.save_config(self.store_dir, claude_profiles=[self.profile])
        server = SimpleNamespace(reader=SimpleNamespace(directory=self.store_dir), claude_usage=claude_usage.Poller())
        with self.answer(HEALTHY):
            ui_server.Server.claude_usage_tick(server)
        self.assertEqual(self.rows()[A]['peak_percent'], 30)

    def test_unusable_readings_store_nothing(self):
        bad = [b'', b'{"usage_report": []}', output(), output(('weekly_scoped', 10, MODEL)), output(('session', 'x', None)),
               json.dumps({'usage_report': {'rate_limits': {'limits': [None, {'kind': []}]}}}).encode()]
        for stdout in bad:
            with self.subTest(stdout), self.answer(stdout), self.assertRaises(claude_usage.UsageError):
                claude_usage.read(self.store, self.profile)
        for error in (OSError('gone'), subprocess.TimeoutExpired('claude', 1)):
            with patch('claude_usage.subprocess.run', side_effect=error), self.assertRaises(claude_usage.UsageError):
                claude_usage.read(self.store, self.profile)
        self.assertEqual(self.store.rows(), [])

    def test_account_switched_mid_reading_is_dropped(self):
        def switch(*args, **kwargs):
            self.sign_in('one', B)
            return subprocess.CompletedProcess([], 0, HEALTHY)
        with patch('claude_usage.subprocess.run', side_effect=switch), self.assertRaises(claude_usage.UsageError):
            claude_usage.read(self.store, self.profile)
        self.assertEqual(self.store.rows(), [])

    def test_one_failure_does_not_stop_the_others_and_is_reported_once(self):
        out = self.sign_in('two', None)
        poller = claude_usage.Poller()
        with self.answer(HEALTHY) as run:
            self.assertEqual(poller.tick(self.store_dir, [out, self.profile]), ['two: not signed in'])
            self.assertEqual(poller.tick(self.store_dir, [out, self.profile]), [])
            self.assertEqual(run.call_count, 2)
        self.assertIn(A, self.rows())

    def test_profile_names_the_session_account(self):
        env = {'CLAUDE_CONFIG_DIR': self.profile}
        self.assertEqual(quota.claude_environment_account(env), A)
        self.assertEqual(quota.claude_environment_account({**env, 'CLAUDE_CODE_ACCOUNT_UUID': B[7:]}), B)
        self.assertIsNone(quota.claude_environment_account({**env, 'ANTHROPIC_API_KEY': 'x'}))
        self.assertIsNone(quota.claude_environment_account({}))
        self.assertIsNone(quota.claude_environment_account({'CLAUDE_CONFIG_DIR': self.sign_in('two', None)}))
        self.assertEqual(quota.claude_hook(self.store, {'session_id': 'session-0001', 'hook_event_name': 'StopFailure',
                                                        'error': 'rate_limit'}, env), 'hit')
        self.assertEqual(self.store.session_account('claude:session-0001'), A)

    def test_configuration(self):
        self.assertEqual(self.cli('quota', 'read')[0], 2)
        self.assertEqual(self.cli('config', '--claude-profile', 'relative')[0], 2)
        self.assertEqual(self.cli('config', '--claude-profile', self.profile)[0], 0)
        self.assertEqual(self.cli('config', '--stale-hours', '5')[0], 0)
        self.assertEqual(effort.load_config(self.store_dir)['claude_profiles'], [self.profile])
        with self.answer(HEALTHY):
            code, out, _ = self.cli('quota', 'read')
        self.assertEqual((code, 'read for claude' in out), (0, True))
        self.assertEqual(self.cli('config', '--clear-claude-profile', '/nowhere')[0], 2)
        self.assertEqual(self.cli('config', '--clear-claude-profile', self.profile)[0], 0)
        self.assertEqual(effort.load_config(self.store_dir)['claude_profiles'], [])
