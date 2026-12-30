"""Reporting classifications stored beside efforts, with independent revisions."""
import hashlib
import json
from pathlib import Path
import re

import records
from locations import ROOT


PROJECTS = {
    'cinema': ('Cinema', {
        'shared-playback': 'Shared playback', 'video-delivery': 'Video delivery',
        'hdr': 'HDR and Dolby Vision', 'live-tv': 'Live TV', 'subtitles': 'Subtitles and translation',
        'library': 'Library and Home', 'sharing-ui': 'Sharing settings and browsing',
        'clients': 'Client UI and playback', 'cluster': 'Cluster and replication',
        'storage': 'Media storage and indexing', 'release': 'Builds and releases', 'ci': 'CI and qualification',
        'api': 'API and access', 'code-health': 'Code health',
    }),
    'ci-fleet': ('CI Fleet', {
        'collector': 'Collector and telemetry', 'scheduling': 'Runner scheduling',
        'firecracker': 'Firecracker lifecycle', 'cloud': 'Cloud capacity', 'artifacts': 'Artifact storage',
        'merge-lanes': 'Merge lanes and qualification', 'runner-storage': 'Runner storage',
        'fleet': 'Fleet operations', 'console': 'Operations console', 'mobile': 'Mobile apps',
        'build-environment': 'Build environment',
    }),
    'effort-registry': ('Effort Registry', {
        'continuation': 'Intake and continuation', 'dashboard': 'Dashboard', 'history': 'History and backups',
        'portfolio': 'Portfolio reporting', 'collaboration': 'Groups, asks and reviews',
        'messaging': 'Messaging and rooms', 'mobile': 'Mobile apps', 'provenance': 'Inventory and lineage',
    }),
    'curator': ('Curator', {
        'activity': 'Activity and recovery', 'library': 'Library and metadata', 'ci': 'CI and dependencies',
        'notifications': 'Notifications', 'settings': 'Settings and household features',
    }),
    'runner': ('Runner', {
        'downloads': 'Download handling', 'ci': 'CI and dependencies', 'security': 'Security and compatibility',
    }),
    'media-pipeline': ('Shared media pipeline', {
        'dolby-vision': 'Dolby Vision', 'mobile-releases': 'Mobile releases',
        'ingest': 'Ingest and quality', 'codecs': 'Codec research and delivery',
    }),
    'festival-link': ('Festival Link', {
        'discovery': 'Discovery and delivery', 'messaging': 'Messaging',
        'map': 'Maps and coordination', 'clients': 'Client integration and testing',
    }),
    'device-platforms': ('Device platforms', {
        'rog': 'ROG Linux HDR and media', 'thinkpad': 'ThinkPad HDR and media',
        'macos': 'macOS hosts and updates', 'libreelec': 'LibreELEC comparison',
    }),
    'infrastructure': ('Infrastructure', {
        'agent-storage': 'Agent storage and workspaces', 'packaging': 'Package distribution',
        'host-storage': 'Host and fleet storage', 'network': 'Network and host connectivity',
        'agent-tooling': 'Agent tooling', 'release-qualification': 'Release qualification',
    }),
}
WORK_TYPES = {
    'feature': 'New feature', 'enhancement': 'Enhancement', 'break-fix': 'Break-fix',
    'maintenance': 'Maintenance', 'operations': 'Operations', 'research': 'Research and design',
}
UNCLASSIFIED = 'unclassified'
# Where an effort works says which project it serves. Repository names come from the workspace's
# origin remote, so a clone named "source" or "tree" still resolves to its repository.
REPOSITORIES = {
    'plurx': 'cinema', 'curator': 'curator', 'runner': 'runner', 'ci-fleet': 'ci-fleet',
    'effort': 'effort-registry', 'effort-registry': 'effort-registry', 'festival-link': 'festival-link', 'ansible': 'infrastructure',
    'rog_hdr_dv': 'device-platforms', 'rog_audio': 'device-platforms', 'libreelec-hades': 'device-platforms',
    'video-codec-research': 'media-pipeline',
}
# Names that identify a project when they appear in an effort's own words or its workspace paths, with
# their strength. CI and build-host vocabulary points at CI Fleet even when the work happens inside the
# plurx repository, and fleet-wide disk cleanup is Infrastructure even though it names the fleet.
TERMS = [
    (r'plurxd?|cinema', 'cinema', 1),
    (r'curator', 'curator', 1),
    (r'runner app|runner:', 'runner', 1),
    (r'ci[- ]fleet|fleet|firecracker|forgejo|buildkit|cargo|incus|heavy runners?|ci runners?|cloud runners?'
     r'|cross-runner|runner (?:storage|hosts?|disk)|ci queue|compile jobs?|aws overflow|lab[0-9]+', 'ci-fleet', 1),
    (r'effort[- ]registry|effort app|registry inbox(?:es)?', 'effort-registry', 1),
    (r'festival', 'festival-link', 1),
    (r'rog|thinkpad|libreelec', 'device-platforms', 1),
    (r'mobile betas?|beta builds?|testflight', 'media-pipeline', 1),
    (r'(?:disk|storage) (?:cleanup|sweep|reclaim)|(?:reclaim|free) disk|disk space|agent drive|disk-reclaim',
     'infrastructure', 2),
]
MEDIA_APPS = {'cinema', 'curator', 'runner'}
FIELDS = ('project', 'subsystem', 'work_type', 'secondary')
SCHEMA = (
    """CREATE TABLE IF NOT EXISTS classifications (
        effort TEXT PRIMARY KEY REFERENCES efforts(id) ON DELETE CASCADE,
        revision INTEGER NOT NULL, document TEXT NOT NULL
    )""",
    """CREATE TABLE IF NOT EXISTS classification_events (
        effort TEXT NOT NULL REFERENCES classifications(effort) ON DELETE CASCADE,
        revision INTEGER NOT NULL, at TEXT NOT NULL, agent TEXT NOT NULL, session TEXT NOT NULL,
        document TEXT NOT NULL, PRIMARY KEY(effort, revision)
    )""",
)


class ClassificationError(ValueError):
    pass


LOCAL_REPOSITORIES = {}


def load_projects(path):
    """Add local projects to the catalog without touching the checkout."""
    if not path.is_file():
        return
    try:
        mapping = json.loads(path.read_text())
        if not isinstance(mapping, dict):
            raise ValueError("expected an object keyed by project slug")
        for slug, entry in mapping.items():
            if not re.fullmatch(r"[a-z0-9][a-z0-9-]*", slug) or not isinstance(entry, dict):
                raise ValueError("expected a project object under a lowercase slug")
            label, parts = entry.get("label"), entry.get("subsystems", {})
            if not isinstance(label, str) or not label.strip() or not isinstance(parts, dict):
                raise ValueError("each project needs a label and optional subsystems object")
            if not all(isinstance(v, str) and v.strip() for v in parts.values()):
                raise ValueError("each subsystem needs a text label")
            repos = entry.get("repositories", [slug])
            if not isinstance(repos, list) or not all(isinstance(r, str) and r for r in repos):
                raise ValueError("repositories must be a list of repository names")
            PROJECTS[slug] = (label, parts)
            for name in repos:
                LOCAL_REPOSITORIES[name.lower()] = slug
    except (ValueError, OSError) as exc:
        raise ClassificationError(f"Check {path}: {exc}") from exc


load_projects(ROOT / "projects.json")


def project_label(project):
    return PROJECTS[project][0] if project in PROJECTS else 'Unclassified'


def _term_hits(text):
    """{project: strength} for the project names found in text."""
    found = {}
    for pattern, project, strength in TERMS:
        if re.search(rf'(?<![a-z0-9])(?:{pattern})(?![a-z0-9])', text.lower()):
            found[project] = max(found.get(project, 0), strength)
    return found


def _media_apps(title):
    """Media apps a title lists together ("Cinema and Curator", "Cinema, Curator and Runner").

    A title that names one app's feature for another ("Runner holds in Curator Activity") belongs to the
    first app, so only a list counts. "Runner" counts only capitalized, the app's name, not a CI runner.
    """
    app = r'(?:Cinema|Plurx|Curator|Runner)'
    match = re.search(rf'\b{app}(?:(?:,| and|, and) {app}\b)+', title)
    if not match:
        return set()
    names = {'plurx': 'cinema'}
    return {names.get(n.lower(), n.lower()) for n in re.findall(app, match.group(0))}


def _read(path, limit=65536):
    with open(path, 'rb') as handle:
        return handle.read(limit).decode('utf-8', 'replace')


def _origin(path, hops=3):
    """The repository name behind a workspace, read from git config without running git.

    Any unreadable or unexpected layout yields None: deduction runs inside registry writes and must never
    fail one.
    """
    path = Path(path)
    for _ in range(hops):
        try:
            dot = path / '.git'
            if dot.is_file():  # A worktree or submodule: follow gitdir, then commondir, to the shared config.
                pointer = _read(dot).partition('gitdir:')[2].strip()
                if not pointer:
                    return None
                gitdir = (path / pointer).resolve()
                common = gitdir / 'commondir'
                if common.is_file():
                    gitdir = (gitdir / _read(common).strip()).resolve()
            elif dot.is_dir():
                gitdir = dot
            else:
                return None
            config = _read(gitdir / 'config')
            section = re.search(r'^\s*\[remote "origin"\](.*?)(?=^\s*\[|\Z)', config, re.M | re.S)
            match = section and re.search(r'^\s*url\s*=\s*(.+?)\s*$', section.group(1), re.M)
            if not match:
                return None
            url = match.group(1)
            if '://' in url and not url.startswith('file://'):
                return url.rstrip('/').rsplit('/', 1)[-1].removesuffix('.git').lower() or None
            if re.match(r'^[^/.][^/]*:', url):  # scp style, user@host:path or host:path
                return url.rstrip('/').rsplit('/', 1)[-1].rsplit(':', 1)[-1].removesuffix('.git').lower() or None
            path = (path / url.removeprefix('file://')).resolve()  # A local clone: keep following it.
        except (OSError, ValueError, RuntimeError):
            return None
    return None


def _field(doc, key):
    """A text field of an effort document; older and test documents may hold other shapes."""
    value = doc.get(key)
    return value if isinstance(value, str) else ''


def _workspaces(doc):
    value = doc.get('workspaces')
    return [p for p in value if isinstance(p, str) and p] if isinstance(value, list) else []


def repositories(doc):
    checkpoint = doc.get('checkpoint') if isinstance(doc.get('checkpoint'), dict) else {}
    snapshot = checkpoint.get('snapshot') if isinstance(checkpoint.get('snapshot'), dict) else {}
    paths = [p for p in [*_workspaces(doc), snapshot.get('repo')] if isinstance(p, str) and p]
    return sorted({name for name in map(_origin, paths) if name})


def deduce(doc, repos=None):
    """Best-supported project for an effort from its repositories and its own words, or None.

    The effort's title and request say what it delivers, so they outweigh where the code lives: CI work
    done inside the plurx repository is still CI Fleet when the request says so. Work naming two or more
    media apps equally belongs to the shared media pipeline.
    """
    repos = repositories(doc) if repos is None else repos
    # Explicit local mappings always win. Site-specific vocabulary is only
    # useful for known example repositories, never an unrelated checkout.
    mapped = {LOCAL_REPOSITORIES[name] for name in repos if name in LOCAL_REPOSITORIES}
    if len(mapped) == 1:
        return {'project': mapped.pop(), 'reason': 'Deduced from local repository mapping'}
    if mapped or not any(name in REPOSITORIES or name.startswith('ci-fleet-') for name in repos):
        return None
    scores, evidence = {}, {}

    def add(project, weight, why):
        scores[project] = scores.get(project, 0) + weight
        evidence.setdefault(project, []).append(why)

    for repo in repos:
        name = 'ci-fleet' if repo not in REPOSITORIES and repo.startswith('ci-fleet') else repo
        if name in REPOSITORIES:
            add(REPOSITORIES[name], 3, f'works in the {repo} repository')
    title = _field(doc, 'title')
    apps = _media_apps(title)
    if len(apps) > 1:
        return {'project': 'media-pipeline',
                'reason': 'Deduced: the title names ' + ' and '.join(project_label(p) for p in sorted(apps))}
    for project, strength in _term_hits(title).items():
        add(project, 4 * strength, 'named in the title')
    words = ' '.join(_field(doc, k) for k in ('request', 'outcome'))
    for project, strength in _term_hits(words).items():
        add(project, 2 * strength, 'named in the request')
    paths = ' '.join(Path(p).name.replace('-', ' ').replace('_', ' ') for p in _workspaces(doc))
    for project, strength in _term_hits(paths).items():
        add(project, strength, 'named in a workspace path')
    if not scores:
        return None
    ranked = sorted(scores.items(), key=lambda item: -item[1])
    best, top = ranked[0]
    tied = [p for p, score in ranked if score == top]
    if len(tied) > 1:
        if set(tied) <= MEDIA_APPS:
            return {'project': 'media-pipeline',
                    'reason': 'Deduced: ' + ' and '.join(project_label(p) for p in sorted(tied)) + ' are equally involved'}
        return None
    if top < 3:
        return None
    return {'project': best, 'reason': f'Deduced: {project_label(best)} ' + ', '.join(dict.fromkeys(evidence[best]))}


def catalog():
    return {'projects': {key: {'label': label, 'subsystems': subsystems}
                         for key, (label, subsystems) in PROJECTS.items()},
            'work_types': WORK_TYPES}


def _area(project, subsystem):
    if project is not None and (not isinstance(project, str) or project not in PROJECTS):
        raise ClassificationError(f'Unknown reporting project: {project}')
    if subsystem is not None and (not isinstance(subsystem, str) or project is None
                                  or subsystem not in PROJECTS[project][1]):
        raise ClassificationError(f'Unknown subsystem for {project or "an unclassified project"}: {subsystem}')
    return project, subsystem


def values(data):
    if not isinstance(data, dict) or set(data).difference(FIELDS):
        raise ClassificationError('Classification accepts project, subsystem, work_type and secondary')
    project, subsystem = _area(data.get('project'), data.get('subsystem'))
    work_type = data.get('work_type')
    if work_type is not None and (not isinstance(work_type, str) or work_type not in WORK_TYPES):
        raise ClassificationError(f'Unknown work type: {work_type}')
    secondary = data.get('secondary', [])
    if not isinstance(secondary, list) or len(secondary) > 20:
        raise ClassificationError('secondary must contain at most 20 areas')
    keys = set()
    for item in secondary:
        if not isinstance(item, dict) or set(item) != {'project', 'subsystem'}:
            raise ClassificationError('A secondary area needs project and subsystem')
        area = _area(item['project'], item['subsystem'])
        if None in area or area == (project, subsystem) or area in keys:
            raise ClassificationError('Secondary areas must be distinct complete areas outside the primary area')
        keys.add(area)
    return {'project': project, 'subsystem': subsystem, 'work_type': work_type,
            'secondary': [{'project': p, 'subsystem': s} for p, s in sorted(keys)]}


def blank(effort_id):
    return {'effort': effort_id, 'revision': 0, **values({}), 'reason': '', 'suggestion': None}


def listing(db):
    if not records.has(db, 'classifications'):
        return {}
    return {effort_id: json.loads(doc) for effort_id, doc in db.execute('SELECT effort,document FROM classifications')}


def get(db, effort_id):
    if records.has(db, 'classifications'):
        row = db.execute('SELECT document FROM classifications WHERE effort=?', (effort_id,)).fetchone()
        if row:
            return json.loads(row[0])
    return blank(effort_id)


def history(db, effort_id):
    if not records.has(db, 'classification_events'):
        return []
    return [json.loads(row[0]) for row in db.execute(
        'SELECT document FROM classification_events WHERE effort=? ORDER BY revision DESC', (effort_id,))]


def complete(doc):
    return all(doc[k] for k in ('project', 'subsystem', 'work_type'))


def matches(doc, project=None, subsystem=None, work_type=None, include_secondary=False):
    def area_matches(area):
        return ((not project or (area['project'] or UNCLASSIFIED) == project)
                and (not subsystem or (area['subsystem'] or UNCLASSIFIED) == subsystem))
    return ((not work_type or (doc['work_type'] or UNCLASSIFIED) == work_type)
            and (area_matches(doc) or (include_secondary and any(map(area_matches, doc['secondary'])))))


def _write(db, doc, agent, session, stamp):
    for ddl in SCHEMA:
        db.execute(ddl)
    doc = {**doc, 'revision': doc['revision'] + 1, 'updated_at': stamp, 'agent': agent, 'session': session}
    body = records.encoded(doc)
    db.execute('INSERT INTO classifications VALUES(?,?,?) ON CONFLICT(effort) DO UPDATE '
               'SET revision=excluded.revision, document=excluded.document', (doc['effort'], doc['revision'], body))
    db.execute('INSERT INTO classification_events VALUES(?,?,?,?,?,?)',
               (doc['effort'], doc['revision'], stamp, agent, session, body))
    return doc


def initial(db, effort_id, data, agent, session, stamp):
    return _write(db, {**blank(effort_id), **values(data), 'reason': 'Recorded at intake'}, agent, session, stamp)


def fill_missing(db, doc, agent, session, stamp):
    """Record a deduced project for an effort nobody has classified yet; None when there is nothing to add.

    Only a never-classified effort (revision zero) is filled, so a person's or agent's choice, including a
    deliberate empty project, is never overwritten.
    """
    if get(db, doc['id'])['revision']:
        return None
    guess = deduce(doc)
    if guess is None:
        return None
    return _write(db, {**blank(doc['id']), 'project': guess['project'], 'reason': guess['reason']}, agent, session, stamp)


def preview(db, updates):
    if not isinstance(updates, list) or not updates:
        raise ClassificationError('Provide a nonempty list of classification updates')
    seen = set()
    result = []
    for row in updates:
        if not isinstance(row, dict) or set(row) != {'effort', 'revision', 'classification', 'reason'}:
            raise ClassificationError('Each update needs effort, revision, classification and reason')
        effort_id, revision, reason = row['effort'], row['revision'], row['reason']
        if not isinstance(effort_id, str) or effort_id in seen:
            raise ClassificationError('Each effort must appear once')
        seen.add(effort_id)
        if type(revision) is not int or revision < 0:
            raise ClassificationError('Classification revision must be a nonnegative integer')
        if not isinstance(reason, str) or not reason.strip() or len(reason) > 1200:
            raise ClassificationError('A classification reason of 1–1200 characters is required')
        target = values(row['classification'])
        effort = db.execute('SELECT revision FROM efforts WHERE id=?', (effort_id,)).fetchone()
        if effort is None:
            raise ClassificationError(f'Effort not found: {effort_id}')
        doc = get(db, effort_id)
        if revision != doc['revision']:
            raise ClassificationError(f'Stale classification revision for {effort_id}: expected {revision}, current {doc["revision"]}')
        result.append((doc, target, reason.strip()))
    return result


def apply(db, updates, agent, session, operation, *, stage=False):
    if any(not isinstance(value, str) or not value.strip() for value in (agent, session, operation)):
        raise ClassificationError('Agent, session and operation ID are required')
    request = records.encoded({'classification': updates, 'stage': stage, 'agent': agent, 'session': session})
    digest = hashlib.sha256(request.encode()).hexdigest()
    db.execute('BEGIN IMMEDIATE')
    try:
        previous = db.execute('SELECT request_hash,result FROM operations WHERE id=?', (operation,)).fetchone()
        if previous:
            if previous[0] != digest:
                raise ClassificationError('Operation ID already used with different input')
            stored = json.loads(previous[1])
            written = []
            for effort_id, revision in stored['$classification_events']:
                event = db.execute('SELECT document FROM classification_events WHERE effort=? AND revision=?',
                                   (effort_id, revision)).fetchone()
                if event:
                    written.append(json.loads(event[0]))
            db.rollback()
            return {'classifications': written, 'operation_id': operation, 'replayed': True}
        changes = preview(db, updates)
        stamp = records.now()
        written = []
        for doc, target, reason in changes:
            if stage:
                pending = {**target, 'reason': reason}
                if doc['suggestion'] == pending or (complete(doc) and target == {k: doc[k] for k in FIELDS}):
                    continue
                doc['suggestion'] = pending
            else:
                if doc['revision'] and target == {k: doc[k] for k in FIELDS} and not doc['suggestion'] and doc['reason'] == reason:
                    continue
                doc.update(target, reason=reason, suggestion=None)
            written.append(_write(db, doc, agent, session, stamp))
        # Operation receipts reference revisions so permanent deletion also removes their reasons.
        receipt = {'$classification_events': [[doc['effort'], doc['revision']] for doc in written]}
        db.execute('INSERT INTO operations VALUES(?,?,?)', (operation, digest, records.encoded(receipt)))
        db.commit()
        return {'classifications': written, 'operation_id': operation, 'replayed': False}
    except BaseException:
        db.rollback()
        raise
