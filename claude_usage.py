"""Live usage for Claude accounts that have their own CLI profile (CLAUDE_CONFIG_DIR). Standard library only.

Sessions started through the Agent SDK (T3 Code, for one) never run a status line, so their accounts' usage would
go unseen. `claude -p /usage` reports each limit with its reset time, answers locally without a model turn, and
with --safe-mode and --no-session-persistence it runs no hooks and leaves no session behind.
"""
from contextlib import closing
import datetime as dt
import json
from pathlib import Path
import sqlite3
import subprocess
import time

import auto_resume
import quota

SOURCE = 'Claude usage command'
POLL_SECONDS = 300
TIMEOUT = 20
COMMAND = ['-p', '/usage', '--output-format', 'stream-json', '--verbose', '--safe-mode', '--no-session-persistence']
KINDS = {'session': 300, 'weekly_all': 10080}  # Per-model weekly limits do not stop the account's other models.


class UsageError(Exception):
    pass


def epoch(value):
    try:
        stamp = dt.datetime.fromisoformat(value)
    except (TypeError, ValueError):
        return None
    return int(stamp.timestamp()) if stamp.tzinfo else None


def parse(output):
    """(windows, whether every reported limit has room) from the command's stream-json output.

    A reading replaces what is stored, so one that leaves the weekly limit out, or gives a limit this module counts
    without a usable percentage, is refused whole. The 5-hour limit is absent while no 5-hour window is open."""
    for line in output.splitlines():
        try:
            event = json.loads(line)
        except (ValueError, RecursionError):
            continue
        report = event.get('usage_report') if isinstance(event, dict) else None
        rates = report.get('rate_limits') if isinstance(report, dict) else None
        limits = rates.get('limits') if isinstance(rates, dict) else None
        if not isinstance(limits, list):
            continue
        windows, percents = {}, []
        for limit in limits:
            limit = limit if isinstance(limit, dict) else {}
            kind = limit.get('kind') if isinstance(limit.get('kind'), str) else None
            minutes = KINDS.get(kind)
            window = quota.clean_window(quota.window_name(minutes), limit.get('percent'), epoch(limit.get('resets_at')), minutes)
            percents.append(window['used_percent'] if window else None)
            if minutes:
                windows[kind] = window
        if 'weekly_all' not in windows or None in windows.values():
            raise UsageError('the reading is incomplete')
        return list(windows.values()), all(p is not None and p < 100 for p in percents)
    raise UsageError('no usage in the output (signed out, or the output format changed)')


def read(store, profile):
    """Record one profile's usage under the account it is signed in to. Returns the account."""
    account = quota.profile_account(profile)
    if not account:
        raise UsageError('not signed in')
    started = time.time()
    try:
        done = subprocess.run([auto_resume.executable('claude'), *COMMAND], cwd=profile,
                              env=auto_resume.profile_env('claude', profile), stdin=subprocess.DEVNULL,
                              stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, timeout=TIMEOUT)
    except subprocess.TimeoutExpired:
        raise UsageError(f'no answer in {TIMEOUT} s') from None
    except (OSError, ValueError) as exc:
        raise UsageError(str(exc)) from None
    windows, room = parse(done.stdout.decode('utf-8', 'replace'))
    if quota.profile_account(profile) != account:
        raise UsageError('the profile changed accounts during the reading')
    store.record(account, windows, SOURCE, observed_at=started)
    if room:
        # With no 5-hour limit reported, none is open: any that was when an older hit happened has ended since.
        settled = started if len(windows) == len(KINDS) else started - KINDS['session'] * 60
        store.clear_hit(account, before=settled)
    return account


def read_profile(directory, profile):
    with closing(quota.Store(directory)) as store:
        return read(store, profile)


def poll(directory, profiles, read_one=read_profile):
    """Read every profile once: [{'profile', 'account', 'error'}]. One failure does not stop the others."""
    results = []
    for profile in profiles:
        try:
            results.append({'profile': profile, 'account': read_one(directory, profile), 'error': None})
        except (UsageError, quota.QuotaError, OSError, sqlite3.Error) as exc:
            results.append({'profile': profile, 'account': None, 'error': str(exc)})
    return results


class Poller:
    """Polls for the dashboard service, reporting a profile's problem once rather than on every tick."""
    def __init__(self, read_one=read_profile):
        self.read_one = read_one
        self.problems = {}

    def tick(self, directory, profiles):
        problems = {r['profile']: r['error'] for r in poll(directory, profiles, self.read_one) if r['error']}
        new = [f'{Path(p).name if p else "default"}: {e}' for p, e in problems.items() if self.problems.get(p) != e]
        self.problems = problems
        return new
