"""Dashboard network settings, device pairing and roles. Python standard library only.

Localhost is the owner. Other machines on the LAN must pair once with a short-lived code shown to the
owner; they then hold a random device token (stored here only as a SHA-256 hash) in an HttpOnly cookie.
"""
import hashlib
import hmac
import ipaddress
import json
import os
from pathlib import Path
import re
import secrets
import socket
import threading
import time
import uuid

ROLES = ['viewer', 'editor']
COOKIE = 'effort_device'
CI_FLEET_TOKEN = 'ci-fleet-token.json'
PAIR_TTL = 300
MAX_CODE_ATTEMPTS = 5
LOCKOUT_FAILURES = 20
LOCKOUT_WINDOW = 600
DEFAULT_PORT = 8769
DEFAULT_SETTINGS = {'mode': 'loopback', 'port': DEFAULT_PORT, 'allowed_networks': [], 'hostnames': []}
HOSTNAME = re.compile(r'^(?=.{1,253}$)[a-z0-9]([a-z0-9-]{0,61}[a-z0-9])?(\.[a-z0-9]([a-z0-9-]{0,61}[a-z0-9])?)*$')


class AccessError(Exception):
    def __init__(self, message, status=400):
        super().__init__(message)
        self.status = status


def validate_settings(data):
    if not isinstance(data, dict):
        raise AccessError('Settings must be an object')
    unknown = set(data) - set(DEFAULT_SETTINGS)
    if unknown:
        raise AccessError('Unknown settings: ' + ', '.join(sorted(unknown)))
    result = {**DEFAULT_SETTINGS, **data}
    if result['mode'] not in ['loopback', 'lan']:
        raise AccessError('mode must be loopback or lan')
    port = result['port']
    if not isinstance(port, int) or isinstance(port, bool) or not 1024 <= port <= 65535:
        raise AccessError('port must be between 1024 and 65535')
    networks = result['allowed_networks']
    if not isinstance(networks, list) or len(networks) > 32:
        raise AccessError('allowed_networks must be a list of at most 32 CIDR ranges')
    clean = []
    for item in networks:
        try:
            clean.append(str(ipaddress.ip_network(str(item).strip(), strict=False)))
        except ValueError:
            raise AccessError(f'Not a network range: {item}') from None
    result['allowed_networks'] = clean
    hostnames = result['hostnames']
    if not isinstance(hostnames, list) or len(hostnames) > 16:
        raise AccessError('hostnames must be a list of at most 16 names')
    names = []
    for name in hostnames:
        name = str(name).strip().lower().rstrip('.')
        if not HOSTNAME.match(name):
            raise AccessError(f'Not a hostname: {name}')
        names.append(name)
    result['hostnames'] = names
    return result


def bind_address(settings):
    return '0.0.0.0' if settings['mode'] == 'lan' else '127.0.0.1'


def local_addresses():
    """IPv4 addresses of this machine. Connecting a UDP socket sends no packet."""
    found = set()
    for probe in ['192.0.2.1', '10.255.255.255']:
        try:
            with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as s:
                s.connect((probe, 9))
                found.add(s.getsockname()[0])
        except OSError:
            pass
    try:
        for info in socket.getaddrinfo(socket.gethostname(), None, socket.AF_INET):
            found.add(info[4][0])
    except OSError:
        pass
    return sorted(a for a in found if not ipaddress.ip_address(a).is_loopback and not a.startswith('0.') and _owned(a))


def _owned(address):
    """DNS for this host name can be stale; keep only addresses actually assigned to an interface here."""
    try:
        with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as s:
            s.bind((address, 0))
        return True
    except OSError:
        return False


def bonjour_name():
    """macOS LocalHostName, the name Bonjour publishes as <name>.local (differs from gethostname on many Macs)."""
    try:
        import subprocess
        result = subprocess.run(['scutil', '--get', 'LocalHostName'], capture_output=True, text=True, timeout=2)
        name = result.stdout.strip().lower()
        return name if result.returncode == 0 and HOSTNAME.match(name) else None
    except (OSError, subprocess.SubprocessError):
        return None


def machine_names():
    name = socket.gethostname().lower().rstrip('.')
    short = name.split('.')[0]
    names = {name, short, short + '.local'}
    local = bonjour_name()
    if local:
        names |= {local, local + '.local'}
    return sorted(names)


SERVICE_TYPE = '_effort._tcp'


def advertise(port):
    """Publish the dashboard over Bonjour so the mobile apps can find it. Returns the dns-sd process, or None."""
    import shutil
    import subprocess
    tool = shutil.which('dns-sd')
    if not tool:
        return None
    local = bonjour_name()
    label = local or socket.gethostname().split('.')[0]
    # TXT host/port let clients use the stable .local name instead of whichever interface address resolves first.
    txt = ['path=/', 'v=1', f'port={port}'] + ([f'host={local}.local'] if local else [])
    try:
        return subprocess.Popen([tool, '-R', f'Effort registry on {label}', SERVICE_TYPE, 'local', str(port), *txt],
                                stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    except OSError:
        return None


def is_loopback(address):
    try:
        return ipaddress.ip_address(address).is_loopback
    except ValueError:
        return False


def client_allowed(address, settings):
    try:
        ip = ipaddress.ip_address(address)
    except ValueError:
        return False
    if ip.is_loopback:
        return True
    if settings['mode'] != 'lan':
        return False
    if getattr(ip, 'ipv4_mapped', None):
        ip = ip.ipv4_mapped
    networks = [ipaddress.ip_network(n) for n in settings['allowed_networks']]
    return any(ip in n for n in networks) if networks else ip.is_private


def token_hash(token):
    return hashlib.sha256(token.encode()).hexdigest()


class Access:
    def __init__(self, directory):
        self.folder = Path(directory) / 'ui'
        self.lock = threading.Lock()
        self.pending = []  # [{code, role, expires, attempts}]
        self.failures = []

    def _read(self, name, default):
        try:
            return json.loads((self.folder / name).read_text())
        except FileNotFoundError:
            return default

    def _write(self, name, value):
        self.folder.mkdir(parents=True, exist_ok=True, mode=0o700)
        temporary = self.folder / f'.{name}.{uuid.uuid4().hex}.tmp'
        fd = os.open(temporary, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
        with os.fdopen(fd, 'w') as stream:
            stream.write(json.dumps(value, indent=2) + '\n')
        os.replace(temporary, self.folder / name)

    def settings(self):
        stored = self._read('settings.json', {})
        try:
            return validate_settings(stored)
        except AccessError:
            return dict(DEFAULT_SETTINGS)  # A damaged file must not open the dashboard to the network.

    def save_settings(self, data):
        with self.lock:
            settings = validate_settings({**self.settings(), **data})
            self._write('settings.json', settings)
            return settings

    def ci_fleet_key_configured(self):
        return bool(self._read(CI_FLEET_TOKEN, {}).get('hash'))

    def change_ci_fleet_key(self, revoke=False):
        with self.lock:
            token = None if revoke else secrets.token_urlsafe(32)
            self._write(CI_FLEET_TOKEN, {'hash': token_hash(token)} if token else {})
            return {'configured': token is not None, **({'token': token} if token else {})}

    def valid_ci_fleet_key(self, authorization):
        match = re.fullmatch(r'Bearer ([A-Za-z0-9_-]{43})', authorization or '')
        expected = self._read(CI_FLEET_TOKEN, {}).get('hash', '')
        return bool(match and expected and hmac.compare_digest(expected, token_hash(match[1])))

    def devices(self):
        rows = self._read('devices.json', [])
        return rows if isinstance(rows, list) else []

    def public_devices(self):
        return [{k: d[k] for k in ['id', 'name', 'role', 'created_at', 'last_seen']} for d in self.devices()]

    def create_code(self, role):
        if role not in ROLES:
            raise AccessError('role must be viewer or editor')
        with self.lock:
            now = time.time()
            self.pending = [p for p in self.pending if p['expires'] > now]
            code = f'{secrets.randbelow(10 ** 6):06d}'
            self.pending.append({'code': code, 'role': role, 'expires': now + PAIR_TTL, 'attempts': 0})
            return {'code': code, 'role': role, 'expires_in': PAIR_TTL}

    def pair(self, code, name):
        name = str(name or '').strip()[:60]
        if not name:
            raise AccessError('Give this device a name')
        code = str(code or '').strip()
        with self.lock:
            now = time.time()
            self.failures = [t for t in self.failures if t > now - LOCKOUT_WINDOW]
            if len(self.failures) >= LOCKOUT_FAILURES:
                raise AccessError('Too many pairing attempts. Wait ten minutes and ask for a new code.', 429)
            self.pending = [p for p in self.pending if p['expires'] > now and p['attempts'] < MAX_CODE_ATTEMPTS]
            match = None
            for entry in self.pending:
                if hmac.compare_digest(entry['code'].encode(), code.encode()):
                    match = entry
            if match is None:
                self.failures.append(now)
                for entry in self.pending:
                    entry['attempts'] += 1
                raise AccessError('That code is not valid or has expired.', 403)
            self.pending.remove(match)
            token = secrets.token_urlsafe(32)
            stamp = time.strftime('%Y-%m-%dT%H:%M:%SZ', time.gmtime())
            device = {'id': 'D-' + uuid.uuid4().hex[:10], 'name': name, 'role': match['role'],
                      'token_hash': token_hash(token), 'created_at': stamp, 'last_seen': stamp}
            self._write('devices.json', self.devices() + [device])
            return token, {k: device[k] for k in ['id', 'name', 'role']}

    def device_for(self, token):
        if not token:
            return None
        wanted = token_hash(token)
        rows = self.devices()
        for device in rows:
            if hmac.compare_digest(device.get('token_hash', ''), wanted):
                stamp = time.strftime('%Y-%m-%dT%H:%M:%SZ', time.gmtime())
                if device.get('last_seen', '')[:16] != stamp[:16]:  # Write at most once a minute.
                    with self.lock:
                        current = self.devices()
                        for row in current:
                            if row['id'] == device['id']:
                                row['last_seen'] = stamp
                        self._write('devices.json', current)
                return device
        return None

    def update_device(self, device_id, role=None, revoke=False):
        with self.lock:
            rows = self.devices()
            if not any(d['id'] == device_id for d in rows):
                raise AccessError('Unknown device', 404)
            if revoke:
                rows = [d for d in rows if d['id'] != device_id]
            else:
                if role not in ROLES:
                    raise AccessError('role must be viewer or editor')
                for d in rows:
                    if d['id'] == device_id:
                        d['role'] = role
            self._write('devices.json', rows)
