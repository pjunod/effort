"""Per-account usage quota: what each Claude and Codex account has left, and when it resets. Standard library only.

Kept in its own SQLite file (WAL) beside the registry, like the session mailbox, so a status line writing on
every assistant message never waits on registry writes. Observations come from what the harnesses already
report, never from auth or credential files:

- Claude Code passes `rate_limits` (five_hour, seven_day) to its status line command on stdin, and fires a
  StopFailure hook with error `rate_limit` when a turn ends on a limit. The account is the harness account
  (CLAUDE_CODE_ACCOUNT_UUID), the account its CLI profile is signed in to, or the account a session was last
  seen with (`session_accounts`).
- `claude -p /usage` reports the limits of each configured CLI profile (claude_usage.py).
- Codex writes `rate_limits` into each session's rollout log (`token_count` events), and the log's first line
  names the account (`creator_account_id`). Reading the newest logs needs no hook.
- `codex app-server` reports the limits of an account whose sessions are idle (codex_usage.py).

A window whose reset time has passed counts as cleared: the harness has not been asked since, so what was used
before is gone, not unknown.
"""
from contextlib import closing
import datetime as dt
import json
import math
import os
from pathlib import Path
import re
import sqlite3
import time

FILENAME = 'quota.sqlite3'
LOW_PERCENT = 98  # A window at or above this is "low": time to hand off now.
ROOM_PERCENT = 90  # An account at or above this has too little left to be given a session automatically.
UNKNOWN_HIT_SECONDS = 5 * 3600  # A limit hit with no window to say when it clears lasts one session window.
SESSION_MEMORY_SECONDS = 30 * 86400  # Session-to-account notes older than this are dropped.
META_BYTES = 1 << 20  # A rollout's first line carries the session's instructions; real ones run 20-30 KB.
CODEX_SCAN_FILES = 60  # Newest rollouts read per scan; each read is the first line and the last TAIL_BYTES.
TAIL_BYTES = 262144
ID = re.compile(r'^[A-Za-z0-9_-]{8,128}$')
SESSION_ID = re.compile(r'^[A-Za-z0-9_-]{8,140}$')
CLAUDE_WINDOWS = {'five_hour': 300, 'seven_day': 10080}

SCHEMA = '''
CREATE TABLE IF NOT EXISTS usage (
    account TEXT PRIMARY KEY, provider TEXT NOT NULL, observed_at REAL NOT NULL, source TEXT NOT NULL,
    session TEXT, windows TEXT NOT NULL DEFAULT '[]', plan TEXT,
    hit_at REAL, hit_until REAL, hit_detail TEXT
);
CREATE TABLE IF NOT EXISTS session_accounts (session TEXT PRIMARY KEY, account TEXT NOT NULL, seen_at REAL NOT NULL);
CREATE TABLE IF NOT EXISTS launcher_status (
    account TEXT PRIMARY KEY, profile TEXT, ready INTEGER, at REAL
);
CREATE TABLE IF NOT EXISTS launches (
    effort TEXT, revision INTEGER, state TEXT NOT NULL, at REAL NOT NULL, PRIMARY KEY(effort, revision)
);
CREATE TABLE IF NOT EXISTS notices (key TEXT PRIMARY KEY, created_at REAL NOT NULL);
'''
NOTICE_MEMORY_SECONDS = 14 * 86400
# Read on a timer: an hour without one means the timer or the sign-in broke, and usage may have moved on.
POLLED_SOURCES = ('Claude Desktop', 'Claude usage panel', 'Claude usage command')
UNSEEN_SECONDS = 3 * 86400  # Unseen this long, with every known window reset since: may be retired.
DESKTOP_YIELD_SECONDS = 900  # Three missed usage polls (claude_usage.POLL_SECONDS).
PAUSE_SECONDS = 30 * 60  # A window resetting sooner than this calls for a pause, not a handoff.
HIT_SETTLE_SECONDS = 180  # A limit hit younger than this may be a passing 429: no one is told yet.


class QuotaError(Exception):
    pass


def window_name(minutes):
    return {300: '5h', 10080: '7d'}.get(minutes) or (f'{minutes // 1440}d' if minutes and minutes % 1440 == 0 else
                                                     f'{minutes // 60}h' if minutes and minutes % 60 == 0 else
                                                     f'{minutes}m' if minutes else 'window')


def clean_window(name, used, resets_at, minutes):
    """A window as stored: used percent 0-100 (clamped), reset as epoch seconds; None when unusable."""
    if isinstance(used, bool):
        return None
    if isinstance(resets_at, bool):
        resets_at = None
    try:
        used = float(used)
    except (TypeError, ValueError, OverflowError):
        return None
    if not math.isfinite(used):
        return None
    used = max(0.0, min(100.0, used))
    try:
        resets_at = int(resets_at) if resets_at is not None else None
    except (TypeError, ValueError, OverflowError):
        resets_at = None
    if resets_at is not None and not 0 < resets_at < 2 ** 40:
        resets_at = None
    if isinstance(minutes, float) and minutes.is_integer():
        minutes = int(minutes)
    minutes = minutes if isinstance(minutes, int) and not isinstance(minutes, bool) and 0 < minutes < 10 ** 6 else None
    return {'name': name or window_name(minutes), 'used_percent': round(used, 1), 'resets_at': resets_at,
            'window_minutes': minutes}


def account_key(provider, ident):
    return f'{provider}:{ident}' if ident and ID.match(str(ident)) else None


class Store:
    def __init__(self, directory, timeout=2.0):
        self.path = Path(directory) / FILENAME
        new = not self.path.exists()
        self.db = sqlite3.connect(self.path, timeout=timeout, isolation_level=None)
        self.db.row_factory = sqlite3.Row
        if new:
            os.chmod(self.path, 0o600)
        self.db.execute('PRAGMA journal_mode=WAL')
        self.db.executescript(SCHEMA)

    def close(self):
        self.db.close()

    def record(self, account, windows, source, session=None, observed_at=None, plan=None):
        """Store an account's latest usage; an observation older than the stored one is ignored."""
        provider = account.split(':', 1)[0]
        if provider not in ('claude', 'codex') or not ID.match(account.split(':', 1)[1] if ':' in account else ''):
            raise QuotaError(f'Not an account key: {account}')
        observed_at = observed_at or time.time()
        windows = [w for w in windows if w]
        plan = plan if isinstance(plan, str) and len(plan) <= 40 else None
        self.db.execute(
            'INSERT INTO usage(account, provider, observed_at, source, session, windows, plan) VALUES (?,?,?,?,?,?,?) '
            'ON CONFLICT(account) DO UPDATE SET observed_at=excluded.observed_at, source=excluded.source, '
            'session=excluded.session, windows=excluded.windows, plan=COALESCE(excluded.plan, usage.plan) '
            'WHERE excluded.observed_at >= usage.observed_at',
            (account, provider, observed_at, source, session, json.dumps(windows), plan))

    def record_hit(self, account, detail, session=None, at=None):
        """A turn ended on a usage limit. It clears when the fullest known window resets."""
        at = at or time.time()
        row = self.db.execute('SELECT windows FROM usage WHERE account=?', (account,)).fetchone()
        windows = [w for w in json.loads(row['windows']) if w.get('resets_at') and w['resets_at'] > at] if row else []
        until = max(windows, key=lambda w: (w['used_percent'], w['resets_at']))['resets_at'] if windows else at + UNKNOWN_HIT_SECONDS
        self.db.execute(
            'INSERT INTO usage(account, provider, observed_at, source, session, hit_at, hit_until, hit_detail) '
            "VALUES (?,?,?,'limit hit',?,?,?,?) ON CONFLICT(account) DO UPDATE SET hit_at=excluded.hit_at, "
            'hit_until=excluded.hit_until, hit_detail=excluded.hit_detail',
            (account, account.split(':', 1)[0], at, session, at, until, (detail or 'usage limit reached')[:200]))

    def observed_at(self, account):
        row = self.db.execute('SELECT observed_at FROM usage WHERE account=?', (account,)).fetchone()
        return row['observed_at'] if row else 0

    def standing_hit(self, account, now):
        """When the limit hit that still holds was first seen; None without one."""
        row = self.db.execute('SELECT hit_at FROM usage WHERE account=? AND hit_until > ?', (account, now)).fetchone()
        return row['hit_at'] if row else None

    def clear_hit(self, account, before=None):
        """Forget a limit hit (only one recorded by `before`, when given): the account works again."""
        self.db.execute('UPDATE usage SET hit_at=NULL, hit_until=NULL, hit_detail=NULL WHERE account=? AND hit_at <= ?',
                        (account, before if before is not None else float('inf')))

    def remember_session(self, session, account):
        """Which account a harness session runs on, for reporters whose environment does not say."""
        if session and account and SESSION_ID.match(session.split(':', 1)[-1]):
            at = time.time()
            self.db.execute('INSERT INTO session_accounts VALUES (?,?,?) ON CONFLICT(session) DO UPDATE SET '
                            'account=excluded.account, seen_at=excluded.seen_at', (session, account, at))
            self.db.execute('DELETE FROM session_accounts WHERE seen_at < ?', (at - SESSION_MEMORY_SECONDS,))

    def notice_once(self, key, now=None):
        """True the first time a notice key is seen: the caller sends it. Old keys are forgotten."""
        now = now or time.time()
        self.db.execute('DELETE FROM notices WHERE created_at < ?', (now - NOTICE_MEMORY_SECONDS,))
        return self.db.execute('INSERT OR IGNORE INTO notices VALUES (?,?)', (key, now)).rowcount == 1

    def forget_notice(self, key):
        self.db.execute('DELETE FROM notices WHERE key=?', (key,))

    def session_seen(self, session):
        """When a session last reported its account (status line, writes, resume); None if never."""
        row = self.db.execute('SELECT seen_at FROM session_accounts WHERE session=?', (session,)).fetchone()
        return row['seen_at'] if row else None

    def session_account(self, session):
        row = self.db.execute('SELECT account FROM session_accounts WHERE session=?', (session,)).fetchone()
        return row['account'] if row else None

    def rows(self):
        return [dict(r) for r in self.db.execute('SELECT * FROM usage ORDER BY account')]

    def accounts(self):
        """Every account the store has seen, from usage or from sessions."""
        found = {r[0] for r in self.db.execute('SELECT account FROM usage')}
        found |= {r[0] for r in self.db.execute('SELECT DISTINCT account FROM session_accounts')}
        return sorted(found)


# Assessment --------------------------------------------------------------------------------------------------
def assess(row, now=None):
    """An account's state now: ok, low, exhausted or unknown, with the windows as they stand."""
    now = now or time.time()
    windows = []
    for w in json.loads(row.get('windows') or '[]'):
        w = dict(w)
        if w.get('resets_at') and w['resets_at'] <= now:
            w.update(used_percent=0.0, cleared=True)  # Reset since it was observed.
        windows.append(w)
    hit = row.get('hit_until') and row['hit_until'] > now
    full = [w for w in windows if w['used_percent'] >= 100]
    peak = max((w['used_percent'] for w in windows), default=None)
    if hit or full:
        state = 'exhausted'
        until = max([w['resets_at'] for w in full if w.get('resets_at')] + ([row['hit_until']] if hit else []), default=None)
    elif peak is None:
        state, until = 'unknown', None
    else:
        state, until = ('low' if peak >= LOW_PERCENT else 'ok'), None
    waits = any(w.get('resets_at') for w in full)  # Full until a known reset, however old the reading.
    age = now - row['observed_at']
    stale = age > 3600 if row['source'] in POLLED_SOURCES else age > UNSEEN_SECONDS and all(w.get('cleared') for w in windows)
    if stale and not hit and not waits:
        state, until = 'unknown', None
    return {'account': row['account'], 'provider': row['provider'], 'state': state, 'peak_percent': peak,
            'available_at': until, 'windows': windows, 'observed_at': row['observed_at'], 'source': row['source'],
            'session': row.get('session'), 'plan': row.get('plan'),
            'limit_hit': {'at': row['hit_at'], 'until': row['hit_until'], 'detail': row['hit_detail']} if hit else None}


STATE_ORDER = {'ok': 0, 'low': 1, 'unknown': 2, 'exhausted': 3}


def fullest(a):
    """The window that decides an account's state: the fullest one not yet reset."""
    live = [w for w in a['windows'] if not w.get('cleared')]
    return max(live, key=lambda w: (w['used_percent'], w.get('resets_at') or 0)) if live else None


def notice_key(a):
    """What makes a warning new: the account, its state, and which window at which reset (to ~5 minutes, as
    Codex reset stamps drift). Low then exhausted, or a new window, warns again, as does a changed LOW_PERCENT:
    a session told at the old threshold has not heard about this one."""
    w = fullest(a)
    window = f'{w["name"]}@{round(w["resets_at"] / 300) if w.get("resets_at") else "?"}' if w else 'hit'
    state = f'low{LOW_PERCENT}' if a['state'] == 'low' else a['state']
    return f'{a["account"]}|{state}|{window}'


def settled(a, now=None):
    """Whether an account's trouble is worth telling anyone: low, or exhausted by a full window or by a limit hit
    old enough not to be a passing 429."""
    if a['state'] == 'low':
        return True
    if a['state'] != 'exhausted':
        return False
    w = fullest(a)
    if w and w['used_percent'] >= 100:
        return True
    hit = a.get('limit_hit')
    return bool(hit) and (now or time.time()) - hit['at'] >= HIT_SETTLE_SECONDS


def advice(a, target, now=None):
    """What a session on this account should do: 'pause' when the deciding window resets soon, 'handoff' when
    another account has more headroom, else None (tell the user instead)."""
    w = fullest(a)
    if w and w.get('resets_at') and w['resets_at'] - (now or time.time()) <= PAUSE_SECONDS:
        return 'pause'
    return 'handoff' if target else None


def rank(a):
    return STATE_ORDER[a['state']], a['peak_percent'] if a['peak_percent'] is not None else 101


def suggest(assessments, exclude=None, provider=None, better_than=None):
    """The account with the most headroom: not exhausted, lowest peak; an unknown account ranks after known ones.

    better_than: the caller's own assessment; an account no better than it is no target worth handing off to."""
    pool = [a for a in assessments if a['account'] != exclude and a['state'] != 'exhausted'
            and (provider is None or a['provider'] == provider)
            and (better_than is None or rank(a) < rank(better_than))]
    pool.sort(key=rank)
    return pool[0]['account'] if pool else None


# Claude Code reporters ---------------------------------------------------------------------------------------
def claude_windows(status):
    """Windows from a Claude Code status line payload's `rate_limits`; absent windows are skipped."""
    limits = status.get('rate_limits') if isinstance(status, dict) else None
    if not isinstance(limits, dict):
        return []
    found = []
    for key, minutes in CLAUDE_WINDOWS.items():
        w = limits.get(key)
        if isinstance(w, dict) and w.get('used_percentage') is not None:
            found.append(clean_window(window_name(minutes), w.get('used_percentage'), w.get('resets_at'), minutes))
    return [w for w in found if w]


# With one of these set, Claude Code does not use its profile's sign-in, so the profile cannot name the account.
CLAUDE_SIGN_IN_OVERRIDES = ('ANTHROPIC_API_KEY', 'ANTHROPIC_AUTH_TOKEN', 'CLAUDE_CODE_OAUTH_TOKEN',
                            'CLAUDE_CODE_USE_BEDROCK', 'CLAUDE_CODE_USE_VERTEX', 'CLAUDE_CODE_USE_FOUNDRY')


def profile_account(profile):
    """The account a Claude CLI profile (CLAUDE_CONFIG_DIR) is signed in to; None when signed out or unreadable.

    Only the account ID is taken from the profile's .claude.json. Credentials live elsewhere and are never read.
    The file is large and the dashboard asks on every refresh, so an unchanged file is not parsed again."""
    path = Path(profile) / '.claude.json'
    try:
        stat = path.stat()
        version = stat.st_mtime_ns, stat.st_size, stat.st_ino
        known = PROFILE_ACCOUNTS.get(str(path))  # One read: another thread may replace or drop the entry.
        if not known or known[0] != version:
            signed_in = json.loads(path.read_text()).get('oauthAccount')
            known = PROFILE_ACCOUNTS[str(path)] = version, account_key('claude', signed_in.get('accountUuid'))
        return known[1]
    except (AttributeError, OSError, RecursionError, TypeError, ValueError):
        PROFILE_ACCOUNTS.pop(str(path), None)
        return None


PROFILE_ACCOUNTS = {}  # .claude.json path -> (file version, account)


def claude_environment_account(environ=None):
    """The account this Claude Code environment runs on. Claude Desktop names it; a CLI started with its own
    profile (T3 Code, a second subscription) does not, so there the profile says."""
    environ = os.environ if environ is None else environ
    if environ.get('CLAUDE_CODE_ACCOUNT_UUID'):
        return account_key('claude', environ['CLAUDE_CODE_ACCOUNT_UUID'])
    if environ.get('CLAUDE_CONFIG_DIR') and not any(environ.get(k) for k in CLAUDE_SIGN_IN_OVERRIDES):
        return profile_account(environ['CLAUDE_CONFIG_DIR'])
    return None


def claude_account(store, session_id, environ=None):
    """The status line's account: the harness account in its environment, else the one its session last used."""
    account = claude_environment_account(environ)
    session = f'claude:{session_id}' if session_id and SESSION_ID.match(str(session_id)) else None
    if account and session:
        store.remember_session(session, account)
    return account or (store.session_account(session) if session else None), session


def claude_status(store, payload, environ=None, now=None):
    """Record what a status line payload says. Returns (account, windows); never raises on odd input."""
    if not isinstance(payload, dict):
        return None, []
    account, session = claude_account(store, payload.get('session_id'), environ)
    windows = claude_windows(payload)
    if account and windows:
        store.record(account, windows, 'claude status line', session, now)
    return account, windows


LIMIT_RESUMED = {'quota_auto_resume_fired', 'quota_auto_resume_stale'}


def claude_hook(store, payload, environ=None, now=None):
    """Record a hook event: StopFailure `rate_limit` is a limit hit; a turn that ends normally (Stop) or an
    auto-resume after a limit clears it. Claude Code also reports plain 429 throttling as `rate_limit`, so a
    hit means "exhausted" only until the account completes a turn again."""
    if not isinstance(payload, dict):
        return None
    account, session = claude_account(store, payload.get('session_id'), environ)
    if not account:
        return None
    windows = claude_windows(payload)
    if windows:
        store.record(account, windows, 'claude hook', session, now)
    event = payload.get('hook_event_name')
    if event == 'StopFailure' and payload.get('error') == 'rate_limit':
        detail = payload.get('error_details') or payload.get('last_assistant_message')
        store.record_hit(account, str(detail) if detail else None, session, now)
        return 'hit'
    if event == 'Stop' or (event == 'Notification' and payload.get('notification_type') in LIMIT_RESUMED):
        store.clear_hit(account, before=now or time.time())
        return 'cleared'
    if event in INJECT_EVENTS:
        return warning_for(store, account, session, now)
    return None


INJECT_EVENTS = {'PostToolUse', 'UserPromptSubmit'}


def warning_for(store, account, session, now=None):
    """A one-time warning for a running session whose account is low: (assessment, suggested and automatic targets, advice).

    Read from this store alone, so it reaches the session mid-turn whether or not the dashboard runs."""
    rows = store.rows()
    items = [assess(r, now) for r in rows]
    mine = next((a for a in items if a['account'] == account), None)
    if not mine or not session or not settled(mine, now):
        return None
    import auto_resume
    target, automatic = auto_resume.targets(store.path.parent, items, mine, now)
    if not store.notice_once(f'hook|{session}|{notice_key(mine)}', now):
        return None
    return {'assessment': mine, 'target': target, 'automatic': automatic, 'advice': advice(mine, target, now)}


# Codex session logs ------------------------------------------------------------------------------------------
def codex_sessions(home=None):
    """Codex's session log folder; CODEX_HOME moves it, as it does for Codex itself."""
    return Path(home or os.environ.get('CODEX_HOME') or Path.home() / '.codex') / 'sessions'


def rollout_files(home=None):
    root = codex_sessions(home)
    found = []
    try:
        for path in root.glob('*/*/*/rollout-*.jsonl'):
            try:
                found.append((path.stat().st_mtime, path))
            except OSError:  # Archived or deleted since the listing.
                continue
    except OSError:
        return []
    return [p for _, p in sorted(found, key=lambda x: x[0], reverse=True)]


def codex_home_account(home=None, now=None):
    """The account a Codex home (CODEX_HOME; None is the default one) last started a session on; None before its
    first session. A log names the account that created it and old logs keep being appended to, so the newest
    session is the one created last (its dated path), not the file written last. Listing the logs is slow, so an
    answer is kept for a minute."""
    key, now = str(codex_sessions(home)), now or time.time()
    known = CODEX_HOME_ACCOUNTS.get(key)
    if not known or not 0 <= now - known[0] < 60:
        account = None
        root = codex_sessions(home)
        for path in sorted(rollout_files(home), key=lambda p: str(p.relative_to(root)), reverse=True)[:5]:  # The newest can still be empty.
            meta = rollout_meta(path)
            account = account_key('codex', meta.get('creator_account_id')) if meta else None
            if account:
                break
        known = CODEX_HOME_ACCOUNTS[key] = now, account
    return known[1]


CODEX_HOME_ACCOUNTS = {}  # sessions folder -> (when read, account)


def rollout_meta(path):
    """The rollout's first line: its session_meta payload, or None."""
    try:
        with open(path, 'rb') as f:
            line = f.readline(META_BYTES)
        record = json.loads(line)
    except (OSError, ValueError, RecursionError):
        return None
    payload = record.get('payload') if isinstance(record, dict) and record.get('type') == 'session_meta' else None
    return payload if isinstance(payload, dict) else None


def rollout_limits(path):
    """The newest `rate_limits` in a rollout and when it was written, read from the file's tail."""
    try:
        with open(path, 'rb') as f:
            f.seek(0, os.SEEK_END)
            size = f.tell()
            f.seek(max(0, size - TAIL_BYTES))
            tail = f.read().decode('utf-8', 'replace')
    except OSError:
        return None
    for line in reversed(tail.splitlines()):
        if '"rate_limits"' not in line:
            continue
        try:
            record = json.loads(line)
        except (ValueError, RecursionError):
            continue
        payload = record.get('payload') if isinstance(record, dict) else None
        limits = payload.get('rate_limits') if isinstance(payload, dict) else None
        if isinstance(limits, dict):
            return limits, record.get('timestamp')
    return None


def iso_epoch(stamp):
    try:
        return dt.datetime.fromisoformat(str(stamp).replace('Z', '+00:00')).timestamp()
    except (ValueError, OverflowError, OSError):
        return None


def codex_windows(limits):
    found = []
    for key in ('primary', 'secondary'):
        w = limits.get(key)
        if isinstance(w, dict):
            found.append(clean_window(None, w.get('used_percent'), w.get('resets_at'), w.get('window_minutes')))
    return [w for w in found if w]


def scan_codex(store, home=None, limit=CODEX_SCAN_FILES):
    """Record each Codex account's newest usage from the newest rollout logs. Returns the accounts seen."""
    seen = {}
    for path in rollout_files(home)[:limit]:
        meta = rollout_meta(path)
        account = account_key('codex', meta.get('creator_account_id')) if meta else None
        if not account or account in seen:
            continue
        found = rollout_limits(path)
        if not found:
            continue
        limits, stamp = found
        try:
            at = iso_epoch(stamp) or path.stat().st_mtime
        except OSError:
            continue
        thread = meta.get('id') if isinstance(meta.get('id'), str) and ID.match(meta['id']) else None
        session = f'codex:{thread}' if thread else None
        reached = limits.get('rate_limit_reached_type')
        store.record(account, codex_windows(limits), 'codex session log', session, at, limits.get('plan_type'))
        if store.observed_at(account) > at:
            pass  # A newer reading (codex_usage.py) has already settled whether the limit still holds.
        elif reached:
            store.record_hit(account, f'Codex limit reached ({str(reached)[:40]})', session, at)
        else:  # A newer turn ran without reaching the limit.
            store.clear_hit(account, before=at)
        seen[account] = at
    return seen


def codex_thread_account(thread_id, home=None):
    """The Codex account a thread runs on, from its rollout log's first line; None when not found."""
    if not thread_id or not ID.match(thread_id):
        return None
    root = codex_sessions(home)
    try:
        match = next(iter(root.glob(f'*/*/*/rollout-*-{thread_id}.jsonl')), None)
    except OSError:
        return None
    meta = rollout_meta(match) if match else None
    return account_key('codex', meta.get('creator_account_id')) if meta else None


def scan_desktop(store, home, now=None):
    """Desktop v2 plan history is per organization. Only use unambiguous account directories
    with actual session filenames. Empty cross-product directories also exist. Read no chats."""
    now = now or time.time()
    try:
        with (home / 'plan-usage-history.json').open('rb') as f:
            data = json.loads(f.read(2 << 20))
        if not isinstance(data, dict) or data.get('version') != 2 or not isinstance(data.get('samples'), list):
            return
        owners = {}
        for path in (home / 'claude-code-sessions').glob('*/*'):
            account = account_key('claude', path.parent.name)
            if account and path.is_dir() and next(path.glob('local_*.json'), None):
                owners.setdefault(path.name, set()).add(account)
    except (ValueError, OSError, RecursionError):
        return
    latest = {}
    for row in data['samples']:
        if not isinstance(row, dict) or not isinstance(row.get('org'), str):
            continue
        matches = owners.get(row['org'], set())
        usage, stamp = row.get('u'), row.get('t')
        if len(matches) != 1 or not isinstance(usage, dict) or type(stamp) is not int or not 0 < stamp <= now * 1000:
            continue
        account = next(iter(matches))
        windows = [clean_window(window_name(minutes), usage[k], None, minutes)
                   for k, minutes in [('fh', 300), ('sd', 10080)]
                   if type(usage.get(k)) in (float, int) and 0 <= usage[k] <= 100]
        if windows and stamp > latest.get(account, (0,))[0]:
            latest[account] = stamp, windows
    previous = {r['account']: r for r in store.rows()}
    for account, (stamp, windows) in latest.items():
        row = previous.get(account)
        # These samples have no reset times, so they do not replace a recent reading that does.
        keep = DESKTOP_YIELD_SECONDS if row and any(w.get('resets_at') for w in json.loads(row['windows'])) else 0
        if not row or stamp / 1000 > row['observed_at'] + keep:
            store.record(account, windows, 'Claude Desktop', observed_at=stamp / 1000)


from locations import DEFAULT_STORE


def overview(directory, codex_home=None, now=None, scan=True, extra_homes=()):
    """Every known account's assessment, newest data first; the Codex logs are read fresh unless scan is False.
    extra_homes: further Codex homes (second accounts) whose logs are read too."""
    with closing(Store(directory)) as store:
        if scan:
            for home in (codex_home, *extra_homes):
                scan_codex(store, home)
            if Path(directory).resolve() == DEFAULT_STORE.resolve():
                scan_desktop(store, Path.home() / 'Library/Application Support/Claude', now)
        rows = store.rows()
    result = [assess(r, now) for r in rows]
    result.sort(key=lambda a: (a['provider'], a['account']))
    return result
