"""Cross-harness reviews (MVP): lifecycle, isolation from the effort, roles, pinning, brief, finish and delete."""

import contextlib
import importlib.util
import io
import json
import os
from pathlib import Path
import sqlite3
import subprocess
import sys
import tempfile
import unittest
from unittest import mock

SOURCE = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(SOURCE))
spec = importlib.util.spec_from_file_location('effort', SOURCE / 'effort.py')
effort = importlib.util.module_from_spec(spec)
spec.loader.exec_module(effort)
os.environ['CODEX_HOME'] = str(effort.ROOT / 'claude/effort-registry-tests-no-codex')  # Never the real Codex logs.
import reviews  # noqa: E402  (the same module effort.py imported)
import sessions  # noqa: E402

SCRATCH = effort.ROOT / 'gpt/effort-registry-build'
IDENTITY_VARIABLES = ['CODEX_THREAD_ID', 'CLAUDE_SESSION_ID', 'CLAUDE_CODE_SESSION_ID']
AUTHOR = ('claude', 'aaaaaaaa-1111-4111-8111-aaaaaaaaaaaa')
REVIEWER = ('codex', 'bbbbbbbb-2222-4222-8222-bbbbbbbbbbbb')
OTHER_CODEX = ('codex', 'cccccccc-3333-4333-8333-cccccccccccc')
OTHER_CLAUDE = ('claude', 'dddddddd-4444-4444-8444-dddddddddddd')


def git(path, *args):
    return subprocess.run(['git', '-C', str(path), *args], check=True, capture_output=True, text=True).stdout.strip()


class ReviewTest(unittest.TestCase):
    def setUp(self):
        SCRATCH.mkdir(parents=True, exist_ok=True)
        self.temp = tempfile.TemporaryDirectory(dir=SCRATCH)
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
        self.repo = self.root / 'author'
        self.repo.mkdir()
        git(self.repo, 'init', '-q', '-b', 'main')
        git(self.repo, 'config', 'user.email', 'test@example.invalid')
        git(self.repo, 'config', 'user.name', 'Review Test')
        (self.repo / 'queue.py').write_text('def poll():\n    return 1\n')
        git(self.repo, 'add', '.')
        git(self.repo, 'commit', '-qm', 'base')
        self.base = git(self.repo, 'rev-parse', 'HEAD')
        git(self.repo, 'checkout', '-qb', 'feature')
        (self.repo / 'queue.py').write_text('def poll():\n    return 2\n')
        git(self.repo, 'commit', '-qam', 'feature')
        self.head = git(self.repo, 'rev-parse', 'HEAD')
        self.ops = 0
        out = self.ok(AUTHOR, 'create', '--workspace', str(self.repo), '--json',
                      data={'title': 'Queue fix', 'request': 'Fix the queue', 'outcome': 'Queue never deadlocks',
                            'criteria': ['No deadlock under pressure'], 'work': ['Fix'], 'next': 'Fix it'})
        self.effort = json.loads(out)['effort']
        self.ok(AUTHOR, 'checkpoint', self.effort['id'], '--expect-revision', '1', '--workspace', str(self.repo),
                data={'summary': 'SECRET-RATIONALE lock ordering', 'next': 'Review', 'decisions': ['DECISION-XYZ']})

    def tearDown(self):
        self.temp.cleanup()

    # Helpers ------------------------------------------------------------------------------------------
    def cli(self, who, *argv, data=None):
        self.ops += 1
        extra = []
        if who is not None:
            extra = ['--op-id', f'op-{self.ops}', '--agent', who[0], '--session', f'{who[0]}-label']
        if data is not None:
            path = self.root / f'data{self.ops}.json'
            path.write_text(json.dumps(data))
            extra += ['--data', str(path)]
        variables = {}
        if who is not None:
            variables = {'CODEX_THREAD_ID' if who[0] == 'codex' else 'CLAUDE_CODE_SESSION_ID': who[1]}
        out, err = io.StringIO(), io.StringIO()
        with mock.patch.dict(os.environ, variables, clear=False), contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            code = effort.main(['--store', str(self.store), *argv, *extra])
        return code, out.getvalue(), err.getvalue()

    def ok(self, who, *argv, data=None):
        code, out, err = self.cli(who, *argv, data=data)
        self.assertEqual(code, 0, err)
        return out

    def fails(self, who, *argv, data=None, message=''):
        code, out, err = self.cli(who, *argv, data=data)
        self.assertNotEqual(code, 0, out)
        self.assertIn(message, err)
        return err

    def effort_row(self):
        reg = effort.Registry(self.store)
        try:
            return reg.get(self.effort['id'])
        finally:
            reg.db.close()

    def review(self, review_id):
        return json.loads(self.ok(None, 'review', 'show', review_id))

    def request(self, to='codex', data=None, **kw):
        payload = {'focus': 'Deadlocks in poll', 'questions': ['Can poll starve?'], 'criteria': ['AC-1']}
        payload.update(data or {})
        argv = ['review', 'request', self.effort['id'], '--to', to, '--workspace', str(self.repo), '--json',
                '--pr', 'https://forge.example.org/example/api/pulls/9999']
        return json.loads(self.ok(AUTHOR, *argv, data=payload))['review']

    def clone(self, name='reviewer', at=None):
        target = self.root / name
        if not target.exists():
            git(self.root, 'clone', '-q', str(self.repo), str(target))
        else:
            git(target, 'fetch', '-q', str(self.repo), '+refs/heads/*:refs/remotes/origin/*')
        git(target, 'checkout', '-q', at or self.head)
        return target

    def claim(self, review, who=REVIEWER, workspace=None):
        workspace = workspace or self.clone()
        out = self.ok(who, 'review', 'claim', review['id'], '--expect-revision', str(review['revision']),
                      '--workspace', str(workspace), '--json')
        return json.loads(out)['review']

    def write(self, who, action, review, data=None, *argv):
        out = self.ok(who, 'review', action, review['id'], '--expect-revision', str(review['revision']), '--json', *argv, data=data)
        return json.loads(out)['review']

    def findings(self):
        return {'summary': 'Two issues', 'verdict': 'changes-requested', 'findings': [
            {'severity': 'important', 'file': 'queue.py', 'line': 2, 'claim': 'poll returns a constant',
             'scenario': 'Any caller loops forever'},
            {'severity': 'nit', 'file': 'queue.py', 'claim': 'no docstring', 'scenario': 'Readers guess intent'}]}

    def refs(self):
        return git(self.repo, 'for-each-ref', '--format=%(refname)', 'refs/review')

    def next_round(self, review):
        (self.repo / 'queue.py').write_text(f'def poll():\n    return compute({self.ops})\n')
        git(self.repo, 'commit', '-qam', 'follow-up fix')
        self.head = git(self.repo, 'rev-parse', 'HEAD')
        review = self.write(AUTHOR, 'respond', review, {'dispositions': [
            {'id': 'F-1', 'disposition': 'fixed', 'commit': self.head, 'text': 'Computes now'},
            {'id': 'F-2', 'disposition': 'rejected', 'text': 'Self-explanatory'}]})
        return self.write(AUTHOR, 'round', review, None, '--workspace', str(self.repo))

    def legacy_next_round(self, review):
        new_round = reviews.new_round

        def reserve_for_previous_reviewer(*args):
            doc = new_round(*args)
            doc['rounds'][-1]['preferred'] = doc['rounds'][-2]['claim']['session']
            return doc

        with mock.patch.object(reviews, 'new_round', side_effect=reserve_for_previous_reviewer):
            return self.next_round(review)

    # Tests --------------------------------------------------------------------------------------------
    def test_full_lifecycle_never_touches_the_effort(self):
        before = self.effort_row()
        review = self.request()
        self.assertEqual(review['rounds'][0]['source']['head'], self.head)
        self.assertEqual(review['rounds'][0]['source']['base'], self.base)
        self.assertIn(f'refs/review/{review["id"]}/r1', self.refs())
        review = self.claim(review)
        review = self.write(REVIEWER, 'submit', review, self.findings())
        self.assertEqual([f['id'] for f in review['findings']], ['F-1', 'F-2'])
        # The author fixes F-1 and rejects F-2.
        (self.repo / 'queue.py').write_text('def poll():\n    return compute()\n')
        git(self.repo, 'commit', '-qam', 'fix')
        fix = git(self.repo, 'rev-parse', 'HEAD')
        review = self.write(AUTHOR, 'respond', review, {'dispositions': [
            {'id': 'F-1', 'disposition': 'fixed', 'commit': fix, 'text': 'Computes now'},
            {'id': 'F-2', 'disposition': 'rejected', 'text': 'Self-explanatory'}]})
        self.assertEqual(review['status'], 'responded')
        # Verifying the fix needs a round whose head contains it.
        err = self.fails(REVIEWER, 'review', 'reply', review['id'], '--expect-revision', str(review['revision']),
                         data={'replies': [{'id': 'F-1', 'state': 'verified', 'text': 'ok'}]}, message='not in this round')
        review = self.write(AUTHOR, 'round', review, None, '--workspace', str(self.repo))
        self.assertEqual(review['status'], 'requested')
        self.assertIsNone(review['rounds'][1]['preferred'])
        self.assertIn(f'refs/review/{review["id"]}/r2', self.refs())
        self.head = fix
        review = self.claim(review, who=OTHER_CODEX, workspace=self.clone('other'))
        # Round 2 must reconfirm every answered finding.
        self.fails(OTHER_CODEX, 'review', 'submit', review['id'], '--expect-revision', str(review['revision']),
                   data={'summary': 's', 'verdict': 'approve', 'replies': [{'id': 'F-1', 'state': 'verified', 'text': 'ok'}]},
                   message='F-2')
        review = self.write(OTHER_CODEX, 'submit', review, {'summary': 'Good', 'verdict': 'approve', 'replies': [
            {'id': 'F-1', 'state': 'verified', 'text': 'Fix holds'},
            {'id': 'F-2', 'state': 'verified', 'text': 'Fair'}]})
        self.assertEqual(review['status'], 'responded')  # Nothing left for the author.
        review = self.write(OTHER_CODEX, 'close', review)
        self.assertEqual(review['status'], 'closed')
        self.assertEqual(review['closed']['unverified'], [])
        self.assertEqual(self.refs(), '')
        after = self.effort_row()
        self.assertEqual(after['revision'], before['revision'])
        self.assertEqual(after['session_log'], before['session_log'])
        self.assertEqual(after['status'], before['status'])
        self.assertNotIn('handoff_accepted', after)

    def test_a_reviewer_writing_to_the_effort_does_not_take_it_over(self):
        review = self.claim(self.request())
        revision = self.effort_row()['revision']
        self.ok(REVIEWER, 'checkpoint', self.effort['id'], '--expect-revision', str(revision), '--workspace', str(self.repo),
                data={'summary': 'Reviewer note', 'next': 'Review'})
        self.assertEqual(reviews.effort_owner(self.effort_row()), 'claude:' + AUTHOR[1])
        review = self.write(REVIEWER, 'submit', review, self.findings())
        # Another session continuing the work does take it over, and inherits the author's side of the review.
        self.ok(OTHER_CLAUDE, 'checkpoint', self.effort['id'], '--expect-revision', str(revision + 1), '--workspace', str(self.repo),
                data={'summary': 'Continuing', 'next': 'Respond'})
        self.assertEqual(reviews.effort_owner(self.effort_row()), 'claude:' + OTHER_CLAUDE[1])
        self.write(OTHER_CLAUDE, 'respond', review, {'dispositions': [
            {'id': 'F-1', 'disposition': 'deferred', 'follow_up': 'E-LATER', 'text': 'Later'},
            {'id': 'F-2', 'disposition': 'rejected', 'text': 'No'}]})

    def test_close_by_reviewer_and_refs_removed(self):
        review = self.claim(self.request())
        review = self.write(REVIEWER, 'submit', review, self.findings())
        review = self.write(AUTHOR, 'respond', review, {'dispositions': [
            {'id': 'F-1', 'disposition': 'deferred', 'follow_up': 'E-LATER', 'text': 'Later'},
            {'id': 'F-2', 'disposition': 'rejected', 'text': 'No'}]})
        review = self.write(REVIEWER, 'reply', review, {'replies': [
            {'id': 'F-1', 'state': 'verified', 'text': 'fine'}, {'id': 'F-2', 'state': 'withdrawn', 'text': 'fair'}]})
        self.assertEqual(review['status'], 'responded')
        review = self.write(AUTHOR, 'close', review)  # Everything verified or withdrawn: the author may close.
        self.assertEqual(review['closed']['by'], 'author')
        # A contested finding goes back to the author, then the reviewer closes with it unverified.
        review = self.claim(self.request(data={'focus': 'second'}), workspace=self.clone('second'))
        review = self.write(REVIEWER, 'submit', review, self.findings())
        review = self.write(AUTHOR, 'respond', review, {'dispositions': [
            {'id': 'F-1', 'disposition': 'rejected', 'text': 'Intended'},
            {'id': 'F-2', 'disposition': 'rejected', 'text': 'No'}]})
        review = self.write(REVIEWER, 'reply', review, {'replies': [{'id': 'F-1', 'state': 'contested', 'text': 'Still wrong'}]})
        self.assertEqual(review['status'], 'submitted')
        review = self.write(AUTHOR, 'respond', review, {'dispositions': [
            {'id': 'F-1', 'disposition': 'deferred', 'follow_up': 'E-NEXT', 'text': 'Will revisit'}]})
        self.fails(AUTHOR, 'review', 'close', review['id'], '--expect-revision', str(review['revision']),
                   message='has not answered')
        review = self.write(REVIEWER, 'close', review)
        self.assertEqual(review['status'], 'closed')
        self.assertEqual(sorted(review['closed']['unverified']), ['F-1', 'F-2'])
        self.assertNotIn(review['id'], self.refs())

    def test_author_can_close_after_reviewer_goes_stale(self):
        review = self.claim(self.request())
        review = self.write(REVIEWER, 'submit', review, self.findings())
        review = self.write(AUTHOR, 'respond', review, {'dispositions': [
            {'id': 'F-1', 'disposition': 'rejected', 'text': 'No'}, {'id': 'F-2', 'disposition': 'rejected', 'text': 'No'}]})
        with mock.patch.object(reviews, 'is_stale', return_value=True):
            review = self.write(AUTHOR, 'close', review)
        self.assertEqual(review['closed']['by'], 'author')

    def test_roles(self):
        review = self.request()
        workspace = self.clone()
        self.fails(AUTHOR, 'review', 'claim', review['id'], '--expect-revision', '1', '--workspace', str(workspace),
                   message='cannot review its own work')
        self.fails(OTHER_CLAUDE, 'review', 'claim', review['id'], '--expect-revision', '1', '--workspace', str(workspace),
                   message='addressed to codex')
        self.fails(REVIEWER, 'review', 'claim', review['id'], '--expect-revision', '1', '--workspace', str(self.repo),
                   message='own clone')
        review = self.claim(review, workspace=workspace)
        self.fails(OTHER_CODEX, 'review', 'claim', review['id'], '--expect-revision', str(review['revision']),
                   '--workspace', str(self.clone('other')), message='reclaimed once stale')
        self.fails(OTHER_CODEX, 'review', 'submit', review['id'], '--expect-revision', str(review['revision']),
                   data=self.findings(), message='Only the session that claimed')
        review = self.write(REVIEWER, 'submit', review, self.findings())
        self.fails(REVIEWER, 'review', 'respond', review['id'], '--expect-revision', str(review['revision']),
                   data={'dispositions': [{'id': 'F-1', 'disposition': 'rejected', 'text': 'x'}]}, message='current owner')
        # No harness session ID: refused.
        code, out, err = self.cli(None, 'review', 'touch', review['id'], '--expect-revision', str(review['revision']),
                                  '--op-id', 'anon', '--agent', 'codex', '--session', 'x')
        self.assertNotEqual(code, 0)
        self.assertIn('harness session ID', err)

    def test_stale_claim_can_be_reclaimed_or_withdrawn(self):
        review = self.claim(self.request())
        with mock.patch.object(reviews, 'is_stale', return_value=True):
            review = self.claim(review, who=OTHER_CODEX, workspace=self.clone('other'))
            self.assertEqual(review['rounds'][0]['claims'][0]['released'], 'stale')
            review = self.write(AUTHOR, 'withdraw', review, {'reason': 'Superseded'})
        self.assertEqual(review['status'], 'withdrawn')
        self.assertEqual(self.refs(), '')

    def test_release_still_accepts_a_completed_submission(self):
        review = self.claim(self.request())
        self.fails(REVIEWER, 'review', 'release', review['id'], '--expect-revision', str(review['revision']),
                   message='Release needs a completed submission')
        review = self.write(REVIEWER, 'submit', review, self.findings())
        released = self.write(REVIEWER, 'release', review)
        self.assertEqual(released['status'], 'submitted')
        self.assertEqual(released['rounds'][0]['claim'], review['rounds'][0]['claim'])
        self.assertEqual(released['findings'], review['findings'])

    def test_legacy_reservation_allows_another_reviewer_to_claim_immediately(self):
        review = self.claim(self.request())
        review = self.write(REVIEWER, 'submit', review, self.findings())
        review = self.legacy_next_round(review)
        self.assertEqual(review['rounds'][1]['preferred'], 'codex:' + REVIEWER[1])
        workspace = self.clone('other')
        self.fails(OTHER_CLAUDE, 'review', 'claim', review['id'],
                   '--expect-revision', str(review['revision']), '--workspace', str(workspace),
                   message='addressed to codex')
        review = self.claim(review, who=OTHER_CODEX, workspace=workspace)
        self.assertIsNone(review['rounds'][1]['preferred'])
        self.assertEqual(review['rounds'][1]['claim']['session'], 'codex:' + OTHER_CODEX[1])

    def test_author_or_previous_reviewer_can_release_requested_followup(self):
        for releaser in [AUTHOR, REVIEWER]:
            with self.subTest(releaser=releaser):
                review = self.claim(self.request())
                review = self.write(REVIEWER, 'submit', review, self.findings())
                review = self.legacy_next_round(review)
                workspace = self.clone('other')
                self.fails(OTHER_CODEX, 'review', 'release', review['id'],
                           '--expect-revision', str(review['revision']), message='effort owner or reserved reviewer')
                released = self.write(releaser, 'release', review)
                self.assertEqual(released['status'], 'requested')
                self.assertIsNone(released['rounds'][1]['preferred'])
                self.assertEqual(released['rounds'][1]['source'], review['rounds'][1]['source'])
                self.fails(OTHER_CLAUDE, 'review', 'claim', review['id'],
                           '--expect-revision', str(released['revision']), '--workspace', str(workspace),
                           message='addressed to codex')
                claimed = self.claim(released, who=OTHER_CODEX, workspace=workspace)
                self.fails(AUTHOR, 'review', 'release', review['id'], '--expect-revision', str(claimed['revision']),
                           message='Release needs a completed submission')

    def test_followup_preserves_explicit_reviewer_target(self):
        target = 'codex:' + REVIEWER[1]
        review = self.claim(self.request(to=target))
        review = self.write(REVIEWER, 'submit', review, self.findings())
        review = self.legacy_next_round(review)
        self.fails(OTHER_CODEX, 'review', 'claim', review['id'], '--expect-revision', str(review['revision']),
                   '--workspace', str(self.clone('other')), message=f'addressed to session {target}')

    def test_pinning(self):
        (self.repo / 'scratch.txt').write_text('untracked\n')
        self.fails(AUTHOR, 'review', 'request', self.effort['id'], '--to', 'codex', '--workspace', str(self.repo),
                   data={'focus': 'x'}, message='commit first')
        (self.repo / 'scratch.txt').unlink()
        review = self.request()
        self.fails(REVIEWER, 'review', 'claim', review['id'], '--expect-revision', '1',
                   '--workspace', str(self.clone(at=self.base)), message='not the pinned head')
        # A rebase that drops the commit cannot make it unreachable: the ref keeps it.
        git(self.repo, 'reset', '-q', '--hard', self.base)
        git(self.repo, 'reflog', 'expire', '--expire=now', '--all')
        git(self.repo, 'gc', '-q', '--prune=now')
        self.assertEqual(git(self.repo, 'cat-file', '-t', self.head), 'commit')

    def test_pasted_prompt_and_brief_cover_review_through_submission(self):
        request = self.ok(AUTHOR, 'review', 'request', self.effort['id'], '--to', 'codex',
                          '--workspace', str(self.repo), data={'focus': 'Inspect poll'})
        rid = request.split()[0]
        submit = f'effort review submit {rid}'
        review = self.claim(self.review(rid))
        claimed = self.ok(None, 'review', 'brief', rid)
        self.assertIn(submit, claimed)
        self.assertIn('If you hold the claim, continue in your claimed clone', claimed)
        self.assertIn(f'reclaim it with `effort review claim {rid} --expect-revision {review["revision"]}', claimed)
        review = self.write(REVIEWER, 'submit', review, {'summary': 'Looks good', 'verdict': 'approve', 'findings': []})
        self.assertNotIn(submit, self.ok(None, 'review', 'brief', rid))

        git(self.repo, 'commit', '--allow-empty', '-qm', 'follow-up')
        follow_up = self.ok(AUTHOR, 'review', 'round', rid, '--expect-revision', str(review['revision']),
                            '--workspace', str(self.repo))
        for output in [request, follow_up]:
            prompt = output.split('Paste into the reviewing agent:')[1]
            self.assertIn(f'effort review brief {rid}', prompt)
            self.assertLess(prompt.index('claim'), prompt.index('Inspect'))
            self.assertLess(prompt.index('Inspect'), prompt.index(submit))
            self.assertIn('no issues', prompt)
        brief = self.ok(None, 'review', 'brief', rid)
        self.assertIn(f'effort review claim {rid}', brief)
        self.assertIn(submit, brief)
        self.assertIn('replies', brief)

    def test_blind_then_informed_brief(self):
        review = self.request()
        blind = self.ok(None, 'review', 'brief', review['id'])
        self.assertIn('BLIND', blind)
        for hidden in ['SECRET-RATIONALE', 'DECISION-XYZ', 'pulls/9999']:
            self.assertNotIn(hidden, blind)
        self.assertIn('Deadlocks in poll', blind)
        self.assertIn('No deadlock under pressure', blind)
        self.assertIn('BEGIN REVIEW DATA', blind)
        review = self.write(REVIEWER, 'submit', self.claim(review), self.findings())
        informed = self.ok(None, 'review', 'brief', review['id'])
        for shown in ['SECRET-RATIONALE', 'DECISION-XYZ', 'pulls/9999', 'F-1']:
            self.assertIn(shown, informed)

    def test_finish_accounting(self):
        review = self.request()
        reg = effort.Registry(self.store)
        try:
            self.assertTrue(any('is requested' in e for e in reviews.finish_errors(reg.db, self.effort['id'])))
        finally:
            reg.db.close()
        err = self.fails(AUTHOR, 'finish', self.effort['id'], '--expect-revision', '2', message=review['id'])
        review = self.write(REVIEWER, 'submit', self.claim(review), self.findings())
        reg = effort.Registry(self.store)
        try:
            self.assertTrue(any('need a disposition' in e for e in reviews.finish_errors(reg.db, self.effort['id'])))
        finally:
            reg.db.close()
        self.write(AUTHOR, 'respond', review, {'dispositions': [
            {'id': 'F-1', 'disposition': 'rejected', 'text': 'No'}, {'id': 'F-2', 'disposition': 'rejected', 'text': 'No'}]})
        reg = effort.Registry(self.store)
        try:
            self.assertEqual(reviews.finish_errors(reg.db, self.effort['id']), [])
        finally:
            reg.db.close()

    def test_resume_reports_reviews_and_moved_head(self):
        review = self.request()
        (self.repo / 'queue.py').write_text('changed\n')
        git(self.repo, 'commit', '-qam', 'later')
        out = self.ok(None, 'resume', self.effort['id'], '--json')
        view = json.loads(out)
        self.assertEqual(view['reviews']['items'][0]['id'], review['id'])
        self.assertTrue(any(review['id'] in w and 'now at' in w for w in view['warnings']))
        self.assertIn('Reviews:', self.ok(None, 'resume', self.effort['id']))

    def test_idempotent_replay_and_stale_revision(self):
        review = self.request()
        workspace = self.clone()
        argv = ['review', 'claim', review['id'], '--expect-revision', '1', '--workspace', str(workspace), '--json',
                '--op-id', 'fixed-op', '--agent', 'codex', '--session', 'codex-label']
        with mock.patch.dict(os.environ, {'CODEX_THREAD_ID': REVIEWER[1]}):
            for expected_replay in [False, True]:
                out = io.StringIO()
                with contextlib.redirect_stdout(out):
                    self.assertEqual(effort.main(['--store', str(self.store), *argv]), 0)
                self.assertEqual(json.loads(out.getvalue())['replayed'], expected_replay)
        self.fails(REVIEWER, 'review', 'touch', review['id'], '--expect-revision', '1', message='Stale review revision')

    def test_schema_version_unchanged_and_tables_lazy(self):
        db = sqlite3.connect(self.store / 'registry.sqlite3')
        try:
            version = db.execute('PRAGMA user_version').fetchone()[0]
            self.assertFalse(db.execute("SELECT 1 FROM sqlite_master WHERE name='reviews'").fetchone())
        finally:
            db.close()
        self.assertIn('No reviews', self.ok(None, 'review', 'list'))
        self.request()
        db = sqlite3.connect(self.store / 'registry.sqlite3')
        try:
            self.assertEqual(db.execute('PRAGMA user_version').fetchone()[0], version)
            self.assertTrue(db.execute("SELECT 1 FROM sqlite_master WHERE name='reviews'").fetchone())
        finally:
            db.close()
        effort.Registry(self.store).db.close()  # Still opens.

    def test_delete_removes_reviews_and_refs(self):
        review = self.request()
        revision = self.effort_row()['revision']
        self.ok(AUTHOR, 'delete', self.effort['id'], '--expect-revision', str(revision), data={'reason': 'test'})
        self.assertEqual(self.refs(), '')
        self.fails(None, 'review', 'show', review['id'], message='Unknown review')

    def test_claim_links_reviewer_to_author(self):
        self.claim(self.request())
        store = sessions.Store(self.store)
        try:
            links = store.db.execute('SELECT source, target, kind FROM links').fetchall()
        finally:
            store.close()
        self.assertIn(('codex:' + REVIEWER[1], 'claude:' + AUTHOR[1], 'reviews'), [tuple(r) for r in links])


    # Regressions from the adversarial review ---------------------------------------------------------
    def test_replay_after_close_does_not_restore_refs(self):
        payload = {'focus': 'Replay', 'questions': [], 'criteria': []}
        argv = ['review', 'request', self.effort['id'], '--to', 'codex', '--workspace', str(self.repo), '--json',
                '--op-id', 'replayed-request', '--agent', 'claude', '--session', 'claude-label', '--data', '-']

        def send():
            out = io.StringIO()
            with mock.patch.dict(os.environ, {'CLAUDE_CODE_SESSION_ID': AUTHOR[1]}), \
                    mock.patch('sys.stdin', io.StringIO(json.dumps(payload))), contextlib.redirect_stdout(out):
                self.assertEqual(effort.main(['--store', str(self.store), *argv]), 0)
            return json.loads(out.getvalue())

        review = send()['review']
        review = self.write(REVIEWER, 'submit', self.claim(review), {'summary': 'Fine', 'verdict': 'approve'})
        self.assertEqual(review['status'], 'responded')
        self.write(REVIEWER, 'close', review)
        self.assertEqual(self.refs(), '')
        self.assertTrue(send()['replayed'])
        self.assertEqual(self.refs(), '')

    def test_respond_must_cover_every_pending_finding(self):
        review = self.write(REVIEWER, 'submit', self.claim(self.request()), self.findings())
        self.fails(AUTHOR, 'review', 'respond', review['id'], '--expect-revision', str(review['revision']),
                   data={'dispositions': [{'id': 'F-1', 'disposition': 'rejected', 'text': 'No'}]}, message='missing: F-2')

    def test_closed_review_stops_warning_and_contested_blocks_finish(self):
        review = self.write(REVIEWER, 'submit', self.claim(self.request()), self.findings())
        review = self.write(AUTHOR, 'respond', review, {'dispositions': [
            {'id': 'F-1', 'disposition': 'rejected', 'text': 'No'}, {'id': 'F-2', 'disposition': 'rejected', 'text': 'No'}]})
        review = self.write(REVIEWER, 'reply', review, {'replies': [{'id': 'F-1', 'state': 'contested', 'text': 'Wrong'}]})
        reg = effort.Registry(self.store)
        try:
            self.assertTrue(any('F-1' in e for e in reviews.finish_errors(reg.db, self.effort['id'])))
        finally:
            reg.db.close()
        review = self.write(AUTHOR, 'respond', review, {'dispositions': [
            {'id': 'F-1', 'disposition': 'deferred', 'follow_up': 'E-NEXT', 'text': 'Later'}]})
        self.write(REVIEWER, 'close', review)
        (self.repo / 'queue.py').write_text('later\n')
        git(self.repo, 'commit', '-qam', 'later')
        view = json.loads(self.ok(None, 'resume', self.effort['id'], '--json'))
        self.assertFalse(any(review['id'] in w for w in view['warnings']))

    def test_unknown_owner_is_refused(self):
        out = self.ok(None, 'create', '--workspace', str(self.repo), '--json', '--op-id', 'anon-create', '--agent', 'claude',
                      '--session', 'script', data={'title': 'No owner', 'request': 'r', 'outcome': 'o', 'criteria': ['c'], 'next': 'n'})
        anonymous = json.loads(out)['effort']['id']
        self.fails(AUTHOR, 'review', 'request', anonymous, '--to', 'codex', '--workspace', str(self.repo),
                   data={'focus': 'x'}, message='no recorded owner')

    def test_malformed_ids_are_rejected_cleanly(self):
        self.fails(AUTHOR, 'review', 'request', self.effort['id'], '--to', 'codex', '--workspace', str(self.repo),
                   data={'focus': 'x', 'criteria': [['AC-1']]}, message='criteria')
        review = self.write(REVIEWER, 'submit', self.claim(self.request()), self.findings())
        self.fails(AUTHOR, 'review', 'respond', review['id'], '--expect-revision', str(review['revision']),
                   data={'dispositions': [{'id': ['F-1'], 'disposition': 'rejected', 'text': 'No'}]}, message='ID string')

    def test_worktree_of_author_repo_cannot_claim(self):
        review = self.request()
        tree = self.root / 'tree'
        git(self.repo, 'worktree', 'add', '-q', '--detach', str(tree), self.head)
        self.fails(REVIEWER, 'review', 'claim', review['id'], '--expect-revision', '1', '--workspace', str(tree),
                   message='worktree')

    def test_round_records_rewritten_history_and_inherits_base(self):
        review = self.write(REVIEWER, 'submit', self.claim(self.request()), self.findings())
        review = self.write(AUTHOR, 'respond', review, {'dispositions': [
            {'id': 'F-1', 'disposition': 'rejected', 'text': 'No'}, {'id': 'F-2', 'disposition': 'rejected', 'text': 'No'}]})
        (self.repo / 'queue.py').write_text('amended\n')
        git(self.repo, 'commit', '-q', '--amend', '-am', 'feature, amended')
        review = self.write(AUTHOR, 'round', review, None, '--workspace', str(self.repo))
        source = review['rounds'][1]['source']
        self.assertFalse(source['descends_from_previous'])
        self.assertEqual(source['base'], self.base)
        self.assertIn('inherited', source['base_from'])
        self.assertIn('history was rewritten', self.ok(None, 'review', 'brief', review['id']))


if __name__ == '__main__':
    unittest.main()
