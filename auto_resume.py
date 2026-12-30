"""Local dashboard executor. Only an owner's newly committed quota handoff can start work."""
from contextlib import closing
import datetime as dt
import json
import os
from pathlib import Path
import re
import shutil
import sqlite3
import subprocess
import threading
import time

import quota
import reviews

MAX_AGE = 3600
CLAIM_MARGIN = 300  # The child checks eligibility again when it claims, so start only what will still pass by then.
CONFIG = 'auto-resume.json'


def settings(directory):
    """Local administrator configuration, never supplied by the dashboard API or a handoff."""
    try:
        data = json.loads((Path(directory) / CONFIG).read_text())
        if data.get('enabled') is True and isinstance(data.get('profiles', {}), dict):
            return data
    except (AttributeError, ValueError, OSError):
        pass
    return {}


def fresh(item, now):
    return (bool(item) and item['state'] == 'ok' and item['peak_percent'] < quota.ROOM_PERCENT
            and 0 <= now - item['observed_at'] <= MAX_AGE
            and (any((w.get('resets_at') or 0) > now for w in item['windows'])
                 or (item['source'] == 'Claude Desktop' and len(item['windows']) == 2)))


def profile_env(provider, profile):
    env = {k: v for k, v in os.environ.items() if k in ('HOME', 'USER', 'LOGNAME', 'PATH', 'LANG', 'TMPDIR')}
    for name in ('EFFORT_HOME', 'EFFORT_STORE', 'EFFORT_STATE_VOLUME'):
        if name in os.environ:
            env[name] = os.environ[name]
    if profile is not None:
        if not isinstance(profile, str) or not Path(profile).is_absolute() or not Path(profile).is_dir():
            raise ValueError('Profile unavailable')
        env['CLAUDE_CONFIG_DIR' if provider == 'claude' else 'CODEX_HOME'] = profile
    return env


def executable(provider):
    if provider == 'claude':
        return 'claude'
    return shutil.which('codex') or '/Applications/ChatGPT.app/Contents/Resources/codex-cli/CodexCLI.app/Contents/MacOS/codex'


def probe(directory):
    """Run login checks only on the service timer. Never read or store credentials."""
    config = settings(directory)
    if not config:
        return
    with closing(quota.Store(directory)) as store:
        for key, profile in config.get('profiles', {}).items():
            provider = key.split(':')[0]
            if provider not in ('claude', 'codex'):
                continue
            args = ['auth', 'status'] if provider == 'claude' else ['login', 'status']
            try:
                status = subprocess.run([executable(provider), *args], env=profile_env(provider, profile),
                                        stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                                        stderr=subprocess.DEVNULL, timeout=8)
                ready = status.returncode == 0
            except (OSError, ValueError, subprocess.TimeoutExpired):
                ready = False
            store.db.execute('INSERT OR REPLACE INTO launcher_status VALUES (?,?,?,?)',
                             (key, json.dumps(profile), ready, time.time()))


def available(directory, config, now):
    with closing(quota.Store(directory)) as store:
        profiles = config.get('profiles', {})
        return {r['account'] for r in store.db.execute('SELECT * FROM launcher_status')
                if r['ready'] and r['account'] in profiles and r['profile'] == json.dumps(profiles[r['account']])
                and 0 <= now - r['at'] < 360}


def automatic(directory, items, mine, now=None):
    """The account a quota handoff from `mine` can continue on by itself; None when continuation is off or no
    configured account is ready."""
    config = settings(directory)
    if not config:
        return None
    now = now or time.time()
    ready = available(directory, config, now)
    pool = [a for a in items if a['account'] in ready and fresh(a, now)
            and (a['provider'] != mine['provider'] or config['profiles'][a['account']])]
    return quota.suggest(pool, exclude=mine['account'], better_than=mine)


def targets(directory, items, mine, now=None):
    """(suggested, automatic): the account with the most headroom, and the one a handoff can continue on by itself.

    When they differ, or automatic is None, the user has to start the suggested account. Equal headroom goes to the
    automatic one."""
    best = quota.suggest(items, exclude=mine['account'], better_than=mine)
    ready = automatic(directory, items, mine, now)
    ranks = {a['account']: quota.rank(a) for a in items}
    return (ready if ready and ranks[ready] == ranks[best] else best), ready


def mark(directory, doc, revision):
    """Only queue handoffs that already meet the quota conditions when committed."""
    if not settings(directory):
        return
    try:
        items = quota.overview(directory, scan=False)
        accounts = {a['account']: a for a in items}
        cp = doc['checkpoint']
        source = accounts.get(cp['by']['account'])
        if not source or not cp.get('to_account') or automatic(directory, items, source) != cp['to_account']:
            return
        candidate = dict(doc, revision=revision, checkpoint=dict(cp, auto_revision=revision))
        if eligible(candidate, accounts, time.time()):
            cp['auto_revision'] = revision
    except (OSError, sqlite3.Error, ValueError, quota.QuotaError):
        return  # A manual handoff still works.


def eligible(doc, accounts, now):
    """Whether an owner's quota handoff may start by itself. Recorded blockers and processes do not stop it: they are
    free text that usually holds up one step, and the launched session is told to respect them."""
    cp = doc.get('checkpoint') or {}
    writer = cp.get('by') or {}
    source, target = writer.get('account'), cp.get('to_account')
    if (doc.get('status') != 'handoff' or doc.get('archived')
            or cp.get('kind') != 'handoff' or cp.get('synthesized') or not cp.get('processes_confirmed')
            or cp.get('auto_revision') != doc['revision'] or not writer.get('session')
            or reviews.effort_owner(doc) != f"{writer['provider']}:{writer['session']}"
            or any(e.get('status') == 'running' for e in doc.get('evidence', []))
            or not source or not target or source == target or not fresh(accounts.get(target), now)):
        return False
    origin = accounts.get(source)
    if not origin or not quota.settled(origin, now) or quota.advice(origin, target, now) != 'handoff':
        return False
    seen = max(origin['observed_at'], (origin.get('limit_hit') or {}).get('at', 0))
    return 0 <= now - dt.datetime.fromisoformat(cp['at']).timestamp() <= MAX_AGE and 0 <= now - seen <= MAX_AGE


def workspace(doc, root):
    path = doc['checkpoint']['snapshot'].get('workspace')
    if path and path in doc['workspaces'] and Path(path).resolve() == Path(path) and Path(path).is_dir():
        if Path(path).is_relative_to(root) and Path(path) != root:
            return path


def command(doc, config, directory, launcher):
    target = doc['checkpoint']['to_account']
    provider = target.split(':')[0]
    ident, rev = doc['id'], doc['revision']
    if provider not in ('codex', 'claude') or not re.fullmatch('E-[A-F0-9]{10}', ident) or type(rev) is not int:
        raise ValueError('Invalid launch identity')
    env = profile_env(provider, config['profiles'][target])
    claim = (f'{launcher} bind {ident} --accept-quota --expect-revision {rev} --agent {provider} '
             f'--session resume-{ident}-{rev} --op-id resume-{ident}-{rev}')
    prompt = (f'Run this exact command first in the current directory: {claim}\n'
              'If it fails, stop immediately without editing anything or retrying. Only after success, '
              f'run {launcher} resume {ident} --json, follow the standing instructions and registry protocol, '
              'verify the live workspace and continue the recorded next action. Preserve existing work. '
              'Before other work, account for every recorded process by its disposition, and never start anything a '
              'recorded process is already doing. If you cannot observe one, treat it as still running: check its log '
              'or remote status, or record a blocker. Read the recorded blockers too: do the work they leave open, '
              'and do not retry or work around a blocked step unless its condition has cleared. '
              'Checkpoint progress, and hand off to the exact recommended account on a quota warning. '
              'If a step is blocked, document it and checkpoint before stopping.')
    if provider == 'claude':
        return ['claude', '-p', '--permission-mode', 'auto', '--add-dir', str(directory),
                '--allowedTools', f'Bash({claim})', f'Bash({launcher} resume {ident} --json)', '--', prompt], env
    exe = executable(provider)
    return [exe, 'exec', '--sandbox', 'workspace-write',
            '--add-dir', str(directory), prompt], env


def report(directory):
    config = settings(directory)
    ready = available(directory, config, time.time()) if config else set()
    with closing(quota.Store(directory)) as store:
        rows = store.db.execute('SELECT effort, revision, state, at FROM launches ORDER BY at DESC LIMIT 10')
        return {'enabled': bool(config), 'ready': sorted(ready), 'configured': list(config.get('profiles', {})),
                'recent': [dict(r) for r in rows], 'max_age': MAX_AGE}


def spawn(argv, path, env):
    return subprocess.Popen(argv, cwd=path, env=env, stdin=subprocess.DEVNULL,
                            stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, start_new_session=True)


def in_use(path, doc, docs, starting, now, stale_seconds):
    """Whether another effort is working in this checkout: active within the stale window, or just launched."""
    return any(d['id'] != doc['id'] and path in d['workspaces'] and not d.get('archived')
               and ((d['id'], d['revision']) in starting or d.get('status') == 'active'
                    and now - dt.datetime.fromisoformat(d['updated_at']).timestamp() <= stale_seconds) for d in docs)


def expired(doc, now):
    """A handoff that was queued to start by itself and ran out of time."""
    cp = doc.get('checkpoint') or {}
    return (doc.get('status') == 'handoff' and not doc.get('archived') and cp.get('auto_revision') == doc['revision']
            and now - dt.datetime.fromisoformat(cp['at']).timestamp() > MAX_AGE)


def dispatch(directory, docs, registry):
    """Start at most one agent per call, oldest handoff first: a low account hands off many efforts at once."""
    config = settings(directory)
    if not config:
        return
    ready = available(directory, config, time.time())
    accounts = {a['account']: a for a in quota.overview(directory, scan=False)}
    with closing(quota.Store(directory)) as store:
        now = time.time()
        for doc in docs:
            if expired(doc, now):
                store.db.execute('INSERT OR IGNORE INTO launches VALUES (?,?,?,?)',
                                 (doc['id'], doc['revision'], 'Not started in time', now))
        starting = {tuple(r) for r in store.db.execute(
            "SELECT effort, revision FROM launches WHERE state='Starting' AND at>?", (now - MAX_AGE,))}
        stale_seconds = registry.load_config(directory)['stale_hours'] * 3600
        pending = [d for d in docs if eligible(d, accounts, now + CLAIM_MARGIN)]
        for doc in sorted(pending, key=lambda d: dt.datetime.fromisoformat(d['checkpoint']['at'])):
            if doc['checkpoint']['to_account'] not in ready:
                continue
            key = doc['id'], doc['revision']
            if store.db.execute('SELECT 1 FROM launches WHERE effort=? AND revision=?', key).fetchone():
                continue
            path = workspace(doc, registry.ROOT)
            if not path or in_use(path, doc, docs, starting, now, stale_seconds):
                continue
            if not registry.handoff_readiness(doc, {path: registry.snapshot(path)})['ready']:
                continue
            # Claim the launch once across concurrent dashboard processes and restarts. Never
            # blindly retry an ambiguous spawn. The child claims ownership separately by CAS.
            inserted = store.db.execute('INSERT OR IGNORE INTO launches VALUES (?,?,?,?)',
                                        (*key, 'Starting', time.time())).rowcount
            if not inserted:
                continue
            try:
                argv, env = command(doc, config, directory, registry.LAUNCHER)
                child = spawn(argv, path, env)
            except (OSError, ValueError, TypeError):
                store.db.execute("UPDATE launches SET state='Launch failed' WHERE effort=? AND revision=?", key)
                continue
            threading.Thread(target=monitor, args=(directory, key, child), daemon=True).start()
            return


def monitor(directory, key, child):
    child.wait()
    with closing(quota.Store(directory)) as store:
        store.db.execute("UPDATE launches SET state=CASE WHEN state='Starting' THEN 'Failed to claim' ELSE ? END "
                         "WHERE effort=? AND revision=?", ('Agent exited' if not child.returncode else 'Agent error', *key))
