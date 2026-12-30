"""Asks, groups and effort links: validation, lifecycle, delivery, resume/status/finish wiring, links and the dashboard API.

Design: docs/ASKS_AND_GROUPS.md. The CLI is driven through effort.main so argument wiring is covered too.
"""
import contextlib
import datetime as dt
import http.client
import importlib.util
import io
import json
import os
from pathlib import Path
import sqlite3
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from unittest import mock

SOURCE = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(SOURCE))
spec = importlib.util.spec_from_file_location('effort', SOURCE / 'effort.py')
effort = importlib.util.module_from_spec(spec)
spec.loader.exec_module(effort)
os.environ['CODEX_HOME'] = str(effort.ROOT / 'claude/effort-registry-tests-no-codex')  # Never the real Codex logs.
import asks  # noqa: E402
import records  # noqa: E402
import ui_server  # noqa: E402

SCRATCH = effort.ROOT / 'claude/effort-registry-build'
IDENTITY_VARIABLES = ['CODEX_THREAD_ID', 'CLAUDE_SESSION_ID', 'CLAUDE_CODE_SESSION_ID']
S1 = 'aaaaaaaa-1111-4111-8111-aaaaaaaaaaaa'
FUTURE = '2099-11-24T18:00:00+00:00'
GONE = object()  # In a mutation table: remove the key.
WORKSPACE_COMMANDS = {'create', 'checkpoint', 'handoff', 'evidence', 'trace', 'finish', 'delete'}


def git(path, *args):
    return subprocess.run(['git', '-C', str(path), *args], check=True, capture_output=True, text=True).stdout.strip()


def decision(**over):
    data = {'kind': 'decision', 'question': 'Which cache layout should I use?', 'context': 'The cache grows by 2 GB a day.',
            'options': [{'label': 'Flat', 'consequence': 'I will keep one flat directory of files.'},
                        {'label': 'Nested', 'consequence': 'I will shard files by hash prefix.'}],
            'recommendation': {'option': 'Flat', 'why': 'It is simpler to maintain.'}, 'blocking': True, 'expires_at': FUTURE,
            'only_you': 'scope'}
    for key, value in over.items():
        if value is GONE:
            data.pop(key, None)
        else:
            data[key] = value
    return data


def info(**over):
    data = {'kind': 'info', 'question': 'What is the ci-fleet runner token path?', 'blocking': True,
            'recommendation': {'path': 'Use the fixture and defer the live check.', 'why': 'The fixture covers this path.'},
            'expires_at': FUTURE, 'only_you': 'user-only'}
    data.update(over)
    return data


def action(**over):
    data = {'kind': 'action', 'question': 'Merge example/ci-fleet#91?', 'done_when': 'The pull request shows as merged.',
            'blocking': False, 'recommendation': {'option':'agent','why':'I can take over within existing authority.'},
            'expires_at': FUTURE}
    for key, value in over.items():
        if value is GONE:
            data.pop(key, None)
        else:
            data[key] = value
    return data


def trace_data(key, title, objective='Ship the programme'):
    return {'reason': 'Lineage reviewed', 'origin': {
        'key': key, 'title': title, 'objective': objective, 'request': 'Original request', 'confidence': 'traced',
        'chain': [{'label': 'Request', 'reference': 'msg-1', 'kind': 'user-request'}]}}


class Base(unittest.TestCase):
    def setUp(self):
        SCRATCH.mkdir(parents=True, exist_ok=True)
        self.temp = tempfile.TemporaryDirectory(dir=SCRATCH)
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        self.store = self.root / 'store'
        env = mock.patch.dict(os.environ, {}, clear=False)
        env.start()
        self.addCleanup(env.stop)
        for variable in IDENTITY_VARIABLES:
            os.environ.pop(variable, None)
        cache = mock.patch.object(effort, 'DIGEST_CACHE', self.root / 'blob-digests.sqlite3')
        cache.start()
        self.addCleanup(cache.stop)
        self.repo = self.root / 'repo'
        self.repo.mkdir()
        git(self.repo, 'init', '-q', '-b', 'main')
        git(self.repo, 'config', 'user.email', 'test@example.invalid')
        git(self.repo, 'config', 'user.name', 'Asks Test')
        (self.repo / 'a.txt').write_text('a\n')
        git(self.repo, 'add', '.')
        git(self.repo, 'commit', '-qm', 'base')
        self.n = 0

    # Plumbing ------------------------------------------------------------------------------------------
    def op(self):
        self.n += 1
        return f'op-{self.n}'

    def run_cli(self, argv, data=None, env=None):
        self.n += 1
        argv = list(argv)
        if data is not None:
            path = self.root / f'data{self.n}.json'
            path.write_text(json.dumps(data))
            argv += ['--data', str(path)]
        out, err = io.StringIO(), io.StringIO()
        with mock.patch.dict(os.environ, env or {}, clear=False), contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            code = effort.main(['--store', str(self.store), *argv])
        return code, out.getvalue(), err.getvalue()

    def agent(self, argv, data=None, sid=None, agent='claude', rev=None, op=None, opid=True):
        extra = []
        if rev is not None:
            extra += ['--expect-revision', str(rev)]
        if opid:
            extra += ['--op-id', op or self.op()]
        extra += ['--agent', agent, '--session', 'label']
        if argv[0] in WORKSPACE_COMMANDS:
            extra += ['--workspace', str(self.repo)]
        env = {} if sid is None else {('CODEX_THREAD_ID' if agent == 'codex' else 'CLAUDE_CODE_SESSION_ID'): sid}
        return self.run_cli([*argv, *extra], data, env)

    def human(self, argv, data=None, rev=None, op=None, env=None):
        extra = []
        if rev is not None:
            extra += ['--expect-revision', str(rev)]
        return self.run_cli([*argv, *extra, '--op-id', op or self.op()], data, env)

    def good(self, result):
        code, out, err = result
        self.assertEqual(code, 0, err)
        return out

    def jgood(self, result):
        return json.loads(self.good(result))

    def bad(self, result, *phrases):
        code, out, err = result
        self.assertEqual(code, 2, (out, err))
        for phrase in phrases:
            self.assertIn(phrase, err)
        return err

    def sql(self, sql, *args, file='registry.sqlite3'):
        path = self.store / file
        if not path.exists():
            return []
        db = sqlite3.connect(path)
        try:
            return db.execute(sql, args).fetchall()
        except sqlite3.OperationalError:
            return []
        finally:
            db.close()

    # Records -------------------------------------------------------------------------------------------
    def new_effort(self, title='Queue fix', next_='Fix it', criteria=None):
        data = {'title': title, 'request': 'Fix the queue', 'outcome': 'Queue never deadlocks',
                'criteria': criteria or ['No deadlock'], 'work': ['Fix'], 'next': next_}
        return self.jgood(self.agent(['create', '--json'], data, opid=True))['effort']

    def effort_doc(self, effort_id):
        reg = effort.Registry(self.store)
        try:
            return reg.get(effort_id)
        finally:
            reg.db.close()

    def rev(self, effort_id):
        return self.effort_doc(effort_id)['revision']

    def ask(self, effort_id, data=None, sid=None, **kw):
        return self.jgood(self.agent(['ask', 'create', effort_id, '--json'], data or decision(), sid=sid, **kw))['ask']

    def show(self, ask_id):
        return self.jgood(self.run_cli(['ask', 'show', ask_id, '--json']))

    def answer(self, ask_id, data, rev=None, env=None, op=None):
        return self.human(['ask', 'answer', ask_id, '--json'], data, rev=rev or self.show(ask_id)['revision'], env=env, op=op)

    def ask_step(self, name, ask_id, data=None, sid=None):
        argv = ['ask', name, ask_id, '--json']
        return self.agent(argv, data, sid=sid, rev=self.show(ask_id)['revision'])

    def group(self, title='Queue programme', members=(), goal='Make the queue robust', notes=()):
        data = {'title': title, 'goal': goal, 'notes': list(notes), 'members': list(members)}
        return self.jgood(self.agent(['group', 'create', '--json'], data))['group']

    def group_show(self, group_id):
        return self.jgood(self.run_cli(['group', 'show', group_id, '--json']))

    def group_step(self, name, group_id, data=None, efforts=()):
        revision = self.group_show(group_id)['revision']
        return self.agent(['group', name, group_id, *efforts, '--json'], data, rev=revision)

    def link(self, source, target, kind='blocks', note=None):
        argv = ['link', source, target, '--kind', kind, '--json'] + (['--note', note] if note else [])
        return self.agent(argv, opid=False)

    def links(self, effort_id=None):
        return json.loads(self.good(self.run_cli(['links', *([effort_id] if effort_id else []), '--json'])))

    def ask_count(self):
        return self.sql('SELECT COUNT(*) FROM asks')[0][0] if self.sql('SELECT COUNT(*) FROM asks') else 0

    def messages(self):
        return self.sql('SELECT to_kind, to_value, effort, subject, body FROM messages ORDER BY id', file='sessions.sqlite3')


# Ask validation --------------------------------------------------------------------------------------------

class AskValidationTest(Base):
    def setUp(self):
        super().setUp()
        self.eid = self.new_effort()['id']

    def reject(self, data, *phrases):
        self.bad(self.agent(['ask', 'create', self.eid], data), 'The ask was not recorded', *phrases)

    def test_each_rule_rejects_and_names_the_problem(self):
        three = [{'label': label, 'consequence': f'I will go ahead with {label}.'} for label in ['One', 'Two', 'Three', 'Four', 'Five']]
        cases = [
            ('no question mark', decision(question='Which layout should I use'), 'must end with "?"'),
            ('two question marks', decision(question='Which layout? Or which tool?'), 'more than one "?"'),
            ('multiple sentences', decision(question='We need a layout. Which one should I use?'), 'single sentence'),
            ('chained', decision(question='Should I merge the PR and should I delete the branch?'), 'asks two things'),
            ('the user', decision(question='Should the user pick the layout?'), 'address the user directly'),
            ('the owner', decision(question='Does the owner want the flat layout?'), 'address the user directly'),
            ('non-question starter', decision(question='Pick the layout?'), 'must start with a question word'),
            ('no options', decision(options=GONE), 'needs 2'),
            ('one option', decision(options=three[:1]), 'needs 2'),
            ('five options', decision(options=three, recommendation={'option': 'One', 'why': 'First.'}), 'needs 2'),
            ('no consequence', decision(options=[{'label': 'Flat'}, {'label': 'Nested', 'consequence': 'I will shard files.'}]),
             'consequence', 'must be non-empty text'),
            ('short consequence', decision(options=[{'label': 'Flat', 'consequence': 'Do it'},
                                                    {'label': 'Nested', 'consequence': 'I will shard files.'}]), 'too short'),
            ('duplicate labels', decision(options=[{'label': 'Flat', 'consequence': 'I will keep one directory.'},
                                                   {'label': 'flat', 'consequence': 'I will use a different layout.'}]),
             'labels must be distinct'),
            ('no recommendation', decision(recommendation=GONE), 'recommendation must provide'),
            ('missing expiry', decision(expires_at=GONE), 'expires_at must be a future'),
            ('past expiry', decision(expires_at='2000-01-01T00:00:00Z'), 'expires_at must be a future'),
            ('info without fallback', info(recommendation=None), 'recommendation must provide path'),
            ('timeout cannot claim done', action(recommendation={'option': 'done', 'why': 'Simpler.'}),
             'only the user can report done'),
            ('bad recommendation option', decision(recommendation={'option': 'Zig', 'why': 'Fast.'}),
             'recommendation.option must name one of the options'),
            ('string blocking', decision(blocking='yes'), 'blocking must be true or false'),
            ('missing blocking', decision(blocking=GONE), 'blocking must be true or false'),
            ('blocking without only_you', decision(only_you=GONE), 'must set only_you', 'decide it yourself'),
            ('unknown only_you', decision(only_you='unsure'), 'only_you must be one of'),
            ('unhashable only_you', decision(only_you=['scope']), 'only_you must be one of'),
            ('unknown only_you on a notice', decision(blocking=False, only_you='unsure'), 'only_you must be one of'),
            ('too many words', decision(context='word ' * 150), 'the limit is 150'),
            ('long context', decision(context='x' * 1201), 'context is 1201 characters'),
            ('info with options', info(options=decision()['options']), 'takes no options'),
            ('action without done_when', action(done_when=GONE), 'done_when'),
            ('default without timezone', decision(expires_at='2099-11-24T18:00:00'),
             'expires_at must be a future ISO timestamp with a time zone'),
            ('default bad option', decision(default={'option': 'Zig', 'after': '2026-11-24T18:00:00+00:00'}),
             'default.option must name one of the options'),
        ]
        for name, data, *phrases in cases:
            with self.subTest(name):
                self.reject(data, *phrases)
        self.assertEqual(self.ask_count(), 0)

    def test_every_problem_is_listed_at_once(self):
        data = decision(question='Pick the layout', options=GONE, recommendation=GONE, blocking='yes')
        err = self.bad(self.agent(['ask', 'create', self.eid], data))
        for phrase in ['must end with "?"', 'must start with a question word', 'needs 2', 'recommendation must provide',
                       'blocking must be true or false']:
            self.assertIn(phrase, err)
        self.assertEqual(self.ask_count(), 0)

    def test_configured_user_name_is_rejected(self):
        self.good(self.run_cli(['config', '--user-name', 'Paul']))
        self.reject(decision(question='Should Paul pick the layout?'), 'address the user directly')
        self.reject(decision(question="Does Paul's team want the flat layout?"), 'address the user directly')
        self.assertEqual(self.ask_count(), 0)
        self.ask(self.eid, decision(question='Do you want the flat layout?'))

    def test_well_formed_asks_are_accepted(self):
        approval = decision(kind='approval', question='Ok to merge example/ci-fleet#91 into main?',
                            options=[{'label': 'Merge', 'consequence': 'I will merge and delete the branch.'},
                                     {'label': 'Hold', 'consequence': 'I will leave the pull request open.'}],
                            recommendation={'option': 'Merge', 'why': 'CI is green.'})
        docs = {kind: self.ask(self.eid, data) for kind, data in
                [('decision', decision()), ('approval', approval), ('action', action()), ('info', info())]}
        self.assertEqual({k: d['status'] for k, d in docs.items()}, {k: 'open' for k in docs})
        self.assertEqual([o['id'] for o in docs['decision']['options']], ['a', 'b'])
        self.assertEqual(docs['decision']['recommendation']['option'], 'a')
        self.assertEqual([o['id'] for o in docs['action']['options']], ['done', 'wont', 'agent'])
        self.assertEqual(docs['info']['options'], [])

    def test_word_limit_counts_everything_the_user_reads(self):
        data = decision()
        used = asks.reading_words(data['question'], None, data['options'], {'why': data['recommendation']['why']}, None)
        self.ask(self.eid, decision(context=' '.join(['word'] * (150 - used))))
        self.reject(decision(question='Which other layout should I use?', context=' '.join(['word'] * (151 - used))),
                    'a blocking ask is 151 words')

    def test_notices_and_decisions_already_taken_need_no_reason(self):
        long = ' '.join(['word'] * 200)
        self.ask(self.eid, decision(blocking=False, only_you=GONE, context=long))
        taken = self.ask(self.eid, decision(question='Which index should I use?', only_you=GONE, context=long,
                                            decided={'option': 'Flat', 'why': 'It is simpler.'}))
        self.assertEqual(taken['status'], 'defaulted')

    def test_reason_is_shown_and_older_asks_without_one_still_render(self):
        doc = self.ask(self.eid)
        self.assertEqual(doc['only_you'], 'scope')
        self.assertIn('Why you: changes agreed scope', asks.describe(doc))
        doc.pop('only_you')
        self.assertNotIn('Why you', asks.describe(doc))

    def test_colon_and_abbreviations_are_not_sentence_breaks(self):
        self.ask(self.eid, decision(question='Which layout: flat or nested?'))
        self.ask(self.eid, decision(question='Should I use e.g. Redis or a file cache?'))
        self.reject(decision(question='Use flat. Should I?'), 'single sentence')

    def test_default_deadline_is_stored_in_utc(self):
        doc = self.ask(self.eid, decision(expires_at=GONE, default={'option': 'Flat', 'after': '2099-11-24T18:00:00+02:00'}))
        self.assertEqual(doc['expires_at'], '2099-11-24T16:00:00+00:00')
        self.assertEqual(doc['default'], {'option': 'a', 'after': doc['expires_at']})


# Duplicates, supersede, lifecycle ---------------------------------------------------------------------------

class AskLifecycleTest(Base):
    def setUp(self):
        super().setUp()
        self.eid = self.new_effort()['id']

    def test_duplicate_open_question_is_refused_until_it_is_no_longer_pending(self):
        first = self.ask(self.eid)
        self.bad(self.agent(['ask', 'create', self.eid], decision(question='which cache layout should I use?')), first['id'], 'already asks this')
        self.assertEqual(self.ask_count(), 1)
        self.good(self.answer(first['id'], {'option': 'a'}))
        self.ask(self.eid)  # An answered ask no longer blocks asking again.
        other = self.new_effort('Other')
        self.ask(other['id'])  # Duplicates are per effort.

    def test_supersedes_replaces_the_old_ask_in_one_transaction(self):
        old = self.ask(self.eid)
        new = self.ask(self.eid, decision(supersedes=old['id']))
        stored = self.show(old['id'])
        self.assertEqual((stored['status'], stored['superseded_by'], stored['revision']), ('superseded', new['id'], 2))
        self.assertEqual(self.show(new['id'])['status'], 'open')
        old_events = self.sql('SELECT kind, at FROM record_events WHERE record=? ORDER BY sequence', old['id'])
        new_events = self.sql('SELECT kind, at FROM record_events WHERE record=?', new['id'])
        self.assertEqual([k for k, _ in old_events], ['create', 'superseded'])
        self.assertEqual(old_events[1][1], new_events[0][1])
        self.bad(self.agent(['ask', 'create', self.eid], decision(question='Which other layout?', supersedes=old['id'])),
                 'only an open or defaulted ask can be superseded')

    def test_supersedes_must_name_an_ask_on_the_same_effort(self):
        other = self.new_effort('Other')
        elsewhere = self.ask(other['id'])
        self.bad(self.agent(['ask', 'create', self.eid], decision(question='Which other layout?', supersedes=elsewhere['id'])), 'is not an ask on')
        self.bad(self.agent(['ask', 'create', self.eid], decision(question='Which other layout?', supersedes='A-00000000')), 'is not an ask on')
        self.bad(self.agent(['ask', 'create', self.eid], decision(question='Which other layout?', supersedes='nope')), 'supersedes must be an ask ID')

    def test_answer_by_option_id_label_and_text(self):
        a = self.ask(self.eid)
        done = self.jgood(self.answer(a['id'], {'option': 'a', 'text': ' also keep logs '}))['ask']
        self.assertEqual(done['status'], 'answered')
        self.assertEqual((done['answer']['option'], done['answer']['text'], done['answer']['by'], done['answer']['overrides']),
                         ('a', 'also keep logs', 'cli:cli', False))
        b = self.ask(self.eid, decision(question='Which index should I build?'))
        self.assertEqual(self.jgood(self.answer(b['id'], {'option': 'nested'}))['ask']['answer']['option'], 'b')
        self.bad(self.answer(b['id'], {'option': 'a'}), 'only open or defaulted asks can be answered')
        c = self.ask(self.eid, decision(question='Which format should I write?'))
        self.bad(self.answer(c['id'], {'option': 'zig'}), 'choose one of')
        self.bad(self.answer(c['id'], {'option': 'a', 'bogus': 1}), 'answer takes')

    def test_info_answer_needs_text_only(self):
        a = self.ask(self.eid, info())
        self.bad(self.answer(a['id'], {}), 'needs an answer text')
        self.bad(self.answer(a['id'], {'text': '  '}), 'needs an answer text')
        self.bad(self.answer(a['id'], {'option': 'a', 'text': '/x'}), 'text only')
        done = self.jgood(self.answer(a['id'], {'text': '/example/token'}))['ask']
        self.assertEqual((done['status'], done['answer']['text'], done['answer']['option']), ('answered', '/example/token', None))

    def test_action_ask_answers(self):
        a = self.ask(self.eid, action())
        done = self.jgood(self.answer(a['id'], {'option': 'done', 'text': 'merged by hand'}))['ask']
        self.assertEqual((done['answer']['option'], done['answer']['text']), ('done', 'merged by hand'))

    def test_proceed_defaults_and_override_is_recorded(self):
        a = self.ask(self.eid)
        step = self.jgood(self.ask_step('proceed', a['id'], {'option': 'Flat', 'why': 'User away; simplest option'}))['ask']
        self.assertEqual(step['status'], 'defaulted')
        self.assertEqual((step['decided']['option'], step['decided']['why']), ('a', 'User away; simplest option'))
        self.bad(self.ask_step('proceed', a['id'], {'option': 'a', 'why': 'again'}), 'only an open ask')
        confirmed = self.jgood(self.answer(a['id'], {'option': 'a'}))['ask']
        self.assertFalse(confirmed['answer']['overrides'])
        b = self.ask(self.eid, decision(question='Which index should I build?'))
        self.good(self.ask_step('proceed', b['id'], {'option': 'a', 'why': 'Fast to do'}))
        overridden = self.jgood(self.answer(b['id'], {'option': 'b'}))['ask']
        self.assertTrue(overridden['answer']['overrides'])
        self.assertEqual(overridden['decided']['option'], 'a')

    def test_proceed_validation(self):
        a = self.ask(self.eid)
        self.bad(self.ask_step('proceed', a['id'], {'option': 'a'}), 'why is required')
        self.bad(self.ask_step('proceed', a['id'], {'option': 'zig', 'why': 'x'}), 'option must be one of')
        i = self.ask(self.eid, info())
        self.bad(self.ask_step('proceed', i['id'], {'option': 'a', 'why': 'x'}), 'follows its recommendation at expiry')

    def test_created_with_decided_starts_defaulted(self):
        a = self.ask(self.eid, decision(decided={'option': 'Nested', 'why': 'Decided while away'}))
        self.assertEqual((a['status'], a['decided']['option']), ('defaulted', 'b'))
        self.bad(self.agent(['ask', 'create', self.eid], action(decided={'option': 'done', 'why': 'x'})), 'only the user can report done')
        self.bad(self.agent(['ask', 'create', self.eid], info(decided={'option': 'a', 'why': 'x'})), 'not available for info asks')

    def test_withdraw(self):
        a = self.ask(self.eid)
        self.bad(self.ask_step('withdraw', a['id'], {}), 'withdraw takes')
        done = self.jgood(self.ask_step('withdraw', a['id'], {'reason': 'No longer needed'}))['ask']
        self.assertEqual((done['status'], done['withdrawn']['reason']), ('withdrawn', 'No longer needed'))
        self.bad(self.answer(a['id'], {'option': 'a'}), 'only open or defaulted asks can be answered')
        self.bad(self.ask_step('withdraw', a['id'], {'reason': 'twice'}), 'only open or defaulted asks can be withdrawn')
        d = self.ask(self.eid, decision(question='Which index should I build?', decided={'option': 'a', 'why': 'x'}))
        self.assertEqual(self.jgood(self.ask_step('withdraw', d['id'], {'reason': 'moot'}))['ask']['status'], 'withdrawn')

    def test_ack_only_after_answer_and_only_once(self):
        a = self.ask(self.eid)
        self.bad(self.ask_step('ack', a['id']), 'only an answered ask is acknowledged')
        self.good(self.answer(a['id'], {'option': 'a'}))
        done = self.jgood(self.ask_step('ack', a['id']))['ask']
        self.assertEqual(done['acknowledged']['provider'], 'claude')
        self.assertEqual(done['status'], 'answered')
        self.bad(self.ask_step('ack', a['id']), 'already acknowledged')

    def test_stale_revision_is_rejected(self):
        a = self.ask(self.eid)
        self.bad(self.human(['ask', 'answer', a['id']], {'option': 'a'}, rev=7), 'Stale ask revision: expected 7, current 1')
        self.bad(self.agent(['ask', 'proceed', a['id']], {'option': 'a', 'why': 'x'}, rev=7), 'Stale ask revision')
        self.assertEqual(self.show(a['id'])['status'], 'open')

    def test_op_id_replay_returns_the_same_receipt(self):
        data = decision()
        first = self.jgood(self.agent(['ask', 'create', self.eid, '--json'], data, op='fixed-op'))
        again = self.jgood(self.agent(['ask', 'create', self.eid, '--json'], data, op='fixed-op'))
        self.assertFalse(first['replayed'])
        self.assertTrue(again['replayed'])
        self.assertEqual(again['ask']['id'], first['ask']['id'])
        self.assertEqual(self.ask_count(), 1)
        self.bad(self.agent(['ask', 'create', self.eid], decision(question='Which index should I build?'), op='fixed-op'),
                 'already used with different input')
        self.assertEqual(self.ask_count(), 1)

    def test_answer_replay_does_not_resend_the_message(self):
        a = self.ask(self.eid)
        first = self.jgood(self.answer(a['id'], {'option': 'a'}, op='answer-op'))
        again = self.jgood(self.answer(a['id'], {'option': 'a'}, rev=1, op='answer-op'))
        self.assertTrue(again['replayed'])
        self.assertEqual(again['ask']['revision'], first['ask']['revision'])
        self.assertEqual(len(self.messages()), 1)
        self.bad(self.answer(a['id'], {'option': 'b'}, rev=1, op='answer-op'), 'already used with different input')

    def test_answer_is_refused_inside_an_agent_session(self):
        a = self.ask(self.eid)
        for variable in IDENTITY_VARIABLES:
            with self.subTest(variable):
                self.bad(self.answer(a['id'], {'option': 'a'}, env={variable: S1}), 'Answers come from the user')
        self.assertEqual(self.show(a['id'])['status'], 'open')
        self.assertEqual(self.messages(), [])


# Delivery --------------------------------------------------------------------------------------------------

class AnswerDeliveryTest(Base):
    def setUp(self):
        super().setUp()
        self.eid = self.new_effort()['id']

    def test_answer_goes_to_the_asking_session_when_known(self):
        self.good(self.run_cli(['resume', self.eid], env={'CLAUDE_CODE_SESSION_ID': S1}))  # Registers the session.
        a = self.ask(self.eid, sid=S1)
        self.assertEqual(a['asked_by']['session'], 'claude:' + S1)
        self.good(self.answer(a['id'], {'option': 'b'}))
        (to_kind, to_value, effort_id, subject, body), = self.messages()
        self.assertEqual((to_kind, to_value, effort_id), ('session', 'claude:' + S1, self.eid))
        self.assertIn(a['id'], subject)
        self.assertIn('Nested', body)
        self.assertIn('ask ack ' + a['id'], body)

    def test_answer_goes_to_the_effort_when_the_asker_has_no_session(self):
        a = self.ask(self.eid)
        self.assertIsNone(a['asked_by']['session'])
        self.good(self.answer(a['id'], {'option': 'a'}))
        (to_kind, to_value, effort_id, *_), = self.messages()
        self.assertEqual((to_kind, to_value, effort_id), ('effort', self.eid, self.eid))

    def test_asking_registers_the_session_so_the_answer_reaches_it(self):
        # No resume first: creating the ask is enough for the answer to be routed back to the asking session.
        a = self.ask(self.eid, sid=S1)
        self.good(self.answer(a['id'], {'option': 'a'}))
        (to_kind, to_value, *_), = self.messages()
        self.assertEqual(to_kind, 'session')

    def test_answer_goes_to_the_effort_when_the_asking_session_is_unknown(self):
        a = self.ask(self.eid)  # Created without a harness session ID in the environment.
        self.good(self.answer(a['id'], {'option': 'a'}))
        (to_kind, to_value, *_), = self.messages()
        self.assertEqual((to_kind, to_value), ('effort', self.eid))


# Isolation from the effort ------------------------------------------------------------------------------------

class IsolationTest(Base):
    def test_writing_records_never_changes_an_effort(self):
        a, b = self.new_effort('A'), self.new_effort('B')
        self.good(self.agent(['handoff', a['id']], {'summary': 's', 'next': 'Someone continues', 'processes': []}, rev=1))
        before = {e['id']: self.effort_doc(e['id']) for e in (a, b)}
        self.assertEqual(before[a['id']]['status'], 'handoff')
        ask = self.ask(a['id'], sid=S1)
        self.good(self.answer(ask['id'], {'option': 'a'}))
        self.good(self.ask_step('ack', ask['id'], sid=S1))
        group = self.group(members=[a['id'], b['id']])
        self.good(self.group_step('edit', group['id'], {'goal': 'New goal'}))
        link = self.jgood(self.link(a['id'], b['id']))
        self.good(self.agent(['unlink', str(link['id'])], opid=False))
        after = {e['id']: self.effort_doc(e['id']) for e in (a, b)}
        self.assertEqual(before, after)
        events = self.sql('SELECT COUNT(*) FROM events WHERE effort=?', a['id'])[0][0]
        self.assertEqual(events, 2)


# Resume ----------------------------------------------------------------------------------------------------

class ResumeTest(Base):
    def setUp(self):
        super().setUp()
        self.e1 = self.new_effort('First')['id']
        self.e2 = self.new_effort('Second')['id']
        self.g = self.group('Programme', [self.e1, self.e2], 'Ship the programme', ['Never touch production'])['id']
        self.link_id = self.jgood(self.link(self.e1, self.e2, 'blocks', 'needs the schema'))['id']

    def resume(self, effort_id, as_json=False):
        out = self.good(self.run_cli(['resume', effort_id] + (['--json'] if as_json else [])))
        return json.loads(out) if as_json else out

    def test_text_shows_asks_groups_and_links_from_both_ends(self):
        a = self.ask(self.e1)
        text = self.resume(self.e1)
        self.assertIn('Blocking asks:', text)
        self.assertIn(a['id'], text)
        self.assertNotIn('was answered', text)
        self.assertIn(f'Group {self.g}: Programme', text)
        self.assertIn('Goal: Ship the programme', text)
        self.assertIn('Group note (applies to this effort): Never touch production', text)
        self.assertIn(f'- {self.e2} [active] Second', text)
        self.assertIn('Linked efforts:', text)
        self.assertIn(f'#{self.link_id} Blocks {self.e2} [active] Second — needs the schema', text)
        other = self.resume(self.e2)
        self.assertIn(f'#{self.link_id} Blocked by {self.e1} [active] First', other)
        self.assertIn(f'- {self.e1} [active] First', other)
        self.assertNotIn(a['id'], other)

    def test_json_view(self):
        a = self.ask(self.e1)
        view = self.resume(self.e1, as_json=True)
        self.assertEqual([i['id'] for i in view['asks']['items']], [a['id']])
        self.assertEqual(view['asks']['warnings'], [])
        self.assertEqual(view['groups'], [{'id': self.g, 'title': 'Programme', 'goal': 'Ship the programme', 'notes': ['Never touch production']}])
        self.assertEqual([(x['phrase'], x['other'], x['kind']) for x in view['links']], [('Blocks', self.e2, 'blocks')])
        self.assertEqual([x['phrase'] for x in self.resume(self.e2, as_json=True)['links']], ['Blocked by'])

    def test_answered_ask_shows_attention_until_acknowledged(self):
        a = self.ask(self.e1)
        self.good(self.answer(a['id'], {'option': 'a'}))
        text = self.resume(self.e1)
        self.assertIn(f'ATTENTION: {a["id"]} was answered: a (Flat)', text)
        self.assertIn(f'ask ack {a["id"]} --expect-revision 2', text)
        view = self.resume(self.e1, as_json=True)
        self.assertEqual(len(view['asks']['items']), 1)
        self.assertIn('was answered', view['asks']['warnings'][0])
        self.good(self.ask_step('ack', a['id']))
        self.assertNotIn(a['id'], self.resume(self.e1))
        self.assertEqual(self.resume(self.e1, as_json=True)['asks'], {'items': [], 'warnings': []})

    def test_expiry_records_a_fallback_once_then_allows_a_late_answer(self):
        when = dt.datetime(2026, 12, 2, 15, tzinfo=dt.timezone.utc)
        with mock.patch.object(effort.asks, 'utc_now', return_value=when):
            past = self.ask(self.e1, decision(expires_at=(when + dt.timedelta(minutes=2)).isoformat()))
            question = self.ask(self.e1, info(expires_at=(when + dt.timedelta(minutes=2)).isoformat()))
        with mock.patch.object(effort.asks, 'utc_now', return_value=when + dt.timedelta(minutes=2)):
            text = self.resume(self.e1)
            self.assertIn('Selected at expiry: a (Flat)', text)
            self.assertIn('Use the fixture and defer the live check.', text)
            self.assertNotIn(f'ATTENTION: {past["id"]}', text)
            for ask in (past, question):
                updated = self.show(ask['id'])
                self.assertEqual((updated['status'], updated['revision'], updated['answer']), ('defaulted', 2, None))
                self.assertEqual(updated['decided']['source'], 'expiry')
                self.assertEqual(updated['decided']['by']['provider'], 'registry')
            self.assertEqual(self.sql("SELECT COUNT(*) FROM record_events WHERE kind='expired'")[0][0], 2)
            self.good(self.answer(past['id'], {'option': 'b'}))
            self.assertTrue(self.show(past['id'])['answer']['overrides'])

    def test_legacy_ask_gets_one_grace_period_at_migration(self):
        reg = effort.Registry(self.store)
        with contextlib.closing(reg.db) as db:
            fields = effort.asks.validate(decision())
            fields.pop('expires_at')
            fields['default'] = None
            stamp = '2026-11-01T12:00:00+00:00'
            actor = {'provider': 'codex', 'key': None, 'label': 'legacy'}
            with db:
                records.ensure(db)
                doc, _ = effort.asks.create('A-00000000',reg.get(self.e1),actor,fields,[])
                records.write(db,'asks',doc,'create',actor,stamp)
            start = dt.datetime(2026, 12, 2, 15, tzinfo=dt.timezone.utc)
            self.assertEqual(effort.asks.advance(db, start), 1)
            doc = records.get(db,'asks','A-00000000')
            self.assertEqual(doc['expires_at'], (start + dt.timedelta(days=7)).isoformat())
            self.assertEqual(effort.asks.advance(db, start + dt.timedelta(days=1)), 0)
            self.assertEqual(records.get(db,'asks','A-00000000')['revision'], 2)

    def test_legacy_elapsed_deadline_applies_its_original_fallback(self):
        actor = {'provider': 'codex', 'key': None, 'label': 'legacy'}
        stamp = '2026-11-01T12:00:00+00:00'
        old_deadline = '2026-11-02T12:00:00+00:00'
        with contextlib.closing(effort.Registry(self.store).db) as db:
            with db:
                records.ensure(db)
                fields = effort.asks.validate(decision())
                fields.pop('expires_at')
                fields['default'] = {'option': 'b', 'after': old_deadline}
                doc, _ = effort.asks.create('A-00000000', records.effort_docs(db, [self.e1])[self.e1], actor, fields, [])
                records.write(db, 'asks', doc, 'create', actor, stamp)
            self.assertEqual(effort.asks.advance(db, dt.datetime(2026, 12, 1, tzinfo=dt.timezone.utc)), 1)
            migrated = records.get(db, 'asks', doc['id'])
            self.assertEqual(migrated['expires_at'], old_deadline)
            self.assertEqual((migrated['status'], migrated['decided']['option']), ('defaulted', 'b'))

    def test_override_is_called_out(self):
        a = self.ask(self.e1, decision(decided={'option': 'a', 'why': 'Away'}))
        self.good(self.answer(a['id'], {'option': 'b'}))
        self.assertIn('overrides the decision taken without an answer', self.resume(self.e1))

    def test_effort_without_records_has_no_sections(self):
        text = self.resume(self.new_effort('Lonely')['id'])
        for heading in ['Asks (waiting', 'Linked efforts:', 'Group G-']:
            self.assertNotIn(heading, text)


# Finish and next-action warning ----------------------------------------------------------------------------

class FinishAndWarningTest(Base):
    def finishable(self):
        eid = self.new_effort(criteria=['Works'])['id']
        self.good(self.agent(['evidence', eid], {'criteria': ['AC-1'], 'summary': 'Observed', 'reference': 'manual'}, rev=1))
        ref = self.effort_doc(eid)['evidence'][0]['id']
        data = {'summary': 'Done', 'next': 'Complete', 'work': [], 'blockers': [], 'processes': [],
                'assessments': [{'id': 'AC-1', 'status': 'met', 'evidence': [ref], 'reason': 'Observed working'}]}
        self.good(self.agent(['checkpoint', eid], data, rev=2))
        return eid

    def test_finishing_closes_stale_blocking_ask(self):
        eid = self.finishable()
        a = self.ask(eid)
        self.good(self.agent(['finish', eid], rev=3))
        self.assertEqual(self.effort_doc(eid)['status'], 'complete')
        self.assertEqual(self.show(a['id'])['status'], 'withdrawn')
        self.assertEqual(self.jgood(self.run_cli(['ask', 'list', '--json'])), [])

    def test_defaulted_ask_does_not_block_finish(self):
        eid = self.finishable()
        self.ask(eid, decision(decided={'option': 'a', 'why': 'Away'}))
        self.good(self.agent(['finish', eid], rev=3))
        self.assertEqual(self.effort_doc(eid)['status'], 'complete')

    def test_notices_close_at_finish_and_stay_closed_on_reopen(self):
        eid = self.finishable()
        nonblocking = self.ask(eid, decision(blocking=False))
        decided = self.ask(eid, decision(question='Which index should I build?', decided={'option':'a','why':'Away'}))
        answered = self.ask(eid, action())
        self.good(self.answer(answered['id'], {'option':'agent'}))
        self.good(self.agent(['finish', eid], rev=3))
        self.assertEqual(self.show(nonblocking['id'])['status'], 'withdrawn')
        self.assertEqual(self.show(decided['id'])['status'], 'withdrawn')
        ending = self.show(answered['id'])
        self.assertEqual((ending['status'], ending['answer']['option']), ('answered', 'agent'))
        self.assertIsNone(ending['acknowledged'])
        self.assertIsNotNone(ending['closed_with_effort'])
        self.good(self.agent(['reopen', eid, '--workspace', str(self.repo)], {'reason':'Follow-up','next':'Do follow-up'}, rev=4))
        self.assertEqual(self.jgood(self.run_cli(['ask','list','--notices','--effort',eid,'--json'])), [])

    def test_cannot_ask_about_a_complete_effort(self):
        eid = self.finishable()
        self.good(self.agent(['finish', eid], rev=3))
        self.bad(self.agent(['ask', 'create', eid], decision()), 'Effort is complete')

    def test_checkpoint_warns_when_next_waits_on_the_user_without_an_ask(self):
        eid = self.new_effort()['id']
        data = {'summary': 's', 'next': 'The owner merges #91 once CI is green', 'processes': []}
        code, out, err = self.agent(['checkpoint', eid, '--json'], data, rev=1)
        self.assertEqual(code, 0, err)
        self.assertIn('effort: warning: The next action waits on the user', err)
        self.assertIn('effort ask create', json.loads(out)['warnings'][0])
        self.ask(eid)
        code, out, err = self.agent(['checkpoint', eid, '--json'], data, rev=2)
        self.assertEqual(code, 0, err)
        self.assertNotIn('warning', err)
        self.assertNotIn('warnings', json.loads(out))

    def test_warning_for_configured_name_create_handoff_and_neutral_text(self):
        self.good(self.run_cli(['config', '--user-name', 'Paul']))
        code, out, err = self.agent(['create', '--json'], {'title': 'T', 'request': 'r', 'outcome': 'o', 'criteria': ['c'],
                                                           'next': 'Paul reviews the diff'})
        self.assertEqual(code, 0, err)
        self.assertIn('waits on the user', err)
        eid = json.loads(out)['effort']['id']
        code, _, err = self.agent(['checkpoint', eid], {'summary': 's', 'next': 'Fix the queue lock ordering', 'processes': []}, rev=1)
        self.assertEqual((code, err), (0, ''))
        code, _, err = self.agent(['handoff', eid], {'summary': 's', 'next': 'Paul decides', 'processes': []}, rev=2)
        self.assertEqual(code, 0, err)
        self.assertIn('waits on the user', err)


# Status and inbox ------------------------------------------------------------------------------------------

class StatusAndInboxTest(Base):
    def setUp(self):
        super().setUp()
        self.e1 = self.new_effort('First')['id']
        self.e2 = self.new_effort('Second')['id']
        self.g = self.group('Only first', [self.e1])['id']

    def test_status_shows_counts_and_filters_by_group(self):
        self.ask(self.e1)
        self.ask(self.e1, decision(question='Which index should I build?', blocking=False))
        self.ask(self.e1, decision(question='Which format should I write?', decided={'option': 'a', 'why': 'Away'}))
        text = self.good(self.run_cli(['status']))
        self.assertIn('1 blocking ask waiting on the user', text)
        self.assertIn('active; 1 blocking ask]', text)
        self.assertNotIn('open asks', text)
        self.assertNotIn('to review', text)
        rows = {r['id']: r for r in json.loads(self.good(self.run_cli(['status', '--json'])))}
        self.assertEqual((rows[self.e1]['asks_open'], rows[self.e1]['asks_defaulted'], rows[self.e1]['groups']), (2, 1, [self.g]))
        self.assertEqual((rows[self.e2]['asks_open'], rows[self.e2]['groups']), (0, []))
        filtered = json.loads(self.good(self.run_cli(['status', '--group', self.g, '--json'])))
        self.assertEqual([r['id'] for r in filtered], [self.e1])
        self.bad(self.run_cli(['status', '--group', 'G-00000000']), 'Unknown group')

    def test_ask_list_orders_the_inbox_and_filters(self):
        open_ = self.ask(self.e1, decision(question='Which index should I build?', blocking=False))
        defaulted = self.ask(self.e1, decision(question='Which format should I write?', decided={'option': 'a', 'why': 'Away'}))
        blocking = self.ask(self.e2, decision())
        answered = self.ask(self.e2, decision(question='Which queue should I drain?'))
        self.good(self.answer(answered['id'], {'option': 'a'}))
        acked = self.ask(self.e2, decision(question='Which lock should I take?'))
        self.good(self.answer(acked['id'], {'option': 'a'}))
        self.good(self.ask_step('ack', acked['id']))
        withdrawn = self.ask(self.e2, decision(question='Which port should I bind?'))
        self.good(self.ask_step('withdraw', withdrawn['id'], {'reason': 'moot'}))

        def ids(*argv):
            return [a['id'] for a in json.loads(self.good(self.run_cli(['ask', 'list', '--json', *argv])))]
        self.assertEqual(ids(), [blocking['id']])
        self.assertEqual(ids('--notices'), [open_['id'], defaulted['id'], answered['id']])
        self.assertEqual(ids('--notices','--effort', self.e1), [open_['id'], defaulted['id']])
        self.assertEqual(ids('--notices','--group', self.g), [open_['id'], defaulted['id']])
        self.assertEqual(ids('--status', 'defaulted'), [defaulted['id']])
        self.assertEqual(ids('--status', 'withdrawn'), [withdrawn['id']])
        self.assertEqual(set(ids('--status', 'answered')), {answered['id'], acked['id']})
        self.assertEqual(len(ids('--status', 'all')), 6)
        text = self.good(self.run_cli(['ask', 'list']))
        self.assertIn('Blocking asks (1)', text)
        self.assertNotIn('Notices', text)
        self.assertIn('[Ungrouped]',text)
        self.assertIn('Notices (3)', self.good(self.run_cli(['ask','list','--notices'])))
        self.assertNotIn(acked['id'], text)
        self.assertNotIn(withdrawn['id'], text)

    def test_empty_inbox_text(self):
        self.assertEqual(self.good(self.run_cli(['ask', 'list'])).strip(), 'Nothing is waiting on you.')


# Groups ----------------------------------------------------------------------------------------------------

class GroupTest(Base):
    def setUp(self):
        super().setUp()
        self.e1 = self.new_effort('First')['id']
        self.e2 = self.new_effort('Second')['id']
        self.e3 = self.new_effort('Third')['id']

    def test_create_and_validation(self):
        g = self.group('Programme', [self.e1, self.e2], notes=['Be careful'])
        self.assertEqual((g['status'], g['revision'], [m['effort'] for m in g['members']], g['notes']),
                         ('active', 1, [self.e1, self.e2], ['Be careful']))
        self.bad(self.agent(['group', 'create'], {'title': 'programme', 'goal': 'g'}), 'already exists')
        self.bad(self.agent(['group', 'create'], {'title': 'Other', 'goal': 'g', 'members': ['E-0123456789']}), 'Unknown effort: E-0123456789')
        self.bad(self.agent(['group', 'create'], {'title': 'Other', 'goal': 'g', 'members': ['nope']}), 'effort IDs')
        self.bad(self.agent(['group', 'create'], {'title': 'Other'}), 'goal must be non-empty text')
        self.bad(self.agent(['group', 'create'], {'title': 'Other', 'goal': 'g', 'surprise': 1}), 'group create takes')
        self.assertEqual(len(self.jgood(self.run_cli(['group', 'list', '--json']))), 1)

    def test_edit(self):
        g = self.group('Programme', [self.e1])
        edited = self.jgood(self.group_step('edit', g['id'], {'goal': 'A better goal', 'notes': ['n1', 'n2']}))['group']
        self.assertEqual((edited['goal'], edited['notes'], edited['title'], edited['revision']), ('A better goal', ['n1', 'n2'], 'Programme', 2))
        self.bad(self.group_step('edit', g['id'], {}), 'group edit takes')
        self.bad(self.agent(['group', 'edit', g['id']], {'goal': 'x'}, rev=1), 'Stale group revision')

    def test_add_and_remove_members(self):
        g = self.group('Programme', [self.e1])
        added = self.jgood(self.group_step('add', g['id'], efforts=[self.e2, self.e3, self.e1]))['group']
        self.assertEqual([m['effort'] for m in added['members']], [self.e1, self.e2, self.e3])
        self.bad(self.group_step('add', g['id'], efforts=['E-0123456789']), 'Unknown effort')
        removed = self.jgood(self.group_step('remove', g['id'], efforts=[self.e2]))['group']
        self.assertEqual([m['effort'] for m in removed['members']], [self.e1, self.e3])
        self.bad(self.group_step('remove', g['id'], efforts=[self.e2]), f'Not members of {g["id"]}: {self.e2}')
        self.assertEqual([m['id'] for m in self.group_show(g['id'])['members']], [self.e1, self.e3])

    def test_one_effort_can_be_in_several_groups(self):
        g1, g2 = self.group('One', [self.e1]), self.group('Two', [self.e1])
        rows = {r['id']: r for r in json.loads(self.good(self.run_cli(['status', '--json'])))}
        self.assertEqual(sorted(rows[self.e1]['groups']), sorted([g1['id'], g2['id']]))

    def test_archive_and_restore(self):
        g = self.group('Programme', [self.e1])
        self.bad(self.group_step('archive', g['id'], {}), 'take {"reason"')
        self.good(self.group_step('archive', g['id'], {'reason': 'done with it'}))
        self.assertEqual(self.good(self.run_cli(['group', 'list'])).strip(), 'No groups.')
        self.assertIn(g['id'], self.good(self.run_cli(['group', 'list', '--all'])))
        self.bad(self.group_step('archive', g['id'], {'reason': 'again'}), 'already archived')
        self.bad(self.group_step('add', g['id'], efforts=[self.e2]), 'is archived; restore it first')
        self.group('Programme', [self.e2])  # The title is free while the old group is archived.
        status = {r['id']: r for r in json.loads(self.good(self.run_cli(['status', '--json'])))}
        self.assertEqual(len(status[self.e1]['groups']), 0)

    def test_restore_returns_the_group_to_listings(self):
        g = self.group('Programme', [self.e1])
        self.good(self.group_step('archive', g['id'], {'reason': 'later'}))
        restored = self.jgood(self.group_step('restore', g['id'], {'reason': 'needed again'}))['group']
        self.assertEqual(restored['status'], 'active')
        self.assertEqual(restored['restored']['reason'], 'needed again')
        self.assertIn(g['id'], self.good(self.run_cli(['group', 'list'])))
        self.bad(self.group_step('restore', g['id'], {'reason': 'twice'}), 'already active')

    def test_summary_counts(self):
        g = self.group('Programme', [self.e1, self.e2, self.e3], notes=['Note one'])
        self.ask(self.e1)
        self.ask(self.e1, decision(question='Which index should I build?', blocking=False))
        self.ask(self.e2, decision(decided={'option': 'a', 'why': 'Away'}))
        s = self.group_show(g['id'])
        self.assertEqual((s['total'], s['complete'], s['asks_open'], s['asks_blocking'], s['asks_defaulted']), (3, 0, 2, 1, 1))
        self.assertEqual((s['criteria_met'], s['criteria_total'], s['stale']), (0, 3, 0))
        row = next(r for r in s['members'] if r['id'] == self.e1)
        self.assertEqual((row['asks_open'], row['asks_blocking'], row['criteria_total'], row['status']), (2, 1, 1, 'active'))
        text = self.good(self.run_cli(['group', 'show', g['id']]))
        self.assertIn('1 blocking ask', text)
        self.assertIn('Note: Note one', text)
        self.assertIn(f'- {self.e1} [active; 1 blocking ask; 0/1] First', text)
        listing = self.good(self.run_cli(['group', 'list']))
        self.assertIn('0/3 complete, 1 blocking ask, 0 stale', listing)
        self.assertEqual(self.jgood(self.run_cli(['group', 'list', '--json']))[0]['id'], g['id'])
        self.bad(self.run_cli(['group', 'show', 'G-00000000']), 'Unknown group')


# Links -----------------------------------------------------------------------------------------------------

class LinkTest(Base):
    def setUp(self):
        super().setUp()
        self.e = [self.new_effort(f'Effort {i}')['id'] for i in range(3)]

    def test_create_is_idempotent_and_phrased_from_both_ends(self):
        a, b = self.e[:2]
        first = self.jgood(self.link(a, b, 'blocks', 'needs schema'))
        again = self.jgood(self.link(a, b, 'blocks'))
        self.assertEqual((first['created'], again['created'], again['id']), (True, False, first['id']))
        self.assertEqual(len(self.links()), 1)
        self.assertIn(f'#{first["id"]} Blocks {b} — needs schema', self.good(self.run_cli(['links', a])))
        self.assertIn(f'#{first["id"]} Blocked by {a}', self.good(self.run_cli(['links', b])))
        self.assertIn(f'{a} --blocks--> {b}', self.good(self.run_cli(['links'])))
        self.assertEqual(self.links(a)[0]['phrase'], 'Blocks')

    def test_phrases_for_every_kind(self):
        a, b, c = self.e
        self.link(a, b, 'slice-of')
        self.link(b, c, 'follows')
        self.link(a, c, 'related')
        mine, middle, last = self.links(a), self.links(b), self.links(c)
        self.assertEqual(sorted((x['phrase'], x['other']) for x in mine), sorted([('Slice of', b), ('Related to', c)]))
        self.assertEqual(sorted(x['phrase'] for x in middle), ['Follows', 'Has slice'])
        self.assertEqual(sorted(x['phrase'] for x in last), ['Followed by', 'Related to'])

    def test_related_is_stored_once_in_either_direction(self):
        a, b = self.e[:2]
        first = self.jgood(self.link(a, b, 'related'))
        second = self.jgood(self.link(b, a, 'related'))
        self.assertEqual((first['created'], second['created'], second['id']), (True, False, first['id']))
        rows = self.links()
        self.assertEqual(len(rows), 1)
        self.assertEqual((rows[0]['source'], rows[0]['target']), tuple(sorted([a, b])))
        self.assertEqual(self.links(a)[0]['phrase'], 'Related to')
        self.assertEqual(self.links(b)[0]['phrase'], 'Related to')

    def test_validation(self):
        a, b = self.e[:2]
        self.bad(self.link(a, a), 'cannot be linked to itself')
        self.bad(self.link(a, 'E-0123456789'), 'Unknown effort: E-0123456789')
        self.bad(self.link(a, 'nope'), 'effort IDs')
        self.bad(self.agent(['link', a, b, '--kind', 'blocks', '--note', ' '], opid=False), 'note must be non-empty text')
        self.assertEqual(self.links(), [])

    def test_cycles_are_refused_for_blocks_and_slice_of(self):
        a, b, c = self.e
        for kind in ['blocks', 'slice-of']:
            with self.subTest(kind):
                self.good(self.link(a, b, kind))
                self.bad(self.link(b, a, kind), 'would make a cycle')
                self.good(self.link(b, c, kind))
                self.bad(self.link(c, a, kind), 'would make a cycle')
                self.good(self.link(a, c, kind))  # A shortcut is not a cycle.
                for row in self.links():
                    self.good(self.agent(['unlink', str(row['id'])], opid=False))
        self.assertEqual(self.links(), [])

    def test_other_kinds_may_form_cycles_and_kinds_do_not_cross(self):
        a, b = self.e[:2]
        self.good(self.link(a, b, 'follows'))
        self.good(self.link(b, a, 'follows'))
        self.good(self.link(a, b, 'blocks'))
        self.good(self.link(b, a, 'slice-of'))  # Cycles are checked per kind.
        self.assertEqual(len(self.links()), 4)

    def test_unlink_keeps_the_row_and_frees_the_slot(self):
        a, b = self.e[:2]
        first = self.jgood(self.link(a, b))
        self.assertIn('removed', self.good(self.agent(['unlink', str(first['id'])], opid=False)))
        self.assertEqual(self.links(), [])
        self.assertEqual(self.good(self.run_cli(['links'])).strip(), 'No links.')
        rows = self.sql('SELECT id, removed_at, removed_by FROM effort_links')
        self.assertEqual(len(rows), 1)
        self.assertIsNotNone(rows[0][1])
        self.assertEqual(rows[0][2], 'claude:label')
        self.assertIn('already removed', self.good(self.agent(['unlink', str(first['id'])], opid=False)))
        again = self.jgood(self.link(a, b))
        self.assertTrue(again['created'])
        self.assertNotEqual(again['id'], first['id'])
        self.assertEqual(len(self.sql('SELECT id FROM effort_links')), 2)
        self.assertEqual(len(self.links()), 1)

    def test_link_who_uses_session_identity_when_available(self):
        a, b = self.e[:2]
        self.good(self.agent(['link', a, b, '--kind', 'blocks'], sid=S1, opid=False))
        self.assertEqual(self.sql('SELECT by FROM effort_links')[0][0], 'claude:claude:' + S1)


# Origins ---------------------------------------------------------------------------------------------------

class OriginGroupTest(Base):
    def trace(self, effort_id, key, title):
        return self.agent(['trace', effort_id, '--json'], trace_data(key, title, f'Objective of {title}'), rev=self.rev(effort_id))

    def groups(self):
        return self.jgood(self.run_cli(['group', 'list', '--all', '--json']))

    def test_import_creates_one_group_per_origin_key_and_is_idempotent(self):
        e1, e2, e3, plain = (self.new_effort(t)['id'] for t in ['One', 'Two', 'Three', 'Plain'])
        self.good(self.trace(e1, 'prog-a', 'Programme A'))
        self.good(self.trace(e2, 'prog-a', 'Programme A'))
        self.good(self.trace(e3, 'prog-b', 'Programme B'))
        self.assertEqual(self.groups(), [])
        created = self.jgood(self.agent(['group', 'import-origins', '--json'], opid=False))['created']
        self.assertEqual(sorted(g['title'] for g in created), ['Programme A', 'Programme B'])
        by_key = {g['origin_key']: g for g in created}
        self.assertEqual(sorted(m['effort'] for m in by_key['prog-a']['members']), sorted([e1, e2]))
        self.assertEqual([m['effort'] for m in by_key['prog-b']['members']], [e3])
        self.assertEqual(by_key['prog-a']['goal'], 'Objective of Programme A')
        self.assertNotIn(plain, [m['effort'] for g in created for m in g['members']])
        again = self.good(self.agent(['group', 'import-origins'], opid=False))
        self.assertIn('Every traced origin already has a group', again)
        self.assertEqual(len(self.groups()), 2)
        self.assertEqual(self.jgood(self.agent(['group', 'import-origins', '--json'], opid=False)), {'created': [], 'failed': []})

    def test_later_trace_with_a_known_key_joins_the_group(self):
        e1, e2, e3 = (self.new_effort(t)['id'] for t in ['One', 'Two', 'Three'])
        self.good(self.trace(e1, 'prog-a', 'Programme A'))
        self.good(self.agent(['group', 'import-origins'], opid=False))
        group_id = self.groups()[0]['id']
        self.good(self.trace(e2, 'prog-a', 'Programme A'))
        self.assertEqual(sorted(m['id'] for m in self.group_show(group_id)['members']), sorted([e1, e2]))
        self.good(self.trace(e3, 'prog-other', 'Programme Other'))  # No group for this key: nothing joins.
        self.assertEqual(len(self.groups()), 1)
        self.good(self.trace(e2, 'prog-a', 'Programme A'))  # Already a member: no duplicate.
        self.assertEqual(len(self.group_show(group_id)['members']), 2)

    def test_archived_origin_group_is_not_recreated(self):
        e1 = self.new_effort('One')['id']
        self.good(self.trace(e1, 'prog-a', 'Programme A'))
        self.good(self.agent(['group', 'import-origins'], opid=False))
        group_id = self.groups()[0]['id']
        self.good(self.group_step('archive', group_id, {'reason': 'finished'}))
        self.assertEqual(self.jgood(self.agent(['group', 'import-origins', '--json'], opid=False)), {'created': [], 'failed': []})
        self.assertEqual(len(self.groups()), 1)


# Deleting an effort ----------------------------------------------------------------------------------------

class DeleteTest(Base):
    def test_delete_removes_asks_links_and_memberships(self):
        a, b = self.new_effort('A')['id'], self.new_effort('B')['id']
        gone = self.ask(a)
        kept = self.ask(b)
        self.jgood(self.link(a, b))
        other_link = self.jgood(self.link(b, self.new_effort('C')['id'], 'related'))
        g = self.group('Programme', [a, b])
        self.good(self.agent(['delete', a], {'reason': 'test cleanup'}, rev=self.rev(a)))
        self.bad(self.run_cli(['ask', 'show', gone['id']]), 'Unknown ask')
        self.assertEqual(self.sql('SELECT COUNT(*) FROM record_events WHERE record=?', gone['id'])[0][0], 0)
        self.assertEqual(self.show(kept['id'])['status'], 'open')
        self.assertEqual([r['id'] for r in self.links()], [other_link['id']])
        self.assertEqual(self.sql('SELECT COUNT(*) FROM effort_links WHERE source=? OR target=?', a, a)[0][0], 0)
        self.assertEqual([m['id'] for m in self.group_show(g['id'])['members']], [b])
        asks = json.loads(self.good(self.run_cli(['ask', 'list', '--json'])))
        self.assertEqual([x['id'] for x in asks], [kept['id']])


# Dashboard API ---------------------------------------------------------------------------------------------

class DashboardRecordsTest(Base):
    def setUp(self):
        super().setUp()
        self.e1 = self.new_effort('First')['id']
        self.e2 = self.new_effort('Second')['id']
        self.ask_doc = self.ask(self.e1)
        self.server = ui_server.Server(ui_server.Reader(self.store), 0)
        self.thread = threading.Thread(target=self.server.serve_forever, daemon=True)
        self.thread.start()
        self.addCleanup(self.stop)

    def stop(self):
        self.server.shutdown()
        self.server.server_close()
        self.thread.join(timeout=2)
        deadline = time.time() + 5
        while self.server.backup_lock.locked() and time.time() < deadline:  # Let a scheduled backup finish before cleanup.
            time.sleep(0.05)

    def request(self, path, method='GET', body=None):
        headers = {}
        payload = None
        if body is not None:
            headers = {'X-Effort-Request': '1', 'Content-Type': 'application/json'}
            payload = json.dumps(body)
        connection = http.client.HTTPConnection('127.0.0.1', self.server.server_port, timeout=5)
        try:
            connection.request(method, path, body=payload, headers=headers)
            response = connection.getresponse()
            return response.status, json.loads(response.read() or b'{}')
        finally:
            connection.close()

    def post(self, path, op='ui-' + 'a' * 10, revision=None, data=None):
        body = {'op': op, 'data': data if data is not None else {}}
        if revision is not None:
            body['revision'] = revision
        return self.request(path, 'POST', body)

    def test_get_asks_and_groups(self):
        code, body = self.request('/api/asks')
        self.assertEqual(code, 200)
        (row,) = body['asks']
        self.assertEqual((row['id'], row['effort'], row['effort_title'], row['groups']), (self.ask_doc['id'], self.e1, 'First', []))
        self.assertEqual(body['kinds'], ['decision', 'approval', 'action', 'info'])
        group = self.group('Programme', [self.e1, self.e2])
        self.jgood(self.link(self.e1, self.e2))
        code, body = self.request('/api/groups')
        self.assertEqual(code, 200)
        self.assertEqual([g['id'] for g in body['groups']], [group['id']])
        self.assertEqual(body['groups'][0]['asks_open'], 1)
        self.assertEqual(len(body['links']), 1)
        self.assertEqual(body['link_kinds'], ['blocks', 'slice-of', 'follows', 'related'])
        self.assertEqual(self.request('/api/asks')[1]['asks'][0]['groups'], [{'id': group['id'], 'title': 'Programme'}])
        slim = {e['id']: e for e in self.request('/api/efforts')[1]['efforts']}
        self.assertEqual(slim[self.e1]['ui']['asks']['open'], 1)
        self.assertEqual(slim[self.e1]['ui']['groups'][0]['id'], group['id'])

    def test_post_answer_and_stale_revision(self):
        path = f'/api/asks/{self.ask_doc["id"]}/answer'
        code, body = self.post(path, revision=9, data={'option': 'a'})
        self.assertEqual(code, 409, body)
        self.assertIn('Stale ask revision', body['error'])
        code, body = self.post(path, revision=1, data={'option': 'Nested', 'text': 'because'})
        self.assertEqual(code, 200, body)
        self.assertEqual((body['ask']['status'], body['ask']['answer']['option'], body['ask']['answer']['by'], body['replayed']),
                         ('answered', 'b', 'dashboard:this-mac', False))
        code, body = self.post(path, revision=1, data={'option': 'Nested', 'text': 'because'})
        self.assertEqual((code, body['replayed']), (200, True))
        code, body = self.post(path, op='ui-' + 'b' * 10, revision=2, data={'option': 'a'})
        self.assertEqual(code, 400, body)
        self.assertEqual(len(self.messages()), 1)
        self.assertEqual(self.request('/api/asks')[1]['asks'][0]['status'], 'answered')

    def test_post_answer_validation(self):
        path = f'/api/asks/{self.ask_doc["id"]}/answer'
        self.assertEqual(self.post(path, data={'option': 'a'})[0], 400)  # No revision.
        self.assertEqual(self.post(path, op='bad op', revision=1, data={'option': 'a'})[0], 400)
        self.assertEqual(self.post('/api/asks/A-00000000/answer', revision=1, data={'option': 'a'})[0], 404)
        self.assertEqual(self.request('/api/asks/nonsense/answer', 'POST', {})[0], 405)
        self.assertEqual(self.request(path, 'POST')[0] in (400, 403, 415), True)
        self.assertEqual(self.show(self.ask_doc['id'])['status'], 'open')

    def test_group_create_edit_add_remove_archive_restore(self):
        code, body = self.post('/api/groups', data={'title': 'Programme', 'goal': 'Goal', 'members': [self.e1]})
        self.assertEqual(code, 200, body)
        gid = body['group']['id']
        self.assertEqual([g['id'] for g in body['groups']], [gid])
        code, body = self.post('/api/groups', op='ui-' + 'c' * 10, data={'title': 'programme', 'goal': 'Goal'})
        self.assertEqual(code, 400, body)
        revision = 1
        steps = [('edit', {'goal': 'Better goal'}), ('add', {'efforts': [self.e2]}), ('remove', {'efforts': [self.e1]}),
                 ('archive', {'reason': 'done'}), ('restore', {'reason': 'back'})]
        for number, (action_name, data) in enumerate(steps):
            code, body = self.post(f'/api/groups/{gid}/{action_name}', op=f'ui-step-{number}-xyz', revision=revision, data=data)
            self.assertEqual(code, 200, (action_name, body))
            revision += 1
            self.assertEqual(body['group']['revision'], revision)
        group = body['group']
        self.assertEqual((group['goal'], [m['effort'] for m in group['members']], group['status']), ('Better goal', [self.e2], 'active'))
        code, body = self.post(f'/api/groups/{gid}/edit', op='ui-stale-edit-1', revision=1, data={'goal': 'x'})
        self.assertEqual(code, 409, body)
        code, body = self.post(f'/api/groups/{gid}/remove', op='ui-bad-remove-1', revision=revision, data={'efforts': [self.e1]})
        self.assertEqual(code, 400, body)
        self.assertIn('Not members', body['error'])
        self.assertEqual(self.post('/api/groups/G-00000000/edit', op='ui-unknown-gr1', revision=1, data={'goal': 'x'})[0], 404)

    def test_effort_links_create_and_delete(self):
        code, body = self.request('/api/effort-links', 'POST', {'source': self.e1, 'target': self.e2, 'kind': 'blocks', 'note': 'schema'})
        self.assertEqual(code, 200, body)
        (link,) = body['links']
        self.assertEqual((link['source'], link['target'], link['kind'], link['note'], link['by']),
                         (self.e1, self.e2, 'blocks', 'schema', 'user:dashboard:this-mac'))
        code, body = self.request('/api/effort-links', 'POST', {'source': self.e2, 'target': self.e1, 'kind': 'blocks'})
        self.assertEqual(code, 400, body)
        self.assertIn('cycle', body['error'])
        code, body = self.request('/api/effort-links', 'POST', {'source': self.e1, 'target': 'E-0123456789', 'kind': 'related'})
        self.assertEqual(code, 404, body)
        self.assertEqual(self.request('/api/effort-links', 'POST', {'source': self.e1, 'target': self.e2, 'kind': 'x'})[0], 400)
        code, body = self.request(f'/api/effort-links/{link["id"]}/delete', 'POST', {})
        self.assertEqual((code, body['links']), (200, []))
        self.assertEqual(self.request(f'/api/effort-links/{link["id"]}/delete', 'POST', {})[0], 200)  # A retry succeeds.
        self.assertEqual(self.request('/api/effort-links/999/delete', 'POST', {})[0], 400)
        self.assertEqual(len(self.sql('SELECT id FROM effort_links WHERE removed_at IS NOT NULL')), 1)

    def test_viewer_cannot_write_but_editor_can(self):
        path = f'/api/asks/{self.ask_doc["id"]}/answer'
        with mock.patch.object(ui_server.Handler, 'principal', lambda handler: ('viewer', {'id': 'D-1', 'name': 'phone'})):
            self.assertEqual(self.post(path, revision=1, data={'option': 'a'})[0], 403)
            self.assertEqual(self.post('/api/groups', data={'title': 'T', 'goal': 'g'})[0], 403)
            self.assertEqual(self.request('/api/effort-links', 'POST', {'source': self.e1, 'target': self.e2, 'kind': 'related'})[0], 403)
            self.assertEqual(self.request('/api/asks')[0], 200)  # Viewers can read.
        self.assertEqual(self.show(self.ask_doc['id'])['status'], 'open')
        self.assertEqual((self.jgood(self.run_cli(['group', 'list', '--json'])), self.links()), ([], []))
        with mock.patch.object(ui_server.Handler, 'principal', lambda handler: ('editor', {'id': 'D-1', 'name': 'phone'})):
            code, body = self.post(path, revision=1, data={'option': 'a'})
        self.assertEqual(code, 200, body)
        self.assertEqual(body['ask']['answer']['by'], 'dashboard:phone')


if __name__ == '__main__':
    unittest.main()


# Review regressions --------------------------------------------------------------------------------------------

class ReviewRegressionTest(unittest.TestCase):
    """Cases from the pre-merge review: compound questions slipping through, legitimate questions refused."""

    def problems(self, question, kind='decision', names=('Paul', 'Will')):
        import asks
        return asks.question_problems(question, kind, list(names))

    def test_compound_questions_and_statements_are_refused(self):
        for q in ['What is the token path, and what is the runner name?',
                  'Which cache layout should I use, and when should I migrate it?',
                  'Should I deploy now, should I notify the team first?',
                  'OK to merge — I already ran the tests and fixed the lint errors?',
                  'What is the runner token path: I looked in config and found nothing?',
                  'Will the user decide today?']:
            self.assertTrue(self.problems(q), q)
        self.assertTrue(self.problems('I already deployed everything?', 'action'))
        self.assertTrue(self.problems('We merged it already?', 'approval'))

    def test_legitimate_questions_are_accepted(self):
        for q in ['Should the user-facing error page show the request ID?',
                  'Which fields should the user profile page show?',
                  'Should I transfer the owner of the repo to the org?',
                  'Should I email Dr. Smith about the outage?',
                  'Should I hit https://x.example/api?debug=1 to test?',
                  'Should I rebase and then do it again on the release branch?',
                  'Should I use A, or should I use B?',
                  'Will you review it today?']:
            self.assertEqual(self.problems(q), [], q)
        self.assertEqual(self.problems('Merge PR #12 now?', 'approval'), [])


class ReviewRegressionCliTest(Base):
    def trace(self, effort_id, key, rev):
        origin = {'key': key, 'title': 'Prog', 'objective': 'Objective', 'request': 'Original wording',
                  'confidence': 'traced', 'chain': [{'label': 'l', 'reference': 'r', 'kind': 'user-request'}], 'gaps': []}
        self.good(self.agent(['trace', effort_id], {'reason': 'link origin', 'origin': origin}, rev=rev))

    def test_import_origins_skips_a_bad_key_and_reruns_cleanly(self):
        a, b, c = self.new_effort('A'), self.new_effort('B'), self.new_effort('C')
        self.trace(a['id'], 'k' * 600, 1)            # Longer than any group limit
        self.trace(b['id'], 'aa  spaced   key', 1)   # Internal whitespace must be kept verbatim
        self.trace(c['id'], 'zz-plain', 1)
        argv = ['group', 'import-origins', '--json', '--agent', 'claude', '--session', 'imp']
        first = self.run_cli(argv)
        out = json.loads(first[1])
        self.assertEqual(sorted(g['origin_key'] for g in out['created']), sorted(['k' * 600, 'aa  spaced   key', 'zz-plain']))
        again = self.run_cli(argv)
        self.assertEqual(again[0], 0, again)
        self.assertEqual(json.loads(again[1]), {'created': [], 'failed': []})

    def test_unlink_retry_succeeds(self):
        a, b = self.new_effort('A'), self.new_effort('B')
        link = self.jgood(self.link(a['id'], b['id']))
        self.good(self.agent(['unlink', str(link['id'])], opid=False))
        code, out, err = self.agent(['unlink', str(link['id'])], opid=False)
        self.assertEqual(code, 0, err)
        self.assertIn('already removed', out)


class OnlyBlockingAskSilencesNextWarningTest(unittest.TestCase):
    def test_defaulted_ask_does_not_cover_a_new_blocker(self):
        import asks
        doc = {'status': 'defaulted'}
        self.assertIsNotNone(asks.next_warning('Paul reviews the decisions', [doc], ['Paul']))
        self.assertIsNone(asks.next_warning('Paul reviews the decisions', [{'status':'open','blocking':True}], ['Paul']))
        self.assertIsNotNone(asks.next_warning('Paul reviews the decisions', [{'status': 'answered', 'acknowledged': None}], ['Paul']))
