"""Shared locations for the CLI, dashboard and optional local services."""
import os
from pathlib import Path

SOURCE = Path(__file__).resolve().parent
ROOT = Path(os.environ.get('EFFORT_HOME') or Path.home() / '.local/share/effort').expanduser()
if not ROOT.is_absolute() or ROOT.resolve() == Path(ROOT.anchor):
    raise ValueError('EFFORT_HOME must name an absolute, dedicated directory')
ROOT = ROOT.resolve()
DEFAULT_STORE = ROOT / 'state/efforts'


def prepare_home():
    """Create the default home, but never recreate a missing custom mount."""
    if not ROOT.exists() and os.environ.get('EFFORT_HOME'):
        raise ValueError(f'Create EFFORT_HOME first or check its mount: {ROOT}')
    ROOT.mkdir(parents=True, mode=0o700, exist_ok=True)
