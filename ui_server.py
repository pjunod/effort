"""HTTP dashboard for the effort database: loopback by default, optionally LAN with paired devices."""
from contextlib import closing, redirect_stdout, redirect_stderr
import datetime as dt
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import gzip
import hashlib
import json
import errno
import os
import sys
import time
from pathlib import Path
import re
import sqlite3
import threading
from urllib.parse import parse_qs, urlsplit
import webbrowser

import a2a
import access
import asks
import classification
import effort
import auto_resume
import claude_usage
import codex_usage
import groups
import launch
import history as event_history
import presence
import quota
import records
import rooms
import sessions
import pr_index
import progress
import portfolio
import standing

ASSETS = Path(__file__).resolve().parent / 'ui'
DEFAULT_PORT = 8769
MAX_TEXT = 256 * 1024
CI_FLEET_API = '/api/integrations/ci-fleet'
MAX_FLEET_EFFORT_IDS = 4096
FLEET_REPORT_TTL = 150
LAUNCH_COOLDOWN = 20  # Seconds before the dashboard may start the same effort in a terminal again.
SOURCE_INDEX_ROOT = effort.ROOT / 'receipts/effort-registry'





def handoff_target(doc, labels, accounts):
    """Who a handed-off effort is meant for, so the launcher can open the right app and name the account."""
    cp = doc.get('checkpoint') if isinstance(doc.get('checkpoint'), dict) else {}
    provider = cp.get('to_provider')
    if doc.get('status') != 'handoff' or provider not in ('claude', 'codex'):
        return None
    account = cp.get('to_account')
    quota = (accounts or {}).get(account) if account else None
    return {'provider': 'Claude' if provider == 'claude' else 'Codex', 'account': account,
            'name': effort.account_name(account, labels) if account else None,
            'state': quota['state'] if quota else None, 'available_at': quota.get('available_at') if quota else None,
            'nearly_full': bool(quota) and (quota.get('peak_percent') or 0) >= effort.quota.ROOM_PERCENT}

class Reader:
    def __init__(self, directory):
        self.directory = Path(directory).expanduser().resolve()
        if not effort.ROOT.is_dir() or not effort.on_agent_drive(self.directory):
            raise ValueError('Registry storage must be within EFFORT_HOME')
        self.path = self.directory / 'registry.sqlite3'

    def connection(self):
        connection = sqlite3.connect(self.path.as_uri() + '?mode=ro', uri=True, timeout=5)
        connection.row_factory = sqlite3.Row
        return connection

    def check(self):
        """Raise unless the registry database is there and readable. Opened read-only, so a missing database is an
        error and never an empty new one. Cheap: the full listing takes seconds on a large registry."""
        with closing(self.connection()) as c:
            c.execute('SELECT 1 FROM efforts LIMIT 1').fetchone()

    def all(self):
        with closing(self.connection()) as c:
            c.execute('BEGIN')
            docs = [json.loads(r[0]) for r in c.execute('SELECT document FROM efforts')]
            tags = classification.listing(c)
            all_asks = records.listing(c, 'asks')
            group_docs = [g for g in records.listing(c, 'groups') if g['status'] == 'active']
            actors = {r['effort']: dict(r) for r in c.execute('''
                SELECT e.effort,e.agent,e.session,e.at,e.kind FROM events e
                JOIN (SELECT effort,MAX(sequence) AS seq FROM events
                      WHERE kind NOT IN ('source-import','trace') GROUP BY effort) last ON e.sequence=last.seq
            ''')}
        config = effort.load_config(self.directory)
        hours = config['stale_hours']
        accounts = None
        for doc in docs:
            actor = actors.get(doc['id'])
            imported = actor and actor['kind'] == 'create' and any(
                s.startswith('Inventory goal identity:') for s in doc['decisions'])
            execution = presence.describe(doc, actor, imported)
            if accounts is None and doc.get('status') == 'handoff':
                report = effort.quota_report(self.directory, scan=False)
                accounts = {a['account']: a for a in report.get('accounts') or []}
            mine = [a for a in all_asks if a['effort'] == doc['id']] if effort.live_ask_effort(doc) else []
            doc['classification'] = tags.get(doc['id']) or classification.blank(doc['id'])
            doc['ui'] = {'project': classification.project_label(doc['classification']['project']), 'actor': actor, 'execution': execution,
                         'groups': [{'id': g['id'], 'title': g['title']} for g in groups.for_effort(group_docs, doc['id'])],
                         'asks': {'open': sum(a['status'] == 'open' for a in mine),
                                  'blocking': sum(asks.needs_user(a) for a in mine),
                                  'defaulted': sum(a['status'] == 'defaulted' for a in mine),
                                  'unpicked': sum(asks.unpicked(a) for a in mine)},
                         'activity_at': actor['at'] if actor else doc['created_at'],
                         'launch_workspaces': [p for p in doc['workspaces'] if Path(p).is_absolute() and Path(p).is_dir()],
                         'owner': 'Awaiting continuation' if imported else
                                  (actor['agent'].capitalize() if actor else 'Unassigned'),
                         'handoff_target': handoff_target(doc, config['account_labels'], accounts),
                         'stale_hours': hours,
                         # A live session signal overrides the clock: long turns between checkpoints are not stale.
                         'stale': effort.is_stale(doc, actor['at'] if actor else doc['created_at'], hours)
                                  and execution.get('state') != 'running'}
        return sorted(docs, key=lambda d: d['updated_at'], reverse=True)

    def get(self, effort_id):
        with closing(self.connection()) as c:
            row = c.execute('SELECT document FROM efforts WHERE id=?', (effort_id,)).fetchone()
        if row is None:
            raise KeyError('Effort not found')
        return json.loads(row[0])

    def asks(self):
        with closing(self.connection()) as c:
            return effort.inbox_rows(c)

    def groups(self):
        with closing(self.connection()) as c:
            return {'groups': effort.group_summaries(c, self.directory, records.listing(c, 'groups')),
                    'links': groups.live_links(c), 'link_kinds': groups.LINK_KINDS}

    def progress(self, view):
        with closing(self.connection()) as c:
            c.execute('BEGIN')
            return view(c, progress.utc_now())

    def acceptance(self, effort_id):
        with closing(self.connection()) as c:
            c.execute('BEGIN')
            if c.execute('SELECT 1 FROM efforts WHERE id=?', (effort_id,)).fetchone() is None:
                raise KeyError('Effort not found')
            return list(progress.acceptance_events(c, effort_id))

    def history(self, effort_id, revision=None):
        with closing(self.connection()) as c:
            c.execute('BEGIN')
            if c.execute('SELECT 1 FROM efforts WHERE id=?', (effort_id,)).fetchone() is None:
                raise KeyError('Effort not found')
            if revision is None:
                rows = event_history.events(c, effort_id, limit=100)
            else:
                row = c.execute('SELECT sequence FROM events WHERE effort=? AND revision=?',
                                (effort_id, revision)).fetchone()
                if row is None:
                    raise KeyError('Revision not found')
                rows = event_history.events(c, effort_id, limit=1, before=row[0])
        result = []
        for row in rows:
            event = {k: row[k] for k in ['revision', 'kind', 'at', 'agent', 'session', 'document']}
            doc = json.loads(event.pop('document'))
            event['summary'] = ('Source references linked; owner state preserved.' if event['kind'] == 'source-import' else
                                doc.get('last_trace', {}).get('reason', 'Original effort lineage traced; owner state preserved.') if event['kind'] == 'trace' else
                                'Effort created.' if event['kind'] == 'create' else
                                doc.get('last_scope_change', {}).get('reason', 'Agreed scope updated.') if event['kind'] == 'scope' else
                                doc.get('reopened_reason', 'Effort reopened.') if event['kind'] == 'reopen' else
                                'Completion gates passed; effort marked complete.' if event['kind'] == 'finish' else
                                'Workspace associated with this effort.' if event['kind'] == 'bind' else
                                'Workspace association removed.' if event['kind'] == 'unbind' else
                                'Edited in the dashboard: ' + doc.get('last_edit', {}).get('reason', '') if event['kind'] == 'edit' else
                                'Archived: ' + doc.get('archived', {}).get('reason', '') if event['kind'] == 'archive' else
                                'Restored: ' + doc.get('restored', {}).get('reason', '') if event['kind'] == 'restore' else
                                (doc['evidence'][-1].get('summary', 'Evidence recorded.') if doc['evidence'] else 'Evidence recorded.') if event['kind'] == 'evidence' else
                                f'Check {event["kind"].split("-")[-1]} recorded.' if event['kind'].startswith('check-') else
                                (doc.get('checkpoint') or {}).get('summary', 'Registry state updated.'))
            if revision is not None:
                event['evidence'] = [
                    entry['id'] for entry in reversed(doc['evidence'][-5:])
                ]
            result.append(event)
        return result

    def sources(self, effort_id):
        doc = self.get(effort_id)
        entries = []
        base = SOURCE_INDEX_ROOT
        for decision in doc['decisions']:
            match = re.search(r'^Preserved handoff/source inventory: (.+?\.json)', decision)
            if not match:
                continue
            path = Path(match[1]).resolve()
            if not path.is_relative_to(base) or not path.is_file():
                continue
            manifest = json.loads(path.read_text())
            if not isinstance(manifest, dict) or not isinstance(manifest.get('sources'), list):
                continue
            rows = list(manifest.get('sources', []))
            canonical = manifest.get('canonical_document')
            rows = [r for r in rows if isinstance(r, dict)]
            if isinstance(canonical, dict) and not any(r.get('path') == canonical.get('path') for r in rows):
                rows.insert(0, canonical)
            for row in rows:
                target = Path(row.get('preserved_snapshot', '')).resolve()
                original = Path(row.get('path', '')).resolve()
                key = row.get('sha256', '')
                if (not re.fullmatch('[a-f0-9]{64}', key) or not target.is_relative_to(base)
                        or target.suffix != '.md' or not original.is_relative_to(effort.ROOT)):
                    continue
                entries.append({'key': key, 'title': row.get('title') or original.name,
                                'path': str(original), 'snapshot': str(target),
                                'disposition': row.get('disposition', 'historical source'),
                                'canonical': str(original) == manifest.get('canonical_source')})
        return sorted(entries, key=lambda r: (not r['canonical'], r['path']))

    def source(self, effort_id, key):
        matches = [row for row in self.sources(effort_id) if row['key'] == key]
        if not matches:
            raise KeyError('Source not found in this effort')
        entry = matches[0]
        return {**entry, **self.text(Path(entry['snapshot']))}

    def evidence(self, effort_id, evidence_id):
        doc = self.get(effort_id)
        entry = next((e for e in doc['evidence'] if e['id'] == evidence_id), None)
        if entry is None:
            raise KeyError('Evidence not found')
        if not entry.get('log'):
            return {'text': entry.get('reference', ''), 'truncated': False}
        path = Path(entry['log']).resolve()
        if not path.is_relative_to(self.directory / 'evidence' / effort_id) or path.suffix != '.log':
            raise KeyError('Evidence log is outside this effort')
        return self.text(path)

    @staticmethod
    def text(path):
        with path.open('rb') as f:
            raw = f.read(MAX_TEXT + 1)
        return {'text': raw[:MAX_TEXT].decode(errors='replace'), 'truncated': len(raw) > MAX_TEXT}


SNAPSHOT_FIELDS = ['workspace', 'branch', 'head', 'dirty']
EVIDENCE_HEAVY = {'snapshot', 'after', 'child_identity', 'runner_identity', 'process_group', 'child_pid', 'runner_pid'}


def slim(doc):
    """The dashboard list omits raw git status listings and evidence fingerprints (90%+ of the bytes, never shown)."""
    doc = dict(doc)
    checkpoint = doc.get('checkpoint')
    if checkpoint and checkpoint.get('snapshot'):
        doc['checkpoint'] = {**checkpoint, 'snapshot': {k: checkpoint['snapshot'].get(k) for k in SNAPSHOT_FIELDS}}
        if isinstance(checkpoint.get('synthesized'), dict):  # A synthesized handoff's per-workspace Git facts.
            doc['checkpoint']['synthesized'] = {k: v for k, v in checkpoint['synthesized'].items()
                                                if k not in ('since', 'base_snapshot')}
    doc['evidence'] = [{k: v for k, v in e.items() if k not in EVIDENCE_HEAVY} for e in doc.get('evidence', [])]
    return doc


OP_ID = re.compile(r'^ui-[A-Za-z0-9_-]{8,80}$')
STATIC = {'/': ('index.html', 'text/html; charset=utf-8'),
          '/favicon.png': ('favicon.png', 'image/png'),
          '/app.js': ('app.js', 'text/javascript; charset=utf-8'),
          '/rooms.js': ('rooms.js', 'text/javascript; charset=utf-8'),
          '/theme.js': ('theme.js', 'text/javascript; charset=utf-8'),
          '/launch.js': ('launch.js', 'text/javascript; charset=utf-8'),
          '/view.js': ('view.js', 'text/javascript; charset=utf-8'),
          '/progress.js': ('progress.js', 'text/javascript; charset=utf-8'),
          '/classification.js': ('classification.js', 'text/javascript; charset=utf-8'),
          '/portfolio.js': ('portfolio.js', 'text/javascript; charset=utf-8'),
          '/themes.css': ('themes.css', 'text/css; charset=utf-8'),
          '/style.css': ('style.css', 'text/css; charset=utf-8')}


ADVERTISER = None


def stop_advertising():
    global ADVERTISER
    if ADVERTISER is not None:
        ADVERTISER.terminate()
        try:
            ADVERTISER.wait(timeout=2)
        except Exception:
            ADVERTISER.kill()
        ADVERTISER = None


def restart_process():
    """Re-exec with the same arguments so a changed bind address takes effect (sockets are not inherited)."""
    time.sleep(0.5)
    stop_advertising()  # exec would orphan dns-sd and the new process would publish a duplicate.
    os.execv(sys.executable, [sys.executable] + sys.argv)


class Server(ThreadingHTTPServer):
    daemon_threads = True
    allow_reuse_address = True

    def __init__(self, reader, port=DEFAULT_PORT, host='127.0.0.1', settings=None, restart=None):
        self.reader = reader
        self.access = access.Access(reader.directory)
        self.settings = settings or {**access.DEFAULT_SETTINGS, 'port': port}
        self.restart = restart or restart_process
        self.fleet_report = None
        self.standing_backend = None  # Tests substitute an in-memory store for the login Keychain.
        self.backup_lock = threading.Lock()
        self.launch_lock = threading.Lock()
        self.recent_launches = {}  # effort ID -> when the dashboard last started it in a terminal
        self.backup_pending = threading.Event()
        self.room_stop = threading.Event()
        self.claude_usage = claude_usage.Poller()
        self.codex_usage = claude_usage.Poller(codex_usage.read_home)
        super().__init__((host, port), Handler)

    def advance_asks(self):
        if effort.advance_asks(self.reader.directory):
            self.schedule_backup()

    def room_tick(self):
        """Apply due room timeouts so a room pauses (and tells the user) on time even when nobody is looking at it."""
        try:
            self.advance_asks()
            with sessions.open_store(self.reader.directory, timeout=1) as store:
                rooms.Rooms(store, ask_status=effort.ask_status_reader(self.reader.directory)).refresh_all()
        except (OSError, sqlite3.Error, sessions.SessionError) as exc:
            print(f'WARNING: room timer: {exc}', file=sys.stderr, flush=True)

    def a2a_tick(self):
        """Give registered A2A agents their turns. One at a time: an agent's answer can take a while, and order matters."""
        try:
            with sessions.open_store(self.reader.directory, timeout=1) as store:
                def title(effort_id):
                    try:
                        return self.reader.get(effort_id)['title']
                    except KeyError:
                        return None
                titles = {r[0]: title(r[0]) for r in store.db.execute("SELECT DISTINCT effort FROM rooms WHERE state<>'ended'")} \
                    if store.db.execute("SELECT 1 FROM sqlite_master WHERE name='rooms'").fetchone() else {}
                if titles:
                    a2a.dispatch(store, effort.ask_status_reader(self.reader.directory), titles)
        except (OSError, sqlite3.Error, sessions.SessionError) as exc:
            print(f'WARNING: A2A dispatch: {exc}', file=sys.stderr, flush=True)

    def quota_tick(self):
        """The quota watcher: messages to owner sessions on low accounts and to the user (effort.quota_watch)."""
        if self.reader.directory == effort.DEFAULT_STORE.resolve():
            auto_resume.probe(self.reader.directory)
        with closing(self.reader.connection()) as c:  # After the probe, which can take a while: act on current records.
            docs = [json.loads(r[0]) for r in c.execute('SELECT document FROM efforts')]
        result = effort.quota_watch(self.reader.directory, docs)
        if result['error']:
            print(f'WARNING: quota watch: {result["error"]}', file=sys.stderr, flush=True)

        elif self.reader.directory == effort.DEFAULT_STORE.resolve():
            auto_resume.dispatch(self.reader.directory, docs, effort)

    def claude_usage_tick(self):
        """Read the configured Claude profiles' usage. On its own timer, so a slow reading never delays the watcher."""
        directory = self.reader.directory
        for problem in self.claude_usage.tick(directory, effort.load_config(directory)['claude_profiles']):
            print(f'WARNING: Claude usage: {problem}', file=sys.stderr, flush=True)

    def codex_usage_tick(self):
        """Read live usage only for accounts configured by the operator."""
        directory = self.reader.directory
        if directory == effort.DEFAULT_STORE.resolve():
            for problem in self.codex_usage.tick(directory, effort.load_config(directory)['codex_profiles']):
                print(f'WARNING: Codex usage: {problem}', file=sys.stderr, flush=True)

    def start_room_timer(self, interval=15.0, a2a_interval=3.0, quota_interval=120.0, usage_interval=claude_usage.POLL_SECONDS):
        def loop(every, work):
            while not self.room_stop.wait(every):
                try:
                    work()
                except Exception as exc:  # A timer that dies stops rooms pausing on time and A2A agents answering.
                    print(f'WARNING: {work.__name__}: {type(exc).__name__}: {exc}', file=sys.stderr, flush=True)
        threading.Thread(target=loop, args=(interval, self.room_tick), daemon=True, name='room-timer').start()
        threading.Thread(target=loop, args=(a2a_interval, self.a2a_tick), daemon=True, name='a2a-dispatch').start()
        threading.Thread(target=loop, args=(quota_interval, self.quota_tick), daemon=True, name='quota-watch').start()
        threading.Thread(target=loop, args=(usage_interval, self.claude_usage_tick), daemon=True, name='claude-usage').start()
        threading.Thread(target=loop, args=(usage_interval, self.codex_usage_tick), daemon=True, name='codex-usage').start()

    def schedule_backup(self):
        """Back up after dashboard writes without holding the HTTP response; overlapping writes share one run."""
        self.backup_pending.set()
        if not self.backup_lock.acquire(blocking=False):
            return
        def work():
            try:
                while self.backup_pending.is_set():
                    self.backup_pending.clear()
                    registry = effort.Registry(self.reader.directory)
                    try:
                        registry.backup()
                    except (OSError, sqlite3.Error) as exc:
                        print(f'WARNING: dashboard update committed, but backup failed: {exc}', file=sys.stderr, flush=True)
                    finally:
                        registry.db.close()
            finally:
                self.backup_lock.release()
        threading.Thread(target=work, daemon=True).start()


class Handler(BaseHTTPRequestHandler):
    def log_message(self, format, *args):
        # Avoid putting effort IDs, source paths or query text into long-lived access logs.
        pass

    def send(self, status, content, content_type='application/json; charset=utf-8', cookie=None, etag=None):
        raw = content if isinstance(content, bytes) else json.dumps(content, ensure_ascii=False).encode()
        compress = len(raw) > 1024 and 'gzip' in self.headers.get('Accept-Encoding', '')
        if compress:
            raw = gzip.compress(raw, compresslevel=5)
        self.send_response(status)
        self.send_header('Content-Type', content_type)
        self.send_header('Content-Length', str(len(raw)))
        if etag:
            # Revalidated polling: unchanged data costs a 304 with no body.
            self.send_header('ETag', etag)
            self.send_header('Cache-Control', 'private, no-cache')
        else:
            self.send_header('Cache-Control', 'no-store')
        if compress:
            self.send_header('Content-Encoding', 'gzip')
        self.send_header('Vary', 'Accept-Encoding, Cookie')
        self.send_header('X-Content-Type-Options', 'nosniff')
        self.send_header('X-Frame-Options', 'DENY')
        self.send_header('Referrer-Policy', 'no-referrer')
        self.send_header('Content-Security-Policy', "default-src 'self'; script-src 'self'; style-src 'self'; img-src 'self' data:; connect-src 'self'; frame-ancestors 'none'; base-uri 'none'; form-action 'none'")
        if cookie:
            self.send_header('Set-Cookie', cookie)
        self.end_headers()
        if self.command != 'HEAD':
            self.wfile.write(raw)

    def send_not_modified(self, etag):
        self.send_response(304)
        self.send_header('ETag', etag)
        self.send_header('Cache-Control', 'private, no-cache')
        self.send_header('Vary', 'Accept-Encoding, Cookie')
        self.end_headers()

    # Who is asking -----------------------------------------------------------------------------------
    def host_parts(self):
        host = self.headers.get('Host', '').strip().lower()
        match = re.fullmatch(r'(\[[0-9a-f:]+\]|[a-z0-9.-]+):(\d+)', host)
        return (match[1], int(match[2])) if match else (None, None)

    def valid_host(self):
        """Reject DNS-rebinding: the Host header must name this machine, never an arbitrary domain."""
        name, port = self.host_parts()
        if port != self.server.server_port:
            return False
        names = {'127.0.0.1', 'localhost', '[::1]'}
        if self.server.settings['mode'] == 'lan':
            names |= set(access.local_addresses()) | set(access.machine_names()) | set(self.server.settings['hostnames'])
            names.add(self.connection.getsockname()[0])
        return name in names

    def principal(self):
        """Return (role, device). Loopback is the owner; LAN clients need a paired device token."""
        address = self.client_address[0]
        if access.is_loopback(address):
            return 'owner', None
        if not access.client_allowed(address, self.server.settings):
            return None, None
        token = None
        for part in self.headers.get('Cookie', '').split(';'):
            key, _, value = part.strip().partition('=')
            if key == access.COOKIE:
                token = value
        device = self.server.access.device_for(token)
        return (device['role'], device) if device else ('anonymous', None)

    def gate(self):
        if not self.valid_host():
            self.send(403, {'error': 'This app is available on localhost only.' if self.server.settings['mode'] != 'lan'
                            else 'Unrecognized host name. Add it under Network & access.'})
            return None, None
        role, device = self.principal()
        if role is None:
            self.send(403, {'error': 'This network is not allowed to reach the dashboard.'})
            return None, None
        return role, device

    # Reads -------------------------------------------------------------------------------------------
    def do_HEAD(self):
        self.do_GET()

    def do_GET(self):
        request = urlsplit(self.path)
        path = request.path
        if path == CI_FLEET_API + '/v1':
            return self.ci_fleet_associations()
        role, device = self.gate()
        if role is None:
            return
        query = parse_qs(request.query)
        try:
            if path in STATIC:
                filename, content_type = STATIC[path]
                return self.send(200, (ASSETS / filename).read_bytes(), content_type)
            if path == '/api/session':
                return self.send(200, self.session(role, device))
            if role == 'anonymous':
                return self.send(401, {'error': 'Pair this device to view the registry.', 'pairing': True})
            if path == '/healthz':
                # "Is the right dashboard up on the right registry", asked with short timeouts: it must not cost a listing.
                self.server.reader.check()
                return self.send(200, {'app': 'effort-registry', 'version': effort.VERSION, 'registry': str(self.server.reader.directory)})
            if path == '/api/settings':
                if role != 'owner':
                    return self.send(403, {'error': 'Only this Mac can change network settings.'})
                return self.send(200, self.settings_view())
            if path == '/api/standing':
                if role != 'owner':
                    return self.send(403, {'error': 'Only this Mac (127.0.0.1) can view standing instructions and secrets.'})
                st = standing.Standing(self.server.reader.directory, self.server.standing_backend)
                project_name = query.get('project', [None])[0]
                return self.send(200, {**st.public(), 'text': st.compose(project_name)})
            if path == '/api/pull-requests':
                return self.send(200, pr_index.read(self.server.reader.directory))
            fleet_detail = re.fullmatch(r'/api/efforts/(E-[0-9A-F]{10})/ci-fleet', path)
            if fleet_detail:
                report = self.server.fleet_report
                if report and time.monotonic() - report[0] <= FLEET_REPORT_TTL:
                    rows = [row for row in report[1]['pull_requests'] if fleet_detail[1] in row['efforts']]
                    return self.send(200, {'received_at': report[1]['received_at'], 'pull_requests': rows})
                return self.send(200, {'pull_requests': []})
            if path == '/api/efforts':
                listing = json.dumps([slim(d) for d in self.server.reader.all()], ensure_ascii=False)
                taxonomy = json.dumps(classification.catalog())
                places = json.dumps(self.launch_destinations(role), ensure_ascii=False)
                etag = '"' + hashlib.sha256((listing + taxonomy + places).encode()).hexdigest()[:32] + '"'
                if etag in [t.strip() for t in self.headers.get('If-None-Match', '').split(',')]:
                    return self.send_not_modified(etag)
                body = ('{"efforts": ' + listing + ', "taxonomy": ' + taxonomy + ', "destinations": ' + places
                        + ', "observed_at": ' + json.dumps(effort.now()) + '}').encode()
                return self.send(200, body, etag=etag)
            if path == '/api/progress/metrics':
                keys = {'from': 'first', 'through': 'last', 'project': 'project', 'subsystem': 'subsystem', 'work_type': 'work_type'}
                options = {arg: query[name][0] for name, arg in keys.items() if name in query}
                try:
                    return self.send(200, self.server.reader.progress(lambda db, now: portfolio.snapshot(db, now, **options)))
                except ValueError as exc:
                    return self.send(400, {'error': str(exc)})
            if path == '/api/progress/attention':
                self.server.advance_asks()
                return self.send(200, self.server.reader.progress(progress.attention))
            if path == '/api/progress/portfolio':
                return self.send(200, self.server.reader.progress(progress.flow))
            if path == '/api/asks':
                self.server.advance_asks()
                return self.send(200, {'asks': self.server.reader.asks(), 'kinds': asks.KINDS})
            if path == '/api/groups':
                return self.send(200, self.server.reader.groups())
            if path == '/api/sessions':
                with sessions.open_store(self.server.reader.directory, timeout=2) as store:
                    return self.send(200, {'sessions': store.list(), 'links': store.links(), 'link_kinds': sessions.LINK_KINDS,
                                           'threads': store.thread_counts()})
            if path == '/api/quota':
                # The dashboard is no agent session: no current account, so the suggestion is simply the most headroom.
                directory = self.server.reader.directory
                result = effort.quota_report(directory)
                if not result['error']:
                    result['automatic'] = auto_resume.report(directory)
                return self.send(200, result)
            if path == '/api/a2a/agents':
                with sessions.open_store(self.server.reader.directory, timeout=2) as store:
                    agents = a2a.agents(store)
                    if role != 'owner':  # Where agents live is this Mac's business; paired devices see who they are.
                        agents = [{**a, 'url': None} for a in agents]
                    return self.send(200, {'agents': agents})
            if path == '/api/rooms' or re.fullmatch(r'/api/rooms/R-[0-9A-F]{8}', path):
                return self.send(200, self.room_read(path, query))
            if path in ['/api/messages', '/api/messages/conversation', '/api/messages/map']:
                return self.send(200, self.messages(path, query, role))
            messages = re.fullmatch(r'/api/efforts/(E-[A-Za-z0-9]+)/messages', path)
            if messages:
                self.server.reader.get(messages.group(1))
                with sessions.open_store(self.server.reader.directory, timeout=2) as store:
                    return self.send(200, {'messages': store.thread(messages.group(1)), 'notice': sessions.NOTICE})
            match = re.fullmatch(r'/api/efforts/(E-[A-Za-z0-9]+)/(?P<action>history|acceptance|sources|source|evidence|classification)', path)
            if match:
                effort_id, action = match.group(1), match.group('action')
                reader = self.server.reader
                if action == 'classification':
                    reader.get(effort_id)
                    with closing(reader.connection()) as db:
                        return self.send(200, {'events': classification.history(db, effort_id)})
                if action == 'history':
                    revision = query.get('revision', [None])[0]
                    if revision is not None and not re.fullmatch(r'[1-9][0-9]{0,17}', revision):
                        return self.send(400, {'error': 'Revision must be a positive integer.'})
                    return self.send(200, {'events': reader.history(effort_id, revision)})
                if action == 'acceptance':
                    return self.send(200, {'events': reader.acceptance(effort_id)})
                if action == 'sources':
                    return self.send(200, {'sources': reader.sources(effort_id)})
                if action == 'source':
                    return self.send(200, reader.source(effort_id, query.get('key', [''])[0]))
                return self.send(200, reader.evidence(effort_id, query.get('id', [''])[0]))
            return self.send(404, {'error': 'Not found'})
        except standing.StandingError as exc:
            self.send(500, {'error': str(exc)})
        except sessions.SessionError as exc:
            self.send(400, {'error': str(exc)})
        except KeyError as exc:
            self.send(404, {'error': str(exc).strip("'")})
        except (OSError, sqlite3.Error, ValueError):
            self.send(503, {'error': 'The registry or preserved source is unavailable. Check the external drive and retry.'})

    def ci_fleet_associations(self):
        if not self.valid_host() or not access.client_allowed(self.client_address[0], self.server.settings):
            return self.send(403, {'error': 'This network or host is not allowed to reach Effort.'})
        try:
            if not self.server.access.valid_ci_fleet_key(self.headers.get('Authorization')):
                return self.send(401, {'error': 'A valid CI Fleet integration key is required.'})
            requested = []
            reports = None
            if self.command == 'POST':
                size = int(self.headers.get('Content-Length') or 0)
                if not 0 < size <= 1024 * 1024:
                    return self.send(413, {'error': 'PR effort verification body missing or too large.'})
                try:
                    data = json.loads(self.rfile.read(size))
                except (ValueError, UnicodeError):
                    return self.send(400, {'error': 'Expected JSON.'})
                requested = data.get('efforts') if isinstance(data, dict) else None
                if (not isinstance(requested, list) or len(requested) > MAX_FLEET_EFFORT_IDS
                        or any(not isinstance(id_, str) or not re.fullmatch(r'E-[0-9A-F]{10}', id_) for id_ in requested)):
                    return self.send(400, {'error': 'Expected a list of effort IDs.'})
                reports = data.get('pr_states')
            reader = self.server.reader
            with closing(reader.connection()) as db:
                view = pr_index.fleet_view(reader.directory, db, requested)
            if reports is not None:
                known = set(view['verified_efforts'])
                known.update(id_ for row in view['pull_requests'] for id_ in row['efforts'])
                try:
                    rows = pr_index.fleet_states(reports, view, known)
                except ValueError as error:
                    return self.send(400, {'error': str(error)})
                with self.server.access.lock:
                    if not self.server.access.valid_ci_fleet_key(self.headers.get('Authorization')):
                        return self.send(401, {'error': 'The CI Fleet integration key has changed.'})
                    self.server.fleet_report = (time.monotonic(), {'received_at': effort.now(), 'pull_requests': rows})
            return self.send(200, view)
        except (OSError, sqlite3.Error, ValueError):
            return self.send(503, {'error': 'PR effort associations are temporarily unavailable.'})

    def messages(self, path, query, role):
        """Every conversation, for the user's Messages view. Read-only: looking must never acknowledge a message.

        Direct and broadcast mail was never shown on any device before this view, so paired devices get its metadata
        only; effort threads they could already read in full. The map withholds nothing by role because it carries no
        message text by construction (Store.traffic selects counts, participants and times); anonymous callers are
        still refused with 401 in do_GET like every /api read, and that is the gate the map relies on."""
        def number(name):
            value = query.get(name, [None])[0]
            if value is not None and not re.fullmatch(r'-?[0-9]{1,18}', value):
                raise sessions.SessionError(f'{name} must be a whole number')
            return None if value is None else int(value)
        def withhold(item, kind):
            hidden = role != 'owner' and kind not in ('effort', 'room')  # A room's turns are about its effort, like its thread.
            if hidden:
                item.update({k: None for k in ('subject', 'snippet', 'body') if k in item})
            return hidden
        stale = effort.load_config(self.server.reader.directory)['stale_hours']
        current = dt.datetime.now(dt.timezone.utc)
        gone_before = (current - dt.timedelta(hours=stale)).isoformat(timespec='seconds')
        before, limit = number('before'), number('limit')
        limit = 50 if limit is None else limit
        with sessions.open_store(self.server.reader.directory, timeout=2) as store:
            if path == '/api/messages/map':
                hours = number('hours')
                if hours is not None and not 1 <= hours <= 8760:
                    raise sessions.SessionError('hours must be a whole number from 1 to 8760')
                since = None if hours is None else (current - dt.timedelta(hours=hours)).isoformat(timespec='seconds')
                return {**store.traffic(gone_before, since), 'hours': hours, 'since': since, 'stale_hours': stale, 'notice': sessions.NOTICE}
            if path == '/api/messages':
                result = store.conversations(gone_before, before, limit, query.get('only', [None])[0], query.get('session', [None])[0])
                for entry in result['conversations']:
                    entry['withheld'] = withhold(entry['last'], entry['kind'])
                summary = store.delivery_summary(gone_before, (current - dt.timedelta(hours=24)).isoformat(timespec='seconds'))
                return {**result, 'summary': summary, 'stale_hours': stale, 'notice': sessions.NOTICE}
            result = store.conversation(query.get('id', [''])[0], gone_before, before, limit)
            kind = result['conversation']['kind']
            result['conversation']['withheld'] = withhold({}, kind)
            for message in result['messages']:
                message['withheld'] = withhold(message, kind)
            return {**result, 'notice': sessions.NOTICE}

    def room_hub(self, store):
        return rooms.Rooms(store, ask_status=effort.ask_status_reader(self.server.reader.directory))

    def room_read(self, path, query):
        """Rooms for the dashboard. Rooms are about an effort, so paired devices see them as they see effort threads."""
        with sessions.open_store(self.server.reader.directory, timeout=2) as store:
            hub = self.room_hub(store)
            if path == '/api/rooms':
                listing = []
                for room in hub.list():
                    view = hub.view(room['id'], after=10 ** 12)  # Roster and budget only; no events.
                    listing.append({**{k: room[k] for k in ('id', 'effort', 'title', 'state', 'pause_reason', 'floor', 'opened_by', 'opened_at', 'ended_at', 'turns', 'version')},
                                    'members': len([m for m in room['members'] if not m['left_at']]), 'budget': view['budget'],
                                    'roster': view['roster']})
                return {'rooms': listing, 'parts': rooms.PARTS, 'floor_modes': rooms.FLOOR_MODES, 'policy': rooms.DEFAULT_POLICY}
            after = query.get('after', ['0'])[0]
            if not re.fullmatch(r'[0-9]{1,12}', after):
                raise sessions.SessionError('after must be a whole number')
            return {**hub.view(path.rsplit('/', 1)[1], int(after)), 'notice': sessions.NOTICE}

    def write_rooms(self, match, data, device):
        """The user moderating from the dashboard. Loopback is the owner, so this is coordination, not proof the user acted."""
        who = 'dashboard:' + (device['name'] if device else 'this-mac')
        actor = rooms.Actor.user(who)
        directory = self.server.reader.directory
        with sessions.open_store(directory, timeout=2) as store:
            hub = self.room_hub(store)
            room_id, action = match.group('room'), match.group('action')
            if room_id is None:
                effort.keys(data, ['effort', 'title', 'members', 'listeners', 'policy'], 'room')
                try:
                    self.server.reader.get(data.get('effort'))
                except KeyError:
                    raise access.AccessError('Effort not found', 404) from None
                members, listeners = data.get('members') or [], data.get('listeners') or []
                if not isinstance(members, list) or not isinstance(listeners, list):
                    raise access.AccessError('members and listeners are lists of sessions')
                room = hub.open(actor, data['effort'], data.get('title'), [store.resolve(k) for k in members], data.get('policy') or {},
                                [store.resolve(k) for k in listeners])
                return self.send(200, hub.view(room['id']))
            fields = {'say': ['body', 'part'], 'pause': ['reason'], 'resume': [], 'floor': ['holder'], 'policy': ['changes'],
                      'pin': ['message', 'on'], 'summarize': ['writer'], 'end': ['summary'], 'invite': ['session', 'role']}[action]
            effort.keys(data, fields, 'room ' + action)
            if action == 'say':
                hub.say(actor, room_id, data.get('body'), data.get('part') or 'comment')
            elif action == 'pause':
                hub.pause(actor, room_id, data.get('reason'))
            elif action == 'resume':
                hub.resume(actor, room_id)
            elif action == 'floor':
                holder = data.get('holder')
                hub.set_floor(actor, room_id, rooms.USER if holder == 'user' else None if holder in (None, '', 'release') else store.resolve(holder))
            elif action == 'policy':
                if not isinstance(data.get('changes'), dict):
                    raise access.AccessError('changes must be an object of policy settings')
                hub.set_policy(actor, room_id, data['changes'])
            elif action == 'pin':
                message = data.get('message')
                if not isinstance(message, int) or isinstance(message, bool):
                    raise access.AccessError('message must be a message number')
                hub.pin(actor, room_id, message, on=data.get('on', True) is not False)
            elif action == 'summarize':
                hub.request_summary(actor, room_id, store.resolve(data['writer']) if data.get('writer') else None)
            elif action == 'end':
                hub.end(actor, room_id, data.get('summary'))
            else:
                hub.invite(actor, room_id, store.resolve(data.get('session')), data.get('role') or 'speaker')
            return self.send(200, hub.view(room_id))

    def session(self, role, device):
        settings = self.server.settings
        return {'role': role, 'device': {'id': device['id'], 'name': device['name']} if device else None,
                'can_edit': role in ['owner', 'editor'], 'mode': settings['mode']}

    def start_sessions(self, data):
        """Open a terminal session per effort. The client names a destination and efforts; the command, prompt and
        profile come from this Mac's own records, and a folder must be one of the effort's workspaces."""
        effort.keys(data, ['destination', 'efforts'], 'launch')
        directory = self.server.reader.directory
        destination = next((d for d in launch.destinations(effort.load_config(directory))
                            if d['id'] == data.get('destination') and d['place'] == 'cli'), None)
        if not destination:
            raise access.AccessError('That account can no longer be started in a terminal. Reload and choose again.')
        wanted = data.get('efforts')
        if not isinstance(wanted, list) or not all(isinstance(w, dict) and isinstance(w.get('id'), str) for w in wanted):
            raise access.AccessError('A list of efforts is required')
        if len({w['id'] for w in wanted}) != len(wanted):
            raise access.AccessError('Each effort can be started once')
        if not 0 < len(wanted) <= launch.MAX_LAUNCHES:
            raise access.AccessError(f'Continue between 1 and {launch.MAX_LAUNCHES} efforts at a time')
        # One effort's problem is that effort's result: the others still start.
        refused, items = {}, []
        now = time.monotonic()
        with self.server.launch_lock:
            recent = self.server.recent_launches
            for key in [k for k, at in recent.items() if now - at > LAUNCH_COOLDOWN]:
                del recent[key]
            for w in wanted:
                effort.keys(w, ['id', 'folder'], 'launch effort')
                try:
                    doc = self.server.reader.get(w['id'])
                    folder = effort.launch_folder(doc, w.get('folder'))
                except KeyError:
                    refused[w['id']] = 'Effort not found'
                    continue
                except effort.RegistryError as exc:
                    refused[w['id']] = str(exc)
                    continue
                if w['id'] in recent:
                    # A second click, or a second tab, must not open every window again.
                    refused[w['id']] = 'Started a moment ago. Check the terminal windows before starting it again.'
                    continue
                recent[w['id']] = now
                items.append((doc, folder))
        results = []
        try:
            results = effort.start_sessions(directory, destination, items) if items else []
        finally:
            started = {r['id'] for r in results if r['started']}
            with self.server.launch_lock:
                for d, _ in items:
                    if d['id'] not in started:
                        self.server.recent_launches.pop(d['id'], None)  # Nothing opened, so it can be tried again at once.
        done = {r['id']: r for r in results}
        return {'results': [done.get(w['id']) or {'id': w['id'], 'folder': None, 'started': False, 'error': refused[w['id']]}
                            for w in wanted]}

    def launch_destinations(self, role):
        """What the dashboard offers. Paired devices get only desktop links: a terminal opens on this Mac."""
        config = effort.load_config(self.server.reader.directory)
        return [{k: d[k] for k in ('id', 'provider', 'place', 'account', 'name', 'marked')}
                for d in launch.destinations(config) if role == 'owner' or d['place'] == 'desktop']

    def account_choices(self):
        config = effort.load_config(self.server.reader.directory)
        signed_in = {quota.profile_account(p) for p in config['claude_profiles']} - {None}
        known = {k for k in config['account_labels'] if k.startswith('claude:')} | signed_in
        return [{'account': a, 'name': effort.account_name(a, config['account_labels']), 'terminal': a in signed_in} for a in sorted(known)]

    def settings_view(self):
        settings = self.server.access.settings()
        port = self.server.server_port
        urls = ([f'http://{a}:{port}/' for a in access.local_addresses()] +
                [f'http://{n}:{port}/' for n in access.machine_names() if n.endswith('.local')] +
                [f'http://{n}:{port}/' for n in settings['hostnames']]) if self.server.settings['mode'] == 'lan' else []
        report = self.server.fleet_report
        return {'registry': effort.load_config(self.server.reader.directory), 'accounts': self.account_choices(), 'saved': settings, 'running': {'mode': self.server.settings['mode'], 'port': port, 'address': self.server.server_address[0]},
                'urls': urls, 'addresses': access.local_addresses(), 'devices': self.server.access.public_devices(),
                'ci_fleet_configured': self.server.access.ci_fleet_key_configured(),
                'ci_fleet_last_seen': report[1]['received_at'] if report else None}

    # Writes ------------------------------------------------------------------------------------------
    def body(self):
        """Writes need JSON, a custom header (forces a CORS preflight we never grant) and a same-origin Origin."""
        if self.headers.get('X-Effort-Request') != '1':
            raise access.AccessError('Missing request header', 403)
        if not self.headers.get('Content-Type', '').startswith('application/json'):
            raise access.AccessError('Expected JSON', 415)
        origin = self.headers.get('Origin')
        if origin and origin.lower() != 'http://' + self.headers.get('Host', '').lower():
            raise access.AccessError('Cross-origin request refused', 403)
        length = int(self.headers.get('Content-Length') or 0)
        if not 0 < length <= 256 * 1024:
            raise access.AccessError('Request body missing or too large', 413)
        data = json.loads(self.rfile.read(length))
        if not isinstance(data, dict):
            raise access.AccessError('Expected a JSON object')
        return data

    def do_POST(self):
        request = urlsplit(self.path)
        path = request.path
        if path == CI_FLEET_API + '/v1':
            return self.ci_fleet_associations()
        effort_match = re.fullmatch(r'/api/efforts/(E-[A-Za-z0-9]+)/(edit|archive|restore|delete)', path)
        device_match = re.fullmatch(r'/api/devices/(D-[a-f0-9]{10})/(role|revoke)', path)
        standing_match = re.fullmatch(r'/api/standing/(instructions|paths|secrets|secrets/(?P<name>[a-z0-9][a-z0-9._-]{0,63})/delete)', path)
        message_match = re.fullmatch(r'/api/efforts/(E-[A-Za-z0-9]+)/messages', path)
        link_match = re.fullmatch(r'/api/sessions/(links|label|links/(?P<link>[0-9]{1,9})/delete)', path)
        agent_match = re.fullmatch(r'/api/a2a/agents(?:/(?P<key>a2a:[0-9a-f]{16})/delete)?', path)
        room_match = re.fullmatch(r'/api/rooms(?:/(?P<room>R-[0-9A-F]{8})/(?P<action>say|pause|resume|floor|policy|pin|summarize|end|invite))?', path)
        record_match = (re.fullmatch(r'/api/asks/(?P<ask>A-[0-9A-F]{8})/answer', path)
                        or re.fullmatch(r'/api/groups(?:/(?P<group>G-[0-9A-F]{8})/(?P<action>edit|add|remove|archive|restore))?', path)
                        or re.fullmatch(r'/api/effort-children/(?P<parent>E-[0-9A-F]{10})', path)
                        or re.fullmatch(r'/api/effort-links(?:/(?P<link>[0-9]{1,9})/delete)?', path))
        record_kind = path.split('/')[2] if record_match else None
        ci_fleet_key = path in [CI_FLEET_API + '/rotate', CI_FLEET_API + '/revoke']
        if not (effort_match or device_match or standing_match or message_match or link_match or record_match or room_match or agent_match or ci_fleet_key
                or path in ['/api/pair', '/api/pairing', '/api/settings', '/api/config', '/api/classification', '/api/launch']):
            return self.send(405, {'error': 'Not a writable resource.'})
        role, device = self.gate()
        if role is None:
            return
        if role != 'owner' and (standing_match or device_match or ci_fleet_key or agent_match or path in ['/api/pairing', '/api/settings', '/api/launch']):
            # Refuse before reading the body: a secret value from a non-owner must not even be parsed.
            return self.send(403, {'error': 'Only this Mac (127.0.0.1) can start sessions or change settings, instructions or secrets.'})
        try:
            data = self.body()
            if path == '/api/pair':
                if role == 'owner':
                    raise access.AccessError('This Mac does not need pairing.')
                token, paired = self.server.access.pair(data.get('code'), data.get('name'))
                cookie = f'{access.COOKIE}={token}; Path=/; HttpOnly; SameSite=Strict; Max-Age=31536000'
                return self.send(200, {'device': paired}, cookie=cookie)
            if role in ['anonymous', 'viewer']:
                raise access.AccessError('This device can view but not change the registry.' if role == 'viewer' else 'Pair this device first.', 403)
            if path == '/api/classification':
                effort.keys(data, ['op', 'updates'], 'classification')
                operation = data.get('op')
                if not isinstance(operation, str) or not OP_ID.fullmatch(operation):
                    raise access.AccessError('A ui- operation ID is required')
                session = 'dashboard:' + (device['name'] if device else 'this-mac')
                registry = effort.Registry(self.server.reader.directory)
                with closing(registry.db) as db:
                    result = classification.apply(db, data.get('updates'), 'human', session, operation)
                if result['classifications'] and not result['replayed']:
                    self.server.schedule_backup()
                return self.send(200, result)
            if effort_match:
                return self.write_effort(effort_match.group(1), effort_match.group(2), data, device)
            if message_match or link_match:
                return self.write_sessions(message_match, link_match, data, device)
            if room_match:
                return self.write_rooms(room_match, data, device)
            if agent_match:
                # Owner only (checked above): registering an agent is consent to send it room turns.
                with sessions.open_store(self.server.reader.directory, timeout=2) as store:
                    if agent_match.group('key'):
                        effort.keys(data, [], 'agent removal')
                        a2a.remove(store, agent_match.group('key'))
                    else:
                        effort.keys(data, ['url', 'name'], 'agent')
                        a2a.register(store, data.get('url'), 'dashboard:this-mac', data.get('name'))
                    return self.send(200, {'agents': a2a.agents(store)})
            if record_match:
                return self.write_records(record_kind, record_match.groupdict(), data, device)
            if role != 'owner':
                raise access.AccessError('Only this Mac (127.0.0.1) can change settings, instructions or secrets.', 403)
            if standing_match:
                return self.write_standing(standing_match, data)
            if path == '/api/config':
                effort.keys(data, ['stale_hours', 'user_names', 'claude_desktop_account', 'claude_cli_account'], 'config')
                if role != 'owner' and ('claude_desktop_account' in data or 'claude_cli_account' in data):
                    # The marks decide which account this Mac's next sessions spend.
                    raise access.AccessError('Only this Mac (127.0.0.1) can mark the Claude accounts.', 403)
                return self.send(200, effort.save_config(self.server.reader.directory, data.get('stale_hours'), data.get('user_names'),
                                                         desktop_account=data.get('claude_desktop_account'),
                                                         cli_account=data.get('claude_cli_account')))
            if path == '/api/launch':
                return self.send(200, self.start_sessions(data))
            if ci_fleet_key:
                effort.keys(data, [], 'ci-fleet integration key')
                result = self.server.access.change_ci_fleet_key(path.endswith('/revoke'))
                self.server.fleet_report = None
                return self.send(200, result)
            if path == '/api/pairing':
                return self.send(200, self.server.access.create_code(data.get('role', 'viewer')))
            if device_match:
                self.server.access.update_device(device_match.group(1), role=data.get('role'), revoke=device_match.group(2) == 'revoke')
                return self.send(200, {'devices': self.server.access.public_devices()})
            settings = self.server.access.save_settings(data)
            restart = settings['mode'] != self.server.settings['mode'] or settings['port'] != self.server.server_port
            self.send(200, {'saved': settings, 'restart': restart,
                            'url': f'http://127.0.0.1:{settings["port"]}/'})
            if restart:
                threading.Thread(target=self.server.restart, daemon=True).start()
        except access.AccessError as exc:
            self.send(exc.status, {'error': str(exc)})
        except classification.ClassificationError as exc:
            message = str(exc)
            self.send(409 if message.startswith('Stale') else 404 if message.startswith('Effort not found') else 400,
                      {'error': message})
        except (ValueError, json.JSONDecodeError):
            self.send(400, {'error': 'Malformed request.'})
        except standing.StandingError as exc:
            self.send(400, {'error': str(exc)})
        except sessions.SessionError as exc:
            self.send(400, {'error': str(exc)})
        except records.RecordError as exc:
            message = str(exc)
            self.send(409 if message.startswith('Stale') else 404 if message.startswith('Unknown') else 400, {'error': message})
        except effort.RegistryError as exc:
            message = str(exc)
            status = 409 if message.startswith(('Stale revision', 'Effort changed')) else 404 if message.startswith('Unknown effort') else 400
            self.send(status, {'error': message})
        except (OSError, sqlite3.Error):
            self.send(503, {'error': 'The registry is unavailable. Check the external drive and retry.'})

    def write_standing(self, match, data):
        st = standing.Standing(self.server.reader.directory, self.server.standing_backend, source='dashboard (this Mac)')
        kind = match.group(1)
        if kind == 'instructions':
            st.save_instructions(data.get('blocks'))
        elif kind == 'paths':
            st.save_paths(data.get('paths'))
        elif kind == 'secrets':
            st.save_secret(data)  # A value goes to the Keychain and is never echoed back.
        else:
            st.delete_secret(match.group('name'))
        return self.send(200, {**st.public(), 'text': st.compose(None)})

    def write_sessions(self, message_match, link_match, data, device):
        """Messages and links from a person in the dashboard; sessions themselves write through the CLI."""
        who = device['name'] if device else 'this Mac'
        with sessions.open_store(self.server.reader.directory, timeout=2) as store:
            if message_match:
                effort_id = message_match.group(1)
                try:
                    doc = self.server.reader.get(effort_id)
                except KeyError:
                    raise access.AccessError('Effort not found', 404) from None
                if doc['status'] == 'complete':
                    raise access.AccessError('Reopen this effort before messaging it.', 409)
                effort.keys(data, ['body', 'subject', 'to_session', 'reply_to'], 'message')
                reply_to = data.get('reply_to')
                if reply_to is not None and (not isinstance(reply_to, int) or isinstance(reply_to, bool)):
                    raise access.AccessError('reply_to must be a message number')
                if data.get('to_session'):
                    to_kind, to_value = 'session', store.resolve(data['to_session'])
                else:
                    to_kind, to_value = 'effort', effort_id
                message_id = store.send('user', 'user', True, to_kind, to_value, data.get('body'), subject=data.get('subject'),
                                        effort=effort_id, reply_to=reply_to, sender_label=who)
                return self.send(200, {'id': message_id, 'messages': store.thread(effort_id)})
            kind = link_match.group(1)
            if kind == 'label':
                effort.keys(data, ['session', 'label'], 'label')
                store.set_label(store.resolve(data.get('session')), data.get('label'))
            elif kind == 'links':
                effort.keys(data, ['source', 'target', 'kind', 'note'], 'link')
                store.link(store.resolve(data.get('source')), store.resolve(data.get('target')), data.get('kind'),
                           data.get('note'), by='user:' + who)
            else:
                store.unlink(int(link_match.group('link')))
            return self.send(200, {'sessions': store.list(), 'links': store.links()})

    def write_records(self, kind, names, data, device):
        """Answers (kind asks), groups and effort links from a person in the dashboard."""
        where = 'dashboard:' + (device['name'] if device else 'this-mac')
        actor = {'provider': 'human', 'key': None, 'label': where}
        registry = effort.Registry(self.server.reader.directory)
        try:
            if kind == 'effort-children':
                effort.keys(data, ['expected_links', 'children'], 'children')
                effort.write_children(registry, names['parent'], data.get('expected_links'), data.get('children'), 'user:' + where)
                self.server.schedule_backup()
                return self.send(200, self.server.reader.groups())
            if kind == 'effort-links':
                if names.get('link'):
                    effort.delete_link(registry, int(names['link']), 'user:' + where)
                else:
                    effort.keys(data, ['source', 'target', 'kind', 'note'], 'link')
                    effort.write_link(registry, data.get('source'), data.get('target'), data.get('kind'), data.get('note'), 'user:' + where)
                self.server.schedule_backup()
                return self.send(200, self.server.reader.groups())
            operation = data.get('op')
            if not isinstance(operation, str) or not OP_ID.match(operation):
                raise access.AccessError('A ui- operation ID is required')
            revision = data.get('revision')
            changes = data.get('data')
            if not isinstance(changes, dict):
                raise access.AccessError('data must be an object')
            if kind == 'asks':
                if not isinstance(revision, int) or isinstance(revision, bool):
                    raise access.AccessError('The revision you answered is required')
                result, replayed = effort.answer_ask(registry, names['ask'], revision, operation, changes, where)
                self.server.schedule_backup()
                return self.send(200, {'ask': result['ask'], 'replayed': replayed})
            action = names.get('action')
            if action is None:
                group_id = groups.new_id()
                result, replayed = records.mutate(registry, 'groups', None, 'create', changes, None, operation, actor,
                                                  lambda _, db: groups.create(group_id, changes, actor, db, records.listing(db, 'groups')))
            else:
                if not isinstance(revision, int) or isinstance(revision, bool):
                    raise access.AccessError('The revision you edited is required')

                def change(doc, db):
                    if action == 'edit':
                        return groups.edit(doc, changes)
                    if action in ['add', 'remove']:
                        effort.keys(changes, ['efforts'], action)
                        ids = changes.get('efforts')
                        return groups.members(doc, ids if action == 'add' else [], ids if action == 'remove' else [], actor, db)
                    return groups.archive(doc, changes, action == 'archive')
                result, replayed = records.mutate(registry, 'groups', names['group'], action, changes, revision, operation, actor, change)
            self.server.schedule_backup()
            return self.send(200, {'group': result['group'], 'replayed': replayed, **self.server.reader.groups()})
        finally:
            registry.db.close()

    def write_effort(self, effort_id, action, data, device):
        operation = data.get('op')
        if not isinstance(operation, str) or not OP_ID.match(operation):
            raise access.AccessError('A ui- operation ID is required')
        revision = data.get('revision')
        if not isinstance(revision, int) or isinstance(revision, bool):
            raise access.AccessError('The revision you edited is required')
        changes = data.get('data')
        if not isinstance(changes, dict):
            raise access.AccessError('data must be an object')
        session = 'dashboard:' + (device['name'] if device else 'this-mac')
        registry = effort.Registry(self.server.reader.directory)
        try:
            if action == 'delete':
                effort.keys(changes, ['reason', 'confirm'], 'delete')
                if changes.get('confirm') != effort_id:
                    raise access.AccessError('Type the effort ID to confirm permanent deletion')
                result, replayed = registry.delete(effort_id, revision, operation, 'human', session, changes.get('reason'))
                return self.send(200, {**result, 'replayed': replayed})
            if action == 'edit':
                change = lambda doc: effort.edit_document(doc, changes)
            else:
                change = lambda doc: effort.archive_document(doc, changes, action == 'archive')
            result, replayed = registry.mutate(effort_id, action, {'data': changes, 'workspace': None}, revision,
                                               operation, 'human', session, change, backup=False)
            if not replayed:
                self.server.schedule_backup()
            return self.send(200, {'effort': result['effort'], 'replayed': replayed})
        finally:
            registry.db.close()

    def do_DELETE(self):
        self.send(405, {'error': 'Use the dashboard actions to change the registry.'})

    do_PUT = do_PATCH = do_DELETE


def run(directory, port=None, open_browser=True, log_file=None):
    if log_file:
        log = Path(log_file).expanduser().resolve()
        if not effort.ROOT.is_dir() or not effort.on_agent_drive(log):
            raise ValueError('Dashboard logs must stay within EFFORT_HOME')
        log.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
        with log.open('a', buffering=1) as stream, redirect_stdout(stream), redirect_stderr(stream):
            try:
                return run(directory, port, open_browser)
            except (OSError, ValueError, sqlite3.Error) as exc:
                print('effort ui: ' + str(exc), flush=True)
                return 2
    reader = Reader(directory)
    reader.all()  # Fail clearly rather than creating an empty or second database, and before serving a registry that cannot be listed.
    settings = access.Access(reader.directory).settings()
    if port is not None:
        settings['port'] = port  # An explicit --port overrides the saved port for this run.
    port = settings['port']
    if not 1 <= port <= 65535:
        raise ValueError('UI port must be between 1 and 65535')
    url = f'http://127.0.0.1:{port}/'
    try:
        server = Server(reader, port, access.bind_address(settings), settings)
    except OSError as exc:
        if exc.errno != errno.EADDRINUSE:
            raise ValueError('Cannot listen: ' + str(exc)) from exc
        # A subsequent `effort ui` opens the already installed server.
        import urllib.request
        try:
            with urllib.request.urlopen(url + 'healthz', timeout=2) as response:
                health = json.load(response)
            if health.get('app') != 'effort-registry' or health.get('registry') != str(reader.directory):
                raise ValueError('UI port is occupied by a different application')
        except (OSError, ValueError) as exc:
            raise ValueError('UI port is occupied; choose --port or inspect the existing service') from exc
        if open_browser:
            webbrowser.open(url)
        print(url, flush=True)
        return 0
    lan = settings['mode'] == 'lan'
    print(f'Effort registry: {url}' + (f' (LAN: {", ".join(access.local_addresses())} port {port})' if lan else ''), flush=True)
    if open_browser:
        threading.Timer(0.2, lambda: webbrowser.open(url)).start()
    global ADVERTISER
    if lan:
        ADVERTISER = access.advertise(port)
    server.start_room_timer()
    if threading.current_thread() is threading.main_thread():
        import signal
        # launchd stops the service with SIGTERM; exit through `finally` so dns-sd is not orphaned.
        signal.signal(signal.SIGTERM, lambda *_: sys.exit(0))
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        stop_advertising()
        server.server_close()
    return 0
