"""Start agent sessions that continue efforts, on the account the user picked. Standard library only.

An account runs in one of two places. `desktop` is the provider's desktop app, which is signed in to one account and
has one draft composer: a deep link fills that composer and the next link replaces it, so only one effort can be
opened there at a time. `cli` is the CLI in a terminal window, where the profile (CLAUDE_CONFIG_DIR) decides the
account and every effort gets its own window and starts at once.
"""
import os
from pathlib import Path
import shlex
import subprocess
import time
import uuid

import auto_resume
import quota

MAX_LAUNCHES = 20
SCRIPT_LIFETIME = 3600  # A launch script removes itself when it runs; one that never ran is swept after this.
PLACES = {'desktop': 'desktop app', 'cli': 'terminal'}


class LaunchError(ValueError):
    pass


def usual_codex_home():
    """Where the Codex app and a plain `codex` in a new terminal keep their sign-in. Not this process's CODEX_HOME:
    a session started on a second account inherits that one, and a new terminal window does not."""
    return Path.home() / '.codex'


def profile_for(account, profiles):
    """The configured profile directory (Claude CLAUDE_CONFIG_DIR or Codex CODEX_HOME) that runs `account`, or None."""
    if not account or account == quota.codex_home_account(usual_codex_home()):
        return None  # The usual Codex home needs no CODEX_HOME, even when an extra home shares its account.
    read = quota.codex_home_account if account.startswith('codex:') else quota.profile_account
    return next((p for p in profiles if read(p) == account), None)


def destinations(config):
    """Every place a session can be started, the default one for each account first.

    The desktop entry has no account until the user marks one: which account the app is signed in to is theirs to say."""
    labels, desktop, cli = config['account_labels'], config['claude_desktop_account'], config['claude_cli_account']
    name = lambda account: labels.get(account) or account.split(':', 1)[1][:8]
    found = []
    for profile in config['claude_profiles']:
        account = quota.profile_account(profile)
        if account and not any(d['account'] == account for d in found):
            found.append({'provider': 'claude', 'place': 'cli', 'account': account, 'name': f'Claude {name(account)}',
                          'profile': profile, 'marked': account == cli})
    found.sort(key=lambda d: not d['marked'])
    found.insert(0, {'provider': 'claude', 'place': 'desktop', 'account': desktop, 'profile': None,
                     'name': f'Claude {name(desktop)}' if desktop else 'Claude', 'marked': bool(desktop)})
    if not any(d['place'] == 'cli' for d in found):
        # No profile configured: the CLI's own default sign-in, whose account is not known here.
        found.append({'provider': 'claude', 'place': 'cli', 'account': None, 'name': 'Claude', 'profile': None, 'marked': False})
    # Codex: its default home is what the desktop app and a plain `codex` both use; other homes run in a terminal.
    usual = quota.codex_home_account(usual_codex_home())
    title = lambda account: f'Codex {labels[account]}' if account in labels else 'Codex' if account == usual else f'Codex {name(account)}'
    found += [{'provider': 'codex', 'place': place, 'account': usual, 'name': title(usual), 'profile': None, 'marked': False}
              for place in ('desktop', 'cli')]
    for profile in config.get('codex_profiles', []):
        account = quota.codex_home_account(profile)
        if account and not any(d['account'] == account for d in found):
            found.append({'provider': 'codex', 'place': 'cli', 'account': account, 'name': title(account), 'profile': profile, 'marked': False})
    for d in found:
        d['id'] = f'{d["account"] or d["provider"]}@{d["place"]}'
    return found


def choose(config, account, provider, place=None, several=False):
    """The destination for `account` (None: any of `provider`). Without a place: where the account is marked,
    except that several efforts always go to the terminal, the only place that can hold them."""
    pool = [d for d in destinations(config) if d['provider'] == provider and (not account or d['account'] == account)]
    if account and not pool:
        raise LaunchError('No configured Codex home has run a session on that account. Run one with CODEX_HOME=<dir> codex, '
                          'then run effort config --codex-profile <dir>' if provider == 'codex' else
                          'That account is not marked as the desktop account and no configured Claude profile is signed in to it. '
                          'Sign in once with CLAUDE_CONFIG_DIR=<dir> claude, then run effort config --claude-profile <dir>')
    if place:
        pool = [d for d in pool if d['place'] == place]
        if not pool:
            raise LaunchError(f'That account is not the one {"the Codex app uses" if provider == "codex" else "marked for the desktop app"}'
                              if place == 'desktop' else
                              'No configured profile runs that account, so it cannot run in a terminal')
    elif several:
        pool = [d for d in pool if d['place'] == 'cli'] or pool
    accounts = {d['account'] for d in pool if d['place'] == 'cli'}
    # Codex has a usual sign-in, listed first, so it needs no mark.
    if provider == 'claude' and not account and (place == 'cli' or several) and len(accounts) > 1 and not pool[0]['marked']:
        # Several profiles and no mark: starting on whichever comes first would spend the wrong account's quota.
        raise LaunchError('Several Claude profiles are configured and none is marked for the terminal. Name one with '
                          '--account, or mark it with effort config --cli-account <label>')
    if several and pool[0]['place'] == 'desktop':
        raise LaunchError('The desktop app holds one draft at a time, so several efforts need an account with a terminal profile')
    if place or several:
        return pool[0]
    # The terminal's marked account goes there even when the desktop app has the same one.
    return next((d for d in pool if d['place'] == 'cli' and d['marked']), pool[0])


def command(destination, prompt):
    """The shell command a person would type for a terminal destination."""
    variable = 'CODEX_HOME' if destination['provider'] == 'codex' else 'CLAUDE_CONFIG_DIR'
    profile = f'{variable}={shlex.quote(destination["profile"])} ' if destination['profile'] else ''
    return f'{profile}{destination["provider"]} {shlex.quote(prompt)}'


def script(destination, prompt, folder):
    """A one-use terminal script. It runs in the user's own interactive shell setup, so `claude` and `codex` resolve
    exactly as when typed there, and removes itself first."""
    provider = destination['provider']
    lines = ['#!/bin/zsh -il', 'rm -f -- "$0"']
    if folder:
        lines.append(f'cd -- {shlex.quote(folder)} || exit 1')
    if provider == 'claude':
        # A sign-in override exported by the shell setup would replace the profile's account without saying so.
        lines.append('unset ' + ' '.join(quota.CLAUDE_SIGN_IN_OVERRIDES))
    if provider == 'codex':
        fallback = shlex.quote(auto_resume.executable('codex'))
        lines.append(f'whence codex >/dev/null || codex() {{ {fallback} "$@"; }}')
    return '\n'.join(lines + [command(destination, prompt), ''])


def open_url(target):
    try:
        result = subprocess.run(['/usr/bin/open', target], stdin=subprocess.DEVNULL, capture_output=True, text=True, timeout=15)
    except (OSError, subprocess.TimeoutExpired) as exc:
        raise LaunchError(f'macOS could not open the session: {exc}') from exc
    if result.returncode:
        raise LaunchError(f'macOS could not open the session: {result.stderr.strip()[:300] or result.returncode}')


def open_terminal(directory, destination, prompt, folder):
    """Open one terminal window running one session. The prompt is submitted by the CLI itself."""
    if folder and not Path(folder).is_dir():
        raise LaunchError(f'The working folder no longer exists: {folder}')
    scripts = Path(directory) / 'launch'
    scripts.mkdir(mode=0o700, exist_ok=True)
    for old in scripts.glob('*.command'):
        try:
            if time.time() - old.stat().st_mtime > SCRIPT_LIFETIME:
                old.unlink()
        except OSError:
            pass
    path = scripts / f'{uuid.uuid4().hex}.command'
    handle = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o700)
    with os.fdopen(handle, 'w') as out:
        out.write(script(destination, prompt, folder))
    try:
        open_url(str(path))
    except LaunchError:
        path.unlink(missing_ok=True)
        raise
