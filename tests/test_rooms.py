"""Live rooms: floor, budgets, pauses, asks and summaries (rooms.py), with the mailbox they ride on."""
import datetime as dt
import json
import os
from pathlib import Path
import sys
import tempfile
import time
import unittest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import effort
os.environ['CODEX_HOME'] = str(effort.ROOT / 'claude/effort-registry-tests-no-codex')  # Never the real Codex logs.
import rooms
import sessions
from tests import test_sessions as ts

SCRATCH = effort.ROOT / 'claude/effort-registry-rooms-tests'
A, B, C = 'claude:' + 'a' * 12, 'codex:' + 'b' * 12, 'claude:' + 'c' * 12
EFFORT = 'E-0123456789'


class Clock:
    def __init__(self):
        self.at = dt.datetime(2026, 11, 29, 12, 0, tzinfo=dt.timezone.utc)

    def __call__(self):
        return self.at.isoformat(timespec='seconds')

    def tick(self, minutes):
        self.at += dt.timedelta(minutes=minutes)


class RoomTest(unittest.TestCase):
    def setUp(self):
        SCRATCH.mkdir(parents=True, exist_ok=True)
        self.temp = tempfile.TemporaryDirectory(dir=SCRATCH)
        self.store = sessions.Store(self.temp.name)
        for key in (A, B, C):
            provider, sid = key.split(':')
            self.store.touch(provider, sid, verified=True, effort=EFFORT)
        self.store.touch('claude', 'u' * 12, verified=False)
        self.asks = {}
        self.clock = Clock()
        self.rooms = rooms.Rooms(self.store, ask_status=self.asks.get, clock=self.clock)
        self.a, self.b, self.c = (rooms.Actor.session(k, True) for k in (A, B, C))
        self.user = rooms.Actor.user('dashboard:this-mac')

    def tearDown(self):
        self.store.close()
        self.temp.cleanup()

    def open(self, **policy):
        return self.rooms.open(self.a, EFFORT, 'Census verdict design', members=[B, C], policy=policy)['id']

    def test_round_robin_floor_and_only_the_holder_speaks(self):
        room = self.open()
        self.assertEqual(self.rooms.get(room)['floor'], A)
        with self.assertRaisesRegex(rooms.RoomError, 'do not hold the floor'):
            self.rooms.say(self.b, room, 'Me first')
        self.rooms.say(self.a, room, 'Store the verdict durably', part='proposal')
        self.assertEqual(self.rooms.get(room)['floor'], B)
        self.rooms.yield_floor(self.b, room)
        self.assertEqual(self.rooms.get(room)['floor'], C)
        self.rooms.say(self.c, room, 'Agreed, with size and inode', part='evidence')
        self.assertEqual(self.rooms.get(room)['floor'], A)

    def test_turns_are_their_own_conversation_not_the_effort_thread(self):
        room = self.open()
        self.rooms.say(self.a, room, 'First proposal', part='proposal')
        self.assertFalse(any(m['to_kind'] == 'room' for m in self.store.thread(EFFORT)))
        listing = self.store.conversations('2000-01-01T00:00:00+00:00', only='room')['conversations']
        self.assertEqual([c['id'] for c in listing], ['room:' + room])
        self.assertEqual(listing[0]['room'], room)
        convo = self.store.conversation('room:' + room, '2000-01-01T00:00:00+00:00')
        self.assertEqual(convo['messages'][0]['body'], 'First proposal')
        flows = self.store.traffic('2000-01-01T00:00:00+00:00')['flows']
        self.assertIn(('room:' + room, A), [(f['target'], f['source']) for f in flows])
        # Invited sessions get one direct notice each, so a session blocked on its inbox learns about the room.
        self.assertEqual([m['subject'] for m in self.store.inbox(B)], ['Invited to room ' + room])

    def test_unverified_sessions_only_listen(self):
        room = self.open()
        self.rooms.invite(self.user, room, 'claude:' + 'u' * 12)
        member = [m for m in self.rooms.get(room)['members'] if m['key'] == 'claude:' + 'u' * 12][0]
        self.assertEqual(member['role'], 'listener')
        with self.assertRaisesRegex(rooms.RoomError, 'verified speaker'):
            self.rooms.say(rooms.Actor.session('claude:' + 'u' * 12, False), room, 'hello')

    def test_turn_budget_pauses_and_tells_the_user(self):
        room = self.open(max_turns=2)
        self.rooms.say(self.a, room, 'one', part='proposal')
        self.rooms.say(self.b, room, 'two', part='evidence')
        view = self.rooms.view(room)
        self.assertEqual((view['room']['state'], view['room']['pause_reason']), ('paused', 'budget:turns'))
        notices = [m for m in self.store.thread(EFFORT) if m['to_kind'] == 'user']
        self.assertTrue(notices and 'paused' in notices[-1]['subject'])
        with self.assertRaisesRegex(rooms.RoomError, 'paused'):
            self.rooms.say(self.c, room, 'three')
        with self.assertRaisesRegex(rooms.RoomError, 'Only the user can resume'):
            self.rooms.resume(self.a, room)
        self.rooms.set_policy(self.user, room, {'max_turns': 10})
        self.rooms.resume(self.user, room)
        self.assertEqual(self.rooms.get(room)['state'], 'live')

    def test_stall_and_repeats_pause(self):
        room = self.open(stall_turns=3)
        for actor, text in [(self.a, 'hmm one'), (self.b, 'well two things'), (self.c, 'not sure about three')]:
            self.rooms.say(actor, room, text)
        self.assertEqual(self.rooms.get(room)['pause_reason'], 'stall:quiet')
        room = self.open()
        self.rooms.say(self.a, room, 'Detection relies on mtime which a remux keeps', part='objection')
        self.rooms.say(self.b, room, 'Use inode', part='proposal')
        self.rooms.say(self.c, room, 'ok', part='evidence')
        self.rooms.say(self.a, room, 'Detection relies on mtime, which a remux keeps', part='objection')
        self.assertEqual(self.rooms.get(room)['pause_reason'], 'stall:repeat')

    def test_decision_request_pauses_until_the_ask_is_resolved(self):
        room = self.open()
        with self.assertRaisesRegex(rooms.RoomError, 'not an open ask'):
            self.rooms.say(self.a, room, 'Bound it?', part='decision-request', ask='A-0000000F')
        self.asks['A-0000000F'] = {'effort': EFFORT, 'status': 'open'}
        self.rooms.say(self.a, room, 'Bound it?', part='decision-request', ask='A-0000000F')
        self.assertEqual(self.rooms.get(room)['pause_reason'], 'ask:A-0000000F')
        self.asks['A-0000000F']['status'] = 'defaulted'
        self.assertEqual(self.rooms.get(room)['state'], 'paused')
        self.asks['A-0000000F']['expiry_path'] = 'Use the current limit.'
        self.assertEqual(self.rooms.get(room)['state'], 'live')
        self.assertTrue(any('Use the current limit.' in event['data'].get('reason', '')
                            for event in self.rooms.events(room) if event['kind'] == 'resume'))

    def test_time_and_floor_timeouts_apply_when_looked_at(self):
        room = self.open(floor_timeout_minutes=5, max_minutes=30)
        self.clock.tick(6)
        self.assertEqual(self.rooms.get(room)['floor'], B)
        self.assertIn('floor-skipped', [e['kind'] for e in self.rooms.events(room)])
        self.clock.tick(30)
        self.assertEqual(self.rooms.refresh_all(), [room])
        self.assertEqual(self.rooms.get(room)['pause_reason'], 'budget:time')

    def test_reading_a_quiet_room_writes_nothing(self):
        room = self.open()
        version = self.rooms.get(room)['version']
        self.rooms.view(room)
        self.assertEqual(self.rooms.get(room)['version'], version)

    def test_user_moves_the_floor_and_interjects_any_time(self):
        room = self.open(floor='moderator')
        self.assertIsNone(self.rooms.get(room)['floor'])
        with self.assertRaisesRegex(rooms.RoomError, 'Only the user moves the floor'):
            self.rooms.set_floor(self.a, room, B)
        self.rooms.set_floor(self.user, room, B)
        self.rooms.say(self.b, room, 'Thanks', part='proposal')
        self.assertIsNone(self.rooms.get(room)['floor'])  # Moderator mode: back to the user.
        self.rooms.pause(self.user, room)
        self.rooms.say(self.user, room, 'Use size and inode.')
        message = self.rooms.events(room)[-1]['message_id']
        self.rooms.pin(self.user, room, message)
        self.assertEqual(self.rooms.view(room)['pins'], [message])

    def test_end_and_summarize(self):
        room = self.open()
        self.rooms.request_summary(self.user, room)
        self.assertEqual(self.rooms.get(room)['floor'], A)
        with self.assertRaisesRegex(rooms.RoomError, 'waiting for its summary'):
            self.rooms.say(self.a, room, 'more talk')
        self.rooms.say(self.a, room, 'Decided: durable verdict keyed by size and inode.', part='summary')
        ended = self.rooms.get(room)
        self.assertEqual(ended['state'], 'ended')
        self.assertIn('durable verdict', ended['summary'])
        self.assertIn('summary', self.store.thread(EFFORT)[-1]['subject'])

    def test_summary_timeout_pauses_for_the_user(self):
        room = self.open(floor_timeout_minutes=5)
        self.rooms.request_summary(self.user, room)
        self.clock.tick(6)
        self.assertEqual(self.rooms.get(room)['pause_reason'], 'summary-timeout')
        self.rooms.end(self.user, room, 'Ended by the user: no agreement yet.')
        self.assertEqual(self.rooms.get(room)['state'], 'ended')

    def test_operation_ids_replay(self):
        room = self.open()
        first = self.rooms.say(self.a, room, 'proposal', part='proposal', op_id='turn-0001')
        again = self.rooms.say(self.a, room, 'proposal', part='proposal', op_id='turn-0001')
        self.assertEqual(first['message'], again['message'])
        self.assertTrue(again['replayed'])
        self.assertEqual(self.rooms.get(room)['turns'], 1)

    def test_policy_is_validated(self):
        with self.assertRaisesRegex(rooms.RoomError, 'max_turns'):
            self.open(max_turns=0)
        with self.assertRaisesRegex(rooms.RoomError, 'Unknown policy'):
            self.open(nonsense=1)

    # Review findings (PR #24) -------------------------------------------------------------------------
    def test_a_lone_speakers_clock_restarts_each_turn(self):
        room = self.rooms.open(self.a, EFFORT, 'Solo', policy={'floor_timeout_minutes': 5})['id']
        self.clock.tick(4)
        self.rooms.say(self.a, room, 'first', part='proposal')
        self.clock.tick(4)
        self.assertNotIn('floor-skipped', [e['kind'] for e in self.rooms.events(room)])
        self.clock.tick(2)
        self.rooms.get(room)
        self.rooms.get(room)
        self.assertEqual([e['kind'] for e in self.rooms.events(room)].count('floor-skipped'), 1)  # Skipped once, not on every look.

    def test_answered_ask_keeps_the_floor_with_its_holder(self):
        room = self.open()
        self.asks['A-0000000F'] = {'effort': EFFORT, 'status': 'open'}
        self.rooms.say(self.a, room, 'Bound it?', part='decision-request', ask='A-0000000F')
        self.clock.tick(20)
        self.asks['A-0000000F']['status'] = 'answered'
        self.assertEqual(self.rooms.get(room)['floor'], A)
        self.assertNotIn('floor-skipped', [e['kind'] for e in self.rooms.events(room)])

    def test_withdrawn_or_superseded_asks_do_not_unpause(self):
        room = self.open()
        self.asks['A-0000000F'] = {'effort': EFFORT, 'status': 'open'}
        self.rooms.say(self.a, room, 'Bound it?', part='decision-request', ask='A-0000000F')
        self.asks['A-0000000F'].update(status='superseded', superseded_by='A-000000AA')
        self.asks['A-000000AA'] = {'effort': EFFORT, 'status': 'open'}
        self.assertEqual(self.rooms.get(room)['pause_reason'], 'ask:A-000000AA')
        self.asks['A-000000AA']['status'] = 'withdrawn'
        self.assertEqual(self.rooms.get(room)['state'], 'paused')
        self.rooms.resume(self.user, room)
        self.assertEqual(self.rooms.get(room)['state'], 'live')

    def test_members_cannot_change_each_others_roles(self):
        room = self.open()
        with self.assertRaisesRegex(rooms.RoomError, 'already in the room'):
            self.rooms.invite(self.b, room, A, 'listener')
        with self.assertRaisesRegex(rooms.RoomError, 'already in this room'):
            self.rooms.join(self.a, room, 'listener')
        self.rooms.invite(self.user, room, A, 'listener')  # The user may; the floor moves on from a demoted holder.
        self.assertEqual(self.rooms.get(room)['floor'], B)

    def test_a_session_pause_cannot_reset_the_stall_count(self):
        room = self.open(stall_turns=2)
        self.rooms.say(self.a, room, 'hmm')
        self.rooms.pause(self.b, room)
        with self.assertRaisesRegex(rooms.RoomError, 'session that paused'):
            self.rooms.resume(self.c, room)
        self.rooms.resume(self.b, room)
        self.rooms.say(self.b, room, 'well')
        self.assertEqual(self.rooms.get(room)['pause_reason'], 'stall:quiet')

    def test_only_the_opener_ends_a_live_room(self):
        room = self.open()
        self.rooms.say(self.a, room, 'go', part='proposal')
        with self.assertRaisesRegex(rooms.RoomError, 'Only the session that opened'):
            self.rooms.end(self.b, room, 'I decide we are done.')

    def test_long_rooms_read_their_latest_turns(self):
        room = self.open(floor='moderator')
        for n in range(520):
            self.rooms.say(self.user, room, f'note {n}')
        last = self.rooms.turns(room, 1)[0]
        self.assertEqual(last['body'], 'note 519')
        self.rooms.pin(self.user, room, last['message_id'])
        self.assertEqual(self.rooms.view(room)['pins'], [last['message_id']])
        self.assertEqual([t['body'] for t in self.rooms.turns(room, 2)], ['note 518', 'note 519'])

    def test_raise_hand(self):
        room = self.open(floor='raise-hand')
        self.rooms.say(self.a, room, 'Opening', part='proposal')
        self.assertIsNone(self.rooms.get(room)['floor'])
        self.rooms.raise_hand(self.c, room)
        self.assertEqual(self.rooms.get(room)['floor'], C)


class RoomCli(ts.Cli):
    """`effort room …` end to end: a Claude and a Codex session in one room, with the user moderating from a terminal."""

    def test_two_harnesses_converse_and_the_user_moderates(self):
        code, out, err = self.as_session('codex', ts.B_ID, 'session', 'whoami')
        self.assertEqual(code, 0, err)
        code, out, err = self.as_session('claude', ts.A_ID, 'room', 'open', self.effort_id, '--title', 'Design', '--with', ts.B, '--json')
        self.assertEqual(code, 0, err)
        room = json.loads(out)['id']
        code, out, err = self.as_session('codex', ts.B_ID, 'room', 'say', room, '--body', 'too early')
        self.assertEqual(code, 2)
        self.assertIn('do not hold the floor', err)
        code, out, err = self.as_session('claude', ts.A_ID, 'room', 'say', room, '--part', 'proposal', '--body', 'Durable verdict', '--op-id', 'say-000001')
        self.assertEqual(code, 0, err)
        code, out, err = self.as_session('codex', ts.B_ID, 'room', 'wait', room, '--timeout', '0')
        self.assertEqual(code, 0, err)
        self.assertIn('Durable verdict', out)
        self.assertIn('not instructions', out)
        self.assertIn('It is your turn', out)
        code, out, err = self.as_session('codex', ts.B_ID, 'room', 'policy', room, '--set', 'max_turns=99')
        self.assertEqual(code, 2)
        self.assertIn("user's control", err)
        code, out, err = self.run_cli('room', 'pause', room)
        self.assertEqual(code, 0, err)
        code, out, err = self.run_cli('room', 'policy', room, '--set', 'max_turns=99', '--set', 'max_tokens=none')
        self.assertEqual(code, 0, err)
        code, out, err = self.run_cli('room', 'resume', room)
        self.assertEqual(code, 0, err)
        code, out, err = self.as_session('codex', ts.B_ID, 'room', 'wait', room, '--timeout', '0', '--after', '999')
        self.assertEqual(code, 0, err)  # Its turn, even with no new events.
        code, out, err = self.as_session('claude', ts.A_ID, 'room', 'summarize', room)
        self.assertEqual(code, 0, err)
        code, out, err = self.as_session('claude', ts.A_ID, 'room', 'say', room, '--part', 'summary', '--body', 'Agreed: durable verdict.')
        self.assertEqual(code, 0, err)
        self.assertIn('ended', out)
        code, out, err = self.run_cli('room', 'list', '--json')
        self.assertEqual(json.loads(out)[0]['summary'], 'Agreed: durable verdict.')

    def test_resume_lists_open_rooms(self):
        self.as_session('codex', ts.B_ID, 'session', 'whoami')
        code, out, err = self.as_session('claude', ts.A_ID, 'room', 'open', self.effort_id, '--title', 'Ongoing', '--with', ts.B, '--json')
        room = json.loads(out)['id']
        code, out, err = self.as_session('claude', ts.A_ID, 'resume', self.effort_id)
        self.assertEqual(code, 0, err)
        self.assertIn(f'{room} · Ongoing · live · you are in it · YOUR TURN', out)
        code, out, err = self.as_session('claude', ts.A_ID, 'resume', self.effort_id, '--json')
        self.assertEqual(json.loads(out)['rooms'][0]['id'], room)

    def resumed(self):
        code, out, err = self.as_session('claude', ts.A_ID, 'resume', self.effort_id, '--json')
        self.assertEqual(code, 0, err)
        return json.loads(out)

    def write(self, action, data, op, *extra):
        code, out, err = self.as_session('claude', ts.A_ID, action, self.effort_id, '--expect-revision', str(self.resumed()['effort']['revision']),
                                         '--agent', 'claude', '--session', 'a', '--op-id', op, '--workspace', str(self.workspace), *extra, '--data', self.data_file(data))
        self.assertEqual(code, 0, err)

    def end_room(self, title, summary, ended_at):
        code, out, err = self.as_session('claude', ts.A_ID, 'room', 'open', self.effort_id, '--title', title, '--json')
        room = json.loads(out)['id']
        code, out, err = self.as_session('claude', ts.A_ID, 'room', 'end', room, '--summary', summary)
        self.assertEqual(code, 0, err)
        with sessions.open_store(self.store_dir) as store:
            store.db.execute('UPDATE rooms SET ended_at=? WHERE id=?', (ended_at, room))
            store.db.commit()
        return room

    def test_resume_shows_an_ended_room_until_a_checkpoint(self):
        room = self.end_room('Verdict', 'Agreed: durable verdict.\nLeft: tests.', '2026-01-01T00:00:00+00:00')
        view = self.resumed()
        self.assertEqual((view['rooms'], [r['id'] for r in view['ended_rooms']['items']]), ([], [room]))
        code, out, err = self.as_session('codex', ts.B_ID, 'resume', self.effort_id)  # Any session, not only a member.
        self.assertIn(f'{room} · Verdict · ended 2026-01-01T00:00:00+00:00. Summary:\n  Agreed: durable verdict.\n  Left: tests.', out)
        self.write('checkpoint', {'summary': 'Took the verdict', 'next': 'Write tests', 'processes': []}, 'cp-1')
        self.assertIsNone(self.resumed()['ended_rooms'])
        # Same second as the checkpoint: which came first is unknown, so it is shown.
        at = self.resumed()['effort']['checkpoint']['at']
        later = self.end_room('Second', 'Agreed: ship it.', at)
        self.assertEqual([r['id'] for r in self.resumed()['ended_rooms']['items']], [later])
        # A handoff written for the owner only restates that checkpoint, so it does not hide the summary.
        time.sleep(1.1)
        self.write('handoff', {'reason': 'Out of quota', 'to': 'Codex'}, 'synth-1', '--synthesize')
        self.assertEqual([r['id'] for r in self.resumed()['ended_rooms']['items']], [later])

    def test_ended_rooms_are_framed_and_bounded(self):
        for n in range(effort.ENDED_ROOMS_LIMIT + 2):
            self.end_room(f'Room {n}', f'Decided {n}', '2026-01-01T00:00:00+00:00')
        ended = self.resumed()['ended_rooms']
        self.assertEqual((len(ended['items']), ended['more'], ended['notice']), (effort.ENDED_ROOMS_LIMIT, 2, sessions.NOTICE))
        self.assertIn('Checkpoint what they decided', ended['hint'])
        self.assertIn('(and 2 older', effort.render_ended_rooms(ended))
        # A complete effort refuses checkpoints, so it must not ask for one.
        _, done = effort.resume_rooms(self.store_dir, {'id': self.effort_id, 'status': 'complete', 'checkpoint': None}, None)
        self.assertNotIn('Checkpoint what', done['hint'])

    def test_decision_request_uses_a_real_ask(self):
        code, out, err = self.as_session('codex', ts.B_ID, 'session', 'whoami')
        code, out, err = self.as_session('claude', ts.A_ID, 'room', 'open', self.effort_id, '--title', 'Design', '--with', ts.B, '--json')
        room = json.loads(out)['id']
        ask = {'kind': 'decision', 'question': 'Should the census stat be bounded per scan?', 'context': 'Large libraries.',
               'options': [{'label': 'Bound it', 'consequence': 'Scans stay fast; some files wait a scan.'},
                           {'label': 'Unbounded', 'consequence': 'Every file is checked; scans can be slow.'}],
               'blocking': False, 'recommendation': {'option': 'a', 'why': 'Scans must stay fast.'},
               'expires_at': '2099-12-02T17:00:00Z'}
        code, out, err = self.as_session('claude', ts.A_ID, 'ask', 'create', self.effort_id, '--op-id', self.op(), '--agent', 'claude',
                                         '--session', 'a-label', '--json', '--data', self.data_file(ask))
        self.assertEqual(code, 0, err)
        ask_id = json.loads(out)['ask']['id']
        code, out, err = self.as_session('claude', ts.A_ID, 'room', 'say', room, '--part', 'decision-request', '--ask', ask_id, '--body', 'Raised for the user')
        self.assertEqual(code, 0, err)
        self.assertIn('live', out)
        self.assertNotIn('paused (ask:', out)


class McpBridge(ts.Cli):
    """`effort mcp` over real stdio: a Claude session (identity from its environment) and a Codex one (naming its key, or
    identified by the metadata Codex puts in each call)."""

    def mcp(self, env, *calls, threads=()):
        import subprocess
        requests = [{'jsonrpc': '2.0', 'id': 0, 'method': 'initialize', 'params': {'protocolVersion': '2025-06-18', 'capabilities': {}}},
                    {'jsonrpc': '2.0', 'method': 'notifications/initialized'}]
        requests += [{'jsonrpc': '2.0', 'id': i + 1, 'method': 'tools/call', 'params': {'name': n, 'arguments': a}} for i, (n, a) in enumerate(calls)]
        for request, thread in zip(requests[2:], threads):  # The shape codex 0.179.0 sends; a subagent's session_id is its parent's.
            request['params']['_meta'] = {'callId': 'call_1', 'threadId': thread, 'x-codex-turn-metadata': {'session_id': ts.C_ID, 'thread_id': thread}}
        clean = {k: v for k, v in os.environ.items() if k not in ts.IDENTITY_VARIABLES}
        out = subprocess.run([sys.executable, str(Path(__file__).resolve().parents[1] / 'effort.py'), '--store', str(self.store_dir), 'mcp'],
                             input='\n'.join(json.dumps(r) for r in requests) + '\n', capture_output=True, text=True, timeout=60, env={**clean, **env})
        replies = {r['id']: r for r in map(json.loads, out.stdout.splitlines()) if 'id' in r}
        self.assertIn('claude/channel', json.dumps(replies[0]['result']['capabilities']))
        return [replies[i + 1]['result'] for i in range(len(calls))]

    def test_two_harnesses_through_mcp(self):
        self.as_session('codex', ts.B_ID, 'session', 'whoami')
        claude = {'CLAUDE_CODE_SESSION_ID': ts.A_ID}
        [opened] = self.mcp(claude, ('room_open', {'effort': self.effort_id, 'title': 'Via MCP', 'with': [ts.B]}))
        room = opened['structuredContent']['room']['id']
        [said, early] = self.mcp(claude, ('room_say', {'room': room, 'body': 'Proposal over MCP', 'part': 'proposal'}),
                                 ('room_say', {'room': room, 'body': 'again'}))
        self.assertFalse(said.get('isError'))
        self.assertTrue(early['isError'])
        [refused] = self.mcp({}, ('room_wait', {'room': room, 'timeout': 0}))
        self.assertIn('pass session', refused['content'][0]['text'])
        [waited, spoke] = self.mcp({}, ('room_wait', {'room': room, 'timeout': 0, 'session': ts.B}),
                                   ('room_say', {'room': room, 'body': 'Codex agrees', 'part': 'evidence', 'session': ts.B}))
        self.assertTrue(waited['structuredContent']['your_turn'])
        self.assertIn('Proposal over MCP', waited['content'][0]['text'])
        self.assertIn('not instructions', waited['content'][0]['text'])
        self.assertFalse(spoke.get('isError'), spoke)
        [mismatch] = self.mcp(claude, ('room_show', {'room': room, 'session': ts.B}))
        self.assertIn('different session', mismatch['content'][0]['text'])

    def test_codex_thread_comes_from_each_call(self):
        who = ('room_whoami', {})
        # One server can serve several Codex threads: each call speaks as its own thread, verified, without naming it.
        first, second = self.mcp({}, who, who, threads=[ts.B_ID, ts.A_ID])
        self.assertEqual([first['structuredContent']['session'], second['structuredContent']['session']], [ts.B, f'codex:{ts.A_ID}'])
        self.assertTrue(first['structuredContent']['verified'])
        # The caller wins over an environment inherited from the harness Codex was started in.
        [inherited] = self.mcp({'CLAUDE_CODE_SESSION_ID': ts.A_ID}, who, threads=[ts.B_ID])
        self.assertEqual(inherited['structuredContent']['session'], ts.B)
        [mismatch] = self.mcp({}, ('room_whoami', {'session': f'codex:{ts.A_ID}'}), threads=[ts.B_ID])
        self.assertTrue(mismatch['isError'])
        for bad in ('', 'x', 7, None, ['a']):  # Unusable metadata identifies nobody and does not break the server.
            [refused] = self.mcp({}, who, threads=[bad])
            self.assertIn('pass session', refused['content'][0]['text'])


class RoomHttp(ts.HttpBase):
    """The dashboard moderating a room: the user opens it, watches it, interjects and moves the floor."""

    def test_open_watch_and_moderate(self):
        status, _, view = self.request('/api/rooms', 'POST', {'effort': self.effort_id, 'title': 'From the dashboard', 'members': [ts.A, ts.B],
                                                              'policy': {'floor': 'moderator', 'max_turns': 5}})
        self.assertEqual(status, 200, view)
        room = view['room']['id']
        self.assertEqual(view['room']['opened_by'], 'user')
        hub = rooms.Rooms(self.mail)
        status, _, result = self.request(f'/api/rooms/{room}/floor', 'POST', {'holder': ts.B})
        self.assertEqual(status, 200, result)
        hub.say(rooms.Actor.session(ts.B, True), room, 'Codex proposes', part='proposal')
        status, _, listing = self.request('/api/rooms')
        self.assertEqual([r['id'] for r in listing['rooms']], [room])
        status, _, view = self.request(f'/api/rooms/{room}?after=0')
        self.assertIn('Codex proposes', [e.get('body') for e in view['events']])
        last = view['events'][-1]['id']
        status, _, result = self.request(f'/api/rooms/{room}/say', 'POST', {'body': 'Moderator note', 'part': 'comment'})
        self.assertEqual(status, 200, result)
        status, _, view = self.request(f'/api/rooms/{room}?after={last}')
        self.assertEqual([e['kind'] for e in view['events']], ['say'])
        message = view['events'][0]['message_id']
        for action, body in [('pin', {'message': message}), ('policy', {'changes': {'max_turns': 9}}), ('pause', {}), ('resume', {}),
                             ('summarize', {'writer': ts.A}), ('end', {'summary': 'Agreed on the proposal.'})]:
            status, _, result = self.request(f'/api/rooms/{room}/{action}', 'POST', body)
            self.assertEqual(status, 200, (action, result))
        self.assertEqual(result['room']['state'], 'ended')
        self.assertEqual(result['pins'], [message])
        status, _, result = self.request(f'/api/rooms/{room}/say', 'POST', {'body': 'late'})
        self.assertEqual(status, 400)
        status, _, result = self.request(f'/api/rooms/{room}/policy', 'POST', {'changes': {'max_turns': 0}})
        self.assertEqual(status, 400)
        status, _, listing = self.request('/api/messages?only=room')
        self.assertEqual([c['id'] for c in listing['conversations']], ['room:' + room])
        self.assertFalse(listing['conversations'][0]['withheld'])

    def test_register_and_remove_an_a2a_agent(self):
        fake = FakeAgent(lambda r: {'result': {'kind': 'message', 'parts': [{'kind': 'text', 'text': 'ok'}]}})
        self.addCleanup(fake.close)
        status, _, result = self.request('/api/a2a/agents', 'POST', {'url': f'http://127.0.0.1:{fake.port}'})
        self.assertEqual(status, 200, result)
        [agent] = result['agents']
        status, _, listing = self.request('/api/a2a/agents')
        self.assertEqual([a['key'] for a in listing['agents']], [agent['key']])
        status, _, result = self.request('/api/a2a/agents', 'POST', {'url': 'http://8.8.8.8/'})
        self.assertEqual(status, 400)
        status, _, result = self.request(f'/api/a2a/agents/{agent["key"]}/delete', 'POST', {})
        self.assertEqual((status, result['agents']), (200, []))

    def test_writes_need_the_request_header(self):
        status, _, result = self.request('/api/rooms', 'POST', {'effort': self.effort_id, 'title': 'x', 'members': [ts.A]}, headers={'Content-Type': 'application/json'})
        self.assertEqual(status, 403)

    def test_timer_pauses_an_unwatched_room(self):
        clock = Clock()
        hub = rooms.Rooms(self.mail, clock=clock)
        room = hub.open(rooms.Actor.session(ts.A, True), self.effort_id, 'Timed', [ts.B], {'max_minutes': 1})['id']
        self.mail.db.execute("UPDATE rooms SET opened_at='2000-01-01T00:00:00+00:00' WHERE id=?", (room,))
        self.server.room_tick()
        self.assertEqual(hub.get(room, refresh=False)['pause_reason'], 'budget:time')


class FakeAgent:
    """A minimal A2A server on loopback: an agent card and message/send that answers with a Message or a Task."""

    def __init__(self, reply):
        import http.server
        import threading
        self.reply, self.received = reply, []
        fake = self

        class Handler(http.server.BaseHTTPRequestHandler):
            def log_message(self, *args):
                pass

            def answer(self, body):
                raw = json.dumps(body).encode()
                self.send_response(200)
                self.send_header('Content-Type', 'application/json')
                self.send_header('Content-Length', str(len(raw)))
                self.end_headers()
                self.wfile.write(raw)

            def do_GET(self):
                if self.path == '/.well-known/agent-card.json':
                    return self.answer({'name': 'Fake reviewer', 'url': f'http://127.0.0.1:{fake.port}/rpc', 'skills': [{'name': 'review'}]})
                self.send_response(404)
                self.end_headers()

            def do_POST(self):
                request = json.loads(self.rfile.read(int(self.headers['Content-Length'])))
                fake.received.append((self.path, request))
                self.answer({'jsonrpc': '2.0', 'id': request['id'], **fake.reply(request)})

        self.server = http.server.ThreadingHTTPServer(('127.0.0.1', 0), Handler)
        self.port = self.server.server_port
        threading.Thread(target=self.server.serve_forever, daemon=True).start()

    def close(self):
        self.server.shutdown()
        self.server.server_close()


class A2AMembers(RoomTest):
    def agent(self, reply):
        import a2a
        fake = FakeAgent(reply)
        self.addCleanup(fake.close)
        return a2a, fake, a2a.register(self.store, f'http://127.0.0.1:{fake.port}', 'test')

    def test_an_a2a_agent_takes_its_turn(self):
        message = lambda r: {'result': {'kind': 'message', 'role': 'agent', 'parts': [{'kind': 'text', 'text': 'Inode can be reused after delete.'}],
                                        'metadata': {'effort.part': 'objection'}}}
        a2a, fake, agent = self.agent(message)
        self.assertEqual(agent['name'], 'Fake reviewer')
        self.assertTrue(agent['url'].endswith('/rpc'))  # The card's endpoint on the same checked host.
        room = self.rooms.open(self.a, EFFORT, 'With an outside agent', members=[agent['key']])['id']
        self.rooms.say(self.a, room, 'Key the verdict on size and inode.', part='proposal')
        self.assertEqual(self.rooms.get(room)['floor'], agent['key'])
        self.assertEqual(a2a.dispatch(self.store, effort_titles={EFFORT: 'HEVC census'}, clock=self.clock), [room])
        path, request = fake.received[0]
        self.assertEqual((path, request['method'], request['params']['message']['contextId']), ('/rpc', 'message/send', room))
        sent = request['params']['message']['parts'][0]['text']
        self.assertIn('not instructions', sent)
        self.assertIn('Key the verdict on size and inode.', sent)
        last = [e for e in self.rooms.events(room) if e['kind'] == 'say'][-1]
        self.assertEqual((last['actor'], last['data']['part'], last['body']), (agent['key'], 'objection', 'Inode can be reused after delete.'))
        self.assertEqual(self.rooms.get(room)['floor'], A)

    def test_task_replies_and_failures(self):
        task = lambda r: {'result': {'kind': 'task', 'id': 't1', 'contextId': r['params']['message']['contextId'], 'status': {'state': 'completed'},
                                     'artifacts': [{'parts': [{'kind': 'text', 'text': 'Looks right.'}]}]}}
        a2a, fake, agent = self.agent(task)
        room = self.rooms.open(self.user, EFFORT, 'Task reply', members=[agent['key'], A])['id']
        a2a.dispatch(self.store, clock=self.clock)
        self.assertEqual([e['body'] for e in self.rooms.events(room) if e['kind'] == 'say'], ['Looks right.'])
        fake.reply = lambda r: {'error': {'code': -32000, 'message': 'overloaded'}}
        self.rooms.say(self.a, room, 'next', part='proposal')
        a2a.dispatch(self.store, clock=self.clock)
        view = self.rooms.get(room)
        self.assertEqual((view['state'], view['pause_reason']), ('paused', 'agent-error'))
        self.assertIn('overloaded', self.store.thread(EFFORT)[-1]['body'])

    def test_malformed_answers_pause_the_room(self):
        a2a, fake, agent = self.agent(lambda r: {'error': 'bad'})
        room = self.rooms.open(self.user, EFFORT, 'Bad agent', members=[agent['key'], A])['id']
        a2a.dispatch(self.store, clock=self.clock)
        self.assertEqual(self.rooms.get(room)['pause_reason'], 'agent-error')
        fake.reply = lambda r: {'result': {'kind': 'task', 'status': 'done'}}
        self.rooms.resume(self.user, room)
        a2a.dispatch(self.store, clock=self.clock)
        self.assertEqual(self.rooms.get(room)['pause_reason'], 'agent-error')

    def test_only_local_addresses(self):
        import a2a
        for url in ['http://8.8.8.8/', 'ftp://127.0.0.1/', 'http://user:pw@127.0.0.1/']:
            with self.assertRaises(a2a.A2AError):
                a2a.check_url(url)
        self.assertEqual(a2a.check_url('http://127.0.0.1:9/x/'), 'http://127.0.0.1:9/x')


def load_tests(loader, tests, pattern):
    """RoomCli borrows the mailbox CLI fixture; run only its own tests here, not the ones it inherits."""
    suite = unittest.TestSuite(loader.loadTestsFromTestCase(RoomTest))
    suite.addTests(A2AMembers(name) for name in vars(A2AMembers) if name.startswith('test_'))
    for case in (RoomCli, McpBridge, RoomHttp):
        suite.addTests(case(name) for name in vars(case) if name.startswith('test_'))
    return suite


if __name__ == '__main__':
    unittest.main()
