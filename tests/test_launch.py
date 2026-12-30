"""Starting sessions on a chosen account: destinations, the terminal script, config marks and the dashboard endpoint."""
import contextlib
import http.client
import io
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
import launch
import ui_server

SCRATCH = effort.ROOT / 'claude/effort-registry-launch-tests'
WORK = 'claude:aaaaaaaa-1111-2222-3333-444444444444'
HOME = 'claude:bbbbbbbb-1111-2222-3333-444444444444'
NO_HARNESS = {'CODEX_THREAD_ID': '', 'CLAUDE_SESSION_ID': '', 'CLAUDE_CODE_SESSION_ID': '',
              'CLAUDE_CODE_ACCOUNT_UUID': '', 'CLAUDE_CONFIG_DIR': ''}


class Base(unittest.TestCase):
    def setUp(self):
        SCRATCH.mkdir(parents=True, exist_ok=True)
        self.temp = tempfile.TemporaryDirectory(dir=SCRATCH)
        self.root = Path(self.temp.name)
        self.store = self.root / 'store'
        self.reg = effort.Registry(self.store)
        self.env = patch.dict(os.environ, NO_HARNESS, clear=False)
        self.env.start()
        usual = patch.object(launch, 'usual_codex_home', lambda: self.root / 'no-codex-home')  # Never the real one.
        usual.start()
        self.addCleanup(usual.stop)
        self.profiles = {}
        for name, account in (('work', WORK), ('home', HOME)):
            self.profiles[account] = str(self.profile(name, account))
        effort.save_config(self.store, account_labels={WORK: 'work', HOME: 'home'}, claude_profiles=list(self.profiles.values()))
        self.ids = [self.create(f'Effort {n}') for n in range(3)]

    def tearDown(self):
        self.env.stop()
        self.reg.db.close()
        self.temp.cleanup()

    def profile(self, name, account):
        path = self.root / 'profiles' / name
        path.mkdir(parents=True)
        (path / '.claude.json').write_text(json.dumps({'oauthAccount': {'accountUuid': account.split(':')[1]}}))
        return path

    def create(self, title):
        folder = self.root / title.replace(' ', '-')
        folder.mkdir()
        data = {'title': title, 'request': 'r', 'outcome': 'o', 'criteria': ['c'], 'next': 'n'}
        result, _ = self.reg.mutate(None, 'create', data, None, 'create-' + title, 'claude', 's',
                                    lambda _: effort.create_document(data, folder))
        return result['effort']['id']

    def config(self):
        return effort.load_config(self.store)

    def cli(self, *argv):
        out, err = io.StringIO(), io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            code = effort.main(['--store', str(self.store), *argv])
        return code, out.getvalue(), err.getvalue()


class Destinations(Base):
    def test_marks_decide_which_account_each_place_uses(self):
        effort.save_config(self.store, desktop_account=HOME, cli_account=WORK)
        places = launch.destinations(self.config())
        self.assertEqual([d['id'] for d in places],
                         [f'{HOME}@desktop', f'{WORK}@cli', f'{HOME}@cli', 'codex@desktop', 'codex@cli'])
        self.assertEqual([d['name'] for d in places[:3]], ['Claude home', 'Claude work', 'Claude home'])
        self.assertEqual(places[1]['profile'], self.profiles[WORK])
        self.assertEqual(self.config()['claude_cli_account'], WORK)
        # One effort on the desktop's account opens the app; the terminal's marked account opens a terminal.
        self.assertEqual(launch.choose(self.config(), HOME, 'claude')['place'], 'desktop')
        self.assertEqual(launch.choose(self.config(), WORK, 'claude')['place'], 'cli')
        # Several efforts need a terminal, on the account that was asked for.
        self.assertEqual(launch.choose(self.config(), HOME, 'claude', several=True)['id'], f'{HOME}@cli')
        self.assertEqual(launch.choose(self.config(), None, 'claude', several=True)['id'], f'{WORK}@cli')
        self.assertEqual(launch.choose(self.config(), None, 'codex', several=True)['id'], 'codex@cli')

    def test_an_unmarked_desktop_app_has_no_account_and_an_unmarked_terminal_is_not_guessed(self):
        places = launch.destinations(self.config())
        self.assertIsNone(places[0]['account'])
        self.assertEqual(places[0]['id'], 'claude@desktop')
        with self.assertRaisesRegex(launch.LaunchError, 'none is marked for the terminal'):
            launch.choose(self.config(), None, 'claude', several=True)
        with self.assertRaisesRegex(launch.LaunchError, 'none is marked for the terminal'):
            launch.choose(self.config(), None, 'claude', 'cli')
        self.assertEqual(launch.choose(self.config(), WORK, 'claude', 'cli')['profile'], self.profiles[WORK])

    def test_an_account_without_a_profile_cannot_run_in_a_terminal(self):
        other = 'claude:cccccccc-1111-2222-3333-444444444444'
        with self.assertRaisesRegex(effort.RegistryError, 'No configured Claude profile'):
            effort.save_config(self.store, cli_account=other)
        effort.save_config(self.store, desktop_account=other)
        self.assertEqual(launch.choose(self.config(), other, 'claude')['place'], 'desktop')
        with self.assertRaisesRegex(launch.LaunchError, 'cannot run in a terminal'):
            launch.choose(self.config(), other, 'claude', 'cli')
        with self.assertRaisesRegex(launch.LaunchError, 'one draft at a time'):
            launch.choose(self.config(), other, 'claude', several=True)
        effort.save_config(self.store, desktop_account='')
        self.assertIsNone(self.config()['claude_desktop_account'])

    def test_a_profile_that_signs_in_to_another_account_is_seen_without_a_restart(self):
        effort.save_config(self.store, cli_account=WORK)
        path = Path(self.profiles[WORK]) / '.claude.json'
        launch.destinations(self.config())  # Read once, so the next read has a remembered answer to replace.
        path.write_text(json.dumps({'oauthAccount': {'accountUuid': 'dddddddd-1111-2222-3333-444444444444'}}))  # Same size.
        self.assertNotIn(f'{WORK}@cli', [d['id'] for d in launch.destinations(self.config())])


class Codex(Base):
    FIRST, SECOND = 'codex:11111111-aaaa-bbbb-cccc-000000000001', 'codex:22222222-aaaa-bbbb-cccc-000000000002'

    def home(self, name, account):
        path = self.root / 'codex' / name
        day = path / 'sessions' / '2026' / '12' / '21'
        day.mkdir(parents=True)
        (day / 'rollout-2026-12-21T00-00-00-x.jsonl').write_text(json.dumps(
            {'type': 'session_meta', 'payload': {'creator_account_id': account.split(':')[1]}}) + '\n')
        return str(path)

    def setUp(self):
        super().setUp()
        import quota
        quota.CODEX_HOME_ACCOUNTS.clear()
        self.usual = self.home('usual', self.FIRST)
        self.other = self.home('other', self.SECOND)
        # The usual home is the user's own, whatever CODEX_HOME this process inherited (here: the second account's).
        self.env2 = patch.dict(os.environ, {'CODEX_HOME': self.other})
        self.env2.start()
        self.addCleanup(self.env2.stop)
        self.home_patch = patch.object(launch, 'usual_codex_home', lambda: Path(self.usual))
        self.home_patch.start()
        self.addCleanup(self.home_patch.stop)
        self.addCleanup(quota.CODEX_HOME_ACCOUNTS.clear)

    def test_the_usual_codex_home_names_the_app_and_a_second_home_adds_a_terminal_account(self):
        codex = lambda: [(d['id'], d['name'], d['profile']) for d in launch.destinations(self.config()) if d['provider'] == 'codex']
        self.assertEqual(codex(), [(f'{self.FIRST}@desktop', 'Codex', None), (f'{self.FIRST}@cli', 'Codex', None)])
        code, out, _ = self.cli('config', '--codex-profile', self.other, '--account-label', f'{self.SECOND}=spare')
        self.assertEqual(code, 0)
        self.assertIn(f'codex_profiles: {self.other}', out)
        self.assertEqual(codex()[2], (f'{self.SECOND}@cli', 'Codex spare', self.other))
        # Several efforts with no account named go to the usual sign-in, never to the spare one.
        self.assertEqual(launch.choose(self.config(), None, 'codex', several=True)['id'], f'{self.FIRST}@cli')
        self.assertEqual(launch.choose(self.config(), self.SECOND, 'codex')['profile'], self.other)
        # One effort with no place named still opens a desktop draft, as before.
        self.assertEqual(launch.choose(self.config(), None, 'codex')['id'], f'{self.FIRST}@desktop')
        self.assertEqual(launch.choose(self.config(), self.FIRST, 'codex')['place'], 'desktop')
        self.assertEqual(launch.choose(self.config(), None, 'codex', 'cli')['profile'], None)
        with self.assertRaisesRegex(launch.LaunchError, 'not the one the Codex app uses'):
            launch.choose(self.config(), self.SECOND, 'codex', 'desktop')
        with self.assertRaisesRegex(launch.LaunchError, 'effort config --codex-profile'):
            launch.choose(self.config(), 'codex:33333333-aaaa-bbbb-cccc-000000000003', 'codex')

    def test_continue_starts_codex_on_the_named_account_with_its_home(self):
        self.cli('config', '--codex-profile', self.other, '--account-label', f'{self.SECOND}=spare')
        opened = []
        with patch.object(launch, 'open_url', lambda path: opened.append(Path(path).read_text())):
            code, out, _ = self.cli('continue', *self.ids[:2], '--account', 'spare')
            self.assertEqual(code, 0)
            code, out, _ = self.cli('continue', self.ids[2], '--provider', 'codex', '--in', 'cli')
        self.assertEqual(len(opened), 3)
        import shlex
        self.assertEqual(shlex.split(opened[0].splitlines()[-1])[:2], [f'CODEX_HOME={self.other}', 'codex'])
        self.assertEqual(shlex.split(opened[2].splitlines()[-1])[0], 'codex')
        self.assertNotIn('unset', opened[0])
        hint = effort.continue_hint(self.reg.get(self.ids[0]), self.SECOND, self.config()['account_labels'], None,
                                    self.config()['claude_profiles'] + self.config()['codex_profiles'])
        self.assertEqual(len(hint), 2)
        self.assertIn(f'CODEX_HOME={self.other} codex', hint[1])
        self.cli('config', '--clear-codex-profile', self.other)
        self.assertEqual(self.config()['codex_profiles'], [])

    def test_the_account_is_the_one_that_started_the_latest_session_not_the_file_written_last(self):
        import quota
        old = Path(self.usual) / 'sessions' / '2026' / '11' / '01'
        old.mkdir(parents=True)
        log = old / 'rollout-2026-11-01T00-00-00-y.jsonl'
        log.write_text(json.dumps({'type': 'session_meta', 'payload': {'creator_account_id': self.SECOND.split(':')[1]}}) + '\n')
        future = __import__('time').time() + 60
        os.utime(log, (future, future))  # An old session on another account was appended to just now.
        quota.CODEX_HOME_ACCOUNTS.clear()
        self.assertEqual(quota.codex_home_account(self.usual), self.FIRST)

    def test_an_extra_home_on_the_usual_account_does_not_replace_the_app_link(self):
        twin = self.home('twin', self.FIRST)
        self.cli('config', '--codex-profile', twin)
        hint = effort.continue_hint(self.reg.get(self.ids[0]), self.FIRST, {}, None, self.config()['codex_profiles'])
        self.assertTrue(hint[1].strip().startswith('codex://new?'))
        self.assertNotIn('CODEX_HOME', '\n'.join(hint))

    def test_a_codex_home_that_never_ran_a_session_is_not_offered(self):
        empty = self.root / 'codex' / 'empty'
        empty.mkdir()
        self.cli('config', '--codex-profile', str(empty))
        self.assertEqual(len([d for d in launch.destinations(self.config()) if d['provider'] == 'codex']), 2)


class Script(Base):
    def test_the_terminal_script_carries_the_profile_and_prompt_as_data(self):
        effort.save_config(self.store, cli_account=WORK)
        place = launch.choose(self.config(), WORK, 'claude')
        folder, prompt = str(self.root / "it's here"), "Continue 'this'; $(touch nope) `nope`"
        text = launch.script(place, prompt, folder)
        lines = text.splitlines()
        self.assertEqual(lines[:2], ['#!/bin/zsh -il', 'rm -f -- "$0"'])
        self.assertIn('cd -- \'' + folder.replace("'", "'\"'\"'") + "' || exit 1", lines)
        self.assertIn('unset ANTHROPIC_API_KEY', text)
        import shlex
        self.assertEqual(shlex.split(lines[-1]), [f'CLAUDE_CONFIG_DIR={self.profiles[WORK]}', 'claude', prompt])
        codex = launch.script({'provider': 'codex', 'profile': None}, prompt, None)
        self.assertEqual(shlex.split(codex.splitlines()[-1]), ['codex', prompt])
        self.assertNotIn('unset', codex)

    def test_each_effort_gets_its_own_script_and_a_failed_open_leaves_none_behind(self):
        effort.save_config(self.store, cli_account=WORK)
        place = launch.choose(self.config(), WORK, 'claude')
        docs = [(self.reg.get(i), effort.launch_folder(self.reg.get(i))) for i in self.ids]
        opened = []
        def fake(path):
            opened.append((path, Path(path).read_text()))
            if len(opened) == 2:
                raise launch.LaunchError('macOS could not open the session: no terminal')
        stale = self.store / 'launch' / 'old.command'
        stale.parent.mkdir()
        stale.write_text('x')
        os.utime(stale, (1, 1))
        with patch.object(launch, 'open_url', fake):
            results = effort.start_sessions(self.store, place, docs)
        self.assertEqual([r['started'] for r in results], [True, False, True])
        self.assertIn('no terminal', results[1]['error'])
        self.assertEqual(len({p for p, _ in opened}), 3)
        for (path, text), effort_id in zip(opened, self.ids):
            self.assertIn(f'resume {effort_id} --json', text)
            self.assertEqual(Path(path).stat().st_mode & 0o777 if Path(path).exists() else 0o700, 0o700)
        self.assertFalse(Path(opened[1][0]).exists())
        self.assertFalse(stale.exists())

    def test_a_missing_folder_is_reported_instead_of_starting_somewhere_else(self):
        place = launch.choose(self.config(), WORK, 'claude', 'cli')
        with patch.object(launch, 'open_url') as opener:
            results = effort.start_sessions(self.store, place, [(self.reg.get(self.ids[0]), str(self.root / 'gone'))])
        self.assertFalse(results[0]['started'])
        self.assertIn('no longer exists', results[0]['error'])
        opener.assert_not_called()

    def test_the_script_runs_under_zsh_with_the_prompt_and_profile_intact(self):
        import subprocess
        bin_dir = self.root / 'bin'
        bin_dir.mkdir()
        stub = bin_dir / 'claude'
        stub.write_text('#!/bin/sh\nprintf "%s|%s|%s|" "$CLAUDE_CONFIG_DIR" "${ANTHROPIC_API_KEY:-unset}" "$PWD"; printf "%s" "$1"\n')
        stub.chmod(0o700)
        prompt = "Continue 'x'; $(echo BAD) `echo BAD`\nline \"two\""
        folder = self.root / "it's here"
        folder.mkdir()
        text = launch.script({'provider': 'claude', 'profile': self.profiles[WORK]}, prompt, str(folder))
        path = self.root / 'run.zsh'
        path.write_text(text.replace('#!/bin/zsh -il', '#!/bin/zsh').replace('rm -f -- "$0"\n', ''))
        done = subprocess.run(['/bin/zsh', str(path)], env={'PATH': f'{bin_dir}:/usr/bin:/bin', 'ANTHROPIC_API_KEY': 'k'},
                              capture_output=True, text=True, timeout=20)
        self.assertEqual(done.stdout, f'{self.profiles[WORK]}|unset|{folder.resolve()}|{prompt}')


class Command(Base):
    def test_config_marks_accounts_by_label_and_clears_them(self):
        code, out, _ = self.cli('config', '--desktop-account', 'home', '--cli-account', 'Claude (work)')
        self.assertEqual(code, 0)
        self.assertIn('claude_desktop_account: claude (home)', out)
        self.assertIn('claude_cli_account: claude (work)', out)
        self.cli('config', '--cli-account', 'none')
        self.assertIsNone(self.config()['claude_cli_account'])
        self.assertEqual(self.config()['claude_desktop_account'], HOME)
        code, _, err = self.cli('config', '--desktop-account', 'nobody')
        self.assertNotEqual(code, 0)
        self.assertIn('No account is labelled nobody', err)

    def test_config_says_when_the_desktop_mark_disagrees_with_the_app_it_runs_in(self):
        with patch.dict(os.environ, {'CLAUDE_CODE_ACCOUNT_UUID': WORK.split(':')[1]}):
            _, _, err = self.cli('config')
            self.assertIn('no desktop account is marked', err)
            self.assertIn(f'--desktop-account {WORK}', err)
            _, _, err = self.cli('config', '--desktop-account', 'work')
            self.assertNotIn('note:', err)

    def test_continue_starts_one_terminal_session_per_effort_on_the_named_account(self):
        opened = []
        with patch.object(launch, 'open_url', lambda path: opened.append(Path(path).read_text())):
            code, out, _ = self.cli('continue', *self.ids, '--account', 'home')
        self.assertEqual(code, 0)
        self.assertEqual(len(opened), 3)
        for text, effort_id in zip(opened, self.ids):
            self.assertIn(f'CLAUDE_CONFIG_DIR={self.profiles[HOME]} claude', text)
            self.assertIn(effort_id, text)
        self.assertEqual(out.count('opened in Claude home (terminal)'), 3)

    def test_continue_accepts_another_spelling_of_a_recorded_folder(self):
        doc = self.reg.get(self.ids[0])
        alias = self.root / 'alias'
        alias.symlink_to(doc['workspaces'][0])
        self.assertEqual(effort.launch_folder(doc, str(alias)), doc['workspaces'][0])
        with self.assertRaisesRegex(effort.RegistryError, 'Not an available workspace'):
            effort.launch_folder(doc, '/usr/bin')

    def test_continue_prints_without_starting_and_uses_the_marks_by_default(self):
        self.cli('config', '--desktop-account', 'home', '--cli-account', 'work')
        with patch.object(launch, 'open_url') as opener:
            code, out, _ = self.cli('continue', self.ids[0], '--print')
            self.assertIn(f'CLAUDE_CONFIG_DIR={self.profiles[WORK]} claude', out)
            code, out, _ = self.cli('continue', self.ids[0], '--in', 'desktop', '--print')
            self.assertIn('Claude home (desktop app)', out)
            self.assertIn('claude://code/new?', out)
            code, out, _ = self.cli('continue', self.ids[0], '--provider', 'codex', '--in', 'cli', '--print', '--json')
            self.assertEqual(json.loads(out)['destination']['id'], 'codex@cli')
            code, _, err = self.cli('continue', *self.ids, '--in', 'desktop')
            self.assertNotEqual(code, 0)
            self.assertIn('one draft at a time', err)
        opener.assert_not_called()

    def test_a_handoff_hint_gives_only_the_terminal_command_when_the_app_is_on_another_account(self):
        doc = self.reg.get(self.ids[0])
        profiles = list(self.profiles.values())
        labels = self.config()['account_labels']
        lines = effort.continue_hint(doc, WORK, labels, None, profiles, HOME)
        self.assertEqual(len(lines), 2)
        self.assertIn('run in a terminal', lines[0])
        self.assertIn(f'CLAUDE_CONFIG_DIR={self.profiles[WORK]} claude', lines[1])
        same = effort.continue_hint(doc, HOME, labels, None, profiles, HOME)
        self.assertIn('in the Claude app: open', same[0])
        self.assertTrue(same[1].strip().startswith('claude://code/new?'))
        unmarked = effort.continue_hint(doc, WORK, labels, None, profiles)
        self.assertIn('make sure the Claude app is signed in to that account', unmarked[0])


class Endpoint(Base):
    def setUp(self):
        super().setUp()
        effort.save_config(self.store, desktop_account=HOME, cli_account=WORK)
        self.server = ui_server.Server(ui_server.Reader(self.store), 0)
        self.thread = threading.Thread(target=self.server.serve_forever, daemon=True)
        self.thread.start()

    def tearDown(self):
        self.server.shutdown()
        self.server.server_close()
        self.thread.join(timeout=2)
        super().tearDown()

    def request(self, path, body=None, headers=None):
        connection = http.client.HTTPConnection('127.0.0.1', self.server.server_port, timeout=5)
        try:
            sent = {'X-Effort-Request': '1', 'Content-Type': 'application/json', **(headers or {})} if body is not None else {}
            connection.request('POST' if body is not None else 'GET', path, body=json.dumps(body) if body is not None else None, headers=sent)
            response = connection.getresponse()
            return response.status, json.loads(response.read() or b'null')
        finally:
            connection.close()

    def test_the_dashboard_lists_destinations_without_profile_paths(self):
        status, data = self.request('/api/efforts')
        self.assertEqual(status, 200)
        self.assertEqual([d['id'] for d in data['destinations']][:2], [f'{HOME}@desktop', f'{WORK}@cli'])
        self.assertNotIn('profile', data['destinations'][1])
        self.assertNotIn(str(self.root / 'profiles'), json.dumps(data['destinations']))

    def test_launch_starts_each_effort_once_and_refuses_a_repeat(self):
        opened = []
        body = {'destination': f'{WORK}@cli', 'efforts': [{'id': i, 'folder': None} for i in self.ids]}
        with patch.object(launch, 'open_url', lambda path: opened.append(Path(path).read_text())):
            status, data = self.request('/api/launch', body)
            self.assertEqual(status, 200)
            self.assertEqual([r['started'] for r in data['results']], [True] * 3)
            self.assertEqual(len(opened), 3)
            status, data = self.request('/api/launch', body)
            self.assertEqual(status, 200)
            self.assertEqual([r['started'] for r in data['results']], [False] * 3)
            self.assertIn('Started a moment ago', data['results'][0]['error'])
            self.assertEqual(len(opened), 3)

    def test_one_bad_effort_does_not_stop_the_others(self):
        opened = []
        body = {'destination': f'{WORK}@cli', 'efforts': [
            {'id': 'E-0000000000', 'folder': None}, {'id': self.ids[0], 'folder': '/usr/bin'}, {'id': self.ids[1], 'folder': None}]}
        with patch.object(launch, 'open_url', lambda path: opened.append(Path(path).read_text())):
            status, data = self.request('/api/launch', body)
        self.assertEqual(status, 200)
        self.assertEqual([(r['id'], r['started']) for r in data['results']],
                         [('E-0000000000', False), (self.ids[0], False), (self.ids[1], True)])
        self.assertEqual(data['results'][0]['error'], 'Effort not found')
        self.assertIn('Not an available workspace', data['results'][1]['error'])
        self.assertEqual(len(opened), 1)

    def test_a_paired_device_cannot_start_sessions_or_mark_accounts(self):
        with patch.object(ui_server.Handler, 'principal', lambda handler: ('editor', {'id': 'd', 'name': 'phone'})):
            status, data = self.request('/api/launch', {'destination': f'{WORK}@cli', 'efforts': [{'id': self.ids[0], 'folder': None}]})
            self.assertEqual(status, 403)
            status, data = self.request('/api/config', {'claude_desktop_account': WORK})
            self.assertEqual(status, 403)
            status, data = self.request('/api/efforts')
            self.assertEqual({d['place'] for d in data['destinations']}, {'desktop'})
        self.assertEqual(self.config()['claude_desktop_account'], HOME)

    def test_a_failed_start_can_be_tried_again_at_once(self):
        body = {'destination': f'{WORK}@cli', 'efforts': [{'id': self.ids[0], 'folder': None}]}
        def fail(path):
            raise launch.LaunchError('macOS could not open the session: no terminal')
        with patch.object(launch, 'open_url', fail):
            status, data = self.request('/api/launch', body)
            self.assertEqual((status, data['results'][0]['started']), (200, False))
        with patch.object(launch, 'open_url', lambda path: None):
            status, data = self.request('/api/launch', body)
            self.assertEqual((status, data['results'][0]['started']), (200, True))

    def test_launch_takes_only_known_destinations_efforts_and_folders(self):
        with patch.object(launch, 'open_url') as opener:
            one = [{'id': self.ids[0], 'folder': None}]
            for body, expected in (
                    ({'destination': f'{HOME}@desktop', 'efforts': one}, 400),
                    ({'destination': 'claude:eeeeeeee-1111@cli', 'efforts': one}, 400),
                    ({'destination': f'{WORK}@cli', 'efforts': one + one}, 400),
                    ({'destination': f'{WORK}@cli', 'efforts': one, 'prompt': 'do something else'}, 400),
                    ({'destination': f'{WORK}@cli', 'efforts': []}, 400)):
                status, data = self.request('/api/launch', body)
                self.assertEqual(status, expected, (body, data))
            status, _ = self.request('/api/launch', {'destination': f'{WORK}@cli', 'efforts': one}, {'X-Effort-Request': '0'})
            self.assertEqual(status, 403)
        opener.assert_not_called()

    def test_settings_mark_the_accounts(self):
        status, data = self.request('/api/config', {'claude_desktop_account': WORK, 'claude_cli_account': ''})
        self.assertEqual(status, 200)
        self.assertEqual((data['claude_desktop_account'], data['claude_cli_account']), (WORK, None))
        status, data = self.request('/api/config', {'claude_cli_account': 'claude:cccccccc-1111-2222-3333-444444444444'})
        self.assertEqual(status, 400)


if __name__ == '__main__':
    unittest.main()
