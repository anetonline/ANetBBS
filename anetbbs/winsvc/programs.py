# anetbbs/winsvc/programs.py
"""The programs the Windows service supervises, and which ones are on.

The table mirrors the Linux units in deploy/*.service and the programs in
docker/single/supervisord.conf, using the same short names, so the web
admin's service panel can map between them (web/control.py's
UNIT_TO_SERVICE_NAME).
"""
import json
import os
from pathlib import Path

INSTALL_DIR = Path(__file__).resolve().parent.parent.parent

SERVICE_NAME = 'ANetBBS'
SERVICE_DISPLAY_NAME = 'ANetBBS'
SERVICE_DESCRIPTION = 'ANetBBS bulletin board system (web, telnet/SSH and network services)'

# name -> (description, argv after the Python interpreter, on by default)
PROGRAMS = {
    'web': ('Web site and admin', ['deploy/serve.py'], True),
    'terminal': ('Telnet / SSH / rlogin / FTP', ['-m', 'anetbbs.main'], True),
    'mrc-bridge': ('MRC chat bridge', ['-m', 'mrc.bridge.main'], False),
    'finger': ('Finger (RFC 1288)', ['-m', 'anetbbs.core.finger_server'], False),
    'binkp': ('BinkP echomail mailer', ['-m', 'anetbbs.echomail.binkp_server'], False),
    'mail': ('Internet mail (SMTP receiver)', ['-m', 'anetbbs.mail.smtp_server'], False),
    # Switched on by Setup when it installs ClamAV (setup --enable clamav).
    'clamav': ('ClamAV virus signature updates', ['-m', 'anetbbs.winsvc.freshclam'], False),
}

# Which program each Linux systemd unit corresponds to.
UNIT_TO_PROGRAM = {
    'anetbbs-web': 'web',
    'anetbbs': 'terminal',
    'anetbbs-mrc-bridge': 'mrc-bridge',
    'anetbbs-finger': 'finger',
    'anetbbs-binkp': 'binkp',
    'anetbbs-mail': 'mail',
}


def data_dir(install_dir=None):
    return Path(install_dir or INSTALL_DIR) / 'data'


def settings_path(install_dir=None):
    return data_dir(install_dir) / 'winsvc.json'


def run_dir(install_dir=None):
    """Holds the control port file; readable only by admins and the service."""
    return data_dir(install_dir) / 'run'


def log_dir(install_dir=None):
    return Path(install_dir or INSTALL_DIR) / 'logs'


def load_enabled(install_dir=None):
    """Names of the programs this install runs, in table order."""
    enabled = {name: default for name, (_, _, default) in PROGRAMS.items()}
    try:
        with open(settings_path(install_dir), encoding='utf-8') as f:
            saved = json.load(f).get('enabled', {})
        for name, on in saved.items():
            if name in enabled:
                enabled[name] = bool(on)
    except FileNotFoundError:
        pass
    except (OSError, ValueError, AttributeError):
        # A damaged settings file must not stop the BBS from starting;
        # fall back to the defaults (web + terminal).
        pass
    enabled['web'] = True  # the admin lives here; never switch it off
    return [name for name in PROGRAMS if enabled[name]]


def _load_settings(install_dir=None):
    try:
        with open(settings_path(install_dir), encoding='utf-8') as f:
            data = json.load(f)
        return data if isinstance(data, dict) else {}
    except (OSError, ValueError):
        return {}


def _save_settings(data, install_dir=None):
    path = settings_path(install_dir)
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix('.tmp')
    with open(tmp, 'w', encoding='utf-8') as f:
        json.dump(data, f, indent=2)
    os.replace(tmp, path)


def save_enabled(names, install_dir=None):
    unknown = set(names) - set(PROGRAMS)
    if unknown:
        raise ValueError('unknown program(s): ' + ', '.join(sorted(unknown)))
    data = _load_settings(install_dir)
    data['enabled'] = {n: (n in names or n == 'web') for n in PROGRAMS}
    _save_settings(data, install_dir)


def load_reach(install_dir=None):
    """Who may reach the BBS through Windows Firewall: 'lan' or 'internet'."""
    return 'internet' if _load_settings(install_dir).get('reach') == 'internet' else 'lan'


def save_reach(reach, install_dir=None):
    data = _load_settings(install_dir)
    data['reach'] = 'internet' if reach == 'internet' else 'lan'
    data.setdefault('enabled', {n: d for n, (_, _, d) in PROGRAMS.items()})
    _save_settings(data, install_dir)


def load_operators(install_dir=None):
    """Windows account SIDs (besides Administrators) allowed to control the
    service: the sysop who installed it, so their tray app works without
    running as administrator."""
    ops = _load_settings(install_dir).get('operators', [])
    return [s for s in ops if isinstance(s, str) and s.startswith('S-1-')]


def add_operator(sid, install_dir=None):
    data = _load_settings(install_dir)
    ops = [s for s in data.get('operators', []) if isinstance(s, str)]
    if sid and sid not in ops:
        ops.append(sid)
    data['operators'] = ops
    data.setdefault('enabled', {n: d for n, (_, _, d) in PROGRAMS.items()})
    _save_settings(data, install_dir)
