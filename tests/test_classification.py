"""Classification edits and portfolio calculations share the real registry event store."""

from contextlib import closing
import datetime as dt
import os
from pathlib import Path
import sqlite3
import subprocess
import tempfile
import unittest

import classification
import portfolio
from test_progress import Fixture
import effort

os.environ['CODEX_HOME'] = str(effort.ROOT / 'claude/effort-registry-tests-no-codex')  # Never the real Codex logs.

AREA = {'project': 'cinema', 'subsystem': 'shared-playback', 'work_type': 'break-fix'}
ACTOR = ('codex', 'test')


class ClassificationTest(unittest.TestCase):
    def test_stage_apply_replay_and_conflicts_preserve_work_events(self):
        with closing(sqlite3.connect(':memory:')) as db:
            db.execute('PRAGMA foreign_keys=ON')
            f = Fixture(db, True)
            first, second = 'E-0000000001', 'E-0000000002'
            f.event(first, 'create', '2026-10-01T04:00:00+00:00')
            f.event(first, 'archive', '2026-11-02T04:00:00+00:00', archived={'reason': 'History'})
            f.event(second, 'create', '2026-11-03T04:00:00+00:00')
            db.commit()
            original = list(db.execute('SELECT * FROM efforts ORDER BY id'))
            events = db.execute('SELECT count(*) FROM events').fetchone()[0]

            update = {'effort': first, 'revision': 0, 'classification': AREA, 'reason': 'Restore shared playback'}
            staged = classification.apply(db, [update], *ACTOR, 'stage', stage=True)
            self.assertEqual(staged['classifications'][0]['suggestion']['project'], 'cinema')
            self.assertIsNone(classification.get(db, first)['project'])
            missing = {'effort': second, 'revision': 9, 'classification': AREA, 'reason': 'Stale'}
            with self.assertRaisesRegex(ValueError, 'Stale classification'):
                classification.apply(db, [{**update, 'revision': 1}, missing], *ACTOR, 'invalid')
            self.assertEqual(classification.get(db, first)['revision'], 1)

            accepted = [{**update, 'revision': 1}]
            classification.apply(db, accepted, *ACTOR, 'accept')
            replay = classification.apply(db, accepted, *ACTOR, 'accept')
            self.assertTrue(replay['replayed'])
            self.assertEqual(replay['classifications'][0]['reason'], 'Restore shared playback')
            self.assertEqual([entry['revision'] for entry in classification.history(db, first)], [2, 1])
            self.assertEqual(list(db.execute('SELECT * FROM efforts ORDER BY id')), original)
            self.assertEqual(db.execute('SELECT count(*) FROM events').fetchone()[0], events)
            db.execute('DELETE FROM efforts WHERE id=?', (first,))
            self.assertEqual(classification.get(db, first)['revision'], 0)
            self.assertEqual(classification.history(db, first), [])
            db.commit()
            purged = classification.apply(db, accepted, *ACTOR, 'accept')
            self.assertTrue(purged['replayed'])
            self.assertEqual(purged['classifications'], [])

    def test_secondary_match_uses_one_area_and_keeps_totals_primary(self):
        tags = classification.values({**AREA, 'secondary': [
            {'project': 'curator', 'subsystem': 'activity'}, {'project': 'runner', 'subsystem': 'downloads'}]})
        self.assertFalse(classification.matches(tags, 'curator', 'activity', 'break-fix'))
        self.assertTrue(classification.matches(tags, 'curator', 'activity', 'break-fix', True))
        self.assertFalse(classification.matches(tags, 'curator', 'downloads', 'break-fix', True))
        with self.assertRaisesRegex(ValueError, 'Unknown subsystem'):
            classification.values({**AREA, 'project': 'curator'})

    def test_report_uses_first_completion_eastern_day_and_known_creation(self):
        with closing(sqlite3.connect(':memory:')) as db:
            f = Fixture(db, True)
            fixed, imported, recent = ('E-0000000001', 'E-0000000002', 'E-0000000003')
            f.event(fixed, 'create', '2026-09-25T03:00:00+00:00')
            f.event(fixed, 'edit', '2026-10-01T03:00:00+00:00', status='complete')
            f.event(fixed, 'reopen', '2026-10-09T03:00:00+00:00', status='active')
            f.event(fixed, 'finish', '2026-10-10T03:00:00+00:00', status='complete')
            f.event(fixed, 'archive', '2026-10-11T03:00:00+00:00', archived={'reason': 'History'})
            f.event(imported, 'create', '2026-09-21T04:00:00+00:00', decisions=['Inventory goal identity: imported'])
            f.event(imported, 'finish', '2026-09-25T04:00:00+00:00', status='complete')
            f.event(recent, 'create', '2026-11-20T05:00:00+00:00')
            f.event(recent, 'finish', '2026-11-21T05:00:00+00:00', status='complete')
            f.event(recent, 'reopen', '2026-11-22T05:00:00+00:00', status='handoff')
            for effort_id in (fixed, imported, recent):
                classification.initial(db, effort_id, AREA, *ACTOR, '2026-12-01')
            stamp = dt.datetime(2026, 12, 1, 12, tzinfo=dt.timezone.utc)
            data = portfolio.snapshot(db, stamp)
            self.assertEqual(data['from'], '2026-09-01')
            self.assertEqual(data['through'], '2026-11-30')
            facts = {row['id']: row for row in data['rows']}
            self.assertEqual(facts[fixed]['month'], '2026-09')
            self.assertEqual(facts[fixed]['elapsed_days'], 6)
            self.assertTrue(facts[fixed]['reopen_eligible'])
            self.assertTrue(facts[fixed]['reopened_within_30'])
            self.assertEqual(facts[fixed]['repeat_completions'], 1)
            self.assertFalse(facts[fixed]['is_open'])
            self.assertIsNone(facts[imported]['elapsed_days'])
            self.assertFalse(facts[recent]['reopen_eligible'])
            self.assertTrue(facts[recent]['is_open'])
            self.assertIn("'=cmd()", portfolio.csv_text([{**facts[recent], 'title': '=cmd()'}]))


class DeduceTest(unittest.TestCase):
    def guess(self, title, repos=(), request='', workspaces=()):
        doc = {'title': title, 'request': request, 'workspaces': list(workspaces)}
        found = classification.deduce(doc, list(repos))
        return found and found['project']

    def test_custom_repository_precedes_example_terms(self):
        from unittest.mock import patch
        with patch.dict(classification.LOCAL_REPOSITORIES, {'mail-api': 'mail'}):
            self.assertEqual(self.guess('Update cargo dependencies', ['mail-api']), 'mail')
            self.assertIsNone(self.guess('Try buildkit', ['unrelated']))

    def test_repository_and_words_decide_the_project(self):
        self.assertEqual(self.guess('Trace replicated Store contract reset timeouts', ['plurx']), 'cinema')
        self.assertEqual(self.guess('plurxd split S2: move http types'), None)
        self.assertEqual(self.guess('Curator: adopted series pick up new seasons'), None)
        self.assertEqual(self.guess('Account for bounded Incus VM promises', ['ci-fleet-bounded-incus-20261203']),
                         'ci-fleet')
        self.assertEqual(self.guess('Airing dates on TV show and season pages',
                                    workspaces=['/w/curator-airing-dates-20261208']), None)
        self.assertEqual(self.guess('Airing dates on TV show and season pages', request='In Curator, show dates',
                                    workspaces=['/w/curator-airing-dates-20261208']), None)
        self.assertIsNone(self.guess('Background-job writes stop materializing the view'))
        for title in ('Rogue wave handling', 'Fleetwood playlist', 'slab1 tiling', 'xcinema', 'Progress bar'):
            self.assertIsNone(self.guess(title), title)

    def test_the_requested_outcome_outweighs_where_the_code_lives(self):
        self.assertEqual(self.guess('Compile jobs sized by class instead of one 22.5 GiB VM', ['plurx']), 'ci-fleet')
        self.assertEqual(self.guess('Free disk space on all runners, cluster nodes and the fleet'), None)
        self.assertEqual(self.guess('Enroll three spare laptops as CI runner hosts', ['ansible']), 'ci-fleet')

    def test_listed_media_apps_share_the_pipeline_but_one_apps_feature_does_not(self):
        self.assertEqual(self.guess('Publish December 13 Cinema and Curator mobile betas', ['curator']),
                         'media-pipeline')
        self.assertEqual(self.guess('A layout across Cinema, Curator and Runner', ['plurx']), 'media-pipeline')
        self.assertEqual(self.guess('Retire superseded Runner holds in Curator Activity', ['curator']), 'curator')
        self.assertEqual(self.guess('Publish Curator mobile build 48', ['curator']), 'curator')

    def test_origin_follows_worktrees_and_local_clones_to_the_forge_repository(self):
        scratch = effort.ROOT / 'tests/classification'
        scratch.mkdir(parents=True, exist_ok=True)
        with tempfile.TemporaryDirectory(dir=scratch) as temp:
            root = Path(temp)
            git = lambda *a: subprocess.run(['git', *a], check=True, capture_output=True)
            git('init', '-q', str(root / 'mirror'))
            git('-C', str(root / 'mirror'), 'remote', 'add', 'origin', 'http://forge.invalid/example/Curator.git')
            git('init', '-q', str(root / 'clone'))
            git('-C', str(root / 'clone'), 'remote', 'add', 'origin', str(root / 'mirror'))
            git('-C', str(root / 'clone'), '-c', 'user.name=t', '-c', 'user.email=t@x.invalid',
                'commit', '-q', '--allow-empty', '-m', 'x')
            git('-C', str(root / 'clone'), 'worktree', 'add', '-q', str(root / 'tree'))
            doc = {'title': 'x', 'workspaces': [str(root / 'tree'), str(root / 'missing')]}
            self.assertEqual(classification.repositories(doc), ['curator'])
            (root / 'broken' / '.git').mkdir(parents=True)
            (root / 'broken' / '.git' / 'config').write_bytes(b'\xff\xfe[remote "origin"]\n\tpushurl = x\n')
            (root / 'scp' / '.git').mkdir(parents=True)
            (root / 'scp' / '.git' / 'config').write_text('[remote "origin"]\n\turl = forge:example/runner.git\n')
            self.assertEqual(classification.repositories({'workspaces': [str(root / 'broken'), str(root / 'scp')]}),
                             ['runner'])

    def test_fill_missing_never_replaces_a_recorded_choice(self):
        with closing(sqlite3.connect(':memory:')) as db:
            db.execute('PRAGMA foreign_keys=ON')
            f = Fixture(db, True)
            f.event('E-0000000001', 'create', '2026-12-01T04:00:00+00:00')
            doc = {'id': 'E-0000000001', 'title': 'Curator: stale folder review queue', 'workspaces': []}
            from unittest.mock import patch
            override = patch.object(classification, 'repositories', return_value=['curator'])
            override.start()
            self.addCleanup(override.stop)
            filled = classification.fill_missing(db, doc, 'registry', 's', '2026-12-01T05:00:00+00:00')
            self.assertEqual((filled['project'], filled['agent'], filled['revision']), ('curator', 'registry', 1))
            self.assertIn('named in the title', filled['reason'])
            self.assertIsNone(classification.fill_missing(db, {**doc, 'title': 'Cinema thing'}, 'registry', 's', 'x'))
