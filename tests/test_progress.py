"""Acceptance, attention and portfolio projections from recorded registry events."""

from contextlib import closing
import copy
import datetime as dt
import sqlite3
import unittest

import os
import effort
os.environ['CODEX_HOME'] = str(effort.ROOT / 'claude/effort-registry-tests-no-codex')  # Never the real Codex logs.
import classification
import history
import progress
import records


ACTOR = {'provider': 'codex', 'label': 'fixture'}


def criterion(number, status='open', text=None, evidence=()):
    return {'id': f'AC-{number}', 'text': text or f'Criterion {number}',
            'status': status, 'assessment': None, 'evidence': list(evidence)}


class Fixture:
    def __init__(self, db, compact):
        self.db = db
        self.compact = compact
        self.docs = {}
        db.executescript(effort.CURRENT_SCHEMA if compact else effort.LEGACY_SCHEMA)
        records.ensure(db)

    def event(self, effort_id, kind, at, **changes):
        before = self.docs.get(effort_id)
        doc = copy.deepcopy(before) if before else {
            'id': effort_id, 'title': effort_id, 'status': 'active', 'created_at': at,
            'criteria': [criterion(1)], 'evidence': [], 'outcome': 'Original outcome',
            'constraints': [], 'exclusions': [], 'revision': 0,
        }
        doc.update(changes)
        doc.update(revision=doc['revision'] + 1, updated_at=at)
        text = history.encoded(doc)
        self.db.execute('INSERT OR REPLACE INTO efforts VALUES (?, ?, ?)', (effort_id, doc['revision'], text))
        params = (effort_id, doc['revision'], kind, at, 'codex', 'fixture')
        if self.compact:
            snapshot, delta = history.compact_columns(before, text, 0, 0)
            self.db.execute('INSERT INTO events(effort,revision,kind,at,agent,session,document,delta) VALUES(?,?,?,?,?,?,?,?)',
                            (*params, history.pack(snapshot), history.pack(delta)))
        else:
            self.db.execute('INSERT INTO events(effort,revision,kind,at,agent,session,document) VALUES(?,?,?,?,?,?,?)',
                            (*params, text))
        self.docs[effort_id] = doc

    def ask(self, ask_id, effort_id, at, status='open', blocking=True):
        records.write(self.db, 'asks', {
            'id': ask_id, 'effort': effort_id, 'asked_at': at, 'kind': 'approval',
            'status': status, 'blocking': blocking, 'question': 'Can you approve the follow-up?',
        }, 'create', ACTOR, at)


class ProgressTest(unittest.TestCase):
    def test_acceptance_tracks_changes_and_evidence_in_legacy_and_compact_history(self):
        for compact in (False, True):
            with self.subTest(compact=compact), closing(sqlite3.connect(':memory:')) as db:
                f = Fixture(db, compact)
                at = '2026-11-25T11:00:00+00:00'
                e = 'E-0000000001'
                f.event(e, 'create', at)
                f.event(e, 'checkpoint', at, criteria=[criterion(1, 'met', evidence=['EV-a'])])
                f.event(e, 'checkpoint', at)
                f.event(e, 'checkpoint', at, criteria=[criterion(1, 'met', evidence=['EV-a', 'EV-b'])])
                f.event(e, 'scope', at, criteria=[criterion(1, text='Revised'), criterion(2)],
                        outcome='Expanded outcome', last_scope_change={'reason': 'User expanded the scope'})
                f.event(e, 'edit', at, criteria=[criterion(1, 'retired', text='Revised'), criterion(2)])
                f.event(e, 'handoff', at, criteria=[criterion(1, 'retired', text='Revised'),
                                                    criterion(2, 'met', evidence=['EV-c'])])
                events = list(progress.acceptance_events(db, e))
                self.assertEqual([event['revision'] for event in events], [1, 2, 4, 5, 6, 7])
                self.assertEqual([(event['met'], event['eligible']) for event in events],
                                 [(0, 1), (1, 1), (1, 1), (0, 2), (0, 1), (1, 1)])
                self.assertEqual(events[1]['changes'][0]['evidence'], ['EV-a'])
                self.assertEqual(events[2]['changes'][0]['kind'], 'reassessed')
                self.assertEqual([change['kind'] for change in events[3]['changes']], ['reopened', 'added'])
                self.assertEqual(events[3]['scope'], {'outcome': 'Expanded outcome'})
                self.assertEqual(events[3]['summary'], 'User expanded the scope')
                self.assertEqual(events[4]['changes'][0]['kind'], 'retired')

    def test_attention_counts_efforts_and_looks_for_transitions_within_72_hours(self):
        with closing(sqlite3.connect(':memory:')) as db:
            f = Fixture(db, True)
            at = '2026-11-27T11:00:00+00:00'
            older = '2026-11-26T11:00:00+00:00'
            recent = '2026-11-28T11:00:00+00:00'
            now = dt.datetime(2026, 11, 30, 11, tzinfo=dt.timezone.utc)
            for index, created in enumerate([at, older, older, older, older, recent, older], 1):
                f.event(str(index), 'create', created)
            f.event('1', 'checkpoint', at)
            f.event('1', 'checkpoint', recent)
            f.event('1', 'handoff', recent, status='handoff')
            f.event('2', 'checkpoint', older, criteria=[criterion(1, 'met', evidence=['EV-a'])])
            f.event('2', 'checkpoint', recent, criteria=[criterion(1, 'met', evidence=['EV-b'])])
            f.event('3', 'checkpoint', at, criteria=[criterion(1, 'met', evidence=['EV-c'])])
            f.event('3', 'checkpoint', recent, criteria=[criterion(1)])
            f.event('4', 'checkpoint', recent)
            f.event('4', 'finish', recent, status='complete')
            f.event('5', 'checkpoint', recent)
            f.event('5', 'archive', recent, archived={'at': recent})
            f.event('6', 'checkpoint', recent)
            f.event('7', 'handoff', recent, status='handoff')
            for ask_id, effort_id, raised, status, blocking in (
                ('A-2', '1', older, 'open', True), ('A-1', '1', at, 'open', True),
                ('A-unblocked', '7', older, 'open', False), ('A-completed', '4', older, 'open', True),
                ('A-archived', '5', older, 'open', True), ('A-defaulted', '2', older, 'defaulted', True),
            ):
                f.ask(ask_id, effort_id, raised, status, blocking)
            result = progress.attention(db, now)
            self.assertEqual((result['open_efforts'], result['blocked_efforts']), (5, 1))
            self.assertEqual([ask['id'] for ask in result['asks']], ['A-2', 'A-1'])
            self.assertEqual([(row['effort'], row['checkpoints'], row['revision'], row['last_met_at'])
                              for row in result['stalled']], [('1', 2, 3, None), ('2', 1, 3, older)])

    def test_flow_uses_full_eastern_days_and_counts_repeat_finishes_and_dashboard_transitions(self):
        with closing(sqlite3.connect(':memory:')) as db:
            f = Fixture(db, True)
            e = 'E-0000000001'
            f.event(e, 'create', '2026-10-26T03:59:59+00:00', title='Festival follow-up')
            f.event(e, 'finish', '2026-10-26T04:00:00+00:00', status='complete')
            f.event(e, 'reopen', '2026-11-01T04:00:00+00:00', status='active')
            f.event(e, 'edit', '2026-11-01T05:30:00+00:00', status='complete')
            f.event(e, 'edit', '2026-11-01T06:30:00+00:00', status='active')
            f.event(e, 'edit', '2026-11-01T06:30:00+00:00', title='Festival follow-up updated')
            f.event(e, 'finish', '2026-11-02T04:59:59+00:00', status='complete')
            f.event(e, 'reopen', '2026-11-02T05:00:00+00:00', status='active')
            f.event(e, 'archive', '2026-11-02T05:01:00+00:00', archived={'reason': 'Preserve history'})
            f.event('E-0000000002', 'create', '2026-11-02T04:59:58+00:00', title='Cinema follow-up')
            records.write(db, 'groups', {'id': 'G-active', 'title': 'Fleet', 'status': 'active',
                                        'members': [{'effort': e}]}, 'create', ACTOR, '2026-11-01')
            records.write(db, 'groups', {'id': 'G-archive', 'title': 'Archive', 'status': 'archived',
                                        'members': [{'effort': e}]}, 'create', ACTOR, '2026-11-01')
            classification.initial(db, e, {'project': 'festival-link', 'subsystem': 'messaging',
                                            'work_type': 'feature'}, 'codex', 'fixture', '2026-11-02')
            result = progress.flow(db, dt.datetime(2026, 11, 2, 16, tzinfo=dt.timezone.utc))
            self.assertEqual(result['timezone'], 'America/New_York')
            self.assertEqual(result['projects'], ['Festival Link', 'Unclassified'])
            self.assertEqual(result['groups'], [{'id': 'G-active', 'title': 'Fleet'}])
            self.assertEqual([day['date'] for day in result['days']],
                             [f'2026-10-{day}' for day in range(26, 32)] + ['2026-11-01'])
            self.assertEqual([event['kind'] for event in result['days'][0]['events']], ['finished'])
            events = result['days'][-1]['events']
            self.assertEqual([event['kind'] for event in events], ['reopened', 'finished', 'reopened', 'created', 'finished'])
            self.assertEqual([event['revision'] for event in events], [3, 4, 5, 1, 7])
            self.assertEqual(events[3]['groups'], [])
            self.assertEqual(events[-1]['groups'], ['G-active'])
