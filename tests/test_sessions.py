"""Session records, links and the mailbox: the Store, the effort CLI commands and the dashboard endpoints."""
import contextlib
import datetime as dt
import http.client
import io
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from unittest import mock
from urllib.parse import quote

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import access
import effort
os.environ['CODEX_HOME'] = str(effort.ROOT / 'claude/effort-registry-tests-no-codex')  # Never the real Codex logs.
import rooms
import sessions
import ui_server

SCRATCH = effort.ROOT / 'claude/effort-registry-mailbox-tests'
HEADERS = {'Content-Type': 'application/json', 'X-Effort-Request': '1'}
IDENTITY_VARIABLES = ['CODEX_THREAD_ID', 'CLAUDE_SESSION_ID', 'CLAUDE_CODE_SESSION_ID']

A_ID = 'aaaaaaaa-1111-4111-8111-aaaaaaaaaaaa'
B_ID = 'bbbbbbbb-2222-4222-8222-bbbbbbbbbbbb'
C_ID = 'cccccccc-3333-4333-8333-cccccccccccc'
A, B, C = 'claude:' + A_ID, 'codex:' + B_ID, 'claude:' + C_ID


def identity(provider, session_id):
    """Environment for one simulated session: exactly one identity variable is set."""
    variable = {'codex': 'CODEX_THREAD_ID', 'claude': 'CLAUDE_CODE_SESSION_ID'}[provider]
    return mock.patch.dict(os.environ, {variable: session_id}, clear=False)


def no_identity():
    return mock.patch.dict(os.environ, {}, clear=False)


class Scratch(unittest.TestCase):
    def setUp(self):
        SCRATCH.mkdir(parents=True, exist_ok=True)
        self.temp = tempfile.TemporaryDirectory(dir=SCRATCH)
        self.root = Path(self.temp.name)
        self.store_dir = self.root / 'store'
        self.store_dir.mkdir()
        patcher = mock.patch.dict(os.environ, {}, clear=False)
        patcher.start()
        self.addCleanup(patcher.stop)
        for variable in IDENTITY_VARIABLES:
            os.environ.pop(variable, None)

    def tearDown(self):
        self.temp.cleanup()


class StoreCase(Scratch):
    def setUp(self):
        super().setUp()
        self.store = sessions.Store(self.store_dir)
        self.addCleanup(self.store.close)

    def sessions3(self):
        for provider, sid in (('claude', A_ID), ('codex', B_ID), ('claude', C_ID)):
            self.store.touch(provider, sid, True)

    def age(self, message_id, days):
        old = (dt.datetime.now(dt.timezone.utc) - dt.timedelta(days=days)).isoformat(timespec='seconds')
        self.store.db.execute('UPDATE messages SET at=? WHERE id=?', (old, message_id))


class Registration(StoreCase):
    def test_touch_registers_once_and_refreshes(self):
        key = self.store.touch('claude', A_ID, False, harness='cli')
        self.assertEqual(key, A)
        first = self.store.get(A)
        self.assertEqual(len(self.store.list()), 1)
        self.store.db.execute('UPDATE sessions SET first_at=?, last_at=? WHERE key=?', ('2020-01-01T00:00:00+00:00', '2020-01-01T00:00:00+00:00', A))
        self.assertEqual(self.store.touch('claude', A_ID, False), A)
        again = self.store.get(A)
        self.assertEqual(len(self.store.list()), 1)
        self.assertEqual(again['first_at'], '2020-01-01T00:00:00+00:00')
        self.assertGreater(again['last_at'], again['first_at'])
        self.assertEqual(again['harness'], 'cli')  # An omitted harness keeps the earlier one.
        self.assertEqual(first['efforts'], {})

    def test_touch_records_efforts_with_join_time_once(self):
        self.store.touch('claude', A_ID, True, effort='E-1')
        joined = self.store.get(A)['efforts']['E-1']
        self.assertTrue(joined)
        time.sleep(1.1)
        self.store.touch('claude', A_ID, True, effort='E-1')
        self.store.touch('claude', A_ID, True, effort='E-2')
        efforts = self.store.get(A)['efforts']
        self.assertEqual(efforts['E-1'], joined)
        self.assertEqual(set(efforts), {'E-1', 'E-2'})

    def test_verified_is_sticky(self):
        self.store.touch('claude', A_ID, True)
        self.store.touch('claude', A_ID, False)
        self.assertEqual(self.store.get(A)['verified'], 1)
        self.store.touch('codex', B_ID, False)
        self.assertEqual(self.store.get(B)['verified'], 0)
        self.store.touch('codex', B_ID, True)
        self.assertEqual(self.store.get(B)['verified'], 1)

    def test_touch_rejects_bad_provider_and_empty_id(self):
        with self.assertRaises(sessions.SessionError):
            self.store.touch('gemini', A_ID, True)
        with self.assertRaises(sessions.SessionError):
            self.store.touch('claude', '', True)

    def test_harness_identity_reads_one_variable(self):
        self.assertIsNone(sessions.harness_identity())
        with identity('codex', B_ID):
            me = sessions.harness_identity()
            self.assertEqual((me['provider'], me['key'], me['variable']), ('codex', B, 'CODEX_THREAD_ID'))
        with identity('claude', A_ID):
            me = sessions.harness_identity()
            self.assertEqual((me['provider'], me['key']), ('claude', A))
        with mock.patch.dict(os.environ, {'CLAUDE_SESSION_ID': 'short'}, clear=False):
            self.assertIsNone(sessions.harness_identity())  # Not a valid session ID.


class Resolution(StoreCase):
    def setUp(self):
        super().setUp()
        self.sessions3()

    def test_full_key_provider_prefix_and_bare_prefix(self):
        self.assertEqual(self.store.resolve(A), A)
        self.assertEqual(self.store.resolve('codex:bbbbbbbb-22'), B)
        self.assertEqual(self.store.resolve('bbbbbbbb-2'), B)
        self.assertEqual(self.store.resolve('  ' + B_ID + '  '), B)

    def test_alias_and_exact_label(self):
        self.store.add_alias(A, 'local_desktop_alias_1')
        self.assertEqual(self.store.resolve('local_desktop_alias_1'), A)
        self.store.set_label(B, 'reviewer')
        self.assertEqual(self.store.resolve('reviewer'), B)
        with self.assertRaises(sessions.SessionError):
            self.store.resolve('review')  # Labels match exactly, and are too short to be an ID prefix.

    def test_ambiguous_and_unknown_raise(self):
        with self.assertRaises(sessions.SessionError) as caught:
            self.store.resolve('claude:')  # Nothing after the provider.
        self.store.touch('claude', 'aaaaaaaa-9999-4999-8999-999999999999', True)
        with self.assertRaises(sessions.SessionError) as caught:
            self.store.resolve('aaaaaaaa')
        self.assertIn('matches 2 sessions', str(caught.exception))
        with self.assertRaises(sessions.SessionError):
            self.store.resolve('zzzzzzzz')
        with self.assertRaises(sessions.SessionError):
            self.store.resolve('')

    def test_short_prefix_does_not_match(self):
        with self.assertRaises(sessions.SessionError):
            self.store.resolve('bbbbb')  # Fewer than six characters.

    def test_wildcard_characters_are_literal(self):
        with self.assertRaises(sessions.SessionError):
            self.store.resolve('%%%%%%%')
        with self.assertRaises(sessions.SessionError):
            self.store.resolve('______')


class Aliases(StoreCase):
    def setUp(self):
        super().setUp()
        self.sessions3()

    def test_alias_owned_by_another_session_rejected(self):
        self.store.add_alias(A, 'shared_alias_01')
        with self.assertRaises(sessions.SessionError) as caught:
            self.store.add_alias(B, 'shared_alias_01')
        self.assertIn('already belongs', str(caught.exception))
        self.store.add_alias(A, 'shared_alias_01')  # Re-adding to the owner is harmless.
        self.assertEqual(self.store.get(A)['aliases'], ['shared_alias_01'])

    def test_alias_equal_to_another_sessions_id_rejected(self):
        with self.assertRaises(sessions.SessionError) as caught:
            self.store.add_alias(A, B_ID)
        self.assertIn('already names another session', str(caught.exception))

    def test_alias_format_and_unknown_session(self):
        with self.assertRaises(sessions.SessionError):
            self.store.add_alias(A, 'x y')
        with self.assertRaises(sessions.SessionError):
            self.store.add_alias('claude:nonexistent-session', 'valid_alias_01')

    def test_label_validation(self):
        with self.assertRaises(sessions.SessionError):
            self.store.set_label(A, '   ')
        with self.assertRaises(sessions.SessionError):
            self.store.set_label(A, 'x' * 81)
        self.store.set_label(A, 'planner')
        self.assertEqual(self.store.get(A)['label'], 'planner')


class Links(StoreCase):
    def setUp(self):
        super().setUp()
        self.sessions3()

    def test_rejects_unknown_kind_self_link_and_unknown_session(self):
        with self.assertRaises(sessions.SessionError):
            self.store.link(A, B, 'friends-with')
        with self.assertRaises(sessions.SessionError):
            self.store.link(A, A, 'related')
        with self.assertRaises(sessions.SessionError):
            self.store.link(A, 'codex:ffffffff-ffff', 'related')
        with self.assertRaises(sessions.SessionError):
            self.store.link('codex:ffffffff-ffff', A, 'related')
        self.assertEqual(self.store.links(), [])

    def test_duplicate_link_updates_note_not_row(self):
        first = self.store.link(A, B, 'spawned', 'first note')
        second = self.store.link(A, B, 'spawned', 'second note')
        self.assertEqual(first, second)
        rows = self.store.links()
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0]['note'], 'second note')
        self.store.link(A, B, 'spawned')  # No note keeps the existing one.
        self.assertEqual(self.store.links()[0]['note'], 'second note')
        self.store.link(A, B, 'reviews')  # A different kind is a different link.
        self.assertEqual(len(self.store.links()), 2)

    def test_links_filter_by_session_and_unlink(self):
        one = self.store.link(A, B, 'spawned')
        self.store.link(B, C, 'blocked-on')
        self.assertEqual([r['id'] for r in self.store.links(A)], [one])
        self.assertEqual(len(self.store.links(B)), 2)
        self.store.unlink(one)
        self.assertEqual(len(self.store.links()), 1)

    def test_unlink_missing_raises(self):
        with self.assertRaises(sessions.SessionError):
            self.store.unlink(999)


class Mailbox(StoreCase):
    def setUp(self):
        super().setUp()
        self.sessions3()

    def test_direct_message_reaches_only_its_target(self):
        self.store.send(A, 'session', True, 'session', B, 'hello')
        self.assertEqual([m['body'] for m in self.store.inbox(B)], ['hello'])
        self.assertEqual(self.store.inbox(A), [])
        self.assertEqual(self.store.inbox(C), [])

    def test_effort_message_reaches_joined_and_watching_only(self):
        self.store.touch('claude', A_ID, True, effort='E-1')  # Sender joined.
        self.store.touch('codex', B_ID, True, effort='E-1')  # Worked on it.
        self.store.watch(C, 'E-1')  # Watching.
        self.store.touch('claude', 'dddddddd-4444', True)  # Unrelated.
        self.store.touch('claude', 'eeeeeeee-5555', True, effort='E-OTHER')
        self.store.send(A, 'session', True, 'effort', 'E-1', 'status?')
        self.assertEqual([m['body'] for m in self.store.inbox(B)], ['status?'])
        self.assertEqual([m['body'] for m in self.store.inbox(C)], ['status?'])
        self.assertEqual(self.store.inbox(A), [])  # Not the sender.
        self.assertEqual(self.store.inbox('claude:dddddddd-4444'), [])
        self.assertEqual(self.store.inbox('claude:eeeeeeee-5555'), [])

    # Suspected bug (sessions.py Store.watch, ~line 171): watching an effort also records it in `efforts`
    # (the join time), and unwatching only edits `watching`, so a session that merely watched an effort keeps
    # receiving its messages after `unwatch`. The CLI help says "Stop watching an effort".
    def test_unwatch_stops_delivery(self):
        self.store.watch(C, 'E-1')
        self.store.watch(C, 'E-1', on=False)
        self.assertEqual(self.store.get(C)['watching'], [])
        self.store.send(A, 'session', True, 'effort', 'E-1', 'x')
        self.assertEqual(self.store.inbox(C), [])

    def test_broadcast_reaches_everyone_but_sender(self):
        self.store.send(A, 'session', True, 'all', None, 'everyone')
        self.assertEqual(self.store.inbox(A), [])
        self.assertEqual(len(self.store.inbox(B)), 1)
        self.assertEqual(len(self.store.inbox(C)), 1)

    def test_read_state_is_per_reader(self):
        self.store.send(A, 'session', True, 'all', None, 'everyone')
        self.assertEqual(self.store.unread_count(B), 1)
        self.assertEqual(len(self.store.inbox(B)), 1)
        self.assertEqual(self.store.unread_count(B), 0)
        self.assertEqual(self.store.inbox(B), [])
        self.assertEqual(self.store.unread_count(C), 1)
        self.assertEqual(len(self.store.inbox(C)), 1)
        again = self.store.inbox(B, include_read=True)
        self.assertEqual(len(again), 1)
        self.assertTrue(again[0]['read'])
        self.assertEqual(set(again[0]['read_by']), {B, C})

    def test_inbox_without_mark_leaves_unread(self):
        self.store.send(A, 'session', True, 'session', B, 'peek')
        self.assertEqual(len(self.store.inbox(B, mark=False)), 1)
        self.assertEqual(self.store.unread_count(B), 1)
        self.assertEqual(len(self.store.inbox(B)), 1)
        self.assertEqual(self.store.unread_count(B), 0)

    def test_invalid_messages_rejected(self):
        for body in ('', '   \n', None):
            with self.assertRaises(sessions.SessionError):
                self.store.send(A, 'session', True, 'session', B, body)
        with self.assertRaises(sessions.SessionError):
            self.store.send(A, 'session', True, 'session', B, 'x' * (sessions.MAX_BODY + 1))
        self.store.send(A, 'session', True, 'session', B, 'x' * sessions.MAX_BODY)  # The limit itself is fine.
        with self.assertRaises(sessions.SessionError):
            self.store.send(A, 'session', True, 'session', A, 'to myself')
        with self.assertRaises(sessions.SessionError):
            self.store.send(A, 'session', True, 'session', 'claude:unknown-session', 'nobody')
        with self.assertRaises(sessions.SessionError):
            self.store.send(A, 'robot', True, 'session', B, 'bad sender')
        with self.assertRaises(sessions.SessionError):
            self.store.send(A, 'session', True, 'planet', B, 'bad target')
        with self.assertRaises(sessions.SessionError):
            self.store.send(A, 'session', True, 'session', B, 'bad reply', reply_to=12345)

    def test_subject_is_trimmed_and_reply_inherits_effort(self):
        first = self.store.send(A, 'session', True, 'effort', 'E-9', 'q', subject='s' * 500)
        self.assertEqual(len(self.store.thread('E-9')[0]['subject']), sessions.MAX_SUBJECT)
        reply = self.store.send(B, 'session', True, 'session', A, 'a', reply_to=first)
        message = [m for m in self.store.thread('E-9') if m['id'] == reply][0]
        self.assertEqual((message['effort'], message['reply_to']), ('E-9', first))

    def test_thread_and_counts(self):
        self.store.send(A, 'session', True, 'effort', 'E-1', 'one')
        self.store.send('user', 'user', True, 'session', B, 'direct about it', effort='E-1')
        self.store.send(A, 'session', True, 'effort', 'E-2', 'two')
        self.store.send(A, 'session', True, 'all', None, 'broadcast')
        self.assertEqual([m['body'] for m in self.store.thread('E-1')], ['one', 'direct about it'])
        self.assertEqual(self.store.thread_counts(), {'E-1': 2, 'E-2': 1})
        self.assertEqual(self.store.thread('E-none'), [])

    def test_formatting(self):
        self.store.set_label(A, 'planner')
        message_id = self.store.send(A, 'session', True, 'session', B, 'line one\nline two', subject='Subj')
        text = sessions.format_message(self.store.inbox(B)[0], self.store)
        self.assertIn(f'#{message_id}', text)
        self.assertIn('planner', text)
        self.assertIn('Subject: Subj', text)
        self.assertIn('  line two', text)
        self.store.touch('claude', 'ffffffff-6666-6666', False)
        unverified = self.store.send('claude:ffffffff-6666-6666', 'session', False, 'session', B, 'who am i')
        shown = [m for m in self.store.inbox(B, include_read=True) if m['id'] == unverified][0]
        self.assertIn('[UNVERIFIED]', sessions.format_message(shown, self.store))


class CatchUp(StoreCase):
    def test_joining_session_sees_recent_but_not_old_effort_messages(self):
        self.store.touch('claude', A_ID, True, effort='E-1')
        old = self.store.send(A, 'session', True, 'effort', 'E-1', 'old')
        recent = self.store.send(A, 'session', True, 'effort', 'E-1', 'recent')
        self.age(old, 5)
        self.age(recent, 2)
        self.store.touch('codex', B_ID, True, effort='E-1')
        self.assertEqual([m['body'] for m in self.store.inbox(B)], ['recent'])

    def test_watch_catch_up_uses_the_same_window(self):
        self.store.touch('claude', A_ID, True)
        old = self.store.send(A, 'session', True, 'effort', 'E-1', 'old')
        recent = self.store.send(A, 'session', True, 'effort', 'E-1', 'recent')
        self.age(old, 4)
        self.age(recent, 1)
        self.store.touch('codex', B_ID, True)
        self.store.watch(B, 'E-1')
        self.assertEqual([m['body'] for m in self.store.inbox(B)], ['recent'])

    def test_old_broadcast_is_hidden_from_a_new_session(self):
        self.store.touch('claude', A_ID, True)
        old = self.store.send(A, 'session', True, 'all', None, 'old broadcast')
        self.age(old, 10)
        self.store.touch('codex', B_ID, True)
        self.assertEqual(self.store.inbox(B), [])


class Waiting(StoreCase):
    def setUp(self):
        super().setUp()
        self.sessions3()

    def test_wait_returns_promptly_when_a_message_exists(self):
        self.store.send(A, 'session', True, 'session', B, 'ready')
        started = time.monotonic()
        self.assertEqual(self.store.wait(B, 5), 1)
        self.assertLess(time.monotonic() - started, 1.5)
        self.assertEqual(self.store.unread_count(B), 1)  # Waiting does not mark read.

    def test_wait_times_out_with_zero(self):
        started = time.monotonic()
        self.assertEqual(self.store.wait(B, 0.3, interval=0.05), 0)
        elapsed = time.monotonic() - started
        self.assertGreaterEqual(elapsed, 0.25)
        self.assertLess(elapsed, 2)

    def test_wait_sees_a_message_that_arrives_meanwhile(self):
        def deliver():
            other = sessions.Store(self.store_dir)  # SQLite connections stay in the thread that made them.
            try:
                other.send(A, 'session', True, 'session', B, 'late')
            finally:
                other.close()
        timer = threading.Timer(0.3, deliver)
        timer.start()
        self.addCleanup(timer.join)
        self.assertEqual(self.store.wait(B, 5, interval=0.05), 1)


LONG_AGO = '2000-01-01T00:00:00+00:00'


def hours_ago(hours):
    return (dt.datetime.now(dt.timezone.utc) - dt.timedelta(hours=hours)).isoformat(timespec='seconds')


class Conversations(StoreCase):
    def setUp(self):
        super().setUp()
        self.sessions3()

    def mixed(self):
        """One message of each routing: direct, direct about an effort, effort, broadcast, for the user, and a direct reply."""
        return [self.store.send(A, 'session', True, 'session', B, 'hi B'),
                self.store.send(B, 'session', True, 'session', A, 'about E-1', effort='E-1'),
                self.store.send(A, 'session', True, 'effort', 'E-1', 'status'),
                self.store.send(C, 'session', True, 'all', None, 'everyone'),
                self.store.send(A, 'session', True, 'user', None, 'for you', effort='E-2'),
                self.store.send(B, 'session', True, 'session', A, 'hi A')]

    def ids(self, **options):
        return [c['id'] for c in self.store.conversations(LONG_AGO, **options)['conversations']]

    def test_grouping_counts_and_order(self):
        sent = self.mixed()
        direct = f'direct:{A}~{B}'
        result = self.store.conversations(LONG_AGO)
        self.assertIsNone(result['next'])
        rows = {c['id']: c for c in result['conversations']}
        self.assertEqual(self.ids(), [direct, 'effort:E-2', 'broadcast', 'effort:E-1'])
        self.assertEqual({k: (c['kind'], c['count'], c['last_id'], c['unacknowledged']) for k, c in rows.items()},
                         {direct: ('direct', 2, sent[5], 2), 'effort:E-2': ('effort', 1, sent[4], 0),
                          'broadcast': ('broadcast', 1, sent[3], 0), 'effort:E-1': ('effort', 2, sent[2], 1)})
        self.assertEqual((rows[direct]['sessions'], rows[direct]['effort']), ([A, B], None))
        self.assertEqual((rows['effort:E-1']['effort'], rows['effort:E-1']['sessions']), ('E-1', []))
        self.assertEqual((rows['broadcast']['effort'], rows['broadcast']['sessions']), (None, []))
        last = rows[direct]['last']
        self.assertEqual((last['id'], last['sender'], last['to_kind'], last['to_value'], last['snippet'], last['length']), (sent[5], B, 'session', A, 'hi A', 4))
        self.assertNotIn('body', last)
        self.assertEqual(self.store.delivery_summary(LONG_AGO, hours_ago(24)),
                         {'total': 6, 'recent': 6, 'unacknowledged': 3, 'gone': 0, 'no_effort': 3, 'conversations': 4})

    def test_unacknowledged_counts_only_session_mail_and_drops_on_a_marking_inbox(self):
        self.store.send(A, 'session', True, 'session', B, 'to B')
        self.store.send(A, 'session', True, 'effort', 'E-1', 'to the effort')
        self.store.send(A, 'session', True, 'all', None, 'to all')
        self.assertEqual(self.store.delivery_summary(LONG_AGO, hours_ago(24))['unacknowledged'], 1)
        self.store.inbox(B, mark=False)
        self.assertEqual(self.store.delivery_summary(LONG_AGO, hours_ago(24))['unacknowledged'], 1)
        self.store.inbox(B)
        self.assertEqual(self.store.delivery_summary(LONG_AGO, hours_ago(24))['unacknowledged'], 0)
        self.assertEqual([c['unacknowledged'] for c in self.store.conversations(LONG_AGO)['conversations']], [0, 0, 0])
        message = self.store.conversation(f'direct:{A}~{B}', LONG_AGO)['messages'][0]
        self.assertEqual((message['acknowledged'], message['gone'], message['read_by']), (True, False, [B]))

    def test_gone_needs_the_recipient_unseen_since_the_cutoff(self):
        self.store.send(A, 'session', True, 'session', B, 'to B')
        self.store.send(A, 'session', True, 'session', C, 'to C')
        self.store.db.execute('UPDATE sessions SET last_at=? WHERE key=?', (hours_ago(10), B))
        cutoff = hours_ago(3)
        self.assertEqual(self.store.delivery_summary(cutoff, hours_ago(24))['gone'], 1)
        self.assertEqual(self.store.delivery_summary(hours_ago(12), hours_ago(24))['gone'], 0)
        self.assertEqual([c['id'] for c in self.store.conversations(cutoff, only='gone')['conversations']], [f'direct:{A}~{B}'])
        message = self.store.conversation(f'direct:{A}~{B}', cutoff)['messages'][0]
        self.assertEqual((message['acknowledged'], message['gone']), (False, True))
        self.assertFalse(self.store.conversation(f'direct:{A}~{C}', cutoff)['messages'][0]['gone'])
        self.store.inbox(B)
        self.assertEqual(self.store.delivery_summary(cutoff, hours_ago(24))['gone'], 0)

    def test_filters_and_session_filter(self):
        self.mixed()
        direct = f'direct:{A}~{B}'
        self.assertEqual(self.ids(only='direct'), [direct])
        self.assertEqual(self.ids(only='effort'), ['effort:E-2', 'effort:E-1'])
        self.assertEqual(self.ids(only='broadcast'), ['broadcast'])
        self.assertEqual(self.ids(only='user'), ['effort:E-2'])
        self.assertEqual(self.ids(only='unacknowledged'), [direct, 'effort:E-1'])
        self.assertEqual(self.ids(only='no-effort'), [direct, 'broadcast'])
        self.assertEqual(self.ids(session=C), ['broadcast'])
        self.assertEqual(self.ids(session=B), [direct, 'effort:E-1'])
        self.assertEqual(self.ids(session=B, only='effort'), ['effort:E-1'])
        whole = self.store.conversations(LONG_AGO, only='direct')['conversations'][0]
        self.assertEqual(whole['count'], 2)  # A filter selects whole conversations.
        for bad in ('unread', 'all', 'DIRECT'):
            with self.assertRaises(sessions.SessionError):
                self.store.conversations(LONG_AGO, only=bad)

    def test_keyset_pagination_is_stable_when_mail_arrives(self):
        for n in range(1, 6):
            self.store.send(A, 'session', True, 'effort', f'E-{n}', f'n{n}')
        first = self.store.conversations(LONG_AGO, limit=2)
        self.assertEqual([c['id'] for c in first['conversations']], ['effort:E-5', 'effort:E-4'])
        self.store.send(A, 'session', True, 'effort', 'E-9', 'late')
        second = self.store.conversations(LONG_AGO, limit=2, before=first['next'])
        self.assertEqual([c['id'] for c in second['conversations']], ['effort:E-3', 'effort:E-2'])
        third = self.store.conversations(LONG_AGO, limit=2, before=second['next'])
        self.assertEqual(([c['id'] for c in third['conversations']], third['next']), (['effort:E-1'], None))
        self.assertEqual(len(self.store.conversations(LONG_AGO, limit=0)['conversations']), 1)
        self.assertEqual(len(self.store.conversations(LONG_AGO, limit=1000)['conversations']), 6)

    def test_conversation_pages_oldest_first(self):
        sent = [self.store.send(A, 'session', True, 'effort', 'E-1', f'm{n}') for n in range(5)]
        page = self.store.conversation('effort:E-1', LONG_AGO, limit=2)
        self.assertEqual(([m['id'] for m in page['messages']], page['next']), (sent[3:], sent[3]))
        self.assertEqual((page['conversation']['count'], page['conversation']['kind']), (5, 'effort'))
        self.assertNotIn('last', page['conversation'])
        self.assertEqual(page['messages'][0]['body'], 'm3')
        self.assertIsNone(page['messages'][0]['acknowledged'])
        page = self.store.conversation('effort:E-1', LONG_AGO, limit=2, before=page['next'])
        self.assertEqual(([m['id'] for m in page['messages']], page['next']), (sent[1:3], sent[1]))
        page = self.store.conversation('effort:E-1', LONG_AGO, limit=2, before=page['next'])
        self.assertEqual(([m['id'] for m in page['messages']], page['next']), (sent[:1], None))

    def test_malformed_or_unknown_conversation_ids_raise(self):
        self.mixed()
        for bad in ('', None, 'effort:', "effort:E-1' OR 1=1 --", 'effort:E-1~x', f'direct:{B}~{A}', f'direct:{A}', f'direct:{A}~{A}',
                    f'direct:{A}~user', f'direct:gemini:{A_ID}~{B}', 'broadcast:x', 'Broadcast', 'effort:E-NONE', f'direct:{A}~{C}'):
            with self.assertRaises(sessions.SessionError, msg=bad) as caught:
                self.store.conversation(bad, LONG_AGO)
            self.assertEqual(str(caught.exception), 'Unknown conversation')

    def test_snippet_is_short_and_length_is_the_full_body(self):
        body = ('word\n\n   ' * 3000)[:sessions.MAX_BODY - 1] + 'x'
        self.store.send(A, 'session', True, 'session', B, body)
        last = self.store.conversations(LONG_AGO)['conversations'][0]['last']
        self.assertEqual(last['length'], sessions.MAX_BODY)
        self.assertLessEqual(len(last['snippet']), 200)
        self.assertTrue(last['snippet'].startswith('word word word'))

    def test_reading_conversations_never_writes(self):
        self.mixed()
        before = [list(map(tuple, self.store.db.execute(f'SELECT * FROM {t}'))) for t in ('messages', 'reads', 'sessions')]
        for conversation in self.store.conversations(LONG_AGO)['conversations']:
            self.store.conversation(conversation['id'], hours_ago(3))
        self.store.delivery_summary(hours_ago(3), hours_ago(24))
        self.store.traffic(hours_ago(3))
        self.store.traffic(hours_ago(3), since=hours_ago(1), limit=1)
        self.assertEqual(before, [list(map(tuple, self.store.db.execute(f'SELECT * FROM {t}'))) for t in ('messages', 'reads', 'sessions')])

    def flows(self, **options):
        result = self.store.traffic(LONG_AGO, **options)
        return {(f['conversation'], f['source'], f['target']): (f['kind'], f['count'], f['unacknowledged'], f['gone']) for f in result['flows']}

    def test_traffic_lines_follow_the_address_and_carry_the_conversation(self):
        self.mixed()
        self.store.send(A, 'session', True, 'session', B, 'again')
        self.store.send('user', 'user', True, 'session', B, 'from you', effort='E-1')
        self.store.send('user', 'user', True, 'all', None, 'from you to all')
        # A to-user row without an effort predates Store.send's check; it stays in the broadcast conversation.
        self.store.db.execute("INSERT INTO messages(at,sender,sender_kind,verified,to_kind,body) VALUES(?,?,'session',1,'user','old')", (sessions.now(), C))
        direct = f'direct:{A}~{B}'
        self.assertEqual(self.flows(), {
            (direct, A, B): ('direct', 2, 2, 0), (direct, B, A): ('direct', 1, 1, 0),
            # Addressed to one session but about an effort: a line to that session that opens the effort's thread.
            ('effort:E-1', B, A): ('effort', 1, 1, 0), ('effort:E-1', 'user', B): ('effort', 1, 1, 0),
            ('effort:E-1', A, 'effort:E-1'): ('effort', 1, 0, 0), ('effort:E-2', A, 'user'): ('effort', 1, 0, 0),
            ('broadcast', C, 'all'): ('broadcast', 1, 0, 0), ('broadcast', 'user', 'all'): ('broadcast', 1, 0, 0),
            ('broadcast', C, 'user'): ('broadcast', 1, 0, 0)})
        result = self.store.traffic(LONG_AGO)
        self.assertEqual([(f['source'], f['target']) for f in result['flows'][:1]], [(A, B)])  # Busiest first.
        self.assertEqual((result['total'], result['truncated']), (9, False))
        nodes = {n['id']: (n['kind'], n['sent'], n['received'], n['known']) for n in result['nodes']}
        self.assertEqual(nodes, {A: ('session', 4, 2, True), B: ('session', 2, 3, True), C: ('session', 2, 0, True),
                                 'user': ('user', 2, 2, False), 'all': ('all', 0, 2, False), 'effort:E-1': ('effort', 0, 1, False)})
        self.assertEqual([n['id'] for n in result['nodes']], sorted(nodes))

    def test_traffic_window_and_limit(self):
        old = self.store.send(A, 'session', True, 'session', B, 'last week')
        self.age(old, 7)
        for _ in range(3):
            self.store.send(A, 'session', True, 'effort', 'E-1', 'busy')
        self.store.send(C, 'session', True, 'all', None, 'quiet')
        self.assertEqual(set(self.flows()), {(f'direct:{A}~{B}', A, B), ('effort:E-1', A, 'effort:E-1'), ('broadcast', C, 'all')})
        self.assertEqual(set(self.flows(since=hours_ago(24))), {('effort:E-1', A, 'effort:E-1'), ('broadcast', C, 'all')})
        page = self.store.traffic(LONG_AGO, limit=1)
        self.assertEqual(([(f['source'], f['target'], f['count']) for f in page['flows']], page['total'], page['truncated']), ([(A, 'effort:E-1', 3)], 3, True))
        self.assertEqual({n['id'] for n in page['nodes']}, {A, 'effort:E-1'})  # Only the nodes the returned flows touch.
        self.assertEqual(len(self.store.traffic(LONG_AGO, limit=0)['flows']), 1)
        self.assertEqual(len(self.store.traffic(LONG_AGO, limit=5000)['flows']), 3)
        self.assertEqual(self.store.traffic(LONG_AGO, since=hours_ago(-1)), {'flows': [], 'nodes': [], 'total': 0, 'truncated': False})

    def test_traffic_nodes_say_gone_and_known_and_carry_no_text(self):
        stranger = 'claude:' + 'd' * 36
        self.store.send(A, 'session', True, 'session', B, 'secret direct', subject='secret subject')
        self.store.send(stranger, 'session', False, 'session', A, 'secret from nowhere')
        self.store.send(A, 'session', True, 'effort', 'E-1', 'secret effort')
        self.store.db.execute('UPDATE sessions SET last_at=? WHERE key=?', (hours_ago(10), B))
        result = self.store.traffic(hours_ago(3))
        nodes = {n['id']: (n['known'], n['gone']) for n in result['nodes']}
        self.assertEqual(nodes, {A: (True, False), B: (True, True), stranger: (False, False), 'effort:E-1': (False, False)})
        self.assertEqual({(f['source'], f['gone']) for f in result['flows']}, {(A, 1), (stranger, 0), (A, 0)})
        self.assertNotIn('secret', json.dumps(result))
        for item in [result, *result['flows'], *result['nodes']]:
            self.assertFalse({'subject', 'snippet', 'body'} & set(item), item)


class Cli(Scratch):
    def setUp(self):
        super().setUp()
        self.workspace = self.root / 'workspace'
        self.workspace.mkdir()
        env = {**os.environ, 'GIT_AUTHOR_NAME': 't', 'GIT_AUTHOR_EMAIL': 't@example.com',
               'GIT_COMMITTER_NAME': 't', 'GIT_COMMITTER_EMAIL': 't@example.com'}
        for command in (['init', '-q'], ['add', '-A'], ['commit', '-q', '--allow-empty', '-m', 'init']):
            subprocess.run(['git', *command], cwd=self.workspace, env=env, check=True, capture_output=True)
        self.ops = 0
        with identity('claude', A_ID):
            code, out, err = self.run_cli('create', '--op-id', self.op(), '--agent', 'claude', '--session', 'a-label',
                                          '--workspace', str(self.workspace), '--json', '--data', self.data_file(
                                              {'title': 'Mailbox', 'request': 'r', 'outcome': 'o', 'criteria': ['c1'], 'next': 'n'}))
        self.assertEqual(code, 0, err)
        self.doc = json.loads(out)['effort']
        self.effort_id = self.doc['id']

    def op(self):
        self.ops += 1
        return f'op-mailbox-{self.ops:04d}-xx'

    def data_file(self, data):
        path = self.root / f'data{self.ops}.json'
        path.write_text(json.dumps(data))
        return str(path)

    def run_cli(self, *argv):
        out, err = io.StringIO(), io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            code = effort.main(['--store', str(self.store_dir), *argv])
        return code, out.getvalue(), err.getvalue()

    def as_session(self, provider, session_id, *argv):
        with identity(provider, session_id):
            return self.run_cli(*argv)

    def store(self):
        store = sessions.Store(self.store_dir)
        self.addCleanup(store.close)
        return store

    def test_session_a_is_registered_by_create(self):
        session = self.store().get(A)
        self.assertIn(self.effort_id, session['efforts'])
        self.assertEqual(session['verified'], 1)

    def test_watch_send_inbox_flow(self):
        code, out, err = self.as_session('codex', B_ID, 'session', 'watch', self.effort_id)
        self.assertEqual(code, 0, err)
        code, out, err = self.as_session('claude', A_ID, 'send', '--effort', self.effort_id, '--subject', 'Heads up', '--body', 'tests are red')
        self.assertEqual(code, 0, err)
        self.assertIn('Sent #1', out)
        code, out, _ = self.as_session('codex', B_ID, 'inbox')
        self.assertEqual(code, 0)
        self.assertIn(sessions.NOTICE, out)
        self.assertIn('tests are red', out)
        self.assertIn('Subject: Heads up', out)
        code, out, _ = self.as_session('codex', B_ID, 'inbox')
        self.assertEqual((code, out.strip()), (0, 'No unread messages.'))
        code, out, _ = self.as_session('codex', B_ID, 'inbox', '--all')
        self.assertIn('tests are red', out)
        # The sender does not receive its own message.
        self.assertIn('No unread messages.', self.as_session('claude', A_ID, 'inbox')[1])

    def test_peek_does_not_mark_read_and_json_output(self):
        self.as_session('codex', B_ID, 'session', 'watch', self.effort_id)
        self.as_session('claude', A_ID, 'send', '--effort', self.effort_id, '--body', 'peekaboo')
        code, out, _ = self.as_session('codex', B_ID, 'inbox', '--peek', '--json')
        data = json.loads(out)
        self.assertEqual((code, data['session'], [m['body'] for m in data['messages']]), (0, B, ['peekaboo']))
        self.assertEqual(data['notice'], sessions.NOTICE)
        self.assertEqual(self.store().unread_count(B), 1)

    def test_reply_to_routes_back_to_the_original_sender(self):
        self.as_session('codex', B_ID, 'session', 'watch', self.effort_id)
        self.as_session('claude', A_ID, 'send', '--effort', self.effort_id, '--body', 'question')
        code, out, err = self.as_session('codex', B_ID, 'send', '--reply-to', '1', '--body', 'answer')
        self.assertEqual(code, 0, err)
        self.assertIn(f'Sent #2 to {A}', out)
        code, out, _ = self.as_session('claude', A_ID, 'inbox')
        self.assertIn('answer', out)
        self.assertIn('reply to #1', out)
        message = self.store().db.execute('SELECT * FROM messages WHERE id=2').fetchone()
        self.assertEqual((message['to_kind'], message['to_value']), ('session', A))

    def test_reply_to_your_own_message_goes_to_its_effort(self):
        self.as_session('claude', A_ID, 'send', '--effort', self.effort_id, '--body', 'first')
        code, out, err = self.as_session('claude', A_ID, 'send', '--reply-to', '1', '--body', 'follow-up')
        self.assertEqual(code, 0, err)
        message = self.store().db.execute('SELECT * FROM messages WHERE id=2').fetchone()
        self.assertEqual((message['to_kind'], message['to_value']), ('effort', self.effort_id))

    def test_send_without_identity_is_refused(self):
        code, out, err = self.run_cli('send', '--effort', self.effort_id, '--body', 'anonymous')
        self.assertEqual(code, 2)
        self.assertIn('needs one agent session', err)
        self.assertEqual(self.store().db.execute('SELECT COUNT(*) FROM messages').fetchone()[0], 0)

    def test_send_requires_a_destination_and_a_known_effort(self):
        code, _, err = self.as_session('claude', A_ID, 'send', '--body', 'nowhere')
        self.assertEqual(code, 2)
        self.assertIn('Choose', err)
        code, _, err = self.as_session('claude', A_ID, 'send', '--effort', 'E-NOSUCHEFFORT', '--body', 'x')
        self.assertEqual(code, 2)
        self.assertIn('Unknown effort', err)

    def test_direct_send_by_prefix_label_and_empty_body(self):
        self.as_session('codex', B_ID, 'session', 'whoami')
        self.as_session('codex', B_ID, 'session', 'label', 'reviewer')
        code, out, err = self.as_session('claude', A_ID, 'send', '--to', 'reviewer', '--body', 'by label')
        self.assertEqual(code, 0, err)
        code, out, err = self.as_session('claude', A_ID, 'send', '--to', 'bbbbbbbb-2', '--body', 'by prefix')
        self.assertEqual(code, 0, err)
        self.assertEqual(len(self.store().inbox(B, mark=False)), 2)
        code, _, err = self.as_session('claude', A_ID, 'send', '--to', 'reviewer', '--body', '  ')
        self.assertEqual(code, 2)
        self.assertIn('empty', err)

    def test_inbox_wait_times_out_with_exit_3(self):
        started = time.monotonic()
        code, out, _ = self.as_session('codex', B_ID, 'inbox', '--wait', '0.2')
        self.assertEqual(code, 3)
        self.assertIn('No unread messages.', out)
        self.assertLess(time.monotonic() - started, 3)

    def test_inbox_wait_returns_0_when_a_message_is_there(self):
        self.as_session('codex', B_ID, 'session', 'watch', self.effort_id)
        self.as_session('claude', A_ID, 'send', '--effort', self.effort_id, '--body', 'already here')
        code, out, _ = self.as_session('codex', B_ID, 'inbox', '--wait', '0.2')
        self.assertEqual(code, 0)
        self.assertIn('already here', out)

    def test_inbox_without_identity_fails(self):
        code, _, err = self.run_cli('inbox')
        self.assertEqual(code, 2)
        self.assertIn('No agent session', err)

    def test_resume_json_includes_unread_inbox(self):
        self.as_session('codex', B_ID, 'session', 'watch', self.effort_id)
        self.as_session('claude', A_ID, 'send', '--effort', self.effort_id, '--body', 'resume me')
        code, out, err = self.as_session('codex', B_ID, 'resume', self.effort_id, '--json')
        self.assertEqual(code, 0, err)
        inbox = json.loads(out)['inbox']
        self.assertEqual(inbox['unread'], 1)
        self.assertEqual(inbox['messages'][0]['body'], 'resume me')
        self.assertEqual(self.store().unread_count(B), 1)  # Resume only previews.

    def test_resume_text_has_an_inbox_block_and_resume_registers_the_session(self):
        self.as_session('claude', A_ID, 'send', '--effort', self.effort_id, '--body', 'for whoever joins')
        code, out, err = self.as_session('codex', B_ID, 'resume', self.effort_id)
        self.assertEqual(code, 0, err)
        self.assertIn('Inbox: 1 unread', out)
        self.assertIn('for whoever joins', out)
        self.assertIn(self.effort_id, self.store().get(B)['efforts'])

    def test_resume_without_identity_has_no_inbox(self):
        code, out, err = self.run_cli('resume', self.effort_id, '--json')
        self.assertEqual(code, 0, err)
        self.assertIsNone(json.loads(out)['inbox'])
        self.assertNotIn('Inbox:', self.run_cli('resume', self.effort_id)[1])

    def test_checkpoint_registers_the_writing_session_and_prints_unread(self):
        self.as_session('codex', B_ID, 'session', 'watch', self.effort_id)
        self.as_session('codex', B_ID, 'send', '--to', 'claude:' + A_ID[:12], '--body', 'ping A')
        code, out, err = self.as_session('claude', A_ID, 'checkpoint', self.effort_id, '--expect-revision', str(self.doc['revision']),
                                         '--op-id', self.op(), '--agent', 'claude', '--session', 'a-label',
                                         '--workspace', str(self.workspace),
                                         '--data', self.data_file({'summary': 'did a thing', 'next': 'do the next'}))
        self.assertEqual(code, 0, err)
        self.assertIn('ping A', out)
        self.assertIn('Inbox: 1 unread', out)
        session = self.store().get(A)
        self.assertIn(self.effort_id, session['efforts'])
        self.assertEqual(self.store().unread_count(A), 1)  # Printing is not reading.

    def test_checkpoint_json_includes_inbox_key_when_unread(self):
        self.as_session('codex', B_ID, 'session', 'watch', self.effort_id)
        self.as_session('codex', B_ID, 'send', '--to', A, '--body', 'ping A')
        code, out, err = self.as_session('claude', A_ID, 'checkpoint', self.effort_id, '--expect-revision', str(self.doc['revision']),
                                         '--op-id', self.op(), '--agent', 'claude', '--session', 'a-label', '--json',
                                         '--workspace', str(self.workspace),
                                         '--data', self.data_file({'summary': 's', 'next': 'n'}))
        self.assertEqual(code, 0, err)
        self.assertEqual(json.loads(out)['inbox']['unread'], 1)

    def test_a_session_that_never_ran_a_session_command_is_registered_by_writing(self):
        code, _, err = self.as_session('codex', B_ID, 'bind', self.effort_id, '--expect-revision', str(self.doc['revision']),
                                       '--op-id', self.op(), '--agent', 'codex', '--session', 'b-label', '--workspace', str(self.workspace))
        self.assertEqual(code, 0, err)
        self.assertIn(self.effort_id, self.store().get(B)['efforts'])

    def test_session_commands(self):
        code, out, err = self.as_session('claude', A_ID, 'session', 'whoami', '--json')
        self.assertEqual(code, 0, err)
        self.assertEqual(json.loads(out)['key'], A)
        self.assertIn('No agent session', self.run_cli('session', 'whoami')[2])
        self.assertEqual(self.as_session('claude', A_ID, 'session', 'label', 'planner')[0], 0)
        self.assertEqual(self.as_session('claude', A_ID, 'session', 'alias', 'desktop_alias_01')[0], 0)
        self.as_session('codex', B_ID, 'session', 'whoami')
        code, out, err = self.as_session('claude', A_ID, 'session', 'link', 'codex:' + B_ID[:10], '--kind', 'spawned', '--note', 'n')
        self.assertEqual((code, out.strip()), (0, 'Link #1 recorded.'), err)
        code, out, _ = self.as_session('claude', A_ID, 'session', 'links')
        self.assertIn(f'#1 {A} --spawned--> {B} · n', out)
        code, out, _ = self.run_cli('session', 'links', '--all', '--json')
        self.assertEqual(len(json.loads(out)), 1)
        code, out, _ = self.run_cli('session', 'list', '--effort', self.effort_id)
        self.assertIn('planner', out)
        self.assertNotIn(B, out)  # B has not joined the effort.
        self.assertEqual(self.run_cli('session', 'unlink', '1')[0], 0)
        self.assertEqual(self.run_cli('session', 'unlink', '1')[0], 2)
        self.assertEqual(self.as_session('claude', A_ID, 'session', 'link', B_ID[:10], '--kind', 'related', '--from', A)[0], 0)
        self.assertEqual(self.as_session('claude', A_ID, 'session', 'link', A_ID[:10], '--kind', 'related')[0], 2)  # Self-link.
        self.assertEqual(self.as_session('claude', A_ID, 'session', 'watch', 'E-NOSUCHEFFORT')[0], 2)

    def test_unknown_session_reference_is_an_error(self):
        code, _, err = self.as_session('claude', A_ID, 'send', '--to', 'nobody-here', '--body', 'x')
        self.assertEqual(code, 2)
        self.assertIn('No session matches', err)


class HttpBase(Scratch):
    settings = None

    def setUp(self):
        super().setUp()
        self.store = self.store_dir
        self.registry = effort.Registry(self.store)
        data = {'title': 'Mailbox effort', 'request': 'r', 'outcome': 'o', 'criteria': ['c1'], 'next': 'n'}
        result, _ = self.registry.mutate(None, 'create', data, None, 'create', 'claude', 's',
                                         lambda _: effort.create_document(data, self.root))
        self.doc = result['effort']
        self.effort_id = self.doc['id']
        self.mail = sessions.Store(self.store)
        self.mail.touch('claude', A_ID, True, effort=self.effort_id)
        self.mail.touch('codex', B_ID, True, effort=self.effort_id)
        self.mail.touch('claude', C_ID, True)
        settings = self.settings or dict(access.DEFAULT_SETTINGS)
        self.server = ui_server.Server(ui_server.Reader(self.store), 0, access.bind_address(settings), settings, restart=lambda: None)
        self.server.settings['port'] = self.server.server_port
        self.thread = threading.Thread(target=self.server.serve_forever, daemon=True)
        self.thread.start()

    def tearDown(self):
        self.server.shutdown()
        self.server.server_close()
        self.thread.join(timeout=2)
        self.mail.close()
        self.registry.db.close()
        super().tearDown()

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

    @property
    def messages_path(self):
        return f'/api/efforts/{self.effort_id}/messages'

    def mail_of_each_kind(self):
        self.mail.send(A, 'session', True, 'session', B, 'secret direct', subject='Direct subject')
        self.mail.send(A, 'session', True, 'effort', self.effort_id, 'effort body', subject='Effort subject')
        self.mail.send(C, 'session', True, 'all', None, 'secret broadcast')
        self.mail.send(B, 'session', True, 'session', A, 'direct about the effort', effort=self.effort_id)
        self.mail.inbox(B)  # Some read marks exist, so an unchanged table proves something.
        return {'direct': f'direct:{A}~{B}', 'effort': 'effort:' + self.effort_id, 'broadcast': 'broadcast'}

    def reads(self):
        return list(map(tuple, self.mail.db.execute('SELECT * FROM reads ORDER BY message_id, reader')))

    def read_everything(self, get):
        """Every conversation through both endpoints; returns the listing and each conversation by id."""
        status, _, listing = get('/api/messages')
        self.assertEqual(status, 200, listing)
        pages = {}
        for conversation in listing['conversations']:
            status, _, pages[conversation['id']] = get('/api/messages/conversation?id=' + quote(conversation['id']))
            self.assertEqual(status, 200, pages[conversation['id']])
        return listing, pages

    def assert_withheld_outside_efforts(self, listing, pages):
        for entry in listing['conversations']:
            hidden = entry['kind'] != 'effort'
            self.assertEqual(entry['withheld'], hidden)
            self.assertEqual(entry['last']['snippet'] is None, hidden)
            self.assertEqual(pages[entry['id']]['conversation']['withheld'], hidden)
            for message in pages[entry['id']]['messages']:
                self.assertEqual((message['withheld'], message['body'] is None, message['subject'] is None and hidden), (hidden, hidden, hidden))
                self.assertTrue(message['at'] and message['sender'] and message['to_kind'])  # Metadata stays.
            if hidden:
                self.assertNotIn('secret', json.dumps(pages[entry['id']]) + json.dumps(entry))
        self.assertEqual(pages['effort:' + self.effort_id]['messages'][0]['body'], 'effort body')


class OwnerHttp(HttpBase):
    def test_owner_posts_an_effort_message_the_sessions_receive(self):
        status, _, result = self.request(self.messages_path, 'POST', {'body': 'Please stop and summarize', 'subject': 'From me'})
        self.assertEqual(status, 200, result)
        self.assertEqual(result['messages'][-1]['id'], result['id'])
        status, _, thread = self.request(self.messages_path)
        self.assertEqual(status, 200)
        message = thread['messages'][0]
        self.assertEqual((message['sender_kind'], message['sender'], message['to_kind'], message['to_value']),
                         ('user', 'user', 'effort', self.effort_id))
        self.assertEqual(message['sender_label'], 'this Mac')
        self.assertEqual(thread['notice'], sessions.NOTICE)
        for key in (A, B):
            inbox = self.mail.inbox(key)
            self.assertEqual([m['body'] for m in inbox], ['Please stop and summarize'])
        self.assertEqual(self.mail.inbox(C), [])  # Not on this effort.
        self.assertIn('you (dashboard', sessions.format_message(thread['messages'][0], self.mail))

    def test_completion_hides_effort_mail_everywhere_and_reopen_restores_it(self):
        self.mail.send(A, 'session', True, 'session', B, 'secret direct')
        self.mail.send(C, 'session', True, 'all', None, 'secret broadcast')
        self.mail.send(A, 'session', True, 'effort', self.effort_id, 'Effort thread')
        self.mail.send(A, 'session', True, 'session', B, 'Effort direct', effort=self.effort_id)
        room = rooms.Rooms(self.mail).open(rooms.Actor.user(), self.effort_id, 'Effort room')
        room_id = room['id']
        self.mail.send(A, 'session', True, 'room', room_id, 'Room turn')
        cid = 'effort:' + self.effort_id
        room_cid = 'room:' + room_id
        before = self.request('/api/messages')[2]
        self.assertEqual(before['summary']['total'], 5)
        self.assertEqual(self.mail.unread_count(B), 4)

        def set_status(operation, status, revision):
            self.registry.mutate(self.effort_id, operation, {}, revision, operation, 'claude', 's',
                                 lambda doc: {**doc, 'status': status})

        set_status('finish', 'complete', 1)
        listing = self.request('/api/messages?limit=1')[2]
        self.assertEqual(listing['conversations'][0]['id'], 'broadcast')
        self.assertEqual(listing['summary']['total'], 2)
        flows = self.request('/api/messages/map')[2]['flows']
        self.assertEqual({f['conversation'] for f in flows}, {f'direct:{A}~{B}', 'broadcast'})
        for hidden in (cid, room_cid):
            self.assertNotEqual(self.request(f'/api/messages/conversation?id={hidden}')[0], 200)
        self.assertEqual(self.request(self.messages_path)[2]['messages'], [])
        self.assertEqual(self.request(self.messages_path, 'POST', {'body': 'Closed thread'})[0], 409)
        self.assertEqual(self.request('/api/sessions')[2]['threads'], {})
        self.assertEqual(self.mail.unread_count(B), 2)
        self.assertEqual([m['body'] for m in self.mail.inbox(B, mark=False)], ['secret direct', 'secret broadcast'])

        set_status('reopen', 'active', 2)
        self.assertEqual(self.request('/api/messages')[2]['summary']['total'], 5)
        self.assertEqual(self.request(f'/api/messages/conversation?id={room_cid}')[2]['messages'][0]['body'],
                         'Room turn')

    def test_to_session_addresses_one_session(self):
        status, _, result = self.request(self.messages_path, 'POST', {'body': 'just you', 'to_session': 'codex:' + B_ID[:10]})
        self.assertEqual(status, 200, result)
        self.assertEqual([m['body'] for m in self.mail.inbox(B)], ['just you'])
        self.assertEqual(self.mail.inbox(A), [])
        thread = self.request(self.messages_path)[2]['messages']
        self.assertEqual((thread[0]['to_kind'], thread[0]['to_value'], thread[0]['effort']), ('session', B, self.effort_id))

    def test_reply_to_a_session_message(self):
        first = self.mail.send(A, 'session', True, 'effort', self.effort_id, 'status?')
        status, _, result = self.request(self.messages_path, 'POST', {'body': 'thanks', 'to_session': A, 'reply_to': first})
        self.assertEqual(status, 200, result)
        self.assertEqual(self.mail.inbox(A)[0]['reply_to'], first)
        self.assertEqual(self.request(self.messages_path, 'POST', {'body': 'x', 'reply_to': 'one'})[0], 400)
        self.assertEqual(self.request(self.messages_path, 'POST', {'body': 'x', 'reply_to': True})[0], 400)
        self.assertEqual(self.request(self.messages_path, 'POST', {'body': 'x', 'reply_to': 9999})[0], 400)

    def test_bad_requests(self):
        self.assertEqual(self.request(self.messages_path, 'POST', {'body': ''})[0], 400)
        self.assertEqual(self.request(self.messages_path, 'POST', {'body': '   '})[0], 400)
        self.assertEqual(self.request(self.messages_path, 'POST', {})[0], 400)
        self.assertEqual(self.request(self.messages_path, 'POST', {'body': 'x' * (sessions.MAX_BODY + 1)})[0], 400)
        self.assertEqual(self.request(self.messages_path, 'POST', {'body': 'x', 'extra': 1})[0], 400)
        self.assertEqual(self.request(self.messages_path, 'POST', {'body': 'x', 'to_session': 'nobody-here'})[0], 400)
        self.assertEqual(self.request('/api/efforts/E-NOSUCHEFFORT/messages', 'POST', {'body': 'hi'})[0], 404)
        self.assertEqual(self.request('/api/efforts/E-NOSUCHEFFORT/messages')[0], 404)
        self.assertEqual(self.mail.thread_counts(), {})

    def test_missing_request_header_is_forbidden(self):
        status, _, _ = self.request(self.messages_path, 'POST', {'body': 'hi'}, headers={'Content-Type': 'application/json'})
        self.assertEqual(status, 403)
        self.assertEqual(self.mail.thread(self.effort_id), [])
        status, _, _ = self.request('/api/sessions/label', 'POST', {'session': A, 'label': 'x'}, headers={'Content-Type': 'application/json'})
        self.assertEqual(status, 403)

    def test_sessions_listing_and_link_label_round_trip(self):
        status, _, listing = self.request('/api/sessions')
        self.assertEqual(status, 200)
        self.assertEqual({s['key'] for s in listing['sessions']}, {A, B, C})
        self.assertEqual(listing['link_kinds'], sessions.LINK_KINDS)
        self.assertEqual(listing['links'], [])
        status, _, result = self.request('/api/sessions/links', 'POST', {'source': A, 'target': 'codex:' + B_ID[:10], 'kind': 'reviews', 'note': 'review pass'})
        self.assertEqual(status, 200, result)
        self.assertEqual([(l['source'], l['target'], l['kind'], l['note'], l['by']) for l in result['links']],
                         [(A, B, 'reviews', 'review pass', 'user:this Mac')])
        link_id = result['links'][0]['id']
        status, _, result = self.request('/api/sessions/label', 'POST', {'session': B_ID[:10], 'label': 'the reviewer'})
        self.assertEqual(status, 200, result)
        self.assertEqual({s['key']: s['label'] for s in result['sessions']}[B], 'the reviewer')
        self.assertEqual(self.request('/api/sessions')[2]['links'][0]['id'], link_id)
        status, _, result = self.request(f'/api/sessions/links/{link_id}/delete', 'POST', {})
        self.assertEqual(status, 200, result)
        self.assertEqual(result['links'], [])
        self.assertEqual(self.request('/api/sessions')[2]['links'], [])
        # Deleting again, bad kinds and self links are rejected.
        self.assertEqual(self.request(f'/api/sessions/links/{link_id}/delete', 'POST', {})[0], 400)
        self.assertEqual(self.request('/api/sessions/links', 'POST', {'source': A, 'target': B, 'kind': 'nope'})[0], 400)
        self.assertEqual(self.request('/api/sessions/links', 'POST', {'source': A, 'target': A, 'kind': 'related'})[0], 400)
        self.assertEqual(self.request('/api/sessions/label', 'POST', {'session': A, 'label': ''})[0], 400)

    def test_threads_counts_in_listing(self):
        self.request(self.messages_path, 'POST', {'body': 'one'})
        self.request(self.messages_path, 'POST', {'body': 'two'})
        self.assertEqual(self.request('/api/sessions')[2]['threads'], {self.effort_id: 2})

    def test_messages_endpoints_list_and_page_every_conversation(self):
        ids = self.mail_of_each_kind()
        listing, pages = self.read_everything(self.request)
        self.assertEqual([c['id'] for c in listing['conversations']], [ids['effort'], ids['broadcast'], ids['direct']])
        self.assertEqual(listing['summary'], {'total': 4, 'recent': 4, 'unacknowledged': 1, 'gone': 0, 'no_effort': 2, 'conversations': 3})
        self.assertEqual((listing['stale_hours'], listing['notice'], listing['next']), (effort.load_config(self.store)['stale_hours'], sessions.NOTICE, None))
        self.assertFalse(any(c['withheld'] for c in listing['conversations']))
        self.assertEqual([m['body'] for m in pages[ids['direct']]['messages']], ['secret direct'])
        self.assertEqual([(m['to_value'], m['acknowledged']) for m in pages[ids['effort']]['messages']], [(self.effort_id, None), (A, False)])
        self.assertEqual(pages[ids['broadcast']]['notice'], sessions.NOTICE)
        only = self.request('/api/messages?only=no-effort&session=' + quote(C))[2]
        self.assertEqual([c['id'] for c in only['conversations']], [ids['broadcast']])
        page = self.request('/api/messages?limit=1')[2]
        self.assertEqual(([c['id'] for c in page['conversations']], page['next']), ([ids['effort']], page['conversations'][0]['last_id']))
        older = self.request(f'/api/messages?limit=1&before={page["next"]}')[2]
        self.assertEqual([c['id'] for c in older['conversations']], [ids['broadcast']])
        for bad in ('/api/messages?before=x', '/api/messages?limit=ten', '/api/messages?limit=1.5', '/api/messages?only=unread',
                    '/api/messages/conversation', '/api/messages/conversation?id=direct:x~y', '/api/messages/conversation?id=broadcast&before=one'):
            self.assertEqual(self.request(bad)[0], 400, bad)

    def test_reading_the_messages_view_never_acknowledges(self):
        self.mail_of_each_kind()
        before = self.reads()
        self.read_everything(self.request)
        device = {'id': 'D-0000000000', 'name': 'tablet', 'role': 'viewer'}
        with mock.patch.object(ui_server.Handler, 'principal', lambda handler: ('viewer', device)):
            self.read_everything(self.request)
        self.assertEqual(self.reads(), before)

    def test_a_paired_device_sees_only_metadata_outside_effort_threads(self):
        self.mail_of_each_kind()
        device = {'id': 'D-0000000000', 'name': 'tablet', 'role': 'editor'}
        with mock.patch.object(ui_server.Handler, 'principal', lambda handler: ('editor', device)):
            self.assert_withheld_outside_efforts(*self.read_everything(self.request))
        with mock.patch.object(ui_server.Handler, 'principal', lambda handler: ('anonymous', None)):
            self.assertEqual(self.request('/api/messages')[0], 401)
            self.assertEqual(self.request('/api/messages/conversation?id=broadcast')[0], 401)
            self.assertEqual(self.request('/api/messages/map')[0], 401)

    def test_messages_map_endpoint(self):
        ids = self.mail_of_each_kind()
        before = self.reads()
        status, _, data = self.request('/api/messages/map')
        self.assertEqual(status, 200, data)
        self.assertEqual({(f['conversation'], f['source'], f['target'], f['count']) for f in data['flows']},
                         {(ids['direct'], A, B, 1), (ids['effort'], A, ids['effort'], 1), (ids['broadcast'], C, 'all', 1), (ids['effort'], B, A, 1)})
        self.assertEqual((data['hours'], data['since'], data['total'], data['truncated']), (None, None, 4, False))
        self.assertEqual((data['stale_hours'], data['notice']), (effort.load_config(self.store)['stale_hours'], sessions.NOTICE))
        self.assertNotIn('secret', json.dumps(data))
        self.mail.db.execute("UPDATE messages SET at='2001-01-01T00:00:00+00:00' WHERE to_kind='all'")
        status, _, day = self.request('/api/messages/map?hours=24')
        self.assertEqual((status, day['hours'], len(day['flows'])), (200, 24, 3))
        self.assertLess(abs(dt.datetime.fromisoformat(day['since']) - (dt.datetime.now(dt.timezone.utc) - dt.timedelta(hours=24))), dt.timedelta(minutes=1))
        self.assertEqual(self.request('/api/messages/map?hours=8760')[0], 200)
        for bad in ('0', '-1', '9000', 'x', '1.5'):
            self.assertEqual(self.request('/api/messages/map?hours=' + bad)[0], 400, bad)
        device = {'id': 'D-0000000000', 'name': 'tablet', 'role': 'viewer'}
        with mock.patch.object(ui_server.Handler, 'principal', lambda handler: ('viewer', device)):
            self.assertEqual(self.request('/api/messages/map?hours=24')[2]['flows'], day['flows'])  # Nothing in it is text to withhold.
        self.assertEqual(self.reads(), before)


ADDRESSES = access.local_addresses()


@unittest.skipUnless(ADDRESSES, 'No non-loopback IPv4 address to test LAN clients')
class LanHttp(HttpBase):
    def setUp(self):
        self.settings = access.validate_settings({'mode': 'lan', 'allowed_networks': [ADDRESSES[0] + '/32']})
        super().setUp()
        self.address = ADDRESSES[0]

    def remote(self, path, method='GET', body=None, cookie=None):
        headers = dict(HEADERS if method == 'POST' else {})
        headers['Host'] = f'{self.address}:{self.server.server_port}'
        if cookie:
            headers['Cookie'] = cookie
        return self.request(path, method, body, headers=headers, address=self.address)

    def pair(self, role):
        code = self.server.access.create_code(role)['code']
        status, headers, result = self.remote('/api/pair', 'POST', {'code': code, 'name': role + ' device'})
        self.assertEqual(status, 200, result)
        return headers['Set-Cookie'].split(';')[0]

    def test_viewer_reads_but_cannot_post(self):
        viewer = self.pair('viewer')
        self.assertEqual(self.remote(self.messages_path, cookie=viewer)[0], 200)
        self.assertEqual(self.remote('/api/sessions', cookie=viewer)[0], 200)
        self.assertEqual(self.remote(self.messages_path, 'POST', {'body': 'let me in'}, cookie=viewer)[0], 403)
        self.assertEqual(self.remote('/api/sessions/label', 'POST', {'session': A, 'label': 'x'}, cookie=viewer)[0], 403)
        self.assertEqual(self.remote('/api/sessions/links', 'POST', {'source': A, 'target': B, 'kind': 'related'}, cookie=viewer)[0], 403)
        self.assertEqual(self.mail.thread(self.effort_id), [])

    def test_editor_can_post_and_is_named_as_the_sender(self):
        editor = self.pair('editor')
        status, _, result = self.remote(self.messages_path, 'POST', {'body': 'from the tablet'}, cookie=editor)
        self.assertEqual(status, 200, result)
        message = self.mail.thread(self.effort_id)[0]
        self.assertEqual((message['sender_kind'], message['sender_label']), ('user', 'editor device'))

    def test_unpaired_device_is_refused(self):
        self.assertEqual(self.remote(self.messages_path)[0], 401)
        self.assertIn(self.remote(self.messages_path, 'POST', {'body': 'hi'})[0], (401, 403))
        self.assertEqual(self.remote('/api/messages')[0], 401)
        self.assertEqual(self.remote('/api/messages/conversation?id=broadcast')[0], 401)
        self.assertEqual(self.remote('/api/messages/map')[0], 401)

    def test_paired_devices_get_messages_metadata_only_and_never_acknowledge(self):
        self.mail_of_each_kind()
        before = self.reads()
        for role in ('viewer', 'editor'):
            cookie = self.pair(role)
            self.assert_withheld_outside_efforts(*self.read_everything(lambda path: self.remote(path, cookie=cookie)))
            self.assertEqual(self.remote('/api/messages/map', cookie=cookie)[2]['flows'], self.request('/api/messages/map')[2]['flows'])
        self.assertEqual(self.reads(), before)




class ReviewFixes(StoreCase):
    """Regression tests for the adversarial review of the first mailbox commit."""

    def setUp(self):
        super().setUp()
        self.sessions3()
        self.store.set_label(B, 'victim')

    def test_alias_cannot_shadow_another_sessions_prefix_or_label(self):
        for alias in (B_ID[:8], 'victimxx'):
            if alias == 'victimxx':
                self.store.set_label(B, 'victimxx')
            with self.assertRaises(sessions.SessionError):
                self.store.add_alias(A, alias)
        self.assertEqual(self.store.resolve(B_ID[:8]), B)

    def test_resolve_pools_every_name_so_nothing_shadows(self):
        self.store.add_alias(A, 'zz-unique-alias')
        self.store.db.execute("INSERT INTO aliases VALUES('victim', ?)", (A,))  # Forced past add_alias's checks.
        with self.assertRaises(sessions.SessionError):
            self.store.resolve('victim')  # The label (B) and the alias (A) collide: ambiguous, never A.

    def test_label_cannot_take_another_sessions_alias_or_prefix(self):
        self.store.add_alias(A, 'aaaa-alias-01')
        for label in ('aaaa-alias-01', B_ID[:8]):
            with self.assertRaises(sessions.SessionError):
                self.store.set_label(C, label)

    def test_identity_needs_a_hint_when_both_harnesses_are_present(self):
        with mock.patch.dict(os.environ, {'CODEX_THREAD_ID': B_ID, 'CLAUDE_CODE_SESSION_ID': A_ID}):
            self.assertIsNone(sessions.harness_identity())
            self.assertEqual(sessions.harness_identity('claude')['key'], A)
            self.assertEqual(sessions.harness_identity('codex')['key'], B)

    def test_message_for_the_user_needs_an_effort_and_reaches_no_session(self):
        with self.assertRaises(sessions.SessionError):
            self.store.send(A, 'session', True, 'user', None, 'hello')
        self.store.touch('codex', B_ID, True, effort='E-ONE')
        self.store.send(A, 'session', True, 'user', None, 'for you', effort='E-ONE')
        self.assertEqual(self.store.inbox(B, mark=False), [])
        self.assertEqual([m['to_kind'] for m in self.store.thread('E-ONE')], ['user'])

    def test_message_from_the_user_to_a_session_needs_an_effort(self):
        # Its conversation would be direct:<session>~user, which parse_conversation rejects, so it could never be opened.
        with self.assertRaisesRegex(sessions.SessionError, 'needs the effort'):
            self.store.send('user', 'user', True, 'session', A, 'no effort')
        self.assertEqual(self.store.db.execute('SELECT COUNT(*) FROM messages').fetchone()[0], 0)
        message_id = self.store.send('user', 'user', True, 'session', A, 'about it', effort='E-ONE')
        self.store.send('user', 'user', True, 'all', None, 'to everyone')  # A user broadcast still lands in `broadcast`.
        self.assertEqual(sorted(c['id'] for c in self.store.conversations(LONG_AGO)['conversations']), ['broadcast', 'effort:E-ONE'])
        self.assertEqual([m['id'] for m in self.store.conversation('effort:E-ONE', LONG_AGO)['messages']], [message_id])

    def test_watch_and_unwatch_are_transactional_and_complete(self):
        self.store.watch(C, 'E-TWO')
        self.store.send(A, 'session', True, 'effort', 'E-TWO', 'hi')
        self.assertEqual(self.store.unread_count(C), 1)
        self.store.watch(C, 'E-TWO', on=False)
        self.assertEqual(self.store.unread_count(C), 0)
        self.assertNotIn('E-TWO', self.store.get(C)['efforts'])


class _CliReviewFixes:
    """Attached to Cli below so they reuse its setup without re-running Cli's own tests."""

    def test_reply_to_a_dashboard_message_stays_with_the_user(self):
        self.as_session('codex', B_ID, 'session', 'watch', self.effort_id)
        store = self.store()
        user_message = store.send('user', 'user', True, 'session', A, 'private note', effort=self.effort_id, sender_label='this Mac')
        code, out, err = self.as_session('claude', A_ID, 'send', '--reply-to', str(user_message), '--body', 'noted')
        self.assertEqual(code, 0, err)
        self.assertIn('you, in the dashboard', out)
        code, out, _ = self.as_session('codex', B_ID, 'inbox')
        self.assertNotIn('noted', out)

    def test_send_to_user_requires_about(self):
        code, _, err = self.as_session('claude', A_ID, 'send', '--user', '--body', 'hi')
        self.assertEqual(code, 2)
        self.assertIn('--about', err)
        code, out, err = self.as_session('claude', A_ID, 'send', '--user', '--about', self.effort_id, '--body', 'hi')
        self.assertEqual(code, 0, err)

    def test_wait_with_all_reports_timeout_when_nothing_new(self):
        self.as_session('codex', B_ID, 'session', 'watch', self.effort_id)
        self.as_session('claude', A_ID, 'send', '--effort', self.effort_id, '--body', 'old news')
        self.as_session('codex', B_ID, 'inbox')  # Marks it read.
        code, out, _ = self.as_session('codex', B_ID, 'inbox', '--all', '--wait', '0.2')
        self.assertEqual(code, 3)
        self.assertIn('old news', out)

    def test_locked_mailbox_does_not_stall_resume(self):
        import time as clock
        blocker = sessions.Store(self.store_dir)
        self.addCleanup(blocker.close)
        blocker.db.execute('BEGIN EXCLUSIVE')
        self.addCleanup(lambda: blocker.db.execute('ROLLBACK'))
        started = clock.monotonic()
        with identity('claude', A_ID):
            code, out, err = self.run_cli('resume', self.effort_id)
        self.assertEqual(code, 0, err)
        self.assertLess(clock.monotonic() - started, 5)


    def test_agent_flag_works_after_each_session_subcommand(self):
        with mock.patch.dict(os.environ, {'CODEX_THREAD_ID': B_ID, 'CLAUDE_CODE_SESSION_ID': A_ID}):
            code, _, err = self.run_cli('session', 'label', 'both-set builder', '--agent', 'claude')
            self.assertEqual(code, 0, err)
            code, out, err = self.run_cli('session', 'whoami', '--agent', 'claude')
            self.assertEqual(code, 0, err)
            self.assertIn('both-set builder', out)
            code, _, err = self.run_cli('session', 'whoami')
            self.assertEqual(code, 2)  # Both harnesses present and no hint: refuse to guess.
            for argv in (['inbox', '--peek', '--agent', 'codex'], ['session', 'list', '--agent', 'codex'],
                         ['session', 'links', '--agent', 'claude'], ['resume', self.effort_id, '--agent', 'claude']):
                code, _, err = self.run_cli(*argv)
                self.assertEqual(code, 0, (argv, err))

for _name, _test in list(vars(_CliReviewFixes).items()):
    if _name.startswith('test_'):
        setattr(Cli, _name, _test)


if __name__ == '__main__':
    unittest.main()
