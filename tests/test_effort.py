"""Behavioral integration tests; all generated material stays on the external drive."""

import concurrent.futures
from contextlib import closing
import importlib.util
import json
import os
from pathlib import Path
import sqlite3
import subprocess
import sys
import tempfile
import time
import unittest
from unittest.mock import patch
import argparse

SOURCE = Path(__file__).resolve().parents[1]
spec = importlib.util.spec_from_file_location('effort', SOURCE / 'effort.py')
effort = importlib.util.module_from_spec(spec)
spec.loader.exec_module(effort)
os.environ['CODEX_HOME'] = str(effort.ROOT / 'claude/effort-registry-tests-no-codex')  # Never the real Codex logs.
SCRATCH = effort.ROOT / 'gpt/effort-registry-build'
SCRATCH.mkdir(parents=True, exist_ok=True)


class RegistryTest(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory(dir=SCRATCH)
        self.root = Path(self.temp.name)
        self.workspace = self.root / 'repo'
        self.workspace.mkdir()
        cache = patch.object(effort, 'DIGEST_CACHE', self.root / 'blob-digests.sqlite3')
        cache.start()
        self.addCleanup(cache.stop)
        self.git('init', '-q')
        self.git('config', 'user.email', 'test@example.invalid')
        self.git('config', 'user.name', 'Registry Test')
        (self.workspace / '.gitignore').write_text('ignored\n')
        (self.workspace / 'source.txt').write_text('initial\n')
        self.git('add', '.')
        self.git('commit', '-qm', 'initial')
        self.store = self.root / 'store'
        self.registry = effort.Registry(self.store)
        self.number = 0
        self.doc = self.create()

    def tearDown(self):
        self.registry.db.close()
        self.temp.cleanup()

    def git(self, *args):
        return subprocess.run(['git', '-C', str(self.workspace), *args], check=True,
                              capture_output=True).stdout

    def op(self):
        self.number += 1
        return 'test-' + str(self.number)

    def create(self):
        data = {'title': 'Import', 'request': 'Import libraries reliably',
                'outcome': 'Imports recover', 'criteria': ['Interrupted imports resume'],
                'work': ['Implement recovery'], 'next': 'Reproduce interruption'}
        result, _ = self.registry.mutate(None, 'create', data, None, self.op(), 'codex', 'session-a',
                                         lambda _: effort.create_document(data, self.workspace))
        return result['effort']

    def change(self, data, kind='checkpoint', revision=None, operation=None, agent='codex'):
        current = self.registry.get(self.doc['id'])
        revision = current['revision'] if revision is None else revision
        if kind in ['checkpoint', 'handoff']:
            callback = lambda d: effort.update_checkpoint(d, data, str(self.workspace), kind)
        elif kind == 'scope':
            callback = lambda d: effort.scope_change(d, data)
        else:
            callback = lambda d: effort.add_evidence(d, data, str(self.workspace))
        return self.registry.mutate(self.doc['id'], kind, data, revision,
                                    operation or self.op(), agent, 'session-a', callback)

    def cli(self, *args, expected=0):
        proc = subprocess.run([sys.executable, str(SOURCE / 'effort.py'), '--store', str(self.store), *args],
                              input='', capture_output=True, text=True, cwd=self.workspace)
        self.assertEqual(proc.returncode, expected, proc.stderr + proc.stdout)
        return proc

    def test_unclassified_effort_gets_its_project_from_the_repository_it_works_in(self):
        self.assertEqual(effort.classification.get(self.registry.db, self.doc['id'])['revision'], 0)
        self.git('remote', 'add', 'origin', 'http://forge.invalid/example/plurx.git')
        self.change({'summary': 'Reproduced', 'next': 'Fix it'})
        tags = effort.classification.get(self.registry.db, self.doc['id'])
        self.assertEqual((tags['project'], tags['agent'], tags['revision']), ('cinema', 'registry', 1))
        self.assertIn('plurx repository', tags['reason'])
        created = self.create()
        self.assertEqual(effort.classification.get(self.registry.db, created['id'])['project'], 'cinema')
        update = [{'effort': created['id'], 'revision': 1, 'classification': {'project': 'curator'},
                   'reason': 'Corrected'}]
        effort.classification.apply(self.registry.db, update, 'claude', 's', self.op())
        self.doc = created
        self.change({'summary': 'More', 'next': 'Continue'})
        self.assertEqual(effort.classification.get(self.registry.db, created['id'])['project'], 'curator')

    def test_classification_deduce_lists_then_records_never_classified_efforts(self):
        self.registry.db.close()
        self.git('remote', 'add', 'origin', 'http://forge.invalid/example/ci-fleet.git')
        listed = json.loads(self.cli('classification', 'deduce').stdout)
        self.assertEqual([(u['effort'], u['classification']) for u in listed],
                         [(self.doc['id'], {'project': 'ci-fleet'})])
        self.cli('classification', 'deduce', '--apply', '--agent', 'claude', '--session', 's')
        rerun = json.loads(self.cli('classification', 'deduce', '--apply', '--agent', 'claude', '--session', 's').stdout)
        self.assertEqual(rerun, {'classifications': []})
        self.assertEqual(json.loads(self.cli('classification', 'deduce').stdout), [])
        self.registry = effort.Registry(self.store)
        self.assertEqual(effort.classification.get(self.registry.db, self.doc['id'])['project'], 'ci-fleet')

    def test_stale_write_is_atomic_and_retry_is_idempotent(self):
        data = {'summary': 'Built parser', 'next': 'Build recovery'}
        result, replayed = self.change(data, revision=1, operation='retry')
        self.assertFalse(replayed)
        same, replayed = self.change(data, revision=1, operation='retry')
        self.assertTrue(replayed)
        self.assertEqual(result, same)
        with self.assertRaisesRegex(effort.RegistryError, 'different input'):
            self.change({'summary': 'Changed', 'next': 'Build recovery'}, revision=1, operation='retry')
        with self.assertRaisesRegex(effort.RegistryError, 'Stale revision'):
            self.change(data, revision=1)
        self.assertEqual(self.registry.get(self.doc['id'])['revision'], 2)
        self.assertEqual(self.registry.db.execute('SELECT count(*) FROM events').fetchone()[0], 2)

    def test_two_writers_only_one_can_write_same_revision(self):
        def update(index):
            registry = effort.Registry(self.store)
            try:
                data = {'summary': str(index), 'next': 'Continue'}
                registry.mutate(self.doc['id'], 'checkpoint', data, 1, f'writer-{index}',
                                'claude', str(index), lambda d: effort.update_checkpoint(d, data, str(self.workspace), 'checkpoint'))
                return 'written'
            except effort.RegistryError:
                return 'stale'
            finally:
                registry.db.close()
        with concurrent.futures.ThreadPoolExecutor(max_workers=2) as pool:
            self.assertCountEqual(list(pool.map(update, [1, 2])), ['written', 'stale'])

    def test_cross_model_handoff_and_workspace_drift(self):
        result, _ = self.change({'summary': 'Parser done, recovery missing', 'next': 'Build recovery',
                                 'decisions': ['Streaming because libraries exceed memory'],
                                 'blockers': ['Need malformed fixture'], 'processes': [], 'to': 'Claude'}, 'handoff')
        doc = result['effort']
        view = effort.resume_view(doc)
        text = effort.render(view, handoff=True)
        for phrase in ['Build recovery', 'Streaming because', 'Need malformed fixture', 'effort resume', 'Unfinished work']:
            self.assertIn(phrase, text)
        self.assertEqual(doc['status'], 'handoff')
        self.assertFalse(view['warnings'])
        (self.workspace / 'source.txt').write_text('changed\n')
        self.assertTrue(effort.resume_view(doc)['warnings'])
        # Claude resumes by ID and writes using the same record, preserving previous decisions.
        after, _ = self.change({'summary': 'Recovery started', 'next': 'Test recovery'}, agent='claude')
        self.assertEqual(after['effort']['decisions'], doc['decisions'])
        self.assertEqual(after['effort']['status'], 'active')

    def test_handoff_requires_process_accounting(self):
        with self.assertRaisesRegex(effort.RegistryError, 'processes'):
            self.change({'summary': 'Partial', 'next': 'Continue'}, 'handoff')
        self.assertEqual(self.registry.get(self.doc['id'])['revision'], 1)

    def test_workspace_resolution_ambiguity_and_multiple_clones(self):
        self.assertEqual(self.registry.resolve(None, self.workspace)['id'], self.doc['id'])
        second = self.create()
        with self.assertRaisesRegex(effort.RegistryError, 'explicit effort ID'):
            self.registry.resolve(None, self.workspace)
        self.assertEqual(self.registry.resolve(second['id'], self.workspace)['id'], second['id'])
        clone = self.root / 'clone'
        subprocess.run(['git', 'clone', '-q', str(self.workspace), str(clone)], check=True)
        self.cli('bind', self.doc['id'], '--expect-revision', '1', '--op-id', 'bind-clone',
                 '--agent', 'claude', '--session', 'other', '--workspace', str(clone))
        self.assertEqual(self.registry.resolve(None, clone)['id'], self.doc['id'])
        self.assertEqual(len(self.registry.get(self.doc['id'])['workspaces']), 2)

    def test_create_rejects_non_git_workspace(self):
        plain = self.root / 'plain'
        plain.mkdir()
        data = self.root / 'create.json'
        data.write_text(json.dumps({'title': 'T', 'request': 'R', 'outcome': 'O', 'criteria': ['C'], 'next': 'N'}))
        proc = self.cli('create', '--data', str(data), '--op-id', 'create-plain', '--agent', 'claude',
                        '--session', 's', '--workspace', str(plain), expected=2)
        self.assertIn('Cannot bind workspace', proc.stderr)

    def test_unbind_removes_stale_binding_so_finish_can_pass(self):
        clone = self.root / 'clone'
        subprocess.run(['git', 'clone', '-q', str(self.workspace), str(clone)], check=True)
        self.cli('bind', self.doc['id'], '--expect-revision', '1', '--op-id', 'bind-clone',
                 '--agent', 'claude', '--session', 'other', '--workspace', str(clone))
        subprocess.run(['rm', '-rf', str(clone)], check=True)
        doc = self.registry.get(self.doc['id'])
        self.assertTrue(any('Workspace missing' in w for w in effort.resume_view(doc)['warnings']))

        def unbind(path, op, expected=0):
            rev = str(self.registry.get(self.doc['id'])['revision'])
            return self.cli('unbind', self.doc['id'], '--expect-revision', rev, '--op-id', op,
                            '--agent', 'claude', '--session', 'other', '--workspace', str(path), expected=expected)
        self.change({'summary': 'Checkpoint', 'next': 'Unbind'})
        self.assertIn('last checkpoint', unbind(self.workspace, 'unbind-cp', 2).stderr)
        unbind(clone, 'unbind-clone')
        doc = self.registry.get(self.doc['id'])
        self.assertEqual(doc['workspaces'], [str(self.workspace.resolve())])
        self.assertFalse(any('Workspace missing' in w for w in effort.resume_view(doc)['warnings']))
        self.assertIn('not bound', unbind(clone, 'unbind-again', 2).stderr)
        self.assertIn('only workspace', unbind(self.workspace, 'unbind-last', 2).stderr)

    def test_unbind_keeps_workspace_holding_met_evidence(self):
        clone = self.root / 'clone'
        subprocess.run(['git', 'clone', '-q', str(self.workspace), str(clone)], check=True)
        self.cli('bind', self.doc['id'], '--expect-revision', '1', '--op-id', 'bind-clone',
                 '--agent', 'claude', '--session', 'other', '--workspace', str(clone))
        doc = self.registry.get(self.doc['id'])
        ev = {'id': 'EV-x', 'status': 'running', 'snapshot': {'workspace': str(clone.resolve())}}
        doc['evidence'].append(ev)
        with self.assertRaisesRegex(effort.RegistryError, 'still running'):
            effort.unbind_workspace(doc, clone)
        ev['status'] = 'passed'
        doc['criteria'][0].update(status='met', evidence=['EV-x'])
        with self.assertRaisesRegex(effort.RegistryError, 'met criterion'):
            effort.unbind_workspace(doc, clone)

    def check(self, command=None, expected=0, operation='check'):
        revision = str(self.registry.get(self.doc['id'])['revision'])
        return self.cli('check', self.doc['id'], '--expect-revision', revision, '--op-id', operation,
                        '--agent', 'codex', '--session', 'session-a', '--criteria', 'AC-1', '--json', '--',
                        *(command or [sys.executable, '-c', 'print("passed")']), expected=expected)

    def test_command_evidence_goes_stale_after_same_name_dirty_edit(self):
        (self.workspace / 'untracked.txt').write_text('first')
        proc = self.check()
        recorded = json.loads(proc.stdout)['effort']['evidence'][-1]
        self.assertEqual(recorded['status'], 'passed')
        self.assertIn('passed', Path(recorded['log']).read_text())
        self.assertFalse(effort.resume_view(self.registry.get(self.doc['id']))['evidence'][0]['warnings'])
        (self.workspace / 'untracked.txt').write_text('other')
        view = effort.resume_view(self.registry.get(self.doc['id']))
        self.assertIn('Source changed', ' '.join(view['evidence'][0]['warnings']))

    def test_failed_command_and_source_changes_during_check(self):
        self.check([sys.executable, '-c', 'raise SystemExit(7)'], expected=1)
        self.check([sys.executable, '-c', 'from pathlib import Path; Path("source.txt").write_text("modified")'], operation='edit-check')
        view = effort.resume_view(self.registry.get(self.doc['id']))
        self.assertTrue(view['evidence'][0]['warnings'])
        self.assertIn('Source changed during', ' '.join(view['evidence'][1]['warnings']))

    def test_retry_check_does_not_execute_again(self):
        command = [sys.executable, '-c', 'from pathlib import Path; p=Path("ignored"); p.write_text(p.read_text()+"x" if p.exists() else "x")']
        first = self.check(command)
        # Retry exactly the same command with its original revision after losing its response.
        self.cli('check', self.doc['id'], '--expect-revision', '1', '--op-id', 'check',
                 '--agent', 'codex', '--session', 'session-a', '--criteria', 'AC-1', '--json', '--', *command)
        self.assertEqual((self.workspace / 'ignored').read_text(), 'x')
        self.assertEqual(len(self.registry.get(self.doc['id'])['evidence']), 1)
        self.assertEqual(json.loads(first.stdout)['effort']['revision'], 3)

    def test_scope_change_history_and_stale_scope_evidence(self):
        self.check()
        original = self.registry.get(self.doc['id'])['request']
        data = {'reason': 'User clarified recovery', 'authorization': 'User: recover within 5 seconds',
                'edit': {'AC-1': 'Interrupted imports resume within 5 seconds'}, 'add': ['Errors name the file']}
        self.change(data, 'scope')
        doc = self.registry.get(self.doc['id'])
        self.assertEqual(doc['request'], original)
        self.assertEqual(doc['criteria'][1]['id'], 'AC-2')
        self.assertIn('scope changed', ' '.join(effort.resume_view(doc)['evidence'][0]['warnings']))
        old = json.loads(next(e for e in effort.history.events(self.registry.db, doc['id']) if e['revision'] == 1)['document'])
        self.assertEqual(old['criteria'][0]['text'], 'Interrupted imports resume')
        with self.assertRaises(effort.RegistryError):
            self.change({'retire': ['AC-1', 'AC-2'], 'reason': 'shortcut', 'authorization': 'none'}, 'scope')

    def test_finish_requires_current_evidence_and_clear_work(self):
        actor = ('--agent', 'codex', '--session', 'session-a')
        early = self.cli('finish', self.doc['id'], '--expect-revision', '1', '--op-id', 'early-finish',
                         *actor, expected=2)
        self.assertEqual(early.stdout, '')
        self.assertIn('Cannot finish', early.stderr)
        self.check()
        doc = self.registry.get(self.doc['id'])
        ref = doc['evidence'][0]['id']
        data = {'summary': 'Recovery verified', 'next': 'Complete', 'work': [], 'blockers': [], 'processes': [],
                'assessments': [{'id': 'AC-1', 'status': 'met', 'evidence': [ref], 'reason': 'Test exercised interrupted import'}]}
        result, _ = self.change(data)
        finish_args = ('finish', self.doc['id'], '--expect-revision', str(result['effort']['revision']),
                       '--op-id', 'finish', *actor)
        finished = self.cli(*finish_args)
        doc = self.registry.get(self.doc['id'])
        self.assertEqual(doc['status'], 'complete')
        self.assertTrue(self.workspace.exists())

        replay = json.loads(self.cli(*finish_args, '--json').stdout)
        self.assertTrue(replay['replayed'])
        self.assertIn(replay['post_finish'], finished.stdout)
        self.assertIn('temporary files and build artifacts', replay['post_finish'])
        self.assertIn('After cleanup, archive this session', replay['post_finish'])
        self.assertNotIn('post_finish', replay['effort'])

        reopen = self.root / 'reopen.json'
        reopen.write_text(json.dumps({'reason': 'More work identified', 'next': 'Review the follow-up'}))
        self.cli('reopen', self.doc['id'], '--expect-revision', str(doc['revision']), '--op-id', 'reopen',
                 '--data', str(reopen), *actor)
        stale_replay = json.loads(self.cli(*finish_args, '--json').stdout)
        self.assertTrue(stale_replay['replayed'])
        self.assertNotIn('post_finish', stale_replay)

    def test_assertion_evidence_is_labelled_and_checked(self):
        self.change({'criteria': ['AC-1'], 'summary': 'Observed recovery in live app',
                     'reference': 'manual observation: session recording 123'}, 'evidence')
        view = effort.resume_view(self.registry.get(self.doc['id']))
        self.assertEqual(view['evidence'][0]['kind'], 'assertion')
        self.assertFalse(view['evidence'][0]['warnings'])

    def test_validation_rollback_preserves_checkpoint(self):
        self.change({'summary': 'Good checkpoint', 'next': 'Continue'})
        before = self.registry.get(self.doc['id'])
        with self.assertRaises(effort.RegistryError):
            self.change({'summary': 'Bad', 'next': 'Continue', 'work': [],
                         'assessments': [{'id': 'AC-1', 'status': 'met', 'evidence': ['missing'], 'reason': 'claim'}]})
        self.assertEqual(self.registry.get(self.doc['id']), before)
        backups = list((self.store / 'backups').glob('*.sqlite3'))
        with closing(sqlite3.connect(backups[-1])) as connection:
            self.assertEqual(connection.execute('PRAGMA integrity_check').fetchone()[0], 'ok')

    def test_ignored_files_do_not_invalidate_and_missing_workspace_warns(self):
        before = effort.snapshot(str(self.workspace))
        (self.workspace / 'ignored').write_text('generated output')
        self.assertEqual(before['fingerprint'], effort.snapshot(str(self.workspace))['fingerprint'])
        self.change({'summary': 'Checkpoint', 'next': 'Continue'})
        moved = self.root / 'moved'
        self.workspace.rename(moved)
        self.assertTrue(effort.resume_view(self.registry.get(self.doc['id']))['warnings'])

    def test_fingerprint_from_git_blobs_matches_reading_every_file(self):
        (self.workspace / 'tool.sh').write_text('#!/bin/sh\n')
        (self.workspace / 'tool.sh').chmod(0o755)
        (self.workspace / 'moved.txt').write_text('to be renamed\n')
        (self.workspace / 'crlf.txt').write_text('converted\n')
        (self.workspace / '.gitattributes').write_text('crlf.txt eol=crlf\n')
        (self.workspace / 'kept.txt').write_text('unchanged\n')
        self.git('add', '.')
        self.git('commit', '-qm', 'more files')
        (self.workspace / 'source.txt').write_text('edited, not staged\n')
        (self.workspace / 'kept.txt').write_text('staged edit\n')
        self.git('add', 'kept.txt')
        self.git('mv', 'moved.txt', 'renamed.txt')
        (self.workspace / 'untracked.txt').write_text('new\n')
        (self.workspace / 'tool.sh').unlink()

        def reading_every_file():
            with patch.object(effort, '_clean_blobs', lambda root, status: {}):
                return effort._fingerprint(str(self.workspace))
        expected = reading_every_file()
        self.assertNotIn('error', expected)
        clean = effort._clean_blobs(self.workspace, self.git(*effort.STRICT_STATUS, 'status', '--porcelain=v1', '-z', '--untracked-files=all'))
        self.assertEqual(set(clean), {b'.gitignore', b'.gitattributes'})  # Changed, renamed, deleted and converted files are read.
        self.assertEqual(effort._fingerprint(str(self.workspace))['fingerprint'], expected['fingerprint'])

        real_popen = effort.subprocess.Popen

        def no_object_reads(command, *args, **kwargs):
            self.assertNotIn('cat-file', command, 'a cached digest was read from Git again')
            return real_popen(command, *args, **kwargs)
        with patch.object(effort.subprocess, 'Popen', no_object_reads):
            self.assertEqual(effort._fingerprint(str(self.workspace))['fingerprint'], expected['fingerprint'])

        (self.workspace / '.gitignore').write_text('ignored\nchanged\n')
        self.assertNotEqual(effort._fingerprint(str(self.workspace))['fingerprint'], expected['fingerprint'])
        self.assertEqual(effort._fingerprint(str(self.workspace))['fingerprint'], reading_every_file()['fingerprint'])

    def test_fingerprint_matches_reading_every_file_when_git_status_cannot_see_the_bytes(self):
        """Each case leaves plain `git status` clean while the working bytes differ from the blob."""
        def run(repo, *args):
            subprocess.run(['git', '-C', str(repo), *args], check=True, capture_output=True)

        def assume_unchanged(repo):
            run(repo, 'update-index', '--assume-unchanged', 'f.txt')
            (repo / 'f.txt').write_text('hidden edit\n')

        def skip_worktree(repo):
            run(repo, 'update-index', '--skip-worktree', 'f.txt')
            (repo / 'f.txt').write_text('hidden edit\n')

        def text_attribute(repo):
            (repo / '.gitattributes').write_text('*.txt text\n')
            (repo / 'f.txt').write_bytes(b'one\r\ntwo\r\n')
            run(repo, 'add', '.')
            run(repo, 'commit', '-qm', 'normalized')

        def autocrlf_yes(repo):
            run(repo, 'config', 'core.autocrlf', 'yes')
            (repo / 'f.txt').write_bytes(b'one\r\ntwo\r\n')
            run(repo, 'add', '.')
            run(repo, 'commit', '-qm', 'normalized')

        def same_size_edit_with_restored_mtime(repo):
            # Like cp -p or rsync -t: same size, old mtime; only ctime shows the edit.
            run(repo, 'config', 'core.trustctime', 'false')
            run(repo, 'config', 'core.checkStat', 'minimal')
            before = (repo / 'f.txt').stat()
            (repo / 'f.txt').write_text('ORIGINAL\n')  # Same length as 'original\n'.
            os.utime(repo / 'f.txt', ns=(before.st_atime_ns, before.st_mtime_ns))

        def missing_object(repo):
            blob = subprocess.run(['git', '-C', str(repo), 'rev-parse', ':f.txt'], check=True,
                                  capture_output=True, text=True).stdout.strip()
            (repo / '.git/objects' / blob[:2] / blob[2:]).unlink()
            effort.DIGEST_CACHE.unlink()  # Force a read from Git, which no longer has the blob.

        for case in (assume_unchanged, skip_worktree, text_attribute, autocrlf_yes,
                     same_size_edit_with_restored_mtime, missing_object):
            with self.subTest(case.__name__):
                repo = self.root / case.__name__
                repo.mkdir()
                run(repo, 'init', '-q')
                run(repo, 'config', 'user.email', 'test@example.invalid')
                run(repo, 'config', 'user.name', 'Registry Test')
                for name, text in (('f.txt', 'original\n'), ('g.txt', 'untouched\n')):
                    (repo / name).write_text(text)
                    past = time.time_ns() - 60 * 10**9  # Older than the index, so not racily clean.
                    os.utime(repo / name, ns=(past, past))
                run(repo, 'add', '.')
                run(repo, 'commit', '-qm', 'initial')
                effort._fingerprint(str(repo))  # Warm the cache with the committed blobs.
                case(repo)
                with patch.object(effort, '_clean_blobs', lambda root, status: {}):
                    expected = effort._fingerprint(str(repo))
                self.assertNotIn('error', expected)
                self.assertEqual(effort._fingerprint(str(repo)), expected)

    def test_fingerprint_without_digest_cache_still_matches(self):
        expected = effort._fingerprint(str(self.workspace))['fingerprint']
        with patch.object(effort, 'DIGEST_CACHE', self.root / 'missing-dir' / 'file' / 'x.sqlite3'):
            (self.root / 'missing-dir').write_text('a file blocks the cache directory')
            self.assertEqual(effort._fingerprint(str(self.workspace))['fingerprint'], expected)

    def test_registry_refuses_internal_storage(self):
        with self.assertRaisesRegex(effort.RegistryError, 'storage must be under'):
            effort.Registry('/tmp/forbidden-effort-registry')

    def test_failed_check_replay_preserves_failure_and_replayed_flag(self):
        command = [sys.executable, '-c', 'raise SystemExit(9)']
        self.check(command, expected=1)
        replay = self.cli('check', self.doc['id'], '--expect-revision', '1', '--op-id', 'check',
                          '--agent', 'codex', '--session', 'session-a', '--criteria', 'AC-1', '--json', '--',
                          *command, expected=1)
        receipt = json.loads(replay.stdout)
        self.assertTrue(receipt['replayed'])
        self.assertEqual(receipt['effort']['evidence'][-1]['status'], 'failed')
        self.cli('check', self.doc['id'], '--expect-revision', '1', '--op-id', 'check',
                 '--agent', 'codex', '--session', 'session-a', '--timeout', '2', '--criteria', 'AC-1', '--',
                 *command, expected=2)

    def test_final_checkpoint_cannot_use_different_clone_source(self):
        self.check()
        doc = self.registry.get(self.doc['id'])
        ref = doc['evidence'][0]['id']
        self.change({'summary': 'Verified', 'next': 'Finish', 'work': [],
                     'assessments': [{'id': 'AC-1', 'status': 'met', 'evidence': [ref], 'reason': 'Tested'}]})
        clone = self.root / 'other'
        subprocess.run(['git', 'clone', '-q', str(self.workspace), str(clone)], check=True)
        (clone / 'source.txt').write_text('untested source')
        doc = self.registry.get(self.doc['id'])
        self.registry.mutate(doc['id'], 'bind', {}, doc['revision'], 'bind-other', 'claude', 'other',
                             lambda d: {**d, 'workspaces': d['workspaces'] + [str(clone)]})
        doc = self.registry.get(self.doc['id'])
        result, _ = self.registry.mutate(doc['id'], 'checkpoint', {}, doc['revision'], 'cp-other', 'claude', 'other',
                                         lambda d: effort.update_checkpoint(d, {'summary': 'Delivery', 'next': 'Finish'}, str(clone), 'checkpoint'))
        errors = effort.completion_errors(result['effort'], effort.resume_view(result['effort']))
        self.assertIn('lacks current passing evidence', ' '.join(errors))

    def test_running_check_blocks_finish_and_requires_explicit_recovery(self):
        self.check()
        doc = self.registry.get(self.doc['id'])
        self.change({'summary': 'Verified', 'next': 'Finish', 'work': [],
                     'assessments': [{'id': 'AC-1', 'status': 'met', 'evidence': [doc['evidence'][0]['id']], 'reason': 'Tested'}]})
        doc = self.registry.get(self.doc['id'])
        unfinished = dict(doc['evidence'][0], id='EV-orphan', status='running')
        doc['evidence'].append(unfinished)
        self.assertIn('still running', ' '.join(effort.completion_errors(doc, effort.resume_view(doc))))
        resolved = effort.resolve_check(doc, {'id': 'EV-orphan', 'reason': 'Harness was killed',
                                              'process_review': 'Checked process group; no surviving children'})
        self.assertEqual(resolved['evidence'][-1]['status'], 'interrupted')
        resolved['evidence'][-1].update(status='running', runner_pid=os.getpid(),
                                        runner_identity=effort.process_identity(os.getpid()))
        with self.assertRaisesRegex(effort.RegistryError, 'still alive'):
            effort.resolve_check(resolved, {'id': 'EV-orphan', 'reason': 'test', 'process_review': 'test'})

    def test_uninitialized_submodule_reports_error_without_recursing(self):
        head = self.git('rev-parse', 'HEAD').decode().strip()
        self.git('update-index', '--add', '--cacheinfo', f'160000,{head},submodule')
        (self.workspace / 'submodule').mkdir()
        self.assertIn('Uninitialized submodule', effort.snapshot(str(self.workspace))['error'])

    def test_crash_during_transaction_leaves_previous_state(self):
        self.change({'summary': 'Durable checkpoint', 'next': 'Continue'})
        code = '''import os, sqlite3, sys
c = sqlite3.connect(sys.argv[1])
c.execute('BEGIN IMMEDIATE')
c.execute("UPDATE efforts SET revision=999")
os._exit(9)
'''
        proc = subprocess.run([sys.executable, '-c', code, str(self.store / 'registry.sqlite3')])
        self.assertEqual(proc.returncode, 9)
        self.assertEqual(self.registry.get(self.doc['id'])['revision'], 2)
        self.assertEqual(self.registry.db.execute('SELECT revision FROM efforts').fetchone()[0], 2)

    def test_assessment_rejects_evidence_for_other_criterion(self):
        self.change({'reason': 'Extend', 'authorization': 'User asked', 'add': ['Another outcome']}, 'scope')
        self.change({'criteria': ['AC-2'], 'summary': 'Observed', 'reference': 'recording'}, 'evidence')
        doc = self.registry.get(self.doc['id'])
        with self.assertRaisesRegex(effort.RegistryError, 'same criterion'):
            self.change({'summary': 'Attempt', 'next': 'Continue', 'assessments': [
                {'id': 'AC-1', 'status': 'met', 'evidence': [doc['evidence'][0]['id']], 'reason': 'Wrong link'}]})

    def test_installer_preserves_global_instructions_and_is_repeatable(self):
        home = self.root / 'home'
        (home / '.codex').mkdir(parents=True)
        (home / '.claude').mkdir()
        codex = home / '.codex/AGENTS.md'
        claude = home / '.claude/CLAUDE.md'
        codex.write_text('Existing Codex instructions.\n')
        claude.write_text('Existing Claude instructions.\n')
        link = self.root / 'effort'
        launcher = self.root / 'bin/effort'
        command = [sys.executable, str(SOURCE / 'install.py'), '--global-instructions',
                   '--home', str(home), '--path-link', str(link), '--backup-root', str(self.root / 'setup-backups'),
                   '--launcher', str(launcher)]
        proc = subprocess.run(command, capture_output=True, text=True)
        self.assertEqual(proc.returncode, 0, proc.stderr)
        receipt = json.loads(proc.stdout)
        self.assertTrue(codex.read_text().startswith('Existing Codex instructions.'))
        self.assertTrue(claude.read_text().startswith('Existing Claude instructions.'))
        before = codex.read_text()
        subprocess.run(command, check=True, capture_output=True)
        self.assertEqual(codex.read_text(), before)
        backup = Path(receipt['setup_backup'])
        self.assertEqual((backup / '0-AGENTS.md').read_text(), 'Existing Codex instructions.\n')
        self.assertEqual(link.resolve(), launcher)

    def test_newer_schema_is_rejected(self):
        self.registry.db.execute('PRAGMA user_version=999')
        with self.assertRaisesRegex(effort.RegistryError, 'Unsupported registry schema'):
            effort.Registry(self.store)

    def test_timeout_kills_descendant_even_if_leader_exits_on_term(self):
        child_code = 'import signal,time; from pathlib import Path; signal.signal(signal.SIGTERM,signal.SIG_IGN); time.sleep(1.5); Path("ignored").write_text("survived")'
        parent_code = 'import subprocess,sys,time; subprocess.Popen([sys.executable,"-c",' + repr(child_code) + ']); time.sleep(60)'
        self.cli('check', self.doc['id'], '--expect-revision', '1', '--op-id', 'timeout',
                 '--agent', 'codex', '--session', 'session-a', '--criteria', 'AC-1', '--timeout', '0.5',
                 '--json', '--', sys.executable, '-c', parent_code, expected=1)
        time.sleep(1.6)
        self.assertFalse((self.workspace / 'ignored').exists(), 'Descendant survived process-group cleanup')
        self.assertEqual(self.registry.get(self.doc['id'])['evidence'][-1]['status'], 'interrupted')

    def test_runtime_write_failure_cleans_up_started_process(self):
        args = argparse.Namespace(id=self.doc['id'], workspace=str(self.workspace), criteria=['AC-1'],
                                  command=[sys.executable, '-c', 'import time; from pathlib import Path; time.sleep(1); Path("ignored").write_text("survived")'],
                                  timeout=5, expect_revision=1, op_id='runtime-write-failure', agent='codex', session='session-a')
        original = Path.write_text
        def write(path, *values, **kwargs):
            if str(path).endswith('.runtime.json'):
                raise OSError('simulated disk error')
            return original(path, *values, **kwargs)
        with patch.object(Path, 'write_text', write):
            result, code = effort.run_check(self.registry, args, {})
        self.assertEqual(code, 1)
        self.assertEqual(result['effort']['evidence'][-1]['status'], 'failed')
        time.sleep(1.1)
        self.assertFalse((self.workspace / 'ignored').exists())


def effort_ui_slim(doc):
    sys.path.insert(0, str(SOURCE))
    import ui_server
    return ui_server.slim(doc)


OWNER = {'CODEX_THREAD_ID': 'codex-thread-owner01', 'CLAUDE_CODE_SESSION_ID': '', 'CLAUDE_SESSION_ID': '',
         'CLAUDE_CODE_ACCOUNT_UUID': ''}
RESCUER = {'CODEX_THREAD_ID': '', 'CLAUDE_SESSION_ID': '', 'CLAUDE_CODE_SESSION_ID': 'claude-session-rescue1',
           'CLAUDE_CODE_ACCOUNT_UUID': 'bbbbbbbb-0000-4000-8000-000000000002'}


class HandoffReadiness(RegistryTest):
    """A session out of quota cannot write its handoff; another session or the user writes it from the record."""

    def setUp(self):
        with patch.dict(os.environ, OWNER):
            super().setUp()

    def synthesize(self, data, env=RESCUER, agent='claude'):
        current = self.registry.get(self.doc['id'])
        with patch.dict(os.environ, env):
            result, _ = self.registry.mutate(self.doc['id'], 'handoff', data, current['revision'], self.op(),
                                             agent, 'rescuer', lambda d: effort.synthesize_handoff(d, data),
                                             prefetch=current['workspaces'])
        return result['effort']

    def checkpoint(self, data):
        with patch.dict(os.environ, OWNER):
            return self.change(data)[0]['effort']

    def test_checkpoints_record_process_confirmation_and_resume_shows_readiness(self):
        doc = self.checkpoint({'summary': 'Parser done', 'next': 'Build recovery'})
        self.assertFalse(doc['checkpoint']['processes_confirmed'])
        readiness = effort.resume_view(doc)['readiness']
        self.assertFalse(readiness['ready'])
        self.assertIn('did not confirm running processes', readiness['gaps'][0])
        doc = self.checkpoint({'summary': 'Parser done', 'next': 'Build recovery', 'processes': []})
        readiness = effort.resume_view(doc)['readiness']
        self.assertEqual((readiness['ready'], readiness['gaps']), (True, []))
        (self.workspace / 'more.txt').write_text('x\n')
        self.git('add', '.')
        self.git('commit', '-qm', 'Add recovery fixture')
        readiness = effort.resume_view(self.registry.get(self.doc['id']))['readiness']
        self.assertIn('1 commit(s) since the last checkpoint', readiness['gaps'])
        self.assertEqual(readiness['since']['commits'][0].split(' ', 1)[1], 'Add recovery fixture')
        self.assertIn('Handoff readiness: gaps', effort.render(effort.resume_view(self.registry.get(self.doc['id']))))

    def test_legacy_checkpoints_read_as_confirmed_only_for_handoffs(self):
        self.assertTrue(effort.processes_confirmed({'kind': 'handoff'}))
        self.assertFalse(effort.processes_confirmed({'kind': 'checkpoint'}))

    def test_another_session_synthesizes_a_handoff_without_taking_over(self):
        self.checkpoint({'summary': 'Parser done', 'next': 'Build recovery', 'processes': ['pid 42: fixture server']})
        (self.workspace / 'recovery.txt').write_text('wip\n')
        self.git('add', '.')
        self.git('commit', '-qm', 'Start recovery')
        (self.workspace / 'source.txt').write_text('uncommitted\n')
        doc = self.synthesize({'reason': 'Codex ran out of quota mid-task', 'to': 'Claude'})
        cp = doc['checkpoint']
        self.assertEqual(doc['status'], 'handoff')
        self.assertEqual(doc['next'], 'Build recovery')
        self.assertEqual(doc['processes'], ['pid 42: fixture server'])
        self.assertTrue(cp['processes_confirmed'])
        self.assertEqual((cp['from']['provider'], cp['from']['session']), ('codex', 'codex-thread-owner01'))
        self.assertEqual(cp['by']['account'], 'claude:' + RESCUER['CLAUDE_CODE_ACCOUNT_UUID'])
        since = cp['synthesized']['since'][0]
        self.assertEqual([c.split(' ', 1)[1] for c in since['commits']], ['Start recovery'])
        self.assertTrue(since['dirty'])
        self.assertIn('Parser done', cp['summary'])
        self.assertEqual(effort.reviews.effort_owner(doc), 'codex:codex-thread-owner01')
        self.assertNotIn('handoff_accepted', doc)
        text = effort.render(effort.resume_view(doc), handoff=True)
        for phrase in ['Synthesized by claude rescuer', 'Codex ran out of quota', 'Start recovery',
                       'Handed off from: codex session-a', '1 commit(s) since the checkpoint; uncommitted changes']:
            self.assertIn(phrase, text)
        # The next Claude session accepts it with its first write.
        other = {**RESCUER, 'CLAUDE_CODE_SESSION_ID': 'claude-session-next01'}
        with patch.dict(os.environ, other):
            doc = self.change({'summary': 'Picked up', 'next': 'Finish recovery', 'processes': []}, agent='claude')[0]['effort']
        self.assertEqual(doc['status'], 'active')
        self.assertEqual(effort.reviews.effort_owner(doc), 'claude:claude-session-next01')

    def test_synthesizing_without_a_checkpoint_or_after_a_rebase_reports_unknowns(self):
        doc = self.synthesize({'reason': 'Owner crashed before checkpointing'}, agent='human', env={**RESCUER, 'CLAUDE_CODE_SESSION_ID': ''})
        cp = doc['checkpoint']
        self.assertFalse(cp['processes_confirmed'])
        self.assertIn('No checkpoint was recorded', cp['summary'])
        self.assertIsNone(cp['synthesized']['since'][0]['commits'])
        self.assertEqual(cp['by']['provider'], 'human')
        self.checkpoint({'summary': 'Resumed', 'next': 'Continue', 'processes': []})
        (self.workspace / 'source.txt').write_text('amended\n')
        self.git('commit', '-qam', 'amend', '--amend')
        self.git('reflog', 'expire', '--expire=now', '--all')
        self.git('gc', '-q', '--prune=now')
        readiness = effort.resume_view(self.registry.get(self.doc['id']))['readiness']
        self.assertTrue(any('not in the current history' in g for g in readiness['gaps']), readiness['gaps'])

    def test_a_rescuer_never_takes_over_whatever_the_target_names(self):
        self.checkpoint({'summary': 'Parser done', 'next': 'Build recovery', 'processes': []})
        codex = {**OWNER, 'CODEX_THREAD_ID': 'codex-rescuer-0001'}
        doc = self.synthesize({'reason': 'Owner out of quota', 'to': 'Codex'}, env=codex, agent='codex')
        self.assertEqual(doc['status'], 'handoff')
        self.assertEqual(effort.reviews.effort_owner(doc), 'codex:codex-thread-owner01')
        effort.save_config(self.store, account_labels={'claude:' + RESCUER['CLAUDE_CODE_ACCOUNT_UUID']: 'work'})
        doc = self.synthesize({'reason': 'Owner out of quota', 'to': 'Claude (work)'})
        self.assertEqual((doc['status'], doc['checkpoint']['to_account_name']), ('handoff', 'claude (work)'))
        self.assertNotIn('handoff_accepted', doc)
        self.assertEqual(effort.reviews.effort_owner(doc), 'codex:codex-thread-owner01')

    def test_resynthesizing_describes_the_real_checkpoint_and_a_genuine_handoff_is_not_replaced(self):
        self.checkpoint({'summary': 'Parser done', 'next': 'Build recovery', 'processes': []})
        (self.workspace / 'a.txt').write_text('a\n')
        self.git('add', '.')
        self.git('commit', '-qm', 'First')
        self.synthesize({'reason': 'Out of quota', 'to': 'Claude'})
        (self.workspace / 'b.txt').write_text('b\n')
        self.git('add', '.')
        self.git('commit', '-qm', 'Second')
        doc = self.synthesize({'reason': 'Out of quota, corrected target', 'to': 'Codex'})
        cp = doc['checkpoint']
        self.assertEqual(cp['summary'].count('Synthesized handoff'), 1)
        self.assertIn('Parser done', cp['summary'])
        self.assertEqual([c.split(' ', 1)[1] for c in cp['synthesized']['since'][0]['commits']], ['Second', 'First'])
        slim = effort_ui_slim(doc)
        self.assertNotIn('since', slim['checkpoint']['synthesized'])
        with patch.dict(os.environ, OWNER):
            self.change({'summary': 'Handing off', 'next': 'Continue', 'processes': [], 'to': 'Claude'}, 'handoff')
        with self.assertRaisesRegex(effort.RegistryError, 'already recorded a handoff'):
            self.synthesize({'reason': 'r'})

    def test_switching_branch_reports_commits_as_unknown(self):
        self.checkpoint({'summary': 'On main', 'next': 'Continue', 'processes': []})
        self.git('checkout', '-q', '-b', 'side', 'HEAD')
        (self.workspace / 'c.txt').write_text('c\n')
        self.git('add', '.')
        self.git('commit', '-qm', 'Side work')
        self.git('checkout', '-q', '--orphan', 'other')
        self.git('commit', '-qm', 'Unrelated root')
        readiness = effort.resume_view(self.registry.get(self.doc['id']))['readiness']
        self.assertIsNone(readiness['since']['commits'])
        self.assertTrue(any('not in the current history' in g for g in readiness['gaps']), readiness['gaps'])

    def test_an_accepted_handoff_can_be_followed_by_a_synthesized_one(self):
        with patch.dict(os.environ, OWNER):
            self.change({'summary': 'Handing off', 'next': 'Continue', 'processes': [], 'to': 'Claude'}, 'handoff')
        current = self.registry.get(self.doc['id'])
        taker = {**RESCUER, 'CLAUDE_CODE_SESSION_ID': 'claude-session-taker1'}
        with patch.dict(os.environ, taker):
            self.registry.mutate(self.doc['id'], 'bind', {}, current['revision'], self.op(), 'claude', 'taker', lambda d: d)
        self.assertEqual(self.registry.get(self.doc['id'])['status'], 'active')
        doc = self.synthesize({'reason': 'Taker out of quota', 'to': 'Codex'}, env={**OWNER, 'CODEX_THREAD_ID': 'codex-rescue-02'}, agent='codex')
        self.assertEqual(doc['checkpoint']['from']['session'], 'claude-session-taker1')
        self.assertEqual(doc['status'], 'handoff')

    def test_resynthesis_without_any_checkpoint_measures_from_nothing(self):
        self.synthesize({'reason': 'Crashed'}, agent='human', env={**RESCUER, 'CLAUDE_CODE_SESSION_ID': ''})
        doc = self.synthesize({'reason': 'Crashed, corrected'}, agent='human', env={**RESCUER, 'CLAUDE_CODE_SESSION_ID': ''})
        self.assertIsNone(doc['checkpoint']['synthesized']['since'][0]['commits'])
        self.assertIn('No checkpoint was recorded', doc['checkpoint']['summary'])

    def test_git_timeout_in_the_ancestor_check_reads_as_unknown(self):
        with patch.object(effort.subprocess, 'run', side_effect=effort.subprocess.TimeoutExpired('git', 30)):
            self.assertFalse(effort.is_ancestor(str(self.workspace), 'a', 'b'))

    def test_finish_view_skips_readiness(self):
        self.assertIsNone(effort.resume_view(self.registry.get(self.doc['id']), readiness=False)['readiness'])

    def test_synthesize_validates_input(self):
        with self.assertRaisesRegex(effort.RegistryError, 'reason'):
            self.synthesize({'to': 'Claude'})
        with self.assertRaisesRegex(effort.RegistryError, 'Unknown'):
            self.synthesize({'reason': 'r', 'summary': 'not allowed'})

    def test_cli_synthesize_and_checkpoint_process_warning(self):
        self.registry.db.close()
        base = [sys.executable, str(SOURCE / 'effort.py'), '--store', str(self.store)]
        env = {**os.environ, **OWNER}
        proc = subprocess.run(base + ['checkpoint', self.doc['id'], '--expect-revision', '1', '--op-id', 'c1',
                                      '--agent', 'codex', '--session', 'owner', '--data', '-'],
                              input=json.dumps({'summary': 'Parsed', 'next': 'Recover'}), capture_output=True,
                              text=True, cwd=self.workspace, env=env)
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertIn('processes not confirmed', proc.stderr)
        proc = subprocess.run(base + ['handoff', self.doc['id'], '--synthesize', '--expect-revision', '2',
                                      '--op-id', 's1', '--agent', 'claude', '--session', 'rescuer', '--data', '-'],
                              input=json.dumps({'reason': 'Quota exhausted', 'to': 'Claude'}), capture_output=True,
                              text=True, cwd=self.workspace, env={**os.environ, **RESCUER})
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertIn('Synthesized by claude rescuer', proc.stdout)
        self.assertIn('Paste into the receiving agent, a claude session:', proc.stdout)
        self.registry = effort.Registry(self.store)


if __name__ == '__main__':
    unittest.main()
