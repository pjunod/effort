"""Live usage for Codex accounts. Standard library only.

A session log only reports usage while its session runs, so an idle account's reading ages until no handoff can start
there by itself. `codex app-server` answers `account/rateLimits/read` without a thread or a model turn.
"""
from contextlib import closing
import json
import os
import signal
import subprocess
import threading
import time

import auto_resume
import quota

SOURCE = 'Codex usage read'
TIMEOUT = 20
CLIENT = {'clientInfo': {'name': 'effort-registry', 'title': None, 'version': '1'}, 'capabilities': None}


class UsageError(quota.QuotaError):
    pass


def ask(home):
    """The rate limit answer of the account signed in to one Codex home (None: the default one)."""
    try:
        child = subprocess.Popen([auto_resume.executable('codex'), 'app-server'], env=auto_resume.profile_env('codex', home),
                                 stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, text=True, start_new_session=True)
    except (OSError, ValueError) as exc:
        raise UsageError(str(exc)) from None

    def send(**message):
        child.stdin.write(json.dumps(message) + '\n')
        child.stdin.flush()

    def answer(ident):
        for line in child.stdout:  # Notifications arrive in between.
            try:
                message = json.loads(line)
            except (ValueError, RecursionError):
                continue
            if isinstance(message, dict) and message.get('id') == ident and 'method' not in message:
                if not isinstance(message.get('result'), dict):
                    raise UsageError('Codex refused the reading (signed out, or no usage limits)')
                return message['result']
        raise UsageError(f'no answer within {TIMEOUT} s, or Codex exited')

    def stop():
        """The whole group: `codex` can be a wrapper whose child would keep the pipe open."""
        try:
            os.killpg(child.pid, signal.SIGKILL)
        except (ProcessLookupError, PermissionError):
            pass

    timer = threading.Timer(TIMEOUT, stop)
    timer.start()
    try:
        send(id=1, method='initialize', params=CLIENT)
        answer(1)
        send(method='initialized')
        send(id=2, method='account/rateLimits/read')
        return answer(2)
    except (OSError, UnicodeDecodeError) as exc:
        raise UsageError(str(exc)) from None
    finally:
        timer.cancel()
        stop()
        child.wait()
        for pipe in (child.stdin, child.stdout):
            try:
                pipe.close()
            except OSError:
                pass


def read(store, home):
    """Record one Codex home's usage. Returns the account."""
    started = time.time()
    result = ask(home)
    # Not guessed from the home's session logs: they name the previous account after a new sign-in.
    account = quota.account_key('codex', result.get('accountId'))
    if not account:
        raise UsageError('the answer does not name its account')
    limits = result.get('rateLimits') if isinstance(result.get('rateLimits'), dict) else {}
    windows = []
    for key in ('primary', 'secondary'):
        w = limits.get(key)
        if w is None:
            continue
        window = quota.clean_window(None, w.get('usedPercent'), w.get('resetsAt'), w.get('windowDurationMins')) \
            if isinstance(w, dict) else None
        if not window:
            raise UsageError('the reading is incomplete')
        windows.append(window)
    if not windows:
        raise UsageError('no usage windows in the answer')
    store.record(account, windows, SOURCE, observed_at=started, plan=limits.get('planType'))
    reached = limits.get('rateLimitReachedType')
    if reached or result.get('ordinaryUsageAllowed') is False:
        store.record_hit(account, f'Codex limit reached ({str(reached or "usage not allowed")[:40]})',
                         at=store.standing_hit(account, started) or started)  # A hit counts from when it began.
    else:
        store.clear_hit(account, before=started)
    return account


def read_home(directory, home):
    with closing(quota.Store(directory)) as store:
        return read(store, home)
