"""Handoff take-over, session history, and stale status."""
import datetime as dt
import http.client
import json
import os
from pathlib import Path
import sys
import tempfile
import threading
import unittest
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import effort
os.environ['CODEX_HOME'] = str(effort.ROOT / 'claude/effort-registry-tests-no-codex')  # Never the real Codex logs.
import reviews
import ui_server

SCRATCH = effort.ROOT / 'claude/effort-registry-continue-tests'


class Base(unittest.TestCase):
    def setUp(self):
        SCRATCH.mkdir(parents=True, exist_ok=True)
        self.temp = tempfile.TemporaryDirectory(dir=SCRATCH)
        self.root = Path(self.temp.name)
        self.store = self.root / 'store'
        self.reg = effort.Registry(self.store)
        data = {'title': 'Reliable import', 'request': 'r', 'outcome': 'o', 'criteria': ['c'], 'next': 'n'}
        with patch.dict(os.environ, {'CODEX_THREAD_ID': 'codex-thread-0001'}, clear=False):
            result, _ = self.reg.mutate(None, 'create', data, None, 'op-create', 'codex', 'codex-a',
                                        lambda _: effort.create_document(data, self.root))
        self.id = result['effort']['id']
        self.ops = 0

    def tearDown(self):
        self.reg.db.close()
        self.temp.cleanup()

    def write(self, kind, agent, change=lambda d: d, env=None, session='s', take_over=False):
        self.ops += 1
        doc = self.reg.get(self.id)
        variables = {'CODEX_THREAD_ID': '', 'CLAUDE_SESSION_ID': '', 'CLAUDE_CODE_SESSION_ID': '',
                     'CLAUDE_CODE_ACCOUNT_UUID': '', 'CLAUDE_CONFIG_DIR': '', **(env or {})}
        data = {'n': self.ops, **({'take_over': True} if take_over else {})}
        with patch.dict(os.environ, variables, clear=False):
            result, _ = self.reg.mutate(self.id, kind, data, doc['revision'], f'op-{self.ops}', agent, session, change)
        return result['effort']

    @staticmethod
    def handoff_to(target):
        def change(d):
            d['status'] = 'handoff'
            d['checkpoint'] = {'at': effort.now(), 'summary': 's', 'snapshot': {}, 'kind': 'handoff', 'to': target}
            return d
        return change


class TakeOver(Base):
    def test_any_write_by_the_next_session_accepts_a_handoff(self):
        doc = self.write('handoff', 'codex', self.handoff_to('Claude'), {'CODEX_THREAD_ID': 'codex-thread-0001'}, 'codex-a')
        self.assertEqual(doc['status'], 'handoff')
        doc = self.write('bind', 'claude', env={'CLAUDE_CODE_SESSION_ID': 'claude-session-0001'}, session='claude-b')
        self.assertEqual(doc['status'], 'active')
        self.assertEqual(doc['handoff_accepted']['provider'], 'claude')
        self.assertEqual(doc['handoff_accepted']['session'], 'claude-session-0001')
        claude = [e for e in doc['session_log'] if e['provider'] == 'claude']
        self.assertEqual(len(claude), 1)
        self.assertIn('took_over_at', claude[0])
        self.assertEqual(claude[0]['label'], 'claude-b')

    def test_a_handoff_naming_yourself_accepts_instead_of_waiting(self):
        self.write('handoff', 'codex', self.handoff_to('Claude'))
        doc = self.write('handoff', 'claude', self.handoff_to('Claude'), {'CLAUDE_SESSION_ID': 'claude-session-0002'})
        self.assertEqual(doc['status'], 'active')

    def test_a_handoff_to_another_agent_stays_a_handoff(self):
        doc = self.write('handoff', 'codex', self.handoff_to('Claude'))
        self.assertEqual(doc['status'], 'handoff')
        self.assertNotIn('handoff_accepted', doc)

    def test_dashboard_and_provenance_writes_do_not_take_over_or_log_sessions(self):
        self.write('handoff', 'codex', self.handoff_to('Claude'))
        before = len(self.reg.get(self.id)['session_log'])
        doc = self.write('trace', 'claude', env={'CLAUDE_SESSION_ID': 'claude-audit-0001'})
        doc = self.write('edit', 'human', lambda d: {**d, 'title': 'Renamed'})
        self.assertEqual(doc['status'], 'handoff')
        self.assertEqual(len(doc['session_log']), before)

    def test_continuing_without_a_handoff_makes_the_writer_the_owner(self):
        # The previous session simply ended; the next one continues with a checkpoint, no handoff recorded.
        self.write('bind', 'claude', env={'CLAUDE_CODE_SESSION_ID': 'claude-session-0001'})
        doc = self.write('checkpoint', 'claude', env={'CLAUDE_CODE_SESSION_ID': 'claude-session-0002'})
        self.assertEqual(reviews.effort_owner(doc), 'claude:claude-session-0002')
        self.assertEqual(doc['status'], 'active')
        self.assertNotIn('handoff_accepted', doc)
        # The original owner cannot take it back while its successor is active (the lease) unless it says so;
        # the owner's own later writes keep the takeover time.
        with self.assertRaisesRegex(effort.RegistryError, 'superseded by claude:claude-session-0002'):
            self.write('evidence', 'codex', env={'CODEX_THREAD_ID': 'codex-thread-0001'})
        doc = self.write('evidence', 'codex', env={'CODEX_THREAD_ID': 'codex-thread-0001'}, take_over=True)
        self.assertEqual(reviews.effort_owner(doc), 'codex:codex-thread-0001')
        taken = lambda d: next(e for e in d['session_log'] if e['id'] == 'codex-thread-0001')['took_over_at']
        stamp = taken(doc)
        doc = self.write('checkpoint', 'codex', env={'CODEX_THREAD_ID': 'codex-thread-0001'})
        self.assertEqual(taken(doc), stamp)

    def test_a_non_owner_handing_off_to_another_agent_does_not_take_over(self):
        doc = self.write('handoff', 'claude', self.handoff_to('Codex'), {'CLAUDE_CODE_SESSION_ID': 'claude-session-0003'})
        self.assertEqual(reviews.effort_owner(doc), 'codex:codex-thread-0001')

    def test_session_history_accumulates_without_a_cap_of_twenty(self):
        for n in range(25):
            self.write('evidence', 'codex', env={'CODEX_THREAD_ID': f'codex-thread-{n:04d}x'})
        doc = self.reg.get(self.id)
        self.assertEqual(len([e for e in doc['session_log'] if e['provider'] == 'codex']), 26)
        self.assertEqual(len(doc['sessions']), 20)  # The legacy presence list keeps its cap.
        repeat = self.write('checkpoint', 'codex', env={'CODEX_THREAD_ID': 'codex-thread-0003x'}, take_over=True)
        entry = next(e for e in repeat['session_log'] if e['id'] == 'codex-thread-0003x')
        self.assertEqual(entry['writes'], 2)
        self.assertEqual(entry['kinds'], ['evidence', 'checkpoint'])


ACCOUNT_A = 'aaaaaaaa-0000-4000-8000-000000000001'
ACCOUNT_B = 'bbbbbbbb-0000-4000-8000-000000000002'


def claude(session, account):
    return {'CLAUDE_CODE_SESSION_ID': session, 'CLAUDE_CODE_ACCOUNT_UUID': account}


class Accounts(Base):
    """Two accounts of one provider run out of quota separately; handoffs must tell them apart."""

    def label(self, **names):
        effort.save_config(self.store, account_labels={f'claude:{v}': k for k, v in names.items()})

    def test_writes_record_the_harness_account(self):
        doc = self.write('bind', 'claude', env=claude('claude-session-a001', ACCOUNT_A), session='claude-a')
        entry = next(e for e in doc['session_log'] if e['provider'] == 'claude')
        self.assertEqual(entry['account'], f'claude:{ACCOUNT_A}')
        doc = self.write('handoff', 'claude', self.handoff_to('Codex'), claude('claude-session-a001', ACCOUNT_A))
        self.assertEqual(doc['checkpoint']['from']['account'], f'claude:{ACCOUNT_A}')
        self.assertEqual(doc['checkpoint']['by'], doc['checkpoint']['from'])
        self.assertEqual(doc['checkpoint']['to_provider'], 'codex')

    def test_a_handoff_to_the_same_provider_waits_for_the_other_account(self):
        self.write('bind', 'claude', env=claude('claude-session-a001', ACCOUNT_A))
        doc = self.write('handoff', 'claude', self.handoff_to('Claude'), claude('claude-session-a001', ACCOUNT_A))
        self.assertEqual(doc['status'], 'handoff')
        self.assertNotIn('handoff_accepted', doc)
        doc = self.write('checkpoint', 'claude', env=claude('claude-session-b001', ACCOUNT_B))
        self.assertEqual(doc['status'], 'active')
        self.assertEqual(doc['handoff_accepted']['account'], f'claude:{ACCOUNT_B}')
        self.assertEqual(reviews.effort_owner(doc), 'claude:claude-session-b001')

    def test_a_handoff_names_an_account_by_its_label(self):
        self.label(personal=ACCOUNT_A, work=ACCOUNT_B)
        self.write('bind', 'claude', env=claude('claude-session-a001', ACCOUNT_A))
        doc = self.write('handoff', 'claude', self.handoff_to('Claude (work)'), claude('claude-session-a001', ACCOUNT_A))
        self.assertEqual(doc['status'], 'handoff')
        self.assertEqual((doc['checkpoint']['to_provider'], doc['checkpoint']['to_account']), ('claude', f'claude:{ACCOUNT_B}'))
        self.assertEqual(doc['checkpoint']['to_account_name'], 'claude (work)')
        # A work-account session re-recording the handoff to itself accepts it instead of waiting on itself.
        doc = self.write('handoff', 'claude', self.handoff_to('work'), claude('claude-session-b001', ACCOUNT_B))
        self.assertEqual(doc['status'], 'active')

    def test_a_handoff_to_codex_from_a_known_account_still_hands_on(self):
        self.write('bind', 'claude', env=claude('claude-session-a001', ACCOUNT_A))
        doc = self.write('handoff', 'claude', self.handoff_to('Codex'), claude('claude-session-a001', ACCOUNT_A))
        self.assertEqual(doc['status'], 'handoff')
        doc = self.write('evidence', 'codex', env={'CODEX_THREAD_ID': 'codex-thread-0002'})
        self.assertEqual(doc['status'], 'active')

    def test_target_resolution(self):
        labels = {f'claude:{ACCOUNT_A}': 'personal', f'claude:{ACCOUNT_B}': 'work'}
        self.assertEqual(effort.resolve_target('work', labels), {'to_provider': 'claude', 'to_account': f'claude:{ACCOUNT_B}'})
        self.assertEqual(effort.resolve_target('claude:personal', labels)['to_account'], f'claude:{ACCOUNT_A}')
        self.assertEqual(effort.resolve_target('GPT', labels), {'to_provider': 'codex', 'to_account': None})
        self.assertEqual(effort.resolve_target('homework', labels), {'to_provider': None, 'to_account': None})
        self.assertEqual(effort.resolve_target(f'claude:{ACCOUNT_B}', {})['to_account'], f'claude:{ACCOUNT_B}')
        # A label inside a sentence, or paired with another provider, names no account.
        self.assertEqual(effort.resolve_target('Codex, to work on the parser', labels), {'to_provider': 'codex', 'to_account': None})
        self.assertEqual(effort.resolve_target('Codex (work)', labels), {'to_provider': 'codex', 'to_account': None})
        self.assertEqual(effort.resolve_target('claude work', labels)['to_account'], f'claude:{ACCOUNT_B}')
        self.assertEqual(effort.resolve_target('claude-code', labels)['to_provider'], 'claude')
        self.assertEqual(effort.resolve_target('GPT-5', labels)['to_provider'], 'codex')
        self.assertIsNone(effort.resolve_target('Claude or Codex', labels)['to_provider'])

    def test_a_writer_with_a_known_account_is_named_only_by_its_account(self):
        mine = f'claude:{ACCOUNT_A}'
        for target in ['Claude', 'claude-code', 'Codex or Claude', 'Claude or Codex']:
            self.assertFalse(effort.names_writer({'to': target, **effort.resolve_target(target, {})}, 'claude', mine), target)
        self.assertTrue(effort.names_writer({'to': 'x', 'to_account': mine}, 'claude', mine))
        self.assertTrue(effort.names_writer({'to': 'Claude'}, 'claude', None))  # Legacy: no account known.

    def test_account_labels_validate_and_label_the_current_account(self):
        with self.assertRaisesRegex(effort.RegistryError, 'its own label'):
            effort.save_config(self.store, account_labels={f'claude:{ACCOUNT_A}': 'work', f'claude:{ACCOUNT_B}': 'Work'})
        for word in ['claude', 'Code', 'cli']:
            with self.assertRaisesRegex(effort.RegistryError, 'provider or product word'):
                effort.save_config(self.store, account_labels={f'claude:{ACCOUNT_A}': word})
        with patch.dict(os.environ, {'CLAUDE_CODE_ACCOUNT_UUID': ACCOUNT_A}):
            labels = effort.account_label_changes({}, ['personal', f'claude:{ACCOUNT_B}=work'], [])
        self.assertEqual(labels, {f'claude:{ACCOUNT_A}': 'personal', f'claude:{ACCOUNT_B}': 'work'})
        self.assertEqual(effort.account_label_changes(labels, [], ['WORK']), {f'claude:{ACCOUNT_A}': 'personal'})
        with patch.dict(os.environ, {'CLAUDE_CODE_ACCOUNT_UUID': '', 'CLAUDE_CONFIG_DIR': ''}):
            with self.assertRaisesRegex(effort.RegistryError, 'names no harness account'):
                effort.account_label_changes({}, ['personal'], [])
        saved = effort.save_config(self.store, account_labels=labels)
        self.assertEqual(effort.load_config(self.store)['account_labels'], saved['account_labels'])


class Stale(Base):
    def test_config_defaults_validates_and_persists(self):
        self.assertEqual(effort.load_config(self.store)['stale_hours'], 3)
        self.assertEqual(effort.save_config(self.store, 5)['stale_hours'], 5)
        self.assertEqual(effort.load_config(self.store)['stale_hours'], 5)
        for bad in [0, -1, 10000, True, 'x']:
            with self.assertRaises(effort.RegistryError):
                effort.save_config(self.store, bad)
        (self.store / 'config.json').write_text('{not json')
        self.assertEqual(effort.load_config(self.store)['stale_hours'], 3)

    def test_stale_only_for_open_unarchived_work_past_the_window(self):
        now = dt.datetime(2026, 11, 21, 12, 0, tzinfo=dt.timezone.utc)
        four = (now - dt.timedelta(hours=4)).isoformat()
        two = (now - dt.timedelta(hours=2)).isoformat()
        self.assertTrue(effort.is_stale({'status': 'active'}, four, 3, now))
        self.assertTrue(effort.is_stale({'status': 'handoff'}, four, 3, now))
        self.assertFalse(effort.is_stale({'status': 'active'}, two, 3, now))
        self.assertFalse(effort.is_stale({'status': 'complete'}, four, 3, now))
        self.assertFalse(effort.is_stale({'status': 'active', 'archived': {'at': 'x'}}, four, 3, now))

    def test_status_and_dashboard_report_stale(self):
        old = (dt.datetime.now(dt.timezone.utc) - dt.timedelta(hours=5)).isoformat(timespec='seconds')
        self.reg.db.execute('UPDATE events SET at=? WHERE effort=?', (old, self.id))
        self.reg.db.commit()
        import io, contextlib
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            effort.main(['--store', str(self.store), 'status', '--json'])
        row = json.loads(out.getvalue())[0]
        self.assertTrue(row['stale'])
        server = ui_server.Server(ui_server.Reader(self.store), 0)
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        try:
            def call(path, method='GET', body=None, headers=None):
                c = http.client.HTTPConnection('127.0.0.1', server.server_port, timeout=5)
                c.request(method, path, body=json.dumps(body) if body is not None else None, headers=headers or {})
                r = c.getresponse()
                return r.status, json.loads(r.read() or b'null')
            doc = call('/api/efforts')[1]['efforts'][0]
            self.assertEqual((doc['ui']['stale'], doc['ui']['stale_hours']), (True, 3))
            self.assertEqual(call('/api/config', 'POST', {'stale_hours': 8}, {'Content-Type': 'application/json'})[0], 403)
            status, config = call('/api/config', 'POST', {'stale_hours': 8}, {'Content-Type': 'application/json', 'X-Effort-Request': '1'})
            self.assertEqual((status, config['stale_hours']), (200, 8))
            self.assertFalse(call('/api/efforts')[1]['efforts'][0]['ui']['stale'])
            self.assertEqual(call('/api/settings')[1]['registry']['stale_hours'], 8)
        finally:
            server.shutdown()
            server.server_close()


if __name__ == '__main__':
    unittest.main()
