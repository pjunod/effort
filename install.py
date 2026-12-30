#!/usr/bin/env python3
"""Install a user-owned launcher and optionally wire both global agent instructions."""

import argparse
import datetime as dt
import hashlib
import json
import os
from pathlib import Path
import shlex
import shutil
import sys

from locations import ROOT, SOURCE, prepare_home
BEGIN = '<!-- shared-effort-registry begin -->'
END = '<!-- shared-effort-registry end -->'
BLOCK = '''<!-- shared-effort-registry begin -->
## Shared effort registry

For multi-session engineering efforts, continuing prior work, and handoff
requests, use the shared Effort registry.
Read `the Effort agent protocol (effort protocol)` and
run `effort resume <id>` before implementation.
Without an ID, try `effort resume --workspace "$PWD"` using that absolute
executable; if there is no unique binding, inspect `effort status` and resolve
the effort explicitly. Create a record for new sustained work from the user's
request; routine small questions and edits do not need one.
Maintain checkpoints after meaningful progress or decisions, and run `effort
handoff` when asked to switch agents. Populate records yourself from the work;
do not make the user maintain registry files. Preserve agreed acceptance
criteria; record authorized scope changes explicitly. Registry completion
and workspace archival are separate operations; preserve active work.
Whenever you need a decision, approval, action or fact from the user, also
record it as one question with `effort ask create` (protocol section 10), and
record decisions you take while the user is away as asks they can review.

At the start of every session, with or without an effort, run
`effort instructions` and follow the user's
standing instructions, paths and credential references it prints. Give a
secret to a program only through its environment (`effort secret run --env
VAR=NAME -- command`) or stdin (`effort secret get NAME | program`), never as
a command-line argument; never print, log or commit it.
<!-- shared-effort-registry end -->
'''


def replacement(old):
    if BEGIN not in old and END not in old:
        return old.rstrip() + '\n\n' + BLOCK
    if old.count(BEGIN) != 1 or old.count(END) != 1 or old.index(BEGIN) > old.index(END):
        raise ValueError('Malformed existing registry block; refusing to modify instructions')
    start = old.index(BEGIN)
    end = old.index(END) + len(END)
    return old[:start] + BLOCK.rstrip('\n') + old[end:]


QUOTA_RESUMED = 'quota_auto_resume_fired|quota_auto_resume_stale'


QUOTA_HOOKS = (('StopFailure', 'rate_limit'), ('Stop', None), ('Notification', QUOTA_RESUMED),
               ('PostToolUse', None), ('UserPromptSubmit', None))  # The last two warn a session whose account is low.


def ours(command, action):
    """Whether a settings command is `<path>/effort quota <action>` (from any launcher path)."""
    try:
        words = shlex.split(command) if isinstance(command, str) else []
    except ValueError:
        return False
    return len(words) == 3 and Path(words[0]).name == 'effort' and words[1:] == ['quota', action]


def quota_view(settings):
    """Only what --claude-quota manages: the status line and the hook events it uses. Never the rest of the
    file, which may hold tokens in its env block."""
    hooks = settings.get('hooks', {})
    return {'statusLine': settings.get('statusLine'), 'hooks': {e: hooks[e] for e, _ in QUOTA_HOOKS if e in hooks}}


def load_settings(old):
    try:
        settings = json.loads(old) if old.strip() else {}
    except ValueError as exc:
        raise ValueError(f'Claude settings are not valid JSON ({exc}); refusing to modify them')
    if not isinstance(settings, dict):
        raise ValueError('Claude settings are not a JSON object; refusing to modify them')
    hooks = settings.get('hooks', {})
    if not isinstance(hooks, dict) or not all(isinstance(hooks.get(e, []), list) for e, _ in QUOTA_HOOKS) or any(
            not isinstance(g, dict) or not isinstance(g.get('hooks', []), list) for e, _ in QUOTA_HOOKS for g in hooks.get(e, [])):
        raise ValueError('Claude settings "hooks" has an unexpected shape; refusing to modify it')
    if 'statusLine' in settings and not isinstance(settings['statusLine'], dict):
        raise ValueError('Claude settings "statusLine" is not an object; refusing to modify it')
    return settings


def strip_quota(settings):
    """Remove effort quota hooks (from any launcher path). Groups without one are left exactly as they were;
    a group, event or hooks object emptied by the removal is dropped."""
    hooks = settings.get('hooks')
    if not hooks:
        return settings
    for event, _ in QUOTA_HOOKS:
        if event not in hooks:
            continue
        changed, kept = False, []
        for group in hooks[event]:
            handlers = [h for h in group.get('hooks', []) if not (isinstance(h, dict) and ours(h.get('command'), 'hook'))]
            if len(handlers) == len(group.get('hooks', [])):
                kept.append(group)
                continue
            changed = True
            if handlers:
                kept.append({**group, 'hooks': handlers})
        if changed:
            if kept:
                hooks[event] = kept
            else:
                del hooks[event]
                if not hooks:
                    del settings['hooks']
                    return settings
    return settings


def claude_quota_settings(old, launcher, replace_statusline=False):
    """Claude Code settings with the quota status line and hooks added; existing settings are kept.

    The status line reports each account's rate_limits; StopFailure rate_limit records a limit hit, and a
    turn that ends normally (Stop) or an auto-resume after a limit clears it. Claude Code runs one status
    line command, so another one is replaced only when asked. Re-running replaces earlier effort quota
    entries, so a moved launcher leaves nothing stale behind."""
    settings = strip_quota(load_settings(old))
    command = shlex.quote(str(launcher))
    current = settings.get('statusLine')
    if current and not ours(current.get('command'), 'statusline') and not replace_statusline:
        raise ValueError(f'Claude Code already runs a status line ({current.get("command")}); '
                         'pass --replace-statusline to use the quota status line instead')
    settings['statusLine'] = {'type': 'command', 'command': f'{command} quota statusline'}
    hooks = settings.setdefault('hooks', {})
    for event, matcher in QUOTA_HOOKS:
        handler = {'type': 'command', 'command': f'{command} quota hook', 'timeout': 5}
        hooks.setdefault(event, []).append({**({'matcher': matcher} if matcher else {}), 'hooks': [handler]})
    return json.dumps(settings, indent=2) + '\n'


def remove_claude_quota(old):
    """Claude Code settings with the effort quota status line and hooks taken out; everything else kept."""
    settings = strip_quota(load_settings(old))
    if ours((settings.get('statusLine') or {}).get('command'), 'statusline'):
        del settings['statusLine']
    return json.dumps(settings, indent=2) + '\n'


def main():
    os.umask(0o077)
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument('--global-instructions', action='store_true')
    p.add_argument('--home', type=Path, default=Path.home(), help=argparse.SUPPRESS)
    p.add_argument('--path-link', type=Path, default=Path.home() / '.local/bin/effort')
    p.add_argument('--backup-root', type=Path, default=ROOT / 'state/efforts/setup-backups', help=argparse.SUPPRESS)
    p.add_argument('--launcher', type=Path, default=ROOT / 'bin/effort', help=argparse.SUPPRESS)
    p.add_argument('--claude-quota', action='store_true',
                   help='Add the quota status line and hooks to ~/.claude/settings.json (effort quota)')
    p.add_argument('--replace-statusline', action='store_true', help='With --claude-quota: replace an existing status line')
    p.add_argument('--remove-claude-quota', action='store_true',
                   help='Take the quota status line and hooks back out of ~/.claude/settings.json')
    p.add_argument('--dry-run', action='store_true')
    args = p.parse_args()
    if not args.dry_run:
        prepare_home()
    if not args.backup_root.resolve().is_relative_to(ROOT):
        p.error('Setup backups must stay in the Effort home')
    launcher = args.launcher
    if not launcher.resolve().is_relative_to(ROOT):
        p.error('Launcher must stay in the Effort home')
    content = ('#!/bin/sh\nexport EFFORT_HOME=' + shlex.quote(str(ROOT))
               + '\nexec ' + shlex.join([sys.executable, '-B', str(SOURCE / 'effort.py')]) + ' "$@"\n')
    # Preflight every target before changing anything.
    if launcher.exists() and launcher.read_text() != content:
        p.error(f'Existing unrelated launcher: {launcher}')
    updates = []
    if args.global_instructions:
        for name in ['.codex/AGENTS.md', '.claude/CLAUDE.md']:
            target = args.home / name
            old = target.read_text() if target.exists() else ''
            updates.append((target, old, replacement(old)))
        link = args.path_link
        if link.exists() or link.is_symlink():
            if not link.is_symlink() or link.resolve() != launcher:
                p.error(f'Existing unrelated executable: {link}')
    instructions = [str(x[0]) for x in updates]
    settings_after = None
    if args.claude_quota and args.remove_claude_quota:
        p.error('Choose --claude-quota or --remove-claude-quota')
    if args.claude_quota or args.remove_claude_quota:
        target = args.home / '.claude/settings.json'
        old = target.read_text() if target.exists() else ''
        try:
            new = remove_claude_quota(old) if args.remove_claude_quota else claude_quota_settings(old, launcher, args.replace_statusline)
        except ValueError as exc:
            p.error(str(exc))
        settings_after = quota_view(json.loads(new))
        if new != old and (target.exists() or not args.remove_claude_quota):
            updates.append((target, old, new))
    plan = {'launcher': str(launcher), 'instructions': instructions,
            'claude_settings': str(args.home / '.claude/settings.json') if settings_after is not None else None,
            'path_link': str(args.path_link) if args.global_instructions else None}
    if args.dry_run:
        if settings_after is not None:
            plan['claude_settings_after'] = settings_after
        print(json.dumps(plan, indent=2))
        return
    launcher.parent.mkdir(parents=True, exist_ok=True)
    if not launcher.exists():
        launcher.write_text(content)
        launcher.chmod(0o755)
    if updates:
        backup = args.backup_root / dt.datetime.now(dt.timezone.utc).strftime('%Y%m%dT%H%M%S%f')
        backup.mkdir(parents=True, mode=0o700)
        receipt = []
        for index, (target, old, new) in enumerate(updates):
            existed = target.exists()
            if existed:
                shutil.copy2(target, backup / (str(index) + '-' + target.name))
            # Files may be compatibility symlinks; preserve the link and update its target.
            destination = target.resolve()
            destination.parent.mkdir(parents=True, exist_ok=True)
            destination.write_text(new)
            receipt.append({'target': str(target), 'existed': existed,
                            'before_sha256': hashlib.sha256(old.encode()).hexdigest(),
                            'after_sha256': hashlib.sha256(new.encode()).hexdigest()})
        if args.global_instructions and not args.path_link.is_symlink():
            args.path_link.parent.mkdir(parents=True, exist_ok=True)
            args.path_link.symlink_to(launcher)
        (backup / 'receipt.json').write_text(json.dumps(receipt, indent=2) + '\n')
        plan['setup_backup'] = str(backup)
    print(json.dumps(plan, indent=2))


if __name__ == '__main__':
    main()
