"""Read local session status without executing agents or reading message bodies."""
from contextlib import closing
from pathlib import Path
import sqlite3
import time

# Desktop currently retains its history here; compatibility aliases are preserved.
# Only these read-only metadata databases are consulted, never auth/config files.
CODEX_HISTORY = Path.home() / '.codex/thread_history_1.sqlite'
FRESH_SECONDS = 300


def codex_turn(thread_id):
    if not CODEX_HISTORY.is_file():
        return None
    try:
        with closing(sqlite3.connect(CODEX_HISTORY.as_uri() + '?mode=ro', uri=True, timeout=.2)) as c:
            row = c.execute('SELECT status,started_at,completed_at,turn_id FROM thread_turns WHERE thread_id=? ORDER BY rollout_ordinal DESC LIMIT 1', (thread_id,)).fetchone()
            if not row:
                return None
            latest = c.execute('SELECT MAX(created_at_ms) FROM thread_items WHERE thread_id=? AND turn_id=?', (thread_id, row[3])).fetchone()[0]
        status, started, ended, _ = row
        if status == 'inProgress':
            # A crashed app can leave an unfinished turn. Recent projection activity
            # is necessary; absence is unknown, not evidence the turn stopped.
            fresh = latest is not None and time.time() - latest / 1000 < FRESH_SECONDS
            return {'state': 'running' if fresh else 'unknown', 'label': 'Active turn' if fresh else 'Unfinished turn · signal stale', 'signal_at': latest / 1000 if latest else started}
        if status not in ['completed', 'failed', 'interrupted']:
            return None
        return {'state': 'idle', 'label': {'completed': 'Idle', 'failed': 'Last turn failed', 'interrupted': 'Interrupted'}.get(status, 'Idle'), 'signal_at': ended or started}
    except (OSError, sqlite3.Error):
        return None


def describe(doc, actor, imported):
    sessions = doc.get('sessions', [])
    recorded = actor['agent'].lower() if actor and not imported else None
    recorded = 'codex' if recorded in ['gpt', 'codex'] else recorded
    # A new working actor supersedes old tracing. Imported records have no actor
    # claim; a source-backed session binding provides only last-known ownership.
    provider = recorded if recorded in ['codex', 'claude'] else (doc.get('assignment', {}).get('provider') or (sessions[-1]['provider'] if sessions else 'unknown'))
    matches = [s for s in sessions if s['provider'] == provider]
    result = {'provider': provider, 'state': 'unknown', 'label': 'Activity unknown', 'basis': 'Last recorded working agent' if recorded in ['codex', 'claude'] else 'Last known assignment from source' if doc.get('assignment') or matches else 'No source-backed session', 'sessions': matches}
    if provider == 'codex' and matches:
        observation = codex_turn(matches[-1]['id'])
        if observation:
            result.update(observation, basis='Local Codex turn history; active requires activity within 5 minutes')
            if doc['status'] == 'handoff' and observation['state'] == 'running':
                result.update(state='unknown', label='Handoff · linked session active', basis='Linked session has an active turn; this slice remains handed off, not confirmed running')
    if doc['status'] == 'complete':
        result.update(state='idle', label='Complete', basis='Registry completion; this does not stop a session')
    return result
