import datetime as dt
import json
import os
import subprocess
import time
from unittest.mock import patch

from test_quota import A, B, CODEX, Base, Owned
import auto_resume
import effort
import quota


class Desktop(Base):
    def test_only_unique_populated_account_and_latest_real_sample(self):
        home = self.root
        folder = home / 'claude-code-sessions'
        a, b = (folder / k.split(':')[1] / 'org' for k in (A, B))
        for path in (a, b):
            path.mkdir(parents=True)
        (a / 'local_session.json').touch()
        now = int(time.time())
        history = home / 'plan-usage-history.json'
        samples = [{'t': (now + d)*1000, 'org': 'org', 'u': {'fh': pct, 'sd': 24}}
                   for d, pct in [(1, 90), (0, 45), (-20, 99)]]
        history.write_text(json.dumps({'version': 2, 'samples': samples + [None]}))
        quota.scan_desktop(self.store, home, now)
        item = self.assessment(A, now)
        self.assertEqual(item['peak_percent'], 45)
        self.assertTrue(auto_resume.fresh(item, now))
        self.assertEqual(self.assessment(A, now+3601)['state'], 'unknown')
        (b / 'local_other.json').touch()
        quota.scan_desktop(self.store, home, now+5)
        self.assertEqual(len(self.store.rows()), 1)
        self.assertEqual(self.assessment(A, now+5)['peak_percent'], 45)
        history.write_text('{')
        quota.scan_desktop(self.store, home, now)


class Automatic(Owned):
    def setUp(self):
        super().setUp()
        self.cfg = self.store_dir / auto_resume.CONFIG
        self.cfg.write_text(json.dumps({'enabled': True, 'profiles': {B: str(self.root)}}))
        self.spawn = self.enterContext(patch('auto_resume.spawn'))
        self.enterContext(patch('auto_resume.threading.Thread'))
        with patch('auto_resume.subprocess.run') as run:
            run.return_value.returncode = 0
            auto_resume.probe(self.store_dir)
        self.usage(A, 98, 7200)
        self.usage(B, 12, 7200)
        self.path = self.root / 'work'
        self.path.mkdir()
        subprocess.run(['git', 'init', '-q', str(self.path)], check=True)
        self.ident = self.ids[0]
        self.args = ['--agent', 'claude', '--session', 'owner', '--workspace', str(self.path)]
        with patch.dict(os.environ, {'CLAUDE_CODE_SESSION_ID': self.OWNER, 'CLAUDE_CODE_ACCOUNT_UUID': A[7:]}):
            self.assertEqual(self.cli('bind', self.ident, '--expect-revision', '1', '--op-id', 'bind', *self.args)[0], 0)
            code, _, err = self.cli('handoff', self.ident, '--expect-revision', '2', '--op-id', 'give', *self.args,
                                    '--data', '-', stdin=json.dumps({'summary':'done','next':'go','to':B,'processes':[]}))
            self.assertEqual(code, 0, err)
        self.doc = self.reg.get(self.ident)

    def dispatch(self):
        auto_resume.dispatch(self.store_dir, [self.doc], effort)

    def claim(self, key):
        with patch.dict(os.environ, {'CLAUDE_CODE_SESSION_ID':'new-session-001', 'CLAUDE_CODE_ACCOUNT_UUID':key[7:]}):
            return self.cli('bind', self.ident, '--accept-quota', '--expect-revision', '3', '--op-id', 'claim', *self.args)

    def test_one_launch_and_only_the_named_account_can_claim(self):
        self.dispatch()
        self.dispatch()
        self.spawn.assert_called_once()
        self.assertNotEqual(self.claim(A)[0], 0)
        code, _, err = self.claim(B)
        self.assertEqual(code, 0, err)
        self.assertNotEqual(self.claim(B)[0], 0)
        doc = self.reg.get(self.ident)
        self.assertEqual((doc['status'], doc['handoff_accepted']['account']), ('active', B))
        self.assertEqual(auto_resume.report(self.store_dir)['recent'][0]['state'], 'Claimed')

    def test_pause_stale_or_changed_workspace_never_launches(self):
        self.usage(A, 98, 300)
        self.dispatch()
        self.usage(A, 99, 7200)
        self.store.db.execute("UPDATE usage SET observed_at=1 WHERE account=?", (B,))
        self.dispatch()
        self.usage(B, 22, 7200)
        (self.path / 'changed').touch()
        self.dispatch()
        self.assertEqual(auto_resume.report(self.store_dir)['recent'], [])

    def test_blockers_and_processes_launch_and_can_be_claimed(self):
        with patch.dict(os.environ, {'CLAUDE_CODE_SESSION_ID': self.OWNER, 'CLAUDE_CODE_ACCOUNT_UUID': A[7:]}):
            self.assertEqual(self.cli('checkpoint', self.ident, '--expect-revision', '3', '--op-id', 'back', *self.args,
                                      '--data', '-', stdin=json.dumps({'summary': 's', 'next': 'n', 'processes': []}))[0], 0)
            code, _, err = self.cli('handoff', self.ident, '--expect-revision', '4', '--op-id', 'again', *self.args, '--data',
                                    '-', stdin=json.dumps({'summary': 's', 'next': 'n', 'to': B, 'blockers': ['waits on review'],
                                                           'processes': ['CI run 7: wait for it']}))
            self.assertEqual(code, 0, err)
        self.doc = self.reg.get(self.ident)
        self.assertEqual(self.doc['checkpoint']['auto_revision'], 5)
        self.dispatch()
        self.spawn.assert_called_once()
        self.assertIn('never start anything a recorded process is already doing', self.spawn.call_args.args[0][-1])
        with patch.dict(os.environ, {'CLAUDE_CODE_SESSION_ID': 'new-session-001', 'CLAUDE_CODE_ACCOUNT_UUID': B[7:]}):
            code, _, err = self.cli('bind', self.ident, '--accept-quota', '--expect-revision', '5', '--op-id', 'claim', *self.args)
        self.assertEqual(code, 0, err)
        doc = self.reg.get(self.ident)
        self.assertEqual((doc['status'], doc['blockers'], doc['processes']),
                         ('active', ['waits on review'], ['CI run 7: wait for it']))

    def test_running_check_never_launches(self):
        self.doc['evidence'] = [{'status': 'running'}]
        self.dispatch()
        self.spawn.assert_not_called()

    def another(self, ident, minutes, name):
        """A copy of the handoff, written `minutes` earlier in the checkout `name`."""
        doc = json.loads(json.dumps(self.doc))
        path = self.root / name
        if not path.exists():
            path.mkdir()
            subprocess.run(['git', 'init', '-q', str(path)], check=True)
        at = dt.datetime.fromisoformat(doc['checkpoint']['at']) - dt.timedelta(minutes=minutes)
        doc.update(id=ident, workspaces=[str(path)])
        doc['checkpoint'].update(at=at.isoformat(), snapshot=effort.snapshot(str(path)))
        return doc

    def dispatch_all(self, *docs):
        auto_resume.dispatch(self.store_dir, list(docs), effort)
        return self.spawn.call_count

    def states(self):
        return {r['effort']: r['state'] for r in auto_resume.report(self.store_dir)['recent']}

    def test_one_launch_per_call_oldest_first(self):
        older = self.another('E-00000000AA', 5, 'other')
        self.assertEqual([self.dispatch_all(self.doc, older) for _ in range(3)], [1, 2, 2])
        self.assertIn(older['id'], self.spawn.call_args_list[0].args[0][-1])
        self.assertIn(self.ident, self.spawn.call_args_list[1].args[0][-1])

    def test_failed_start_does_not_hold_up_the_next(self):
        docs = self.doc, self.another('E-00000000AA', 5, 'a'), self.another('E-00000000BB', 9, 'b')
        self.spawn.side_effect = [OSError, None]
        self.assertEqual(self.dispatch_all(*docs), 2)
        self.assertEqual(self.states(), {'E-00000000BB': 'Launch failed', 'E-00000000AA': 'Starting'})

    def test_one_agent_per_checkout(self):
        older = self.another('E-00000000AA', 5, 'work')
        self.assertEqual([self.dispatch_all(self.doc, older) for _ in range(2)], [1, 1])  # Started, not claimed yet.
        self.store.db.execute("UPDATE launches SET state='Claimed'")
        older.update(status='active', revision=4)
        self.assertEqual(self.dispatch_all(self.doc, older), 1)
        older['updated_at'] = '2026-01-01T00:00:00+00:00'  # Stale: nobody is working there.
        self.assertEqual(self.dispatch_all(self.doc, older), 2)

    def test_too_late_to_claim_is_not_started_and_is_reported(self):
        late, gone = self.another('E-00000000AA', 57, 'a'), self.another('E-00000000BB', 61, 'b')
        self.assertEqual(self.dispatch_all(late, gone), 0)
        self.assertEqual(self.states(), {'E-00000000BB': 'Not started in time'})

    def test_profile_and_sandbox(self):
        self.doc['checkpoint']['to_account'] = CODEX
        argv, env = auto_resume.command(self.doc, {'profiles': {CODEX:str(self.root)}}, self.store_dir, effort.LAUNCHER)
        self.assertEqual(env['CODEX_HOME'], str(self.root))
        self.assertNotIn('CODEX_THREAD_ID', env)
        self.assertEqual(argv[argv.index('--sandbox') + 1], 'workspace-write')
        self.assertFalse(any('network_access=true' in arg for arg in argv))
        self.assertIn('--accept-quota', argv[-1])
        self.assertIn('Preserve existing work', argv[-1])
        self.assertIn('checkpoint before stopping', argv[-1])
        self.assertNotIn('NO_PROXY', argv[-1])
        self.doc['checkpoint']['to_account'] = B
        argv, _ = auto_resume.command(self.doc, {'profiles': {B: str(self.root)}}, self.store_dir, effort.LAUNCHER)
        self.assertNotIn('NO_PROXY', argv[-1])

    def test_healthy_owner_handoff_cannot_become_automatic_later(self):
        self.usage(A, 20, 7200)
        del self.doc['checkpoint']['auto_revision']
        auto_resume.mark(self.store_dir, self.doc, 3)
        self.usage(A, 98, 7200)
        self.dispatch()
        self.spawn.assert_not_called()

    def test_a_nearly_full_account_is_never_started_automatically(self):
        self.usage(B, 90, 7200)
        self.dispatch()
        self.spawn.assert_not_called()
        self.assertEqual(self.assessment(B, time.time())['state'], 'ok')

    def test_signed_out_profile_excluded(self):
        with patch('auto_resume.subprocess.run') as run:
            run.return_value.returncode = 1
            auto_resume.probe(self.store_dir)
        self.dispatch()
        self.spawn.assert_not_called()
        self.assertIsNone(auto_resume.automatic(self.store_dir, quota.overview(self.store_dir, scan=False),
                                                self.assessment(A, time.time())))

    def report(self):
        with patch.dict(os.environ, {'CLAUDE_CODE_SESSION_ID': self.OWNER, 'CLAUDE_CODE_ACCOUNT_UUID': A[7:]}):
            return effort.quota_report(self.store_dir, A, scan=False)

    def test_suggestion_is_not_limited_to_accounts_that_launch_by_themselves(self):
        self.usage(CODEX, 5, 7200)
        report = self.report()
        self.assertEqual((report['suggested'], report['automatic_target']), (CODEX, B))
        self.assertIn('continues without you: ' + report['automatic_target_name'], '\n'.join(effort.render_quota(report)))
        self.usage(B, 2, 7200)
        report = self.report()
        self.assertEqual((report['suggested'], report['automatic_target']), (B, B))
        self.assertNotIn('continues without you', '\n'.join(effort.render_quota(report)))
        self.usage(CODEX, 2, 7200)
        self.assertEqual(self.report()['suggested'], B)  # A tie goes to the account that continues by itself.
        self.cfg.unlink()
        self.usage(CODEX, 1, 7200)
        self.assertEqual((self.report()['suggested'], self.report()['automatic_target']), (CODEX, None))

    def test_warning_names_both_accounts(self):
        self.usage(CODEX, 5, 7200)
        self.store.remember_session('claude:' + self.OWNER, A)
        warning = quota.warning_for(self.store, A, 'claude:' + self.OWNER)
        text = effort.quota_warning(warning, {CODEX: 'gpt work', B: 'second'})
        self.assertIn('hand off to codex (gpt work) (effort handoff with "to": "gpt work")', text)
        self.assertIn('unless your user is here to start it, hand off to claude (second) instead ("to": "second")', text)

    def test_warning_says_when_nothing_continues_by_itself(self):
        def text():
            self.store.db.execute('DELETE FROM notices')
            return effort.quota_warning(quota.warning_for(self.store, A, 'claude:' + self.OWNER), {})
        self.assertNotIn('Nothing starts', text())  # B continues by itself.
        self.cfg.unlink()
        self.assertIn('tell your user to start it', text())

    def test_account_unseen_for_days_is_not_preferred(self):
        self.store.db.execute('DELETE FROM usage WHERE account=?', (CODEX,))
        self.store.record(CODEX, [quota.clean_window('7d', 1, time.time() - 86400, 10080)], 'codex session log',
                          observed_at=time.time() - 31 * 86400)
        self.assertEqual(self.assessment(CODEX, time.time())['state'], 'unknown')
        self.assertEqual(self.report()['suggested'], B)
        self.store.db.execute('DELETE FROM usage WHERE account=?', (CODEX,))
        self.store.record(CODEX, [quota.clean_window('7d', 1, time.time() + 86400, 10080)], 'codex session log',
                          observed_at=time.time() - 4 * 86400)
        self.assertEqual(self.assessment(CODEX, time.time())['state'], 'ok')  # Its week is still open.

    def test_only_the_automatic_account_launches(self):
        self.usage(CODEX, 5, 7200)
        self.dispatch()
        self.spawn.assert_called_once()  # B still launches although CODEX is now the suggestion.
        for target, marked in ((CODEX, False), (B, True)):
            del self.doc['checkpoint']['auto_revision']
            self.doc['checkpoint']['to_account'] = target
            auto_resume.mark(self.store_dir, self.doc, 3)
            self.assertEqual('auto_revision' in self.doc['checkpoint'], marked)
            self.doc['checkpoint']['auto_revision'] = 3

    def test_continue_command_uses_the_accounts_own_profile(self):
        profile = self.root / 'a profile'
        profile.mkdir()
        (profile / '.claude.json').write_text(json.dumps({'oauthAccount': {'accountUuid': B[7:]}}))
        self.assertIn(f"CLAUDE_CONFIG_DIR='{profile}' claude ", effort.continue_hint(self.doc, B, {}, None, [str(profile)])[-1])
        self.assertNotIn('CLAUDE_CONFIG_DIR', effort.continue_hint(self.doc, A, {}, None, [str(profile)])[-1])

    def test_polled_reading_goes_stale_except_until_a_known_reset(self):
        now = time.time()
        for used, resets, state in ((20, now + 86400, 'unknown'), (100, now + 86400, 'exhausted'), (100, None, 'unknown')):
            self.store.db.execute('DELETE FROM usage')
            self.store.record(B, [quota.clean_window('7d', used, resets, 10080)], 'Claude usage command', observed_at=now - 3700)
            self.assertEqual(self.assessment(B, now)['state'], state)

    def test_watcher_subject_names_both_accounts(self):
        doc = dict(self.doc, status='active')
        for used, names in ((5, 'claude (account bbbbbbbb) or codex (account cccccccc)'), (50, 'claude (account bbbbbbbb)')):
            self.usage(CODEX, used, 7200)
            self.store.db.execute('DELETE FROM notices')
            with patch('effort.reviews.effort_owner', return_value='claude:' + self.OWNER), \
                    patch('effort.owner_account', return_value=A), patch('sessions.Store.send') as send:
                self.assertEqual(len(effort.quota_watch(self.store_dir, [doc])['sent']), 1)
            self.assertTrue(send.call_args.args[6].endswith('hand off to ' + names), send.call_args.args[6])
