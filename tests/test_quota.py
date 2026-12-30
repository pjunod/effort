"""Per-account quota: the store, Claude status line and hooks, Codex session logs, and the CLI."""
import contextlib
import io
import datetime as dt
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import time
import unittest
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import effort
import install
import quota

SCRATCH = effort.ROOT / 'claude/effort-registry-quota-tests'
A = 'claude:aaaaaaaa-1111-2222-3333-444444444444'
B = 'claude:bbbbbbbb-1111-2222-3333-444444444444'
CODEX = 'codex:cccccccc-1111-2222-3333-444444444444'
NOW = 1_800_000_000.0


def window(name, used, resets_in, minutes=300):
    return quota.clean_window(name, used, NOW + resets_in if resets_in is not None else None, minutes)


class Base(unittest.TestCase):
    def setUp(self):
        SCRATCH.mkdir(parents=True, exist_ok=True)
        self.temp = tempfile.TemporaryDirectory(dir=SCRATCH)
        self.root = Path(self.temp.name)
        self.store_dir = self.root / 'store'
        self.store_dir.mkdir()
        self.codex = self.root / 'codex'
        env = patch.dict(os.environ, {'CODEX_HOME': str(self.codex), 'CODEX_THREAD_ID': '', 'CLAUDE_SESSION_ID': '',
                                      'CLAUDE_CODE_SESSION_ID': '', 'CLAUDE_CODE_ACCOUNT_UUID': '', 'CLAUDE_CONFIG_DIR': ''})
        env.start()
        self.addCleanup(env.stop)
        self.store = quota.Store(self.store_dir)

    def tearDown(self):
        self.store.close()
        self.temp.cleanup()

    def assessment(self, account, now=NOW):
        row = next(r for r in self.store.rows() if r['account'] == account)
        return quota.assess(row, now)

    def rollout(self, thread, account, lines, day='2026/12/13', mtime=None):
        folder = self.codex / 'sessions' / day
        folder.mkdir(parents=True, exist_ok=True)
        path = folder / f'rollout-2026-12-13T10-00-00-{thread}.jsonl'
        meta = {'type': 'session_meta', 'payload': {'id': thread, 'creator_account_id': account}}
        path.write_text('\n'.join(json.dumps(x) for x in [meta] + lines) + '\n')
        if mtime:
            os.utime(path, (mtime, mtime))
        return path

    @staticmethod
    def token_count(used, resets_at, stamp='2026-12-13T10:05:00Z', reached=None, minutes=10080):
        return {'timestamp': stamp, 'type': 'event_msg', 'payload': {'type': 'token_count', 'rate_limits': {
            'limit_id': 'codex', 'primary': {'used_percent': used, 'window_minutes': minutes, 'resets_at': resets_at},
            'secondary': None, 'plan_type': 'pro', 'rate_limit_reached_type': reached}}}

    def cli(self, *args, stdin=''):
        out, err = io.StringIO(), io.StringIO()
        with patch('sys.stdin', io.StringIO(stdin)), contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            code = effort.main(['--store', str(self.store_dir), *args])
        return code, out.getvalue(), err.getvalue()


class Assessment(Base):
    def test_states_follow_the_fullest_window(self):
        self.store.record(A, [window('5h', 40, 3600), window('7d', 20, 86400, 10080)], 'test', observed_at=NOW)
        self.assertEqual(self.assessment(A)['state'], 'ok')
        self.store.record(A, [window('5h', 97.9, 3600)], 'test', observed_at=NOW + 1)
        self.assertEqual(self.assessment(A)['state'], 'ok')
        self.store.record(A, [window('5h', 98, 3600)], 'test', observed_at=NOW + 1)
        self.assertEqual(self.assessment(A)['state'], 'low')
        self.store.record(A, [window('5h', 100, 3600), window('7d', 100, 86400, 10080)], 'test', observed_at=NOW + 2)
        a = self.assessment(A)
        self.assertEqual(a['state'], 'exhausted')
        self.assertEqual(a['available_at'], NOW + 86400)  # Both full windows must reset.

    def test_an_older_observation_never_replaces_a_newer_one(self):
        self.store.record(A, [window('5h', 50, 3600)], 'test', observed_at=NOW)
        self.store.record(A, [window('5h', 10, 3600)], 'test', observed_at=NOW - 60)
        self.assertEqual(self.assessment(A)['peak_percent'], 50)

    def test_a_window_past_its_reset_counts_as_cleared(self):
        self.store.record(A, [window('5h', 100, -10)], 'test', observed_at=NOW - 7200)
        a = self.assessment(A)
        self.assertEqual(a['state'], 'ok')
        self.assertTrue(a['windows'][0]['cleared'])
        self.assertEqual(a['windows'][0]['used_percent'], 0)

    def test_a_limit_hit_lasts_until_the_fullest_window_resets(self):
        self.store.record(A, [window('5h', 97, 1800), window('7d', 60, 86400, 10080)], 'test', observed_at=NOW)
        self.store.record_hit(A, '429 Too Many Requests', at=NOW + 5)
        a = self.assessment(A)
        self.assertEqual(a['state'], 'exhausted')
        self.assertEqual(a['available_at'], NOW + 1800)
        self.assertEqual(a['limit_hit']['detail'], '429 Too Many Requests')
        self.assertEqual(quota.assess(self.store.rows()[0], NOW + 1801)['state'], 'ok')

    def test_a_limit_hit_without_windows_lasts_one_session_window(self):
        self.store.record_hit(B, None, at=NOW)
        a = self.assessment(B)
        self.assertEqual((a['state'], a['available_at']), ('exhausted', NOW + quota.UNKNOWN_HIT_SECONDS))
        self.store.clear_hit(B)
        self.assertEqual(self.assessment(B)['state'], 'unknown')

    def test_invalid_numbers_and_keys_are_refused_or_dropped(self):
        self.assertIsNone(quota.clean_window('5h', 'lots', NOW, 300))
        self.assertEqual(quota.clean_window('5h', 140, 'soon', 300), {'name': '5h', 'used_percent': 100.0, 'resets_at': None, 'window_minutes': 300})
        with self.assertRaises(quota.QuotaError):
            self.store.record('gemini:aaaaaaaa1111', [], 'test')

    def test_suggest_prefers_headroom_and_skips_no_better_accounts(self):
        self.store.record(A, [window('5h', 96, 3600)], 'test', observed_at=NOW)
        self.store.record(B, [window('5h', 20, 3600)], 'test', observed_at=NOW)
        self.store.record(CODEX, [window('7d', 100, 9000, 10080)], 'test', observed_at=NOW)
        items = [quota.assess(r, NOW) for r in self.store.rows()]
        mine = next(a for a in items if a['account'] == A)
        self.assertEqual(quota.suggest(items, exclude=A, better_than=mine), B)
        b = next(a for a in items if a['account'] == B)
        self.assertIsNone(quota.suggest(items, exclude=B, better_than=b))  # A at 96% is no better than 20%.
        self.assertIsNone(quota.suggest(items, exclude=B, provider='codex'))  # Exhausted accounts never.


class ClaudeReporters(Base):
    def payload(self, five=None, seven=None, session='claude-session-0001'):
        limits = {}
        if five is not None:
            limits['five_hour'] = {'used_percentage': five, 'resets_at': int(NOW + 3600)}
        if seven is not None:
            limits['seven_day'] = {'used_percentage': seven, 'resets_at': int(NOW + 86400)}
        return {'session_id': session, 'model': {'display_name': 'Opus'}, **({'rate_limits': limits} if limits else {})}

    def test_the_status_line_records_under_the_harness_account(self):
        env = {'CLAUDE_CODE_ACCOUNT_UUID': A.split(':')[1]}
        account, windows = quota.claude_status(self.store, self.payload(23.5, 41), env, NOW)
        self.assertEqual(account, A)
        self.assertEqual([(w['name'], w['used_percent']) for w in windows], [('5h', 23.5), ('7d', 41)])
        self.assertEqual(self.assessment(A)['source'], 'claude status line')

    def test_without_the_variable_the_sessions_last_account_is_used(self):
        quota.claude_status(self.store, self.payload(10), {'CLAUDE_CODE_ACCOUNT_UUID': A.split(':')[1]}, NOW)
        account, _ = quota.claude_status(self.store, self.payload(30), {}, NOW + 5)
        self.assertEqual(account, A)
        self.assertEqual(self.assessment(A)['peak_percent'], 30)
        account, _ = quota.claude_status(self.store, self.payload(30, session='claude-session-9999'), {}, NOW + 6)
        self.assertIsNone(account)  # An unknown session records nothing.

    def test_payloads_without_limits_or_of_the_wrong_shape_record_nothing(self):
        env = {'CLAUDE_CODE_ACCOUNT_UUID': A.split(':')[1]}
        self.assertEqual(quota.claude_status(self.store, self.payload(), env, NOW), (A, []))
        self.assertEqual(quota.claude_status(self.store, ['x'], env, NOW), (None, []))
        self.assertEqual(quota.claude_status(self.store, {'session_id': 'claude-session-0001', 'rate_limits': {'five_hour': 'x'}}, env, NOW), (A, []))
        self.assertEqual(self.store.rows(), [])

    def test_stop_failure_rate_limit_is_a_hit_and_auto_resume_clears_it(self):
        env = {'CLAUDE_CODE_ACCOUNT_UUID': B.split(':')[1]}
        base = {'session_id': 'claude-session-0002'}
        self.assertIsNone(quota.claude_hook(self.store, {**base, 'hook_event_name': 'StopFailure', 'error': 'server_error'}, env, NOW))
        self.assertEqual(quota.claude_hook(self.store, {**base, 'hook_event_name': 'StopFailure', 'error': 'rate_limit',
                                                         'error_details': '429 Too Many Requests'}, env, NOW), 'hit')
        self.assertEqual(self.assessment(B)['state'], 'exhausted')
        self.assertEqual(quota.claude_hook(self.store, {**base, 'hook_event_name': 'Notification',
                                                         'notification_type': 'quota_auto_resume_fired'}, env, NOW), 'cleared')
        self.assertEqual(self.assessment(B)['state'], 'unknown')


class ReviewFixes(Base):
    def test_a_throttling_hit_clears_when_the_account_completes_a_turn(self):
        env = {'CLAUDE_CODE_ACCOUNT_UUID': A.split(':')[1]}
        base = {'session_id': 'claude-session-0007'}
        quota.claude_status(self.store, {**base, 'rate_limits': {'five_hour': {'used_percentage': 30, 'resets_at': int(NOW + 9000)}}}, env, NOW)
        quota.claude_hook(self.store, {**base, 'hook_event_name': 'StopFailure', 'error': 'rate_limit'}, env, NOW + 10)
        self.assertEqual(self.assessment(A, NOW + 20)['state'], 'exhausted')
        self.assertEqual(quota.claude_hook(self.store, {**base, 'hook_event_name': 'Stop'}, env, NOW + 60), 'cleared')
        self.assertEqual(self.assessment(A, NOW + 61)['state'], 'ok')
        # A hit recorded after the Stop is not erased by it.
        quota.claude_hook(self.store, {**base, 'hook_event_name': 'StopFailure', 'error': 'rate_limit'}, env, NOW + 120)
        self.store.clear_hit(A, before=NOW + 100)
        self.assertEqual(self.assessment(A, NOW + 121)['state'], 'exhausted')

    def test_hostile_numbers_never_raise(self):
        for used in (float('nan'), float('inf'), 1e400, '1e400'):
            self.assertIsNone(quota.clean_window('5h', used, NOW, 300))
        w = quota.clean_window(None, 50, 1e400, 300.0)
        self.assertEqual((w['resets_at'], w['window_minutes'], w['name']), (None, 300, '5h'))
        self.assertIsNone(quota.clean_window(None, 50, 10 ** 30, True)['window_minutes'])
        self.store.record(A, [w], 'test', plan={'x': 1})
        self.assertIsNone(self.store.rows()[0]['plan'])

    def test_malformed_codex_logs_are_skipped_not_fatal(self):
        bad = self.token_count(50, 0)
        bad['payload']['rate_limits']['primary']['resets_at'] = 'later'
        bad['payload']['rate_limits']['plan_type'] = {'x': 1}
        self.rollout('01a2711a-0000-7ca0-aec3-00000000000a', CODEX.split(':')[1], [bad])
        folder = self.codex / 'sessions/2026/12/14'
        folder.mkdir(parents=True)
        (folder / 'rollout-x-01a2711a-0000-7ca0-aec3-00000000000b.jsonl').write_text(
            json.dumps({'type': 'session_meta', 'payload': {'id': 'x', 'creator_account_id': 'dddddddd-1111'}}) + '\n'
            + '{"payload": {"rate_limits": {"primary": {"used_percent": 1e400, "resets_at": 1e400}}}}\n')
        seen = quota.scan_codex(self.store)
        self.assertIn(CODEX, seen)
        self.assertEqual(self.assessment(CODEX)['windows'][0]['resets_at'], None)
        self.assertEqual(self.assessment('codex:dddddddd-1111')['state'], 'unknown')

    def test_a_broken_quota_store_never_stops_resume_or_quota(self):
        reg = effort.Registry(self.store_dir)
        data = {'title': 't', 'request': 'r', 'outcome': 'o', 'criteria': ['c'], 'next': 'n'}
        result, _ = reg.mutate(None, 'create', data, None, 'op-create', 'human', 'h', lambda _: effort.create_document(data, self.root))
        reg.db.close()
        with patch('quota.overview', side_effect=effort.sqlite3.OperationalError('database is locked')):
            code, out, _ = self.cli('resume', result['effort']['id'])
            self.assertEqual(code, 0)
            self.assertIn('\nQuota:\nquota unavailable (database is locked)', out)
            code, _, err = self.cli('quota')
            self.assertEqual((code, err.strip()), (1, 'quota unavailable (database is locked)'))

    def test_writes_and_resume_remember_the_sessions_account_for_the_status_line(self):
        reg = effort.Registry(self.store_dir)
        data = {'title': 't', 'request': 'r', 'outcome': 'o', 'criteria': ['c'], 'next': 'n'}
        with patch.dict(os.environ, {'CLAUDE_CODE_SESSION_ID': 'claude-session-0008', 'CLAUDE_CODE_ACCOUNT_UUID': B.split(':')[1]}):
            reg.mutate(None, 'create', data, None, 'op-create', 'claude', 'c', lambda _: effort.create_document(data, self.root))
        with patch.dict(os.environ, {'CLAUDE_CODE_SESSION_ID': 'claude-session-0009', 'CLAUDE_CODE_ACCOUNT_UUID': B.split(':')[1]}):
            reg.mutate(None, 'create', data, None, 'op-create-human', 'human', 'h', lambda _: effort.create_document(data, self.root))
        reg.db.close()
        self.assertEqual(self.store.session_account('claude:claude-session-0008'), B)
        self.assertIsNone(self.store.session_account('claude:claude-session-0009'))  # A person's write is no session.
        account, _ = quota.claude_status(self.store, {'session_id': 'claude-session-0008'}, {}, NOW)
        self.assertEqual(account, B)

    def test_on_the_best_account_the_report_says_so(self):
        self.store.record(A, [quota.clean_window('5h', 31, time.time() + 3600, 300)], 'test')
        self.store.record(B, [quota.clean_window('5h', 50, time.time() + 3600, 300)], 'test')
        with patch.dict(os.environ, {'CLAUDE_CODE_SESSION_ID': 'claude-session-0010', 'CLAUDE_CODE_ACCOUNT_UUID': A.split(':')[1]}):
            _, out, _ = self.cli('quota', '--no-scan')
        self.assertIn('This account has the most headroom', out)
        self.assertNotIn('No other account', out)
        self.store.record(B, [quota.clean_window('5h', 100, time.time() + 3600, 300)], 'test')
        with patch.dict(os.environ, {'CLAUDE_CODE_SESSION_ID': 'claude-session-0010', 'CLAUDE_CODE_ACCOUNT_UUID': A.split(':')[1]}):
            _, out, _ = self.cli('quota', '--no-scan')
        self.assertIn('No other account has quota left; soonest: claude (account bbbbbbbb)', out)

    def test_without_a_recent_reading_the_report_does_not_claim_the_most_headroom(self):
        old = time.time() - 2 * 3600  # Polled readings older than an hour are unknown.
        self.store.record(A, [quota.clean_window('7d', 100, None, 10080)], 'Claude Desktop', observed_at=old)
        self.store.record(B, [quota.clean_window('7d', 100, None, 10080)], 'Claude Desktop', observed_at=old)
        with patch.dict(os.environ, {'CLAUDE_CODE_SESSION_ID': 'claude-session-0012', 'CLAUDE_CODE_ACCOUNT_UUID': A.split(':')[1]}):
            _, out, _ = self.cli('quota', '--no-scan')
        self.assertIn('No recent usage reading for this account', out)
        self.assertNotIn('This account has the most headroom', out)
        self.store.record(B, [quota.clean_window('5h', 20, time.time() + 3600, 300)], 'test')  # A fresh, better account.
        with patch.dict(os.environ, {'CLAUDE_CODE_SESSION_ID': 'claude-session-0012', 'CLAUDE_CODE_ACCOUNT_UUID': A.split(':')[1]}):
            _, out, _ = self.cli('quota', '--no-scan')
        self.assertIn('Suggested handoff target: claude (account bbbbbbbb)', out)
        self.assertNotIn('No recent usage reading', out)

    def test_statusline_for_an_account_with_only_a_hit(self):
        self.store.record_hit(A, None)
        self.store.record(B, [quota.clean_window('5h', 5, time.time() + 3600, 300)], 'test')
        with patch.dict(os.environ, {'CLAUDE_CODE_ACCOUNT_UUID': A.split(':')[1]}):
            _, out, _ = self.cli('quota', 'statusline', stdin='{"session_id": "claude-session-0011"}')
        self.assertEqual(out.strip(), 'claude (account aaaaaaaa) · exhausted → hand off to claude (account bbbbbbbb)')


class CodexHandoffs(Base):
    """With its log found, a Codex session is known by account, like a Claude one."""
    THREAD_A = '01a2711a-0000-7ca0-aec3-0000000000a1'
    THREAD_B = '01a2711a-0000-7ca0-aec3-0000000000b1'

    def setUp(self):
        super().setUp()
        for thread in (self.THREAD_A, self.THREAD_B):
            self.rollout(thread, CODEX.split(':')[1], [])
        self.reg = effort.Registry(self.store_dir)
        data = {'title': 't', 'request': 'r', 'outcome': 'o', 'criteria': ['c'], 'next': 'n'}
        with patch.dict(os.environ, {'CODEX_THREAD_ID': self.THREAD_A}):
            result, _ = self.reg.mutate(None, 'create', data, None, 'op-create', 'codex', 'a', lambda _: effort.create_document(data, self.root))
        self.id = result['effort']['id']
        self.ops = 0
        self.addCleanup(self.reg.db.close)

    def write(self, kind, thread, change=lambda d: d):
        self.ops += 1
        doc = self.reg.get(self.id)
        with patch.dict(os.environ, {'CODEX_THREAD_ID': thread}):
            result, _ = self.reg.mutate(self.id, kind, {'n': self.ops}, doc['revision'], f'op-{self.ops}', 'codex', thread[-2:], change)
        return result['effort']

    @staticmethod
    def handoff(d):
        d['status'] = 'handoff'
        d['checkpoint'] = {'at': effort.now(), 'summary': 's', 'snapshot': {}, 'kind': 'handoff', 'to': 'Codex'}
        return d

    def test_a_handoff_to_codex_waits_for_another_codex_session(self):
        doc = self.write('handoff', self.THREAD_A, self.handoff)
        self.assertEqual(doc['status'], 'handoff')
        self.assertEqual(doc['checkpoint']['from']['account'], CODEX)
        doc = self.write('handoff', self.THREAD_B, self.handoff)  # Naming Codex again hands on; it does not accept.
        self.assertEqual(doc['status'], 'handoff')
        doc = self.write('bind', self.THREAD_B)  # Any other first write accepts.
        self.assertEqual(doc['status'], 'active')
        self.assertEqual(doc['handoff_accepted']['account'], CODEX)

    def test_without_its_log_a_codex_session_falls_back_to_the_provider_name(self):
        self.write('handoff', self.THREAD_A, self.handoff)
        doc = self.write('handoff', '01a2711a-0000-7ca0-aec3-0000000000c1', self.handoff)
        self.assertEqual(doc['status'], 'active')  # Legacy: naming your own provider accepts.


class Owned(Base):
    OWNER = 'claude-session-00w1'

    def setUp(self):
        super().setUp()
        self.reg = effort.Registry(self.store_dir)
        self.addCleanup(self.reg.db.close)
        self.ids = [self.create(f'op-{i}') for i in range(2)]
        import sessions
        with sessions.open_store(self.store_dir) as mail:
            mail.touch('claude', self.OWNER, verified=True)

    def create(self, op):
        data = {'title': 't', 'request': 'r', 'outcome': 'o', 'criteria': ['c'], 'next': 'n'}
        with patch.dict(os.environ, {'CLAUDE_CODE_SESSION_ID': self.OWNER, 'CLAUDE_CODE_ACCOUNT_UUID': A.split(':')[1]}):
            result, _ = self.reg.mutate(None, 'create', data, None, op, 'claude', 'w', lambda _: effort.create_document(data, self.root))
        return result['effort']['id']

    def usage(self, account, used, resets_in):
        self.store.record(account, [quota.clean_window('5h', used, time.time() + resets_in, 300)], 'test')

    def watch(self):
        return effort.quota_watch(self.store_dir, self.reg.list())

    def messages(self):
        import sessions
        with sessions.open_store(self.store_dir) as mail:
            return [dict(r) for r in mail.db.execute('SELECT * FROM messages ORDER BY id')]



class Watcher(Owned):
    def test_a_live_owner_on_a_low_account_is_told_once_to_hand_off(self):
        self.usage(A, 98, 7200)
        self.usage(B, 10, 7200)
        result = self.watch()
        self.assertEqual(result['sent'], [{'to': f'claude:{self.OWNER}', 'efforts': sorted(self.ids), 'advice': 'handoff'}])
        message = self.messages()[0]
        self.assertEqual((message['sender'], message['to_value'], message['verified']), ('quota-watcher', f'claude:{self.OWNER}', 0))
        self.assertIn('hand off to claude (account bbbbbbbb)', message['body'])
        self.assertIn(effort.AUTHORITY, message['body'])
        self.assertIn(self.ids[0], message['body'])
        self.assertEqual(self.watch()['sent'], [])  # Once per account state and window.
        self.usage(A, 100, 7200)
        self.store.record(B, [quota.clean_window('5h', 10, time.time() + 7200, 300)], 'test')
        self.assertEqual(self.watch()['sent'][0]['to'], 'user')  # Exhausted is news; the owner cannot act, so the user hears.
        self.assertIn('--synthesize', self.messages()[-1]['body'])

    def test_a_changed_threshold_warns_again_in_the_same_window(self):
        self.usage(A, 98, 7200)
        self.usage(B, 10, 7200)
        with patch.object(quota, 'LOW_PERCENT', 90):
            self.assertEqual(len(self.watch()['sent']), 1)
            self.assertEqual(self.watch()['sent'], [])
        self.assertEqual(self.watch()['sent'][0]['advice'], 'handoff')
        self.assertEqual(self.watch()['sent'], [])

    def test_a_window_resetting_soon_means_pause(self):
        self.usage(A, 98, 600)
        self.usage(B, 10, 7200)
        self.assertEqual(self.watch()['sent'][0]['advice'], 'pause')
        self.assertIn('pause until then', self.messages()[0]['body'])

    def test_no_better_account_tells_the_user_not_the_session(self):
        self.usage(A, 98, 7200)
        self.usage(B, 99, 7200)
        sent = self.watch()['sent']
        self.assertEqual(sent, [{'to': 'user', 'efforts': sorted(self.ids), 'state': 'low'}])
        self.assertIn('no other account has more headroom', self.messages()[0]['body'])

    def test_abandoned_owners_and_closed_efforts_get_nothing(self):
        import sessions
        self.usage(A, 98, 7200)
        self.usage(B, 10, 7200)
        # Every sign of the owner (mailbox, status line, its writes to the efforts) is over seven days old.
        later = time.time() + effort.ABANDONED_SECONDS + 3600
        self.assertEqual(effort.quota_watch(self.store_dir, self.reg.list(), now=later)['sent'], [])
        with sessions.open_store(self.store_dir) as mail:
            mail.touch('claude', self.OWNER, verified=True)
        for i in self.ids:
            doc = self.reg.get(i)
            self.reg.mutate(i, 'finish', {}, doc['revision'], f'close-{i}', 'human', 'h',
                            lambda d: {**d, 'status': 'complete'})
        self.assertEqual(self.watch()['sent'], [])

    def test_the_suggested_to_names_exactly_the_target_account(self):
        self.usage(A, 98, 7200)
        self.usage(B, 10, 7200)
        self.watch()
        body = self.messages()[0]['body']
        to = body.split('"to": "')[1].split('"')[0]
        self.assertEqual(effort.resolve_target(to, {}), {'to_provider': 'claude', 'to_account': B})
        effort.save_config(self.store_dir, account_labels={B: 'personal'})
        self.assertEqual(effort.handoff_to(B, effort.load_config(self.store_dir)['account_labels']), 'personal')
        self.assertEqual(effort.resolve_target('personal', {B: 'personal'})['to_account'], B)

    def test_a_failed_send_is_retried_and_does_not_stop_others(self):
        import sessions
        other = 'claude-session-00w9'
        data = {'title': 't', 'request': 'r', 'outcome': 'o', 'criteria': ['c'], 'next': 'n'}
        with patch.dict(os.environ, {'CLAUDE_CODE_SESSION_ID': other, 'CLAUDE_CODE_ACCOUNT_UUID': B.split(':')[1]}):
            self.reg.mutate(None, 'create', data, None, 'op-other', 'claude', 'w2', lambda _: effort.create_document(data, self.root))
        with sessions.open_store(self.store_dir) as mail:
            mail.touch('claude', other, verified=True)
        self.usage(A, 98, 7200)
        self.usage(B, 99, 7200)
        self.store.record(CODEX, [quota.clean_window('7d', 5, time.time() + 90000, 10080)], 'test')
        real = sessions.Store.send

        def flaky(store, sender, kind, verified, to_kind, to, *rest, **kw):
            if to == f'claude:{self.OWNER}':
                raise effort.sqlite3.OperationalError('database is locked')
            return real(store, sender, kind, verified, to_kind, to, *rest, **kw)
        with patch.object(sessions.Store, 'send', flaky):
            result = self.watch()
        self.assertEqual([s['to'] for s in result['sent']], [f'claude:{other}'])  # The other owner still heard.
        self.assertIn('database is locked', result['error'])
        self.assertEqual([s['to'] for s in self.watch()['sent']], [f'claude:{self.OWNER}'])  # Retried next run.
        code, out, err = self.cli('quota', 'watch')
        self.assertEqual((code, out.strip()), (0, 'Nothing sent.'))

    def test_a_failure_to_forget_is_reported_not_raised(self):
        import sessions
        self.usage(A, 98, 7200)
        self.usage(B, 10, 7200)
        with patch.object(sessions.Store, 'send', side_effect=effort.sqlite3.OperationalError('locked')), \
                patch.object(quota.Store, 'forget_notice', side_effect=effort.sqlite3.OperationalError('also locked')):
            result = self.watch()
        self.assertIn('will not be retried', result['error'])

    def test_an_owner_known_only_from_the_effort_is_still_reported(self):
        import sessions
        with sessions.open_store(self.store_dir) as mail:
            mail.db.execute('DELETE FROM sessions')
        self.store.db.execute('DELETE FROM session_accounts')
        self.usage(A, 98, 7200)
        self.usage(B, 10, 7200)
        self.assertEqual(self.watch()['sent'][0]['to'], 'user')
        body = self.messages()[0]['body']
        self.assertIn(f'(owner claude:{self.OWNER}, not reachable by mailbox)', body)
        self.assertIn('--synthesize', body)
        self.assertNotIn(effort.AUTHORITY, body)

    def test_an_owner_outside_the_mailbox_is_reported_to_the_user(self):
        import sessions
        with sessions.open_store(self.store_dir) as mail:
            mail.db.execute('DELETE FROM sessions')
        self.usage(A, 98, 7200)
        self.usage(B, 10, 7200)
        self.assertEqual(self.watch()['sent'][0]['to'], 'user')
        self.assertIn(f'"to": "{B}"', self.messages()[0]['body'])
        # A new effort for the same owner and window is no reason to tell the user again.
        self.ids.append(self.create('op-new'))
        with sessions.open_store(self.store_dir) as mail:
            mail.db.execute('DELETE FROM sessions')  # Still outside the mailbox (the write registered it).
        self.assertEqual(self.watch()['sent'], [])

    def test_the_hook_speaks_of_running_out_when_exhausted(self):
        self.usage(A, 100, 7200)
        self.usage(B, 10, 7200)
        with patch.dict(os.environ, {'CLAUDE_CODE_ACCOUNT_UUID': A.split(':')[1]}):
            _, out, _ = self.cli('quota', 'hook', stdin=json.dumps({'session_id': 'claude-session-00w3', 'hook_event_name': 'PostToolUse'}))
        text = json.loads(out)['hookSpecificOutput']['additionalContext']
        self.assertIn('has run out of quota (available again', text)
        self.assertIn('Now, checkpoint', text)
        self.assertNotIn('Before it runs out', text)

    def test_the_hook_exits_zero_even_without_a_usable_store(self):
        out, err = io.StringIO(), io.StringIO()
        with patch('sys.stdin', io.StringIO('{}')), contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            code = effort.main(['--store', '/Users/nobody/elsewhere', 'quota', 'hook'])
        self.assertEqual((code, out.getvalue()), (0, ''))

    def test_a_fresh_limit_hit_waits_before_anyone_is_told(self):
        self.usage(B, 10, 7200)
        self.store.record_hit(A, '429')
        self.assertEqual(self.watch()['sent'], [])
        self.store.record_hit(A, '429', at=time.time() - quota.HIT_SETTLE_SECONDS - 1)
        self.assertEqual(self.watch()['sent'][0]['state'], 'exhausted')

    def test_the_hook_warns_a_running_session_once(self):
        self.usage(A, 98, 7200)
        self.usage(B, 10, 7200)
        payload = {'session_id': 'claude-session-00w2', 'hook_event_name': 'PostToolUse'}
        with patch.dict(os.environ, {'CLAUDE_CODE_ACCOUNT_UUID': A.split(':')[1]}):
            code, out, _ = self.cli('quota', 'hook', stdin=json.dumps(payload))
            self.assertEqual(code, 0)
            context = json.loads(out)['hookSpecificOutput']
            self.assertEqual(context['hookEventName'], 'PostToolUse')
            self.assertIn('your account claude (account aaaaaaaa) is at 98% of its 5h window', context['additionalContext'])
            self.assertIn('hand off to claude (account bbbbbbbb)', context['additionalContext'])
            _, out, _ = self.cli('quota', 'hook', stdin=json.dumps({**payload, 'hook_event_name': 'UserPromptSubmit'}))
            self.assertEqual(out, '')  # Already warned for this window.
            self.usage(A, 40, 7200)
            _, out, _ = self.cli('quota', 'hook', stdin=json.dumps(payload))
            self.assertEqual(out, '')  # An ok account is never warned.


class Lease(Owned):
    """Slice 5: a superseded owner cannot silently take the effort back while its successor is active."""
    NEW = 'claude-session-00n2'

    def write(self, session, op, take_over=False, account=A, kind='checkpoint'):
        data = {'data': {'summary': 's', 'next': 'n'}}
        if take_over:
            data['take_over'] = True
        doc = self.reg.get(self.ids[0])

        def change(d):
            d['next'] = 'n'
            return d
        with patch.dict(os.environ, {'CLAUDE_CODE_SESSION_ID': session, 'CLAUDE_CODE_ACCOUNT_UUID': account.split(':')[1]}):
            return self.reg.mutate(self.ids[0], kind, data, doc['revision'], op, 'claude', 'w', change)[0]['effort']

    def test_the_old_owner_is_refused_until_the_lease_lapses_or_it_takes_over(self):
        self.write(self.NEW, 'op-b1', account=B)
        self.assertEqual(effort.reviews.effort_owner(self.reg.get(self.ids[0])), f'claude:{self.NEW}')
        with self.assertRaises(effort.RegistryError) as refused:
            self.write(self.OWNER, 'op-a1')
        self.assertIn(f'superseded by claude:{self.NEW} on claude (account bbbbbbbb)', str(refused.exception))
        self.assertIn('--take-over', str(refused.exception))
        doc = self.write(self.OWNER, 'op-a2', take_over=True)
        self.assertEqual(effort.reviews.effort_owner(doc), f'claude:{self.OWNER}')

    def test_a_new_session_and_a_lapsed_lease_proceed(self):
        self.write(self.NEW, 'op-b1', account=B)
        self.write('claude-session-00x3', 'op-c1')  # Never owned it: an ordinary takeover.
        doc = self.reg.get(self.ids[0])
        later = (dt.datetime.now(dt.timezone.utc) + dt.timedelta(seconds=effort.LEASE_SECONDS + 60)).isoformat()
        self.assertIsNone(effort.lease_holder(doc, f'claude:{self.NEW}', later))
        self.assertIn('superseded', effort.lease_holder(doc, f'claude:{self.OWNER}',
                                                         dt.datetime.now(dt.timezone.utc).isoformat()))

    def test_accepting_a_handoff_back_is_not_blocked(self):
        self.write(self.NEW, 'op-b1', account=B)
        doc = self.reg.get(self.ids[0])
        cp = {'summary': 's', 'next': 'n', 'to': f'claude:{A.split(':')[1]}', 'work': [], 'blockers': [], 'processes': []}
        # Hand it off, as the new owner would when it runs low.
        def hand(d):
            d['status'] = 'handoff'
            d['checkpoint'] = {'at': effort.now(), 'summary': 's', 'snapshot': {}, 'kind': 'handoff', 'to': cp['to'], 'to_account': A}
            return d
        with patch.dict(os.environ, {'CLAUDE_CODE_SESSION_ID': self.NEW, 'CLAUDE_CODE_ACCOUNT_UUID': B.split(':')[1]}):
            self.reg.mutate(self.ids[0], 'handoff', {'data': cp}, doc['revision'], 'op-h', 'claude', 'w', hand)
        doc = self.write(self.OWNER, 'op-a1')
        self.assertEqual(effort.reviews.effort_owner(doc), f'claude:{self.OWNER}')

    def test_accepting_a_handoff_to_someone_else_is_still_leased(self):
        self.write(self.NEW, 'op-b1', account=B)
        doc = self.reg.get(self.ids[0])

        def hand(d):
            d['status'] = 'handoff'
            d['checkpoint'] = {'at': effort.now(), 'summary': 's', 'snapshot': {}, 'kind': 'handoff', 'to': 'codex', 'to_provider': 'codex'}
            return d
        with patch.dict(os.environ, {'CLAUDE_CODE_SESSION_ID': self.NEW, 'CLAUDE_CODE_ACCOUNT_UUID': B.split(':')[1]}):
            self.reg.mutate(self.ids[0], 'handoff', {'data': {}}, doc['revision'], 'op-h', 'claude', 'w', hand)
        with self.assertRaisesRegex(effort.RegistryError, 'superseded'):
            self.write(self.OWNER, 'op-a1')

    def test_a_superseded_owner_cannot_hand_off_over_its_successor(self):
        self.write(self.NEW, 'op-b1', account=B)

        def hand(d):
            d['status'] = 'handoff'
            d['checkpoint'] = {'at': effort.now(), 'summary': 'A overwrites', 'snapshot': {}, 'kind': 'handoff', 'to': 'codex'}
            return d
        doc = self.reg.get(self.ids[0])
        with patch.dict(os.environ, {'CLAUDE_CODE_SESSION_ID': self.OWNER, 'CLAUDE_CODE_ACCOUNT_UUID': A.split(':')[1]}), \
                self.assertRaisesRegex(effort.RegistryError, 'superseded'):
            self.reg.mutate(self.ids[0], 'handoff', {'data': {}}, doc['revision'], 'op-a1', 'claude', 'w', hand)
        self.assertEqual(self.reg.get(self.ids[0])['status'], 'active')

    def test_a_check_result_after_a_takeover_is_recorded_without_taking_back(self):
        self.write(self.NEW, 'op-b1', account=B)
        doc = self.reg.get(self.ids[0])
        with patch.dict(os.environ, {'CLAUDE_CODE_SESSION_ID': self.OWNER, 'CLAUDE_CODE_ACCOUNT_UUID': A.split(':')[1]}):
            doc = self.reg.mutate(self.ids[0], 'check-result', {'id': 'x'}, doc['revision'], 'op-c', 'claude', 'w', lambda d: d)[0]['effort']
        self.assertEqual(effort.reviews.effort_owner(doc), f'claude:{self.NEW}')

    def test_a_superseded_owner_cannot_synthesize_its_way_back_or_start_checks(self):
        self.write(self.NEW, 'op-b1', account=B)

        def synth(d):
            d['status'] = 'handoff'
            d['checkpoint'] = {'at': effort.now(), 'summary': 's', 'snapshot': {}, 'kind': 'handoff', 'to': A,
                               'to_account': A, 'synthesized': {'reason': 'r'}, 'by': {'session': self.OWNER}}
            return d
        for kind, change in (('handoff', synth), ('check-start', lambda d: d)):
            doc = self.reg.get(self.ids[0])
            with patch.dict(os.environ, {'CLAUDE_CODE_SESSION_ID': self.OWNER, 'CLAUDE_CODE_ACCOUNT_UUID': A.split(':')[1]}), \
                    self.assertRaisesRegex(effort.RegistryError, 'superseded'):
                self.reg.mutate(self.ids[0], kind, {'k': kind}, doc['revision'], f'op-{kind}', 'claude', 'w', change)

    def test_a_creator_stays_leased_after_many_kinds_of_writes(self):
        doc = self.reg.get(self.ids[0])
        for kind in ['create', 'bind', 'checkpoint', 'evidence', 'scope', 'trace', 'edit', 'unbind', 'reopen', 'finish',
                     'handoff', 'check-start', 'check-result']:
            effort.record_session(doc, 'claude', self.OWNER, 'w', kind, effort.now(), False)
        effort.record_session(doc, 'claude', self.NEW, 'w', 'checkpoint', effort.now(), True)
        self.assertNotIn('create', next(e for e in doc['session_log'] if e['id'] == self.OWNER)['kinds'])
        self.assertIsNotNone(effort.superseded_by(doc, f'claude:{self.OWNER}'))

    def test_an_addressed_acceptance_without_a_known_account_proceeds(self):
        self.write(self.NEW, 'op-b1', account=B)
        doc = self.reg.get(self.ids[0])

        def hand(d):
            d['status'] = 'handoff'
            d['checkpoint'] = {'at': effort.now(), 'summary': 's', 'snapshot': {}, 'kind': 'handoff', 'to': A,
                               'to_provider': 'claude', 'to_account': A}
            return d
        with patch.dict(os.environ, {'CLAUDE_CODE_SESSION_ID': self.NEW, 'CLAUDE_CODE_ACCOUNT_UUID': B.split(':')[1]}):
            self.reg.mutate(self.ids[0], 'handoff', {'data': {}}, doc['revision'], 'op-h', 'claude', 'w', hand)
        doc = self.reg.get(self.ids[0])
        with patch.dict(os.environ, {'CLAUDE_CODE_SESSION_ID': self.OWNER, 'CLAUDE_CODE_ACCOUNT_UUID': ''}):
            doc = self.reg.mutate(self.ids[0], 'checkpoint', {'x': 1}, doc['revision'], 'op-a', 'claude', 'w', lambda d: d)[0]['effort']
        self.assertEqual(effort.reviews.effort_owner(doc), f'claude:{self.OWNER}')

    def test_a_session_that_never_owned_the_effort_is_not_superseded(self):
        self.write(self.NEW, 'op-b1', account=B)
        doc = self.reg.get(self.ids[0])
        doc['session_log'].append({'provider': 'claude', 'id': 'claude-session-00s9', 'kinds': ['handoff'], 'last_at': effort.now()})
        self.assertIsNone(effort.superseded_by(doc, 'claude:claude-session-00s9'))

    def test_resume_tells_a_superseded_session_it_no_longer_owns_the_effort(self):
        self.write(self.NEW, 'op-b1', account=B)
        with patch.dict(os.environ, {'CLAUDE_CODE_SESSION_ID': self.OWNER, 'CLAUDE_CODE_ACCOUNT_UUID': A.split(':')[1]}):
            code, out, _ = self.cli('resume', self.ids[0], '--agent', 'claude', '--json')
        warnings = json.loads(out)['warnings']
        self.assertTrue(warnings[0].startswith(f'You no longer own this effort: superseded by claude:{self.NEW}'))


class Continue(Owned):
    """Slice 4: the handoff and notices say how to start the next agent on the target account."""

    def test_hint_names_the_app_account_link_and_command(self):
        self.usage(B, 10, 7200)
        doc = self.reg.get(self.ids[0])
        doc['checkpoint'] = {'snapshot': {'workspace': '/example/effort/workspaces/x y'}}
        hint = effort.continue_hint(doc, B, {B: 'personal'}, effort.quota_report(self.store_dir, scan=False))
        self.assertIn(f'To continue {doc["id"]} on claude (personal) (ok, 10.0%): make sure the Claude app is signed in', hint[0])
        from urllib.parse import urlsplit, parse_qs
        link = urlsplit(hint[1].strip())
        self.assertEqual((link.scheme, link.netloc + link.path), ('claude', 'code/new'))
        query = parse_qs(link.query)
        self.assertEqual(query['folder'], ['/example/effort/workspaces/x y'])
        self.assertIn(f'resume {doc["id"]} --json', query['q'][0])
        self.assertTrue(hint[3].strip().startswith("cd '/example/effort/workspaces/x y' && claude 'Continue effort"))
        codex = effort.continue_hint(doc, 'codex', {})
        self.assertTrue(codex[1].strip().startswith('codex://new?prompt='))
        self.assertEqual(effort.continue_hint(doc, 'human', {}), [])

    def test_the_user_notice_for_an_exhausted_owner_includes_the_hint(self):
        self.usage(A, 100, 7200)
        self.usage(B, 10, 7200)
        self.watch()
        body = self.messages()[0]['body']
        self.assertIn('Once the handoff is written:', body)
        self.assertIn('claude://code/new?q=Continue+effort', body)

    def test_the_handoff_output_carries_the_hint(self):
        folder = self.root / 'work'
        folder.mkdir()
        subprocess.run(['git', 'init', '-q', str(folder)], check=True)
        cp = {'summary': 's', 'next': 'n', 'to': B, 'work': [], 'blockers': [], 'processes': []}
        with patch.dict(os.environ, {'CLAUDE_CODE_SESSION_ID': self.OWNER, 'CLAUDE_CODE_ACCOUNT_UUID': A.split(':')[1]}):
            code, _, err = self.cli('bind', self.ids[0], '--expect-revision', '1', '--agent', 'claude', '--session', 'w',
                                    '--op-id', 'op-bind', '--workspace', str(folder))
            self.assertEqual(code, 0, err)
            code, out, err = self.cli('handoff', self.ids[0], '--expect-revision', '2', '--agent', 'claude', '--session', 'w',
                                      '--op-id', 'op-h', '--workspace', str(folder), '--json', '--data', '-', stdin=json.dumps(cp))
        self.assertEqual(code, 0, err)
        hint = json.loads(out)['continue']
        self.assertIn('on claude (account bbbbbbbb): make sure', hint[0])


class CodexLogs(Base):
    def test_the_newest_log_per_account_is_read(self):
        self.rollout('01a2711a-0000-7ca0-aec3-000000000001', CODEX.split(':')[1],
                     [self.token_count(40, int(NOW + 9000))], mtime=NOW - 600)
        self.rollout('01a2711a-0000-7ca0-aec3-000000000002', CODEX.split(':')[1],
                     [self.token_count(70, int(NOW + 9000)), {'type': 'event_msg', 'payload': {'type': 'agent_message'}}],
                     mtime=NOW - 60)
        seen = quota.scan_codex(self.store)
        self.assertEqual(list(seen), [CODEX])
        a = self.assessment(CODEX)
        self.assertEqual((a['peak_percent'], a['plan'], a['windows'][0]['name']), (70, 'pro', '7d'))
        self.assertEqual(a['session'], 'codex:01a2711a-0000-7ca0-aec3-000000000002')

    def test_a_reached_limit_is_a_hit_until_a_later_turn_runs(self):
        thread = '01a2711a-0000-7ca0-aec3-000000000003'
        self.rollout(thread, CODEX.split(':')[1], [self.token_count(100, int(NOW + 9000), reached='primary')])
        quota.scan_codex(self.store)
        self.assertIsNotNone(self.assessment(CODEX)['limit_hit'])
        self.rollout(thread, CODEX.split(':')[1], [self.token_count(30, int(NOW + 9000), stamp='2026-12-13T11:00:00Z')])
        quota.scan_codex(self.store)
        self.assertIsNone(self.assessment(CODEX)['limit_hit'])

    def test_logs_without_meta_or_limits_are_skipped(self):
        folder = self.codex / 'sessions/2026/12/13'
        folder.mkdir(parents=True)
        (folder / 'rollout-x-01a2711a-0000-7ca0-aec3-000000000009.jsonl').write_text('not json\n')
        self.rollout('01a2711a-0000-7ca0-aec3-000000000004', CODEX.split(':')[1], [])
        self.assertEqual(quota.scan_codex(self.store), {})

    def test_a_codex_threads_account_comes_from_its_log(self):
        thread = '01a2711a-0000-7ca0-aec3-000000000005'
        self.rollout(thread, CODEX.split(':')[1], [])
        self.assertEqual(quota.codex_thread_account(thread), CODEX)
        self.assertIsNone(quota.codex_thread_account('01a2711a-0000-7ca0-aec3-00000000000f'))
        with patch.dict(os.environ, {'CODEX_THREAD_ID': thread}):
            self.assertEqual(effort.harness_account('codex'), CODEX)


class Cli(Base):
    def test_statusline_records_and_prints_and_hook_records_quietly(self):
        payload = {'session_id': 'claude-session-0003', 'rate_limits': {
            'five_hour': {'used_percentage': 98, 'resets_at': int(time.time() + 3600)}}}
        self.store.record(B, [quota.clean_window('5h', 10, time.time() + 3600, 300)], 'test')
        with patch.dict(os.environ, {'CLAUDE_CODE_ACCOUNT_UUID': A.split(':')[1]}):
            code, out, _ = self.cli('quota', 'statusline', stdin=json.dumps(payload))
            self.assertEqual(code, 0)
            self.assertEqual(out.strip(), 'claude (account aaaaaaaa) · 5h 98% · low → hand off to claude (account bbbbbbbb)')
            code, out, _ = self.cli('quota', 'hook', stdin=json.dumps({'session_id': 'claude-session-0003',
                                                                       'hook_event_name': 'StopFailure', 'error': 'rate_limit'}))
        self.assertEqual((code, out), (0, ''))
        self.assertEqual(self.assessment(A, time.time())['state'], 'exhausted')

    def test_statusline_never_fails_on_bad_input_or_a_broken_store(self):
        code, out, _ = self.cli('quota', 'statusline', stdin='{not json')
        self.assertEqual((code, out.strip()), (0, 'account unknown'))
        with patch('quota.Store', side_effect=OSError('disk')):
            code, out, _ = self.cli('quota', 'statusline', stdin='{}')
            self.assertEqual((code, out.strip()), (0, 'quota unavailable (OSError)'))
            code, out, _ = self.cli('quota', 'hook', stdin='{}')
            self.assertEqual((code, out), (0, ''))

    def test_show_lists_accounts_with_labels_and_json(self):
        effort.save_config(self.store_dir, account_labels={B: 'personal'})
        self.store.record(A, [quota.clean_window('5h', 100, time.time() + 3600, 300)], 'test')
        self.store.record(B, [quota.clean_window('5h', 15, time.time() + 3600, 300)], 'test')
        self.rollout('01a2711a-0000-7ca0-aec3-000000000006', CODEX.split(':')[1],
                     [self.token_count(50, int(time.time() + 9000))])
        with patch.dict(os.environ, {'CLAUDE_CODE_SESSION_ID': 'claude-session-0004', 'CLAUDE_CODE_ACCOUNT_UUID': A.split(':')[1]}):
            code, out, _ = self.cli('quota')
            self.assertEqual(code, 0)
            self.assertIn('- claude (account aaaaaaaa) [this session]: exhausted until', out)
            self.assertIn('- claude (personal): ok · 5h 15%', out)
            self.assertIn('- codex (account cccccccc): ok · 7d 50%', out)
            self.assertIn('Suggested handoff target: claude (personal)', out)
            code, out, _ = self.cli('quota', '--json', '--no-scan')
        report = json.loads(out)
        self.assertEqual((report['current'], report['suggested'], report['suggested_name']), (A, B, 'claude (personal)'))
        self.assertEqual(sorted(a['account'] for a in report['accounts']), [A, B, CODEX])  # Stored by the earlier scan.

    def test_whoami_shows_quota_and_remembers_the_sessions_account(self):
        self.store.record(A, [quota.clean_window('5h', 98, time.time() + 3600, 300)], 'test')
        self.store.record(B, [quota.clean_window('5h', 5, time.time() + 3600, 300)], 'test')
        with patch.dict(os.environ, {'CLAUDE_CODE_SESSION_ID': 'claude-session-0005', 'CLAUDE_CODE_ACCOUNT_UUID': A.split(':')[1]}):
            code, out, _ = self.cli('session', 'whoami')
        self.assertEqual(code, 0)
        self.assertIn('quota: low · 5h 98%', out)
        self.assertIn('suggested handoff target: claude (account bbbbbbbb)', out)
        self.assertEqual(self.store.session_account('claude:claude-session-0005'), A)

    def test_label_without_a_harness_account_lists_known_accounts(self):
        self.store.record(B, [], 'test')
        effort.save_config(self.store_dir, account_labels={A: 'work'})
        code, _, err = self.cli('config', '--account-label', 'personal')
        self.assertNotEqual(code, 0)
        self.assertIn(f'Known accounts: {A} (work), {B}', err)
        code, out, _ = self.cli('config', '--account-label', f'{B}=personal')
        self.assertEqual(code, 0)
        self.assertIn('personal = ' + B, out)


class Resume(Base):
    def test_resume_shows_quota(self):
        self.store.record(A, [quota.clean_window('5h', 100, time.time() + 3600, 300)], 'test')
        self.store.record(B, [quota.clean_window('5h', 30, time.time() + 3600, 300)], 'test')
        reg = effort.Registry(self.store_dir)
        data = {'title': 't', 'request': 'r', 'outcome': 'o', 'criteria': ['c'], 'next': 'n'}
        result, _ = reg.mutate(None, 'create', data, None, 'op-create', 'human', 'h', lambda _: effort.create_document(data, self.root))
        reg.db.close()
        with patch.dict(os.environ, {'CLAUDE_CODE_SESSION_ID': 'claude-session-0006', 'CLAUDE_CODE_ACCOUNT_UUID': A.split(':')[1]}):
            code, out, _ = self.cli('resume', result['effort']['id'])
        self.assertEqual(code, 0)
        self.assertIn('\nQuota:\n- claude (account aaaaaaaa) [this session]: exhausted until', out)
        self.assertIn('Suggested handoff target: claude (account bbbbbbbb)', out)


class Installer(unittest.TestCase):
    def test_settings_gain_status_line_and_hooks_once_and_keep_the_rest(self):
        old = json.dumps({'model': 'opus', 'hooks': {'StopFailure': [{'matcher': 'server_error', 'hooks': []}]}})
        new = json.loads(install.claude_quota_settings(old, '/x/bin/effort'))
        self.assertEqual(new['model'], 'opus')
        self.assertEqual(new['statusLine'], {'type': 'command', 'command': '/x/bin/effort quota statusline'})
        self.assertEqual([g['matcher'] for g in new['hooks']['StopFailure']], ['server_error', 'rate_limit'])
        self.assertEqual(new['hooks']['Notification'][0]['matcher'], install.QUOTA_RESUMED)
        again = json.loads(install.claude_quota_settings(json.dumps(new), '/x/bin/effort'))
        self.assertEqual(again, new)

    def test_another_status_line_is_replaced_only_when_asked(self):
        old = json.dumps({'statusLine': {'type': 'command', 'command': '~/mine.sh'}})
        with self.assertRaisesRegex(ValueError, 'already runs a status line'):
            install.claude_quota_settings(old, '/x/bin/effort')
        new = json.loads(install.claude_quota_settings(old, '/x/bin/effort', replace_statusline=True))
        self.assertEqual(new['statusLine']['command'], '/x/bin/effort quota statusline')
        self.assertEqual(json.loads(install.claude_quota_settings('', '/x/bin/effort'))['statusLine']['type'], 'command')
        with self.assertRaises(ValueError):
            install.claude_quota_settings('[]', '/x/bin/effort')

    def test_bad_shapes_are_refused_not_crashed_on(self):
        for old in ({'statusLine': 'x'}, {'hooks': {'StopFailure': {'matcher': 'x'}}}, {'hooks': []},
                    {'hooks': {'Stop': [{'hooks': 'x'}]}}):
            with self.assertRaises(ValueError):
                install.claude_quota_settings(json.dumps(old), '/x/bin/effort')
        with self.assertRaisesRegex(ValueError, 'not valid JSON'):
            install.claude_quota_settings('{', '/x/bin/effort')

    def test_a_moved_launcher_replaces_old_entries_and_remove_takes_them_out(self):
        first = install.claude_quota_settings(json.dumps({'hooks': {'Stop': [{'hooks': [{'type': 'command', 'command': 'mine'}]}]}}),
                                              '/old/bin/effort')
        moved = json.loads(install.claude_quota_settings(first, '/new path/bin/effort'))
        self.assertEqual(moved['statusLine']['command'], "'/new path/bin/effort' quota statusline")
        commands = [h['command'] for e in moved['hooks'].values() for g in e for h in g['hooks']]
        self.assertEqual(sorted(commands), sorted(['mine'] + ["'/new path/bin/effort' quota hook"] * len(install.QUOTA_HOOKS)))
        self.assertEqual(moved['hooks']['PostToolUse'], [{'hooks': [{'type': 'command', 'command': "'/new path/bin/effort' quota hook", 'timeout': 5}]}])
        self.assertEqual(moved['hooks']['Stop'][1], {'hooks': [{'type': 'command', 'command': "'/new path/bin/effort' quota hook", 'timeout': 5}]})
        removed = json.loads(install.remove_claude_quota(json.dumps(moved)))
        self.assertEqual(removed, {'hooks': {'Stop': [{'hooks': [{'type': 'command', 'command': 'mine'}]}]}})
        self.assertEqual(json.loads(install.remove_claude_quota(install.claude_quota_settings('', '/x/bin/effort'))), {})
        other = json.dumps({'statusLine': {'type': 'command', 'command': '~/mine.sh'}})
        self.assertEqual(json.loads(install.remove_claude_quota(other)), json.loads(other))

    def test_only_an_effort_launcher_counts_as_ours_and_other_groups_stay_untouched(self):
        self.assertTrue(install.ours("'/a b/bin/effort' quota statusline", 'statusline'))
        self.assertFalse(install.ours('~/bin/my-effort-tools/run.sh quota statusline', 'statusline'))
        self.assertFalse(install.ours('/x/effort quota statusline --then x', 'statusline'))
        with self.assertRaisesRegex(ValueError, 'already runs a status line'):
            install.claude_quota_settings(json.dumps({'statusLine': {'command': '~/bin/my-effort-tools/run.sh quota statusline'}}), '/x/bin/effort')
        old = {'hooks': {'Stop': [{'matcher': 'x'}], 'StopFailure': [], 'PreToolUse': [{'hooks': []}]}}
        new = json.loads(install.claude_quota_settings(json.dumps(old), '/x/bin/effort'))
        self.assertEqual(new['hooks']['Stop'][0], {'matcher': 'x'})
        # An event list the install filled and the removal emptied goes; everything else is as it was.
        self.assertEqual(json.loads(install.remove_claude_quota(json.dumps(new))),
                         {'hooks': {'Stop': [{'matcher': 'x'}], 'PreToolUse': [{'hooks': []}]}})

    def test_dry_run_shows_only_the_managed_keys_and_remove_creates_no_file(self):
        home = Path(tempfile.mkdtemp(dir=SCRATCH))
        (home / '.claude').mkdir()
        (home / '.claude/settings.json').write_text(json.dumps({'env': {'ANTHROPIC_API_KEY': 'sk-secret'}, 'model': 'opus'}))
        empty = Path(tempfile.mkdtemp(dir=SCRATCH))
        self.addCleanup(shutil.rmtree, home)
        self.addCleanup(shutil.rmtree, empty)

        def run(where, *args):
            return subprocess.run([sys.executable, str(Path(install.__file__)), '--home', str(where),
                                   '--launcher', str(where / 'bin/effort'), '--backup-root', str(where / 'backups'), *args],
                                  capture_output=True, text=True)
        out = run(home, '--claude-quota', '--dry-run')
        self.assertEqual(out.returncode, 0, out.stderr)
        self.assertNotIn('sk-secret', out.stdout)
        self.assertEqual(sorted(json.loads(out.stdout)['claude_settings_after']), ['hooks', 'statusLine'])
        out = run(empty, '--remove-claude-quota')
        self.assertEqual(out.returncode, 0, out.stderr)
        self.assertFalse((empty / '.claude/settings.json').exists())


if __name__ == '__main__':
    unittest.main()
