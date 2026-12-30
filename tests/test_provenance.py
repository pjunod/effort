"""Lineage changes preserve working state; presence never treats age as liveness."""
import copy
from contextlib import closing
import json
from pathlib import Path
import sqlite3
import tempfile
import time
import unittest
from unittest.mock import patch
import sys
sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import os
import effort
os.environ['CODEX_HOME'] = str(effort.ROOT / 'claude/effort-registry-tests-no-codex')  # Never the real Codex logs.
import presence


def trace_data():
    return {'reason': 'User requested original scope trace', 'origin': {
        'key': 'programme', 'title': 'Original programme', 'objective': 'Whole original goal',
        'request': 'Original user wording', 'confidence': 'partial', 'gaps': ['Missing intermediate handoff'],
        'chain': [{'label': 'First request', 'reference': 'codex://threads/source', 'kind': 'user-request'}]},
        'assignment': {'provider': 'claude', 'reference': '/external/handoff.md', 'as_of': '2026-11-14'},
        'sessions': [{'provider': 'claude', 'id': 'known-session', 'reference': '/external/handoff.md'}]}


class ProvenanceTest(unittest.TestCase):
    def test_trace_preserves_all_working_fields_and_criterion_signature(self):
        doc = effort.create_document({'title': 'Current slice', 'request': 'Resume the slice', 'outcome': 'Current scope', 'criteria': ['Qualify current work'], 'next': 'Continue'}, Path.cwd())
        doc['status'] = 'handoff'
        before = copy.deepcopy(doc)
        signature = effort.criterion_signature(doc, 'AC-1')
        changed = effort.trace_origin(doc, trace_data())
        for key in before:
            self.assertEqual(before[key], changed[key], key)
        self.assertEqual(signature, effort.criterion_signature(changed, 'AC-1'))
        self.assertEqual(changed['origin']['title'], 'Original programme')

    def test_trace_rejects_bad_sources_and_provider_claims(self):
        for field, bad in [('origin', None), ('sessions', [{'provider':'human','id':'x','reference':'y'}]), ('assignment', {'provider':'fake','reference':'x','as_of':'y'})]:
            d = trace_data(); d[field] = bad
            with self.assertRaises(effort.RegistryError): effort.trace_origin({}, d)
        d = trace_data(); d['origin']['chain'] = []
        with self.assertRaises(effort.RegistryError): effort.trace_origin({}, d)

    def test_working_updates_capture_harness_session_but_audits_do_not(self):
        scratch = effort.ROOT / 'gpt/effort-registry-presence-tests'; scratch.mkdir(exist_ok=True)
        with tempfile.TemporaryDirectory(dir=scratch) as temp:
            root = Path(temp)
            reg = effort.Registry(root / 'store')
            data = {'title':'Slice','request':'User goal','outcome':'Outcome','criteria':['Accept'],'next':'Continue'}
            try:
                with patch.dict('os.environ', {'CODEX_THREAD_ID':'exact-thread-1234'}):
                    result, _ = reg.mutate(None, 'create', data, None, 'create', 'codex', 'label', lambda _: effort.create_document(data, root))
                    doc = result['effort']
                    self.assertEqual(doc['sessions'][-1]['id'], 'exact-thread-1234')
                    result, _ = reg.mutate(doc['id'], 'trace', trace_data(), 1, 'trace', 'codex', 'auditor', lambda d: effort.trace_origin(d, trace_data()))
                    self.assertEqual(result['effort']['sessions'][-1]['id'], 'known-session')
            finally: reg.db.close()

    def test_source_assignment_does_not_override_new_working_actor(self):
        d = {'sessions': [], 'assignment': {'provider':'claude'}, 'status':'active'}
        self.assertEqual(presence.describe(d, {'agent':'codex'}, False)['provider'], 'codex')
        self.assertEqual(presence.describe(d, {'agent':'codex'}, True)['provider'], 'claude')
        self.assertEqual(presence.describe(d, {'agent':'codex'}, True)['state'], 'unknown')

    def test_active_shared_session_does_not_make_a_handed_off_slice_running(self):
        doc = {'status':'handoff','sessions':[{'provider':'codex','id':'programme','reference':'source'}]}
        with patch.object(presence, 'codex_turn', return_value={'state':'running','label':'Active turn','signal_at':1}):
            result = presence.describe(doc, {'agent':'codex'}, False)
        self.assertEqual(result['state'], 'unknown')
        self.assertEqual(result['label'], 'Handoff · linked session active')

    def test_turn_history_is_read_only_and_stale_unfinished_turn_is_unknown(self):
        scratch = effort.ROOT / 'gpt/effort-registry-presence-tests'; scratch.mkdir(exist_ok=True)
        with tempfile.TemporaryDirectory(dir=scratch) as temp:
            db = Path(temp) / 'history.sqlite'
            with closing(sqlite3.connect(db)) as c, c:
                c.executescript('CREATE TABLE thread_turns(thread_id,turn_id,status,started_at,completed_at,rollout_ordinal); CREATE TABLE thread_items(thread_id,turn_id,created_at_ms);')
                c.execute('INSERT INTO thread_turns VALUES(?,?,?,?,?,?)', ('exact','turn','inProgress',1,None,1))
                c.execute('INSERT INTO thread_items VALUES(?,?,?)', ('exact','turn', time.time()*1000))
            with patch.object(presence, 'CODEX_HISTORY', db):
                self.assertEqual(presence.codex_turn('exact')['state'], 'running')
                self.assertIsNone(presence.codex_turn('other'))
                with closing(sqlite3.connect(db)) as c, c:c.execute('UPDATE thread_items SET created_at_ms=1')
                self.assertEqual(presence.codex_turn('exact')['state'], 'unknown')
                with closing(sqlite3.connect(db)) as c, c:c.execute("UPDATE thread_turns SET status='completed',completed_at=2")
                self.assertEqual(presence.codex_turn('exact')['state'], 'idle')
            with patch.object(presence, 'CODEX_HISTORY', Path(temp)/'missing.sqlite'):
                self.assertIsNone(presence.codex_turn('exact'))
                self.assertFalse(presence.CODEX_HISTORY.exists())
