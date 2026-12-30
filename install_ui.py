#!/usr/bin/env python3
"""Install the local dashboard as a user-owned launchd service."""
import argparse
import datetime as dt
import json
import os
from pathlib import Path
import plistlib
import shutil
import subprocess
import sys
import time
import http.client
import urllib.error
import urllib.request

from locations import ROOT, SOURCE
LABEL = 'com.pjunod.effort-registry'


def configuration(python):
    return {'Label': LABEL, 'ProgramArguments': [python, str(SOURCE / 'effort.py'), 'ui', '--no-open',
                                               '--log-file', str(ROOT / 'state/efforts/ui/server.log')],
            'RunAtLoad': True, 'KeepAlive': {'SuccessfulExit': False}, 'ThrottleInterval': 30,
            # Without this launchd runs the job at a background tier with throttled disk access: listing the
            # registry took five to seven times longer than in a terminal, a minute at startup. It serves a
            # person waiting at a browser, so it gets an app's limits.
            'ProcessType': 'Interactive',
            # launchd cannot pre-open removable-volume cwd/logs on this Mac. Python
            # opens its external source/logs after exec, under the user's identity.
            'WorkingDirectory': '/',
            'EnvironmentVariables': {'EFFORT_HOME': str(ROOT), 'PYTHONDONTWRITEBYTECODE': '1',
                                     'PATH': os.pathsep.join([str(ROOT / 'bin'), '/opt/homebrew/bin',
                                                              '/usr/local/bin', '/usr/bin', '/bin'])}}


def loaded(service):
    return subprocess.run(['launchctl', 'print', service], capture_output=True).returncode == 0


def bootstrap(domain, plist):
    """launchd can drop a job from `print` a moment before its process finishes exiting; bootstrap then
    returns 5 (EIO). Retry that one case briefly; anything else fails at once with launchctl's message."""
    for attempt in range(10):
        result = subprocess.run(['launchctl', 'bootstrap', domain, str(plist)], capture_output=True, text=True)
        if result.returncode == 0:
            return
        if result.returncode != 5:
            break
        time.sleep(0.5)
    raise SystemExit(f'launchctl bootstrap failed ({result.returncode}): {(result.stderr or result.stdout).strip()}. '
                     'The dashboard is not running; rerun python3 install_ui.py.')


HEALTH_WAIT = 60  # Seconds. The service starts Python from an external drive, which can take a while after a wake.


def wait_healthy(url, registry, wait=HEALTH_WAIT, pause=0.5):
    """(True, None) once the dashboard at `url` answers for `registry`; else (False, the last problem seen).
    A problem that starts with "no answer" means nothing replied, so the service may only be slow to start."""
    deadline, problem = time.monotonic() + wait, 'no answer'
    while True:
        try:
            # One request never outlasts the wait by much: its timeout shrinks with the time left.
            with urllib.request.urlopen(url + 'healthz', timeout=max(0.5, min(5, deadline - time.monotonic()))) as response:
                health = json.load(response)
            if health.get('app') == 'effort-registry' and health.get('registry') == registry:
                return True, None
            problem = 'another application or registry answered on that port'
        except urllib.error.HTTPError as exc:
            problem = f'it answered HTTP {exc.code}'
            exc.close()  # An HTTP error carries the open response.
        except (OSError, ValueError, http.client.HTTPException) as exc:  # Refused, timed out, or not HTTP at all.
            problem = f'no answer: {str(getattr(exc, "reason", exc)) or type(exc).__name__}'
        if time.monotonic() + pause > deadline:
            return False, problem
        time.sleep(pause)


def main():
    os.umask(0o077)
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--dry-run', action='store_true')
    args = parser.parse_args()
    if not ROOT.is_dir():
        parser.error('Run effort status to initialize the registry first')
    python = shutil.which('python3') or sys.executable
    config = configuration(python)
    destination = Path.home() / 'Library/LaunchAgents' / (LABEL + '.plist')
    if destination.exists():
        old = plistlib.loads(destination.read_bytes())
        if old.get('Label') != LABEL or old.get('ProgramArguments', [None, None])[1:2] != [str(SOURCE / 'effort.py')]:
            parser.error('Existing service does not belong to this application')
    if args.dry_run:
        print(json.dumps({'path': str(destination), 'configuration': config}, indent=2))
        return
    if Path(__file__).resolve().parent != SOURCE:
        parser.error('Install only from the integrated durable source repository')
    (ROOT / 'state/efforts/ui').mkdir(parents=True, exist_ok=True, mode=0o700)
    receipt_root = ROOT / 'receipts/effort-registry/ui'
    receipt_root.mkdir(parents=True, exist_ok=True, mode=0o700)
    stamp = dt.datetime.now(dt.timezone.utc).strftime('%Y%m%dT%H%M%S%f')
    if destination.exists():
        shutil.copy2(destination, receipt_root / (stamp + '-before.plist'))
    destination.parent.mkdir(parents=True, exist_ok=True)
    destination.write_bytes(plistlib.dumps(config))
    domain = f'gui/{os.getuid()}'
    service = domain + '/' + LABEL
    if loaded(service):
        subprocess.run(['launchctl', 'bootout', service], check=True, capture_output=True)
        # bootout returns before launchd has finished removing the job; bootstrapping before then fails
        # with status 5 (EIO). Wait for the old job to disappear instead of racing it.
        deadline = time.monotonic() + 30
        while loaded(service):
            if time.monotonic() > deadline:
                raise SystemExit(f'launchd still lists {service} 30 s after bootout. The dashboard is not running; '
                                 'rerun python3 install_ui.py once launchctl print no longer shows it.')
            time.sleep(0.2)
    bootstrap(domain, destination)
    receipt = {'service': service, 'plist': str(destination), 'url': 'http://127.0.0.1:8769/', 'configuration': config}
    receipt['healthy'], problem = wait_healthy(receipt['url'], str((ROOT / 'state/efforts').resolve()))
    (receipt_root / (stamp + '-installed.json')).write_text(json.dumps(receipt, indent=2) + '\n')
    print(json.dumps(receipt, indent=2))
    if not receipt['healthy']:
        raise SystemExit(f'LaunchAgent registered, but the dashboard did not become healthy within {HEALTH_WAIT} s ({problem}). '
                         + (f'It may still be starting: check {receipt["url"]}healthz. ' if problem.startswith('no answer') else '')
                         + f'Inspect launchctl print {service} and {ROOT / "state/efforts/ui/server.log"}.')


if __name__ == '__main__':
    main()
