"""macOS launchd services: names, paths, state and control commands.

On macOS each ANetBBS service is a LaunchDaemon
(/Library/LaunchDaemons/<label>.plist, from deploy/macos/launchd/) that
launchd starts at boot as the hidden service account and restarts if it
dies (KeepAlive). The web admin uses this module to show each service's
state and logs without privileges, and asks sudo to start, stop or
restart one.

What these choices rest on was tried on real Apple Silicon Macs (GitHub's
macOS runners, tools/macos/probe_launchd.sh), not assumed:

- launchd opens StandardOutPath as the service account. With the log
  folder owned by root the job never starts (exit 78, EX_CONFIG), so
  LOG_DIR belongs to the service account. A link planted there gains
  nothing: launchd opens it with the account's own rights.
- `launchctl print system/<label>` works without root and gives the
  state and pid, so reading state needs no sudo.
- `launchctl kickstart -k` restarts; `bootout` stops until the next
  `bootstrap` or boot; a sudoers rule naming those exact commands lets the
  service account run them and nothing else.
"""
import os
import re
import subprocess
from collections import deque

# unit (the name the rest of ANetBBS uses) -> launchd label. The labels are
# the Linux/FreeBSD service names themselves, so commands and docs read the
# same on every system (launchd only needs a label to be unique).
SERVICES = {unit: unit for unit in (
    'anetbbs', 'anetbbs-web', 'anetbbs-mrc-bridge',
    'anetbbs-finger', 'anetbbs-binkp', 'anetbbs-mail')}

DESCRIPTIONS = {
    'anetbbs': 'ANetBBS terminal services (telnet, SSH, rlogin, FTP)',
    'anetbbs-web': 'ANetBBS web site',
    'anetbbs-mrc-bridge': 'ANetBBS MRC chat bridge',
    'anetbbs-finger': 'ANetBBS finger service',
    'anetbbs-binkp': 'ANetBBS BinkP mailer',
    'anetbbs-mail': 'ANetBBS Internet mail',
}

PLIST_DIR = '/Library/LaunchDaemons'
LOG_DIR = '/Library/Logs/anetbbs'
LAUNCHCTL = '/bin/launchctl'
DOMAIN = 'system'


def label(unit):
    return SERVICES.get(unit)


def plist_path(unit):
    name = label(unit)
    return os.path.join(PLIST_DIR, name + '.plist') if name else None


def log_path(unit):
    """The service's own output (what systemd's journal holds on Linux)."""
    return os.path.join(LOG_DIR, unit + '.log')


def installed(unit):
    path = plist_path(unit)
    return bool(path) and os.path.isfile(path)


def description(unit):
    return DESCRIPTIONS.get(unit, '')


def service_target(unit):
    return f'{DOMAIN}/{label(unit)}'


def parse_print(text):
    """The fields we use from `launchctl print system/<label>`: state,
    pid (int or None) and last exit code (text, or '')."""
    state = re.search(r'^\s*state = (.+)$', text, re.M)
    pid = re.search(r'^\s*pid = (\d+)\s*$', text, re.M)
    last = re.search(r'^\s*last exit code = (.+)$', text, re.M)
    return {'state': state.group(1).strip() if state else '',
            'pid': int(pid.group(1)) if pid else None,
            'last_exit': last.group(1).strip() if last else ''}


def status(unit, run=subprocess.run):
    """{'loaded': bool, 'state', 'pid', 'last_exit'}. Not loaded means
    launchd has no such service: never bootstrapped, or stopped
    (booted out)."""
    name = label(unit)
    if not name:
        return {'loaded': False, 'state': '', 'pid': None, 'last_exit': ''}
    try:
        r = run([LAUNCHCTL, 'print', service_target(unit)],
                capture_output=True, text=True, timeout=10)
    except (OSError, subprocess.SubprocessError):
        return {'loaded': False, 'state': '', 'pid': None, 'last_exit': ''}
    if r.returncode != 0:
        return {'loaded': False, 'state': '', 'pid': None, 'last_exit': ''}
    info = parse_print(r.stdout)
    info['loaded'] = True
    return info


def find(unit, run=subprocess.run):
    """(None, program pid) for the unit, the same shape as rcd.find():
    launchd itself is the supervisor, so there is no supervisor pid."""
    return None, status(unit, run=run)['pid']


def change_command(unit, action, loaded):
    """The launchctl command for start / stop / restart, as the sudoers
    rule the installer writes names it. Start bootstraps a stopped
    (booted-out) service, or kicks one launchd holds back; stop boots it
    out (until a start or the next boot); restart kills and restarts."""
    target = service_target(unit)
    if action == 'stop':
        return [LAUNCHCTL, 'bootout', target]
    if action in ('restart', 'reload'):
        return [LAUNCHCTL, 'kickstart', '-k', target] if loaded else \
            [LAUNCHCTL, 'bootstrap', DOMAIN, plist_path(unit)]
    if action == 'start':
        return [LAUNCHCTL, 'kickstart', target] if loaded else \
            [LAUNCHCTL, 'bootstrap', DOMAIN, plist_path(unit)]
    return None


def sudoers_commands(unit):
    """Every command change_command() can produce for the unit: what the
    sudoers rule must allow, and all it allows."""
    target = service_target(unit)
    return [f'{LAUNCHCTL} bootout {target}',
            f'{LAUNCHCTL} kickstart -k {target}',
            f'{LAUNCHCTL} kickstart {target}',
            f'{LAUNCHCTL} bootstrap {DOMAIN} {plist_path(unit)}']


def started_at(pid):
    """Start time of pid (epoch seconds), or None."""
    try:
        import psutil
        return psutil.Process(pid).create_time()
    except Exception:  # pylint: disable=broad-except
        return None


def tail(path, lines=200, max_bytes=1 << 20):
    """The last `lines` lines of path, reading at most max_bytes from its
    end, so a huge log never gets read whole."""
    with open(path, 'rb') as f:
        f.seek(0, os.SEEK_END)
        size = f.tell()
        f.seek(max(0, size - max_bytes))
        data = f.read()
    text = data.decode('utf-8', 'replace')
    if size > max_bytes:
        text = text.split('\n', 1)[-1]  # drop the partial first line
    return '\n'.join(deque(text.splitlines(), maxlen=max(1, int(lines))))
