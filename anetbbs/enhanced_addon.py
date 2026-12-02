"""Stock integration for the optional Enhanced Client add-on.

The Enhanced Client (a browser Canvas+WebSocket client with its own
listener, default port 6402) is not part of the stock release. Admin ->
Add-ons installs it under DATA_DIR/addons/enhanced_client, keeping the
files' own layout:

    DATA_DIR/addons/enhanced_client/anetbbs/core/enhanced_server.py
    DATA_DIR/addons/enhanced_client/anetbbs/features/enhanced_protocol.py
    DATA_DIR/addons/enhanced_client/anetbbs/enhanced_client/index.html

so core upgrades leave it in place, like the other add-ons. At startup
the terminal service puts those two directories first on
anetbbs.core.__path__ / anetbbs.features.__path__, after which the
usual imports (anetbbs.core.enhanced_server and
anetbbs.features.enhanced_protocol) find the add-on's copies. The older
manual install (tar --strip-components=1 into the install tree) still
works; when both exist, the Admin-installed copy wins.

The listener runs when ENHANCED_ENABLED=true or when it is switched on
in Admin -> Add-ons (a small JSON setting in DATA_DIR). Either way it
starts with the terminal service, so a change needs a restart of
anetbbs.service.
"""
import json
import os
import tempfile

SETTING = 'enhanced-client.json'
ADDON_SUBDIR = os.path.join('addons', 'enhanced_client')
REQUIRED_FILES = (
    os.path.join('anetbbs', 'core', 'enhanced_server.py'),
    os.path.join('anetbbs', 'features', 'enhanced_protocol.py'),
    os.path.join('anetbbs', 'enhanced_client', 'index.html'),
)


def _get(config, key, default=None):
    """Works for a Flask config (a dict) and for a config class."""
    if isinstance(config, dict):
        return config.get(key, default)
    return getattr(config, key, default)


def addon_dir(config):
    return os.path.join(_get(config, 'DATA_DIR'), ADDON_SUBDIR)


def _tree_root():
    # anetbbs/enhanced_addon.py -> the directory holding the anetbbs package
    return os.path.dirname(os.path.dirname(os.path.abspath(__file__)))


def installed_in_data(config):
    root = addon_dir(config)
    return all(os.path.isfile(os.path.join(root, f)) for f in REQUIRED_FILES)


def installed_in_tree():
    root = _tree_root()
    return all(os.path.isfile(os.path.join(root, f)) for f in REQUIRED_FILES)


def installed(config):
    return installed_in_data(config) or installed_in_tree()


def settings_path(config):
    return os.path.join(_get(config, 'DATA_DIR'), SETTING)


def enabled(config):
    """The Admin -> Add-ons switch (not ENHANCED_ENABLED)."""
    try:
        with open(settings_path(config), encoding='utf-8') as fh:
            value = json.load(fh)
        return isinstance(value, dict) and value.get('enabled') is True
    except (OSError, ValueError):
        return False


def set_enabled(config, value):
    path = settings_path(config)
    os.makedirs(os.path.dirname(path), exist_ok=True)
    fd, tmp = tempfile.mkstemp(dir=os.path.dirname(path), prefix='.enhanced-')
    try:
        with os.fdopen(fd, 'w', encoding='utf-8') as fh:
            json.dump({'enabled': bool(value)}, fh)
        os.replace(tmp, path)
    finally:
        if os.path.exists(tmp):
            os.unlink(tmp)


def listener_wanted(config):
    """True when ENHANCED_ENABLED is set or the Admin switch is on."""
    return bool(_get(config, 'ENHANCED_ENABLED', False)) or enabled(config)


def activate(config):
    """Makes the Admin-installed copy importable. Returns True when it
    is installed (and now first on the package paths). Must run before
    anything imports anetbbs.core.enhanced_server."""
    if not installed_in_data(config):
        return False
    import anetbbs.core
    import anetbbs.features
    base = os.path.join(addon_dir(config), 'anetbbs')
    for pkg, sub in ((anetbbs.core, 'core'), (anetbbs.features, 'features')):
        path = os.path.join(base, sub)
        if path not in pkg.__path__:
            pkg.__path__.insert(0, path)
    return True
