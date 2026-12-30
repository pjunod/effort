"""Timestamped PR-to-effort audit snapshots; no forge credentials in the server."""
import json
import datetime as dt
import fcntl
import os
from pathlib import Path
import re
import uuid
from urllib.parse import urlsplit


def validate(data, known_ids):
    if not isinstance(data, dict) or not isinstance(data.get('observed_at'), str):
        raise ValueError('PR index requires an observation time')
    if dt.datetime.fromisoformat(data['observed_at'].replace('Z', '+00:00')).tzinfo is None:
        raise ValueError('PR observation time requires a timezone')
    if not isinstance(data.get('coverage'), list) or not isinstance(data.get('pull_requests'), list):
        raise ValueError('PR index requires coverage and pull_requests lists')
    urls = set()
    for item in data['pull_requests']:
        if not isinstance(item, dict): raise ValueError('Invalid PR entry')
        url = urlsplit(item.get('url', ''))
        if not ((url.scheme == 'https' and url.netloc == 'github.com') or
                (url.scheme == 'https' and url.netloc and not url.username and
                 url.netloc == os.environ.get('EFFORT_FORGE_HOST', ''))):
            raise ValueError('PR URL must point to the known GitHub or Forgejo host')
        if not re.fullmatch(r'/[^/]+/[^/]+/pulls?/\d+', url.path) or url.query or url.fragment:
            raise ValueError('Invalid canonical PR URL')
        if item['url'] in urls: raise ValueError('Duplicate canonical PR URL')
        urls.add(item['url'])
        if item.get('confidence') not in ['mapped','source-only','automated','ambiguous']:
            raise ValueError('Unknown PR mapping confidence')
        ids = item.get('efforts')
        if not isinstance(ids, list) or any(e not in known_ids for e in ids):
            raise ValueError('PR mapping references an unknown effort')
        if item['confidence'] == 'mapped' and not ids:
            raise ValueError('Mapped PR needs an effort ID')
        for field in ['title', 'repository', 'role', 'reason']:
            if not isinstance(item.get(field), str) or not item[field]:
                raise ValueError('PR entry missing ' + field)
    return data


def read(directory):
    path = Path(directory) / 'pull-requests.json'
    if not path.exists():
        return {'observed_at': None, 'coverage': [], 'pull_requests': []}
    return json.loads(path.read_text())


def install(registry, data):
    validate(data, {d['id'] for d in registry.list()})
    with (registry.directory / '.pr-index.lock').open('a') as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        previous = read(registry.directory)
        if previous['observed_at'] and dt.datetime.fromisoformat(data['observed_at'].replace('Z', '+00:00')) < dt.datetime.fromisoformat(previous['observed_at'].replace('Z', '+00:00')):
            raise ValueError('PR snapshot is older than the installed audit; reconcile first')
        return _install_locked(registry, data)


def _install_locked(registry, data):
    validate(data, {d['id'] for d in registry.list()})
    target = registry.directory / 'pull-requests.json'
    if target.exists():
        archive = registry.directory / 'pr-index-history'
        archive.mkdir(exist_ok=True)
        (archive / (uuid.uuid4().hex + '.json')).write_bytes(target.read_bytes())
    temp = target.with_name('.pull-requests-' + uuid.uuid4().hex + '.json')
    try:
        temp.write_text(json.dumps(data, indent=2, ensure_ascii=False) + '\n')
        temp.replace(target)
    finally:
        temp.unlink(missing_ok=True)
    return {'path': str(target), 'observed_at': data['observed_at'], 'count': len(data['pull_requests'])}


FLEET_STATES = {'failed', 'unsatisfiable', 'offline', 'conflict', 'review', 'missing',
                'unknown', 'running', 'no_checks', 'ready', 'draft_green'}


def pull_identity(url):
    """Parse a full forge URL without following it or guessing its repository."""
    if not isinstance(url, str) or len(url) > 512 or re.search(r'[^!-~]|[\\%?#]', url):
        return None
    try:
        parsed = urlsplit(url)
        port = parsed.port
    except ValueError:
        return None
    if parsed.scheme not in ('http', 'https') or not parsed.hostname or parsed.username is not None or port == 0:
        return None
    match = re.fullmatch(r'/([A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+)/pulls?/([1-9][0-9]{0,8})', parsed.path)
    if not match:
        return None
    return parsed.scheme, parsed.hostname.lower(), port or (443 if parsed.scheme == 'https' else 80), match[1].lower(), int(match[2])


def fleet_states(reports, view, known):
    """Accept state reports only for registry records; leave the reviewed audit intact."""
    if not isinstance(reports, list) or len(reports) > 1024:
        raise ValueError('Expected at most 1024 PR states.')
    index = {pull_identity(row['url']): row for row in view['pull_requests']}
    states = {}
    for row in reports:
        if not isinstance(row, dict):
            raise ValueError('Expected a PR state object.')
        url, state, ids = row.get('url'), row.get('state'), row.get('efforts')
        identity = pull_identity(url)
        if (identity is None or not isinstance(state, str) or state not in FLEET_STATES
                or not isinstance(ids, list) or not 1 <= len(ids) <= 16
                or any(not isinstance(id_, str) or not re.fullmatch(r'E-[0-9A-F]{10}', id_) for id_ in ids)
                or identity in states):
            raise ValueError('Invalid or duplicate PR state.')
        ids = set(ids).intersection(known)
        prior = index.get(identity)
        if prior and prior['confidence'] in ('mapped', 'ambiguous'):
            ids.intersection_update(prior['efforts'])
        if ids:
            states[identity] = {'url': url, 'repository': identity[3], 'number': identity[4],
                                'state': state, 'efforts': sorted(ids)}
    return list(states.values())


def fleet_view(directory, db, requested=()):
    """Export PR associations alone for the CI Fleet credential."""
    import reviews

    audit = read(directory)
    known = {row[0] for row in db.execute('SELECT id FROM efforts')}
    items = {}
    for row in audit['pull_requests']:
        ids = sorted({id_ for id_ in row['efforts'] if id_ in known})
        confidence = row['confidence']
        if confidence == 'mapped' and not ids:
            continue
        items[row['url']] = {'url': row['url'], 'confidence': confidence,
                             'efforts': ids if confidence == 'mapped' else []}
    if reviews.has_tables(db):
        declared = {}
        for row in db.execute("""SELECT effort, json_extract(document, '$.pr')
                                 FROM reviews WHERE json_extract(document, '$.status') != 'withdrawn'
                                   AND json_type(document, '$.pr') = 'text'"""):
            effort_id, url = row
            if effort_id in known and pull_identity(url):
                declared.setdefault(url, set()).add(effort_id)
        for url, ids in declared.items():
            prior = items.get(url)
            if prior and prior['confidence'] in ('mapped', 'ambiguous'):
                if prior['confidence'] == 'mapped' and not ids.issubset(prior['efforts']):
                    items[url] = {'url': url, 'confidence': 'ambiguous', 'efforts': []}
            else:
                items[url] = {'url': url, 'confidence': 'mapped' if len(ids) == 1 else 'ambiguous',
                              'efforts': sorted(ids) if len(ids) == 1 else []}
    return {'version': 1, 'observed_at': audit['observed_at'], 'pull_requests': list(items.values()),
            'verified_efforts': sorted(known.intersection(requested))}
