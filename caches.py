"""Build-cache ownership markers, the pre-build free-space floor, and the eviction front end.

The agent drive holds build caches under agent/cache next to the effort registry. A cache that
grows until the volume is full stops every agent: SQLite cannot open the registry. Three parts
keep that from happening, and none of them adds a second cleanup policy:

* A marker (`<cache>/.agent-cache.json`) names each cache's owning effort and session, says
  whether it is private or shared and whether it can be regenerated, and records its last use.
  Claiming a private, regenerable cache also registers it with the agent-storage janitor, bound
  to the owner's workspace (its Git top level). The janitor already evicts registered caches when
  they go idle (or under volume pressure) and checks live leases and open files first; it simply
  never knew who owned the per-task directories. The janitor reads its own records, not the
  marker, so a registered cache can never be re-marked shared or non-regenerable.
* `effort cache evict` runs the janitor's own sweep and shows what it would do with the caches
  under agent/cache. `--apply` runs the pass only when every deletion it plans is a claimed,
  private, regenerable cache; otherwise it refuses and leaves the rest to the janitor's schedule.
* `effort space check` (and `effort cache build`, which runs it first) refuses to start a build
  when the volume is below the floor, so a build cannot take the last free space.

The floor is the janitor's `build_floor_gib` policy value when set (default 40 GiB); the
janitor's `low_free_gib` (default 100) is where its pressure eviction starts.
"""

from __future__ import annotations

import contextlib
import datetime as dt
import fcntl
import json
import os
from pathlib import Path
import shlex
import shutil
import sqlite3
import subprocess
import sys
import uuid

from locations import ROOT as AGENT_ROOT
MARKER = '.agent-cache.json'
LOCK = '.agent-cache.lock'
GIB = 1024 ** 3
DEFAULT_FLOOR_GIB = 40
DEFAULT_PRESSURE_GIB = 100
FLOOR_EXIT = 75  # EX_TEMPFAIL: `cache build` refused by the floor, distinct from the build's own codes.
STORAGE_CLI = AGENT_ROOT / 'bin/agent-storage'


class CacheError(ValueError):
    """A refused cache operation; the CLI reports it like any other usage error (exit 2)."""


def cache_root() -> Path:
    return Path(os.environ.get('EFFORT_CACHE_ROOT', str(AGENT_ROOT / 'cache')))


def storage_config_path() -> Path:
    return Path(os.environ.get('AGENT_STORAGE_CONFIG', '~/.config/agent-storage/config.json')).expanduser()


def storage_state() -> Path:
    return Path(os.environ.get('AGENT_STORAGE_HOME', '~/.local/state/agent-storage')).expanduser()


def storage_cli() -> list[str]:
    configured = os.environ.get('EFFORT_STORAGE_CLI')
    return shlex.split(configured) if configured else [str(STORAGE_CLI)]


def stamp() -> str:
    return dt.datetime.now(dt.timezone.utc).replace(microsecond=0).isoformat().replace('+00:00', 'Z')


def parse_stamp(value):
    try:
        return dt.datetime.fromisoformat(str(value).replace('Z', '+00:00'))
    except ValueError:
        return None


# ---------------------------------------------------------------- free-space floor

def policy() -> dict:
    """Thresholds from the agent-storage policy block, so the janitor and the floor share one config."""
    try:
        raw = json.loads(storage_config_path().read_text()).get('policy', {})
    except (OSError, ValueError, AttributeError):
        raw = {}

    def number(key, default):
        value = raw.get(key, default)
        return value if isinstance(value, (int, float)) and not isinstance(value, bool) and value >= 0 else default
    return {'build_floor_gib': number('build_floor_gib', DEFAULT_FLOOR_GIB),
            'low_free_gib': number('low_free_gib', DEFAULT_PRESSURE_GIB)}


def existing_parent(path: Path) -> Path:
    """The nearest existing directory, never climbing out of the agent drive when the path is on it."""
    path = Path(os.path.normpath(Path(path).expanduser().absolute()))
    on_drive = path == AGENT_ROOT or AGENT_ROOT in path.parents
    if on_drive and not AGENT_ROOT.is_dir():
        raise CacheError(f'The agent drive is not mounted ({AGENT_ROOT} is missing). Stop: there is no '
                         'internal-disk fallback.')
    while not path.exists() and path != path.parent:
        path = path.parent
    return path


def space(path: Path | None = None, need_gib: float = 0) -> dict:
    """Free space on the volume holding `path` against the build floor plus what the build needs."""
    target = existing_parent(path or AGENT_ROOT)
    usage = shutil.disk_usage(target)
    limits = policy()
    required = (limits['build_floor_gib'] + max(need_gib, 0)) * GIB
    return {'path': str(target), 'free_bytes': usage.free, 'total_bytes': usage.total,
            'free_gib': round(usage.free / GIB, 1), 'floor_gib': limits['build_floor_gib'],
            'need_gib': need_gib, 'required_gib': round(required / GIB, 1),
            'pressure_gib': limits['low_free_gib'], 'ok': usage.free >= required,
            'pressure': usage.free < limits['low_free_gib'] * GIB}


def space_text(report: dict) -> str:
    head = (f"{report['free_gib']} GiB free on the volume holding {report['path']}; "
            f"builds need {report['required_gib']} GiB (floor {report['floor_gib']:g}"
            + (f" + {report['need_gib']:g} for this build" if report['need_gib'] else '') + ').')
    if report['ok']:
        return 'OK: ' + head + (' The janitor is evicting idle caches (below '
                                f"{report['pressure_gib']:g} GiB)." if report['pressure'] else '')
    return ('STOP: ' + head + ' Do not start the build. Report this to the user and stop. '
            'See what can be reclaimed with `effort cache evict` (a dry run) and `effort cache list --sizes`; '
            'never delete another owner\'s cache or workspace to make room.')


def low_space_warning(path: Path | None = None) -> str | None:
    """One line for session start (`effort instructions`) when the drive is below the floor."""
    try:
        report = space(path)
    except (OSError, CacheError) as exc:
        return f'Storage: STOP: {exc}'
    return None if report['ok'] else 'Storage: ' + space_text(report)


# ---------------------------------------------------------------- markers

def cache_path(path) -> Path:
    """A cache is a real directory directly under agent/cache (not a symlink, not the root itself)."""
    root = cache_root().absolute()
    raw = Path(path).expanduser()
    candidate = Path(os.path.normpath(raw if raw.is_absolute() else Path.cwd() / raw))
    if candidate.parent != root or candidate.name.startswith('.'):
        raise CacheError(f'A cache must be a directory directly under {root}: {candidate}')
    if candidate.is_symlink():
        raise CacheError(f'A cache cannot be a symlink: {candidate}')
    if candidate.exists() and not candidate.is_dir():
        raise CacheError(f'Not a directory: {candidate}')
    return candidate


def workspace_root(workspace) -> Path:
    """The Git top level of a workspace: the path the janitor's session leases are keyed on."""
    try:
        out = subprocess.run(['git', '-C', str(workspace), 'rev-parse', '--show-toplevel'],
                             capture_output=True, text=True, timeout=10)
    except (OSError, subprocess.SubprocessError) as exc:
        raise CacheError(f'Cannot read the workspace {workspace}: {exc}') from exc
    if out.returncode or not out.stdout.strip():
        raise CacheError(f'The owning workspace must be a Git checkout: {workspace}')
    return Path(out.stdout.strip()).resolve()


def read_marker(path: Path) -> dict | None:
    marker = path / MARKER
    if marker.is_symlink():
        return {'invalid': True}
    if not marker.is_file():
        return None
    try:
        data = json.loads(marker.read_text())
    except (OSError, ValueError):
        return {'invalid': True}
    return data if isinstance(data, dict) and data.get('kind') in ('private', 'shared') else {'invalid': True}


def write_marker(path: Path, data: dict):
    temporary = path / f'.agent-cache.{uuid.uuid4().hex}.tmp'
    try:
        temporary.write_text(json.dumps(data, indent=2) + '\n')
        os.replace(temporary, path / MARKER)
    finally:
        temporary.unlink(missing_ok=True)  # A full drive must not leave partial markers behind.


@contextlib.contextmanager
def locked(path: Path):
    """Serialize marker read-modify-write between claims, touches and builds."""
    with open(path / LOCK, 'a') as handle:
        fcntl.flock(handle, fcntl.LOCK_EX)
        try:
            yield
        finally:
            fcntl.flock(handle, fcntl.LOCK_UN)


def owned_by(data: dict | None, effort: str | None) -> bool:
    """Whether `effort` may use this cache: shared caches are for everyone, private ones for their owner."""
    return bool(data) and not data.get('invalid') and (
        data.get('kind') == 'shared' or (data.get('owner') or {}).get('effort') == effort)


def claim(path, *, effort=None, workspace=None, provider='', session='', label='', purpose='',
          shared=False, regenerable=True, replace=False) -> dict:
    """Write or update the owner marker.

    Changing a cache's owner, or its kind, or claiming over a damaged marker needs `replace`. A cache
    the janitor already holds as evictable can never become shared or non-regenerable: the janitor
    reads its own records, not the marker, and has no way to forget one.
    """
    path = cache_path(path)
    if not shared and not effort:
        raise CacheError('A private cache needs an owning effort (--effort, or run from a bound workspace)')
    if not shared and not workspace:
        raise CacheError('A private cache needs the owning workspace (--workspace)')
    root = workspace_root(workspace) if not shared else None
    path.mkdir(mode=0o755, exist_ok=True)
    with locked(path):
        old = read_marker(path)
        kind = 'shared' if shared else 'private'
        if old and not replace:
            if old.get('invalid'):
                raise CacheError(f'{path.name} has a damaged owner marker; pass --replace once you know whose it is')
            owner = (old.get('owner') or {}).get('effort')
            if old.get('kind') != kind or bool(old.get('regenerable')) != bool(regenerable):
                raise CacheError(f"{path.name} is marked {old.get('kind')}"
                                 + ('' if old.get('regenerable') else ', not regenerable')
                                 + '; pass --replace to change that')
            if kind == 'private' and owner and owner != effort:
                raise CacheError(f'{path.name} is owned by {owner}; pass --replace only when that effort '
                                 'has handed the cache to you')
        if (shared or not regenerable) and str(path) in janitor_records():
            raise CacheError(f'The janitor already holds {path.name} as an evictable cache and cannot forget it. '
                             'Keep shared or irreplaceable data in a new directory instead.')
        now = stamp()
        data = {'version': 1, 'name': path.name, 'kind': kind,
                'regenerable': bool(regenerable), 'purpose': purpose or (old or {}).get('purpose', ''),
                'owner': {'effort': effort or None, 'workspace': str(root) if root else None,
                          'provider': provider, 'session': session, 'label': label},
                'created_at': (old or {}).get('created_at') or now, 'last_use_at': now,
                'last_use_by': {'provider': provider, 'session': session, 'label': label}}
        write_marker(path, data)
    data['janitor'] = register_with_janitor(path, data)
    return data


def touch(path, *, effort=None, provider='', session='', label='') -> dict:
    """Refresh last use; the marker's new mtime also counts as activity in the janitor's idle test.

    With `effort`, refuse a private cache another effort owns rather than keeping it alive.
    """
    path = cache_path(path)
    if not path.is_dir():
        raise CacheError(f'{path} does not exist; claim it first with `effort cache claim`')
    with locked(path):
        data = read_marker(path)
        if not data or data.get('invalid'):
            raise CacheError(f'{path} has no valid owner marker; claim it first with `effort cache claim`')
        if effort and not owned_by(data, effort):
            raise CacheError(f"{path.name} is owned by {data['owner'].get('effort')}, not {effort}")
        data['last_use_at'] = stamp()
        data['last_use_by'] = {'provider': provider, 'session': session, 'label': label}
        write_marker(path, data)
    return data


def janitor_eligible(data: dict) -> bool:
    return data.get('kind') == 'private' and data.get('regenerable') is True and bool((data.get('owner') or {}).get('workspace'))


def janitor_workspace_kind(workspace: Path) -> str | None:
    database = storage_state() / 'registry.sqlite3'
    if not database.is_file():
        return None
    try:
        db = sqlite3.connect(database.resolve().as_uri() + '?mode=ro', uri=True, timeout=3)
        try:
            row = db.execute("SELECT data FROM resources WHERE path=? AND category='workspace'", (str(workspace),)).fetchone()
        finally:
            db.close()
        return json.loads(row[0]).get('kind') if row else None
    except (sqlite3.Error, ValueError, AttributeError):
        return None


def register_with_janitor(path: Path, data: dict) -> dict:
    """Bind a private, regenerable cache to its workspace in agent-storage. Never fatal: the marker stands."""
    if not janitor_eligible(data):
        return {'registered': False, 'reason': 'shared or non-regenerable caches are not handed to the janitor'}
    workspace = Path(data['owner']['workspace'])
    if not workspace.is_dir():
        return {'registered': False, 'reason': f'owning workspace is missing: {workspace}'}
    # Describe the workspace as the janitor already does (its hooks' kind when it knows it), so
    # registering a cache never changes how the janitor treats the workspace itself.
    kind = janitor_workspace_kind(workspace) or ('worktree' if (workspace / '.git').is_file() else 'clone')
    if kind not in ('clone', 'worktree', 'managed', 'primary'):
        kind = 'managed'
    command = storage_cli() + ['register', '--path', str(workspace), '--owner', 'effort',
                               '--kind', kind, '--cache', str(path)]
    try:
        result = subprocess.run(command, capture_output=True, text=True, timeout=60)
    except (OSError, subprocess.SubprocessError) as exc:
        return {'registered': False, 'reason': f'agent-storage unavailable: {exc}; retry with `effort cache sync`'}
    if result.returncode:
        return {'registered': False, 'reason': (result.stderr.strip() or 'agent-storage register failed')
                + '; retry with `effort cache sync` (outside a sandbox that hides ~/.local/state)'}
    return {'registered': True}


def janitor_records() -> dict:
    """Cache paths the janitor knows (read-only). Empty when its state cannot be read."""
    database = storage_state() / 'registry.sqlite3'
    if not database.is_file():
        return {}
    try:
        db = sqlite3.connect(database.resolve().as_uri() + '?mode=ro', uri=True, timeout=3)
        try:
            rows = db.execute("SELECT path, data FROM resources WHERE category='cache'").fetchall()
        finally:
            db.close()
    except sqlite3.Error:
        return {}
    out = {}
    for path, data in rows:
        try:
            out[path] = json.loads(data)
        except ValueError:
            out[path] = {}
    return out


def size_kib(path: Path, timeout=600) -> int | None:
    try:
        result = subprocess.run(['du', '-skx', str(path)], capture_output=True, text=True, timeout=timeout)
        return int(result.stdout.split()[0]) if result.stdout else None
    except (OSError, subprocess.SubprocessError, ValueError):
        return None


def inventory(efforts: dict | None = None, *, sizes=False) -> list[dict]:
    """Every entry under agent/cache with its marker, owner effort state and janitor status."""
    root = cache_root()
    known = janitor_records()
    efforts = efforts or {}
    now = dt.datetime.now(dt.timezone.utc)
    rows = []
    for entry in sorted(root.iterdir()) if root.is_dir() else []:
        if entry.name.startswith('.'):
            continue
        row = {'name': entry.name, 'path': str(entry)}
        if entry.is_symlink() or not entry.is_dir():
            row.update(state='not-a-cache', note='file or symlink; move it out of agent/cache')
        else:
            data = read_marker(entry)
            if data is None:
                row['state'] = 'unclaimed'
            elif data.get('invalid'):
                row['state'] = 'invalid-marker'
            else:
                owner = data.get('owner') or {}
                effort = efforts.get(owner.get('effort')) if owner.get('effort') else None
                last = parse_stamp(data.get('last_use_at'))
                row.update(state=data.get('kind'), regenerable=data.get('regenerable'), owner=owner,
                           purpose=data.get('purpose', ''), last_use_at=data.get('last_use_at'),
                           idle_days=round((now - last).total_seconds() / 86400, 1) if last else None,
                           effort_status=(('archived' if effort.get('archived') else effort.get('status'))
                                          if effort else ('unknown' if owner.get('effort') else None)))
            prefix = str(entry) + '/'
            row['janitor'] = ('registered' if str(entry) in known else
                              'cargo-parts' if any(p.startswith(prefix) for p in known) else 'unknown')
            if row['janitor'] == 'registered' and known[str(entry)].get('shared'):
                row['janitor'] = 'shared'
            row['dir_modified_days'] = round((now.timestamp() - entry.stat().st_mtime) / 86400, 1)
        if sizes:
            row['kib'] = size_kib(entry)
        rows.append(row)
    return rows


def inventory_text(rows: list[dict]) -> str:
    lines = []
    for r in rows:
        size = f" {r['kib'] / 1048576:.1f}G" if r.get('kib') is not None else ''
        if r['state'] in ('private', 'shared'):
            owner = r.get('owner') or {}
            who = owner.get('effort') or 'no effort'
            if r.get('effort_status'):
                who += f" ({r['effort_status']})"
            regen = '' if r.get('regenerable') else ' not-regenerable'
            lines.append(f"{r['name']}{size} [{r['state']}{regen}; janitor {r['janitor']}] owner {who}; "
                         f"last use {r.get('idle_days')}d ago")
        elif r['state'] == 'not-a-cache':
            lines.append(f"{r['name']}{size} [not a cache] {r['note']}")
        else:
            lines.append(f"{r['name']}{size} [{r['state']}; janitor {r.get('janitor')}] "
                         f"top directory modified {r.get('dir_modified_days')}d ago")
    unclaimed = sum(r['state'] in ('unclaimed', 'invalid-marker') for r in rows)
    if unclaimed:
        lines.append(f'\n{unclaimed} entries have no owner marker. `effort cache` never claims or evicts them; '
                     'their owner claims them, or the user decides.')
    return '\n'.join(lines) or 'No caches.'


def sync(efforts: dict) -> list[dict]:
    """Re-register claimed private, regenerable caches whose marker matches a workspace bound to its effort."""
    out = []
    for entry in sorted(cache_root().iterdir()) if cache_root().is_dir() else []:
        if entry.name.startswith('.') or entry.is_symlink() or not entry.is_dir():
            continue
        data = read_marker(entry)
        if not data or data.get('invalid') or not janitor_eligible(data):
            continue
        owner = data['owner']
        effort = efforts.get(owner.get('effort'))
        bound = {str(Path(w).resolve()) for w in (effort or {}).get('workspaces', [])}
        if owner.get('workspace') not in bound:
            out.append({'name': entry.name, 'registered': False,
                        'reason': f"marker names {owner.get('workspace')}, which is not bound to {owner.get('effort')}"})
            continue
        out.append({'name': entry.name, **register_with_janitor(entry, data)})
    return out


# ---------------------------------------------------------------- eviction (janitor front end)

def _sweep(apply: bool) -> dict:
    command = storage_cli() + ['sweep'] + (['--apply'] if apply else [])
    try:
        result = subprocess.run(command, capture_output=True, text=True, timeout=3600)
    except (OSError, subprocess.SubprocessError) as exc:
        raise CacheError(f'agent-storage sweep could not run: {exc}') from exc
    if result.returncode:
        raise CacheError('agent-storage sweep failed: ' + (result.stderr.strip() or f'exit {result.returncode}')
                         + ' (another sweep may be running; the sweep must also see every process, so run it '
                         'outside an agent sandbox)')
    try:
        return json.loads(result.stdout)
    except ValueError as exc:
        raise CacheError('agent-storage sweep returned no report') from exc


def foreign_candidates(report: dict) -> list[dict]:
    """Planned deletions that are not a claimed, private, regenerable cache under agent/cache."""
    root = cache_root()
    out = []
    for item in report.get('candidates', []):
        path = Path(str(item.get('path', '')))
        data = read_marker(path) if path.parent == root and path.is_dir() and not path.is_symlink() else None
        if not (data and not data.get('invalid') and janitor_eligible(data)):
            out.append(item)
    return out


def evict(apply=False) -> dict:
    """Show (or, with apply, run) the janitor pass for agent/cache.

    A dry run is the janitor's `sweep` without --apply: it decides nothing differently, though it
    refreshes the janitor's inventory and writes its report as every sweep does. With apply, a dry
    run comes first. If the janitor would delete anything other than claimed, private, regenerable
    caches under agent/cache (unclaimed Cargo slot parts, shared caches, finished clones, archives),
    apply refuses: those belong to the janitor's own schedule or an explicit `agent-storage sweep --apply`.
    The janitor re-checks leases, open files and working directories immediately before each deletion.
    """
    plan = _sweep(False)
    foreign = foreign_candidates(plan)
    if apply and foreign:
        raise CacheError('Not applying: the janitor pass would also remove entries that are not claimed private '
                         'caches:\n' + '\n'.join(f"  {i.get('path')} ({i.get('reason', '')})" for i in foreign)
                         + '\nThe janitor removes those on its own schedule; run `agent-storage sweep --apply` '
                         'yourself only if you mean the whole pass.')
    report = _sweep(True) if apply else plan
    prefix = str(cache_root()) + '/'
    mine = lambda items: [i for i in items if str(i.get('path', '')).startswith(prefix)]
    return {'apply': apply, 'status': report.get('status', 'ok'),
            'free_bytes_before': report.get('free_bytes_before'), 'free_bytes': report.get('free_bytes'),
            'candidates': report.get('candidates', []), 'removed': report.get('removed', []),
            'preserved': mine(report.get('preserved', [])), 'alerts': report.get('alerts', []),
            'foreign': foreign_candidates(report) if not apply else []}


def evict_text(report: dict) -> str:
    verb = 'Removed' if report['apply'] else 'Would remove'
    items = report['removed'] if report['apply'] else report['candidates']
    lines = [f"{verb} {len(items)} entries"
             + (f" ({sum(i.get('bytes', 0) or 0 for i in items) / GIB:.1f} GiB):" if items else '.')]
    lines += [f"  {i['path']} {(i.get('bytes') or 0) / GIB:.1f} GiB: {i.get('reason', '')}" for i in items]
    if report['preserved']:
        lines.append(f"Kept under agent/cache ({len(report['preserved'])}):")
        lines += [f"  {p['path']}: {p['reason']}" for p in report['preserved']]
    lines += [f'Alert: {a}' for a in report['alerts']]
    if not report['apply']:
        if report['foreign']:
            lines.append(f"{len(report['foreign'])} of these are not claimed private caches, so "
                         '`effort cache evict --apply` would refuse; the janitor removes them on its schedule.')
        lines.append('Dry run. `effort cache evict --apply` runs the janitor pass when it only removes claimed private caches.')
    return '\n'.join(lines)


# ---------------------------------------------------------------- build wrapper

def build(path, command: list[str], *, need_gib=0.0, claim_args: dict | None = None) -> int:
    """Check the floor, claim or touch the cache, run the build, touch again.

    Returns the build's exit code, FLOOR_EXIT when the floor refused it, or 127 when the command is missing.
    """
    if not command:
        raise CacheError('Give the build command after --')
    path = cache_path(path)
    report = space(path, need_gib)
    if not report['ok']:
        print(space_text(report), file=sys.stderr)
        return FLOOR_EXIT
    claim_args = dict(claim_args or {})
    who = {k: claim_args.get(k, '') for k in ('provider', 'session', 'label')}
    effort = claim_args.get('effort')
    data = read_marker(path) if path.is_dir() else None
    if data is None:
        claim(path, **claim_args)
    else:
        touch(path, effort=effort if data.get('kind') == 'private' else None, **who)  # refuses a damaged or foreign marker
    try:
        return subprocess.call(command)
    except FileNotFoundError:
        print(f'effort: command not found: {command[0]}', file=sys.stderr)
        return 127
    finally:
        try:
            touch(path, **who)
        except (CacheError, OSError):
            pass
