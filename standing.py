"""Standing context handed to every agent session: instructions, known paths and secret references.

Instructions and paths are plain text. Secret values live in the macOS login Keychain (or a key file the
user already keeps); only their names, purposes and how to load them ever appear in prompts or API
responses. Python standard library only.
"""
import base64
import contextlib
import fcntl
import hashlib
import json
import os
from pathlib import Path
import re
import shutil
import subprocess
import time
import uuid

CATEGORIES = {
    'workflow': 'Workflow, CI/CD and pull requests',
    'models': 'Model usage',
    'storage': 'Repositories and storage',
    'quality': 'Code quality',
    'reporting': 'Status and reporting',
    'general': 'General',
}
SECRET_CATEGORIES = {
    'repo': 'Repository access',
    'cicd': 'CI/CD',
    'appdev': 'App development',
    'ssh': 'SSH keys',
    'other': 'Other',
}
NAME = re.compile(r'^[a-z0-9][a-z0-9._-]{0,63}$')
ENV = re.compile(r'^[A-Z_][A-Z0-9_]{0,63}$')
SERVICE = 'effort-registry'
# The shared registry's own path. Its Keychain scope is derived from this text, not from where the
# directory resolves, so moving state/efforts onto the registry volume keeps every secret reachable.
from locations import DEFAULT_STORE as SHARED_STORE
MAX_TEXT = 20000
MAX_VALUE = 2048  # Bytes of UTF-8. Larger material (private keys, certificates) belongs in a file secret.


class StandingError(Exception):
    pass


def project(doc):
    """Project label for an effort, from its title (shared by the dashboard and the CLI)."""
    text = doc['title'].lower()
    for label, terms in [('Registry', ['registry', 'handoffs and ongoing']),
                         ('Festival Link', ['festival']), ('ROG', ['rog ']),
                         ('ThinkPad', ['thinkpad']), ('Curator', ['curator proposal']),
                         ('Runner', ['runner pr']), ('Research', ['codec', 'offline fel']),
                         ('Infrastructure', ['ci-fleet', 'ci throughput'])]:
        if any(term in text for term in terms):
            return label
    return 'Cinema'


def _text(value, name, limit=MAX_TEXT, required=True):
    if not isinstance(value, str) or (required and not value.strip()):
        raise StandingError(f'{name} must be nonempty text')
    if len(value) > limit:
        raise StandingError(f'{name} is too long (limit {limit} characters)')
    return value.strip()


def _scope(value):
    if value in (None, 'all'):
        return 'all'
    if not isinstance(value, list) or len(value) > 50 or any(not isinstance(x, str) or not x.strip() for x in value):
        raise StandingError('scope must be "all" or a list of project names')
    return sorted({x.strip() for x in value})


def _block(block):
    """A title that only repeats the text's opening (common for pasted notes) is left out."""
    title = block['title'].rstrip('…').strip()
    text = block['text']
    repeats = text.lower().startswith(title.lower()) and (len(text) == len(title) or not text[len(title)].isalnum())
    return text if repeats else f'**{block["title"]}**\n{text}'


def applies(item, project_name):
    """Enabled and in scope. With no project known, only all-project items apply."""
    return item.get('enabled', True) and (item['scope'] == 'all' or (project_name is not None and project_name in item['scope']))


# Keychain -----------------------------------------------------------------------------------------------
class Keychain:
    """Login Keychain generic passwords. Values travel over stdin to `security -i`, never on argv."""

    # `security -w` prints non-ASCII data as hex, indistinguishable from a hex token, so values are stored
    # base64-wrapped (always printable ASCII) and unwrapped on read.
    PREFIX = 'effort1:'
    # `security -i` splits input lines at about 4 KB; a split line would run part of the value as a command
    # and echo it back in an error. MAX_VALUE bytes of UTF-8 encode to well under that.
    TIMEOUT = 20
    NOT_FOUND = 44  # `security` exit status for errSecItemNotFound.

    def __init__(self, account_suffix):
        self.suffix = account_suffix

    def _account(self, name):
        return f'{name}@{self.suffix}'

    def _run(self, argv, **kwargs):
        try:
            return subprocess.run(argv, capture_output=True, text=True, timeout=self.TIMEOUT, **kwargs)
        except (OSError, subprocess.SubprocessError):
            raise StandingError('The login Keychain did not respond; is this Mac unlocked?') from None

    def set(self, name, value):
        encoded = value.encode()
        if len(encoded) > MAX_VALUE:
            raise StandingError(f'Values are limited to {MAX_VALUE} bytes; register larger material as a key file')
        stored = self.PREFIX + base64.b64encode(encoded).decode()
        command = f'add-generic-password -U -s {SERVICE} -a {self._account(name)} -l "Effort registry: {name}" -w {stored}\n'
        result = self._run(['security', '-i'], input=command)
        # Never echo security's output: on failure it can quote the command line, which holds the value.
        if result.returncode != 0 or result.stderr.strip() or 'error' in result.stdout.lower():
            raise StandingError('Could not store the value in the login Keychain (it may be locked, or this process is sandboxed)')

    def get(self, name):
        result = self._run(['security', 'find-generic-password', '-s', SERVICE, '-a', self._account(name), '-w'])
        if result.returncode not in (0, self.NOT_FOUND):
            raise StandingError(f'Could not read {name} from the login Keychain (security exit {result.returncode}); '
                                'it may be locked, or this process is sandboxed. The value may still be stored.')
        if result.returncode != 0:
            raise StandingError(f'No value stored for {name}. Set it in the dashboard (Settings › Secrets) or with `effort secret set {name}`.')
        raw = result.stdout.rstrip('\n')
        if raw.startswith(self.PREFIX):
            return base64.b64decode(raw[len(self.PREFIX):]).decode()
        return raw  # Added by hand in Keychain Access.

    def has(self, name):
        try:
            return self._run(['security', 'find-generic-password', '-s', SERVICE, '-a', self._account(name)]).returncode == 0
        except StandingError:
            return False

    def delete(self, name):
        try:
            self._run(['security', 'delete-generic-password', '-s', SERVICE, '-a', self._account(name)])
        except StandingError:
            pass


class MemoryBackend:
    """In-memory value store for tests."""

    def __init__(self):
        self.values = {}

    def set(self, name, value):
        if len(value.encode()) > MAX_VALUE:
            raise StandingError(f'Values are limited to {MAX_VALUE} bytes; register larger material as a key file')
        self.values[name] = value

    def get(self, name):
        if name not in self.values:
            raise StandingError(f'No value stored for {name}')
        return self.values[name]

    def has(self, name):
        return name in self.values

    def delete(self, name):
        self.values.pop(name, None)


# Store --------------------------------------------------------------------------------------------------
FILES = {'instructions.json': 'blocks', 'paths.json': 'paths', 'secrets.json': 'secrets'}
REQUIRED = {'instructions.json': {'id', 'title', 'category', 'text', 'scope'},
            'paths.json': {'name', 'path', 'scope'},
            'secrets.json': {'name', 'category', 'kind', 'scope'}}


class Standing:
    def __init__(self, directory, backend=None, source='cli'):
        self.directory = Path(directory).expanduser().resolve()
        self.folder = self.directory / 'standing'
        self.source = source  # Recorded in the change log: 'cli', 'dashboard (this Mac)', ...
        # Scope Keychain entries to this registry so test and preview stores never touch the real ones.
        scope = str(SHARED_STORE) if self.directory == SHARED_STORE.resolve() else str(self.directory)
        self.backend = backend or Keychain(hashlib.sha256(scope.encode()).hexdigest()[:10])

    def _read(self, name):
        """The list stored in `name`; a damaged file is reported, never guessed at."""
        try:
            data = json.loads((self.folder / name).read_text())
        except FileNotFoundError:
            return []
        except (OSError, ValueError) as exc:
            raise StandingError(f'{self.folder / name} is unreadable ({exc}); fix or remove it') from None
        rows = data.get(FILES[name]) if isinstance(data, dict) else None
        if not isinstance(rows, list) or any(not isinstance(r, dict) or not REQUIRED[name] <= set(r) for r in rows):
            raise StandingError(f'{self.folder / name} is damaged (unexpected structure); fix or remove it')
        return rows

    @contextlib.contextmanager
    def _locked(self):
        """Serialize read-modify-write between the dashboard and CLI processes."""
        self.folder.mkdir(parents=True, exist_ok=True, mode=0o700)
        fd = os.open(self.folder / '.lock', os.O_RDWR | os.O_CREAT, 0o600)
        try:
            fcntl.flock(fd, fcntl.LOCK_EX)
            yield
        finally:
            fcntl.flock(fd, fcntl.LOCK_UN)
            os.close(fd)

    def _write(self, name, rows, summary):
        """Atomic replace, keeping the previous version and a change-log line for audit."""
        target = self.folder / name
        stamp = time.strftime('%Y%m%dT%H%M%SZ', time.gmtime())
        if target.exists():
            history = self.folder / 'history'
            history.mkdir(exist_ok=True, mode=0o700)
            shutil.copy2(target, history / f'{stamp}-{uuid.uuid4().hex[:6]}-{name}')
            for old in sorted(history.glob(f'*-{name}'))[:-50]:
                old.unlink(missing_ok=True)
        temporary = self.folder / f'.{name}.{uuid.uuid4().hex}.tmp'
        try:
            fd = os.open(temporary, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
            with os.fdopen(fd, 'w') as stream:
                stream.write(json.dumps({FILES[name]: rows}, indent=2, ensure_ascii=False) + '\n')
            os.replace(temporary, target)
        finally:
            temporary.unlink(missing_ok=True)
        fd = os.open(self.folder / 'changes.jsonl', os.O_WRONLY | os.O_CREAT | os.O_APPEND, 0o600)
        with os.fdopen(fd, 'a') as log:
            log.write(json.dumps({'at': time.strftime('%Y-%m-%dT%H:%M:%SZ', time.gmtime()), 'file': name,
                                  'source': self.source, 'summary': summary}, ensure_ascii=False) + '\n')

    def changes(self, limit=20):
        try:
            lines = (self.folder / 'changes.jsonl').read_text().splitlines()[-limit:]
        except FileNotFoundError:
            return []
        out = []
        for line in reversed(lines):
            try:
                out.append(json.loads(line))
            except ValueError:
                continue
        return out

    # Instructions ---------------------------------------------------------------------------------------
    def instructions(self):
        return self._read('instructions.json')

    def save_instructions(self, blocks):
        if not isinstance(blocks, list) or len(blocks) > 100:
            raise StandingError('instructions must be a list of at most 100 blocks')
        clean = []
        for block in blocks:
            if not isinstance(block, dict):
                raise StandingError('Each instruction block must be an object')
            unknown = set(block) - {'id', 'title', 'category', 'text', 'scope', 'enabled'}
            if unknown:
                raise StandingError('Unknown instruction fields: ' + ', '.join(sorted(unknown)))
            if block.get('category', 'general') not in CATEGORIES:
                raise StandingError('Unknown instruction category: ' + str(block.get('category')))
            ident = block.get('id') or 'I-' + uuid.uuid4().hex[:8]
            if not re.fullmatch(r'I-[a-f0-9]{8}', ident):
                raise StandingError('Bad instruction id')
            clean.append({'id': ident, 'title': _text(block.get('title'), 'title', 120),
                          'category': block.get('category', 'general'), 'text': _text(block.get('text'), 'text'),
                          'scope': _scope(block.get('scope')), 'enabled': bool(block.get('enabled', True))})
        with self._locked():
            self._write('instructions.json', clean, f'{len(clean)} instruction block(s) saved')
        return clean

    # Paths ----------------------------------------------------------------------------------------------
    def paths(self):
        return self._read('paths.json')

    def save_paths(self, entries):
        if not isinstance(entries, list) or len(entries) > 100:
            raise StandingError('paths must be a list of at most 100 entries')
        clean, names = [], set()
        for entry in entries:
            if not isinstance(entry, dict) or set(entry) - {'name', 'path', 'description', 'scope', 'enabled'}:
                raise StandingError('Each path needs name, path, description, scope')
            name = _text(entry.get('name'), 'path name', 64).lower()
            if not NAME.match(name) or name in names:
                raise StandingError(f'Path names must be unique lowercase identifiers: {name}')
            names.add(name)
            path = _text(entry.get('path'), 'path', 1024)
            if '\n' in path:
                raise StandingError('A path must be one line')
            clean.append({'name': name, 'path': path, 'description': _text(entry.get('description', ''), 'description', 500, False),
                          'scope': _scope(entry.get('scope')), 'enabled': bool(entry.get('enabled', True))})
        with self._locked():
            self._write('paths.json', clean, f'{len(clean)} path(s) saved')
        return clean

    # Secrets --------------------------------------------------------------------------------------------
    def secrets(self, with_status=True):
        rows = self._read('secrets.json')
        if with_status:
            for row in rows:
                row['has_value'] = Path(row.get('path', '')).expanduser().is_file() if row['kind'] == 'file' else self.backend.has(row['name'])
        return rows

    def save_secret(self, data):
        """Create or update secret metadata; an optional `value` goes straight to the Keychain."""
        if not isinstance(data, dict) or set(data) - {'name', 'category', 'description', 'kind', 'path', 'env', 'scope', 'enabled', 'value'}:
            raise StandingError('Unknown secret fields')
        name = _text(data.get('name'), 'name', 64).lower()
        if not NAME.match(name):
            raise StandingError('Secret names are lowercase letters, digits, dot, dash and underscore')
        if data.get('category', 'other') not in SECRET_CATEGORIES:
            raise StandingError('Unknown secret category')
        kind = data.get('kind', 'value')
        if kind not in ('value', 'file'):
            raise StandingError('kind must be value or file')
        env = data.get('env') or None
        if env is not None and not ENV.match(env):
            raise StandingError('Environment variable names are UPPER_CASE')
        row = {'name': name, 'category': data.get('category', 'other'), 'kind': kind,
               'description': _text(data.get('description', ''), 'description', 500, False),
               'env': env, 'scope': _scope(data.get('scope')), 'enabled': bool(data.get('enabled', True))}
        value = data.get('value')
        if kind == 'file':
            row['path'] = _text(data.get('path'), 'key file path', 1024)
            if value:
                raise StandingError('A file secret stays in its file; give its path instead of a value')
        elif value is not None and not isinstance(value, str):
            raise StandingError('value must be text')
        with self._locked():
            current = self.secrets(with_status=False)
            previous = next((r for r in current if r['name'] == name), None)
            rows = [r for r in current if r['name'] != name]
            if len(rows) >= 100:
                raise StandingError('At most 100 secrets')
            if kind == 'value' and value:
                self.backend.set(name, value)
            if kind == 'file' and previous and previous['kind'] == 'value':
                self.backend.delete(name)  # No stale value left behind to resurface later.
            self._write('secrets.json', rows + [row],
                        f'secret {name} {"added" if previous is None else "updated"}' + (' (new value)' if kind == 'value' and value else ''))
        return dict(row)

    def delete_secret(self, name):
        with self._locked():
            rows = self.secrets(with_status=False)
            row = next((r for r in rows if r['name'] == name), None)
            if row is None:
                raise StandingError(f'Unknown secret: {name}')
            if row['kind'] == 'value':
                self.backend.delete(name)
            self._write('secrets.json', [r for r in rows if r['name'] != name], f'secret {name} deleted')

    def secret_value(self, name):
        row = next((r for r in self.secrets(with_status=False) if r['name'] == name), None)
        if row is None:
            raise StandingError(f'Unknown secret: {name}. List them with `effort secret list`.')
        if row['kind'] == 'file':
            return Path(row['path']).expanduser().read_text().rstrip('\n')
        return self.backend.get(name)

    # Composition ----------------------------------------------------------------------------------------
    def compose(self, project_name=None):
        """The text agents receive. Without a project only all-project items apply. Never contains values."""
        everything = self.instructions() + self.paths() + self.secrets(with_status=False)
        sections = []
        blocks = [b for b in self.instructions() if applies(b, project_name)]
        for key, label in CATEGORIES.items():
            chosen = [b for b in blocks if b['category'] == key]
            if chosen:
                sections.append(f'### {label}\n' + '\n\n'.join(_block(b) for b in chosen))
        paths = [p for p in self.paths() if applies(p, project_name)]
        if paths:
            sections.append('### Paths\n' + '\n'.join(f'- `{p["name"]}`: {p["path"]}' + (f' — {p["description"]}' if p['description'] else '') for p in paths))
        secrets = [s for s in self.secrets(with_status=False) if applies(s, project_name)]
        if secrets:
            lines = []
            for s in secrets:
                if s['kind'] == 'file':
                    how = f'key file `{s["path"]}` (pass the path, e.g. `ssh -i`; do not read it into output)'
                else:
                    how = f'`effort secret run --env {s["env"] or "VAR"}={s["name"]} -- <command>` (the command reads ${s["env"] or "VAR"})'
                lines.append(f'- `{s["name"]}` ({SECRET_CATEGORIES[s["category"]]}): {s["description"] or "no description"}. Load with {how}.')
            sections.append('### Credentials (values are not in this text)\n' + '\n'.join(lines) +
                            '\nHand a value to a program only through its environment (`effort secret run`) or stdin '
                            '(`effort secret get NAME | program --password-stdin`). Never put a value in a command-line '
                            'argument (other processes can read arguments), and never print, log, commit or paste it.')
        skipped = sum(1 for item in everything if item.get('enabled', True) and not applies(item, project_name))
        if skipped and project_name is None:
            sections.append(f'({skipped} more item(s) apply only to specific projects; `effort instructions <effort-id>` '
                            'or `--project NAME` shows them, and `effort resume` includes them for that effort.)')
        if not sections:
            return ''
        return 'Standing instructions from the user (apply to all work in this session):\n\n' + '\n\n'.join(sections)

    def public(self):
        """Everything except values, for the dashboard (owner only)."""
        return {'instructions': self.instructions(), 'paths': self.paths(), 'secrets': self.secrets(),
                'categories': CATEGORIES, 'secret_categories': SECRET_CATEGORIES, 'changes': self.changes()}
