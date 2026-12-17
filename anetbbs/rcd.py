"""FreeBSD rc.d services: names, paths, and process lookup.

On FreeBSD each ANetBBS service is an rc.d script
(deploy/freebsd/rc.d/<rc name>) that runs the program under daemon(8):
daemon stays root as a supervisor (it restarts the program if it dies and
holds the pidfiles) and runs the program itself as the service user. The
web admin uses this module to show each service's state and logs without
privileges, and asks sudo to start, stop or restart one.

Logs and pidfiles live in root-owned folders (LOG_DIR, PID_DIR), never in
the install folder: daemon opens them as root, and the service user can
write to the install folder, so a log there could be swapped for a link
to a system file.
"""
import os
import sys
from collections import deque

# unit (the name the rest of ANetBBS uses, as on Linux) -> rc.d script name.
# rc.d names are shell variable names (anetbbs_web_enable=YES), so no '-'.
SERVICES = {
    'anetbbs': 'anetbbs',
    'anetbbs-web': 'anetbbs_web',
    'anetbbs-mrc-bridge': 'anetbbs_mrc_bridge',
    'anetbbs-finger': 'anetbbs_finger',
    'anetbbs-binkp': 'anetbbs_binkp',
    'anetbbs-mail': 'anetbbs_mail',
}

LOG_DIR = '/var/log/anetbbs'
PID_DIR = '/var/run/anetbbs'
RC_DIR = '/usr/local/etc/rc.d'
SERVICE_CMD = '/usr/sbin/service'


def is_freebsd():
    return sys.platform.startswith('freebsd')


def rc_name(unit):
    return SERVICES.get(unit)


def log_path(unit):
    """The service's own output (what systemd's journal holds on Linux)."""
    return os.path.join(LOG_DIR, unit + '.log')


def installed(unit):
    name = rc_name(unit)
    return bool(name) and os.path.isfile(os.path.join(RC_DIR, name))


def description(unit):
    """The desc= line of the installed rc.d script, or ''."""
    name = rc_name(unit)
    if not name:
        return ''
    try:
        with open(os.path.join(RC_DIR, name), encoding='utf-8') as f:
            for line in f:
                if line.startswith('desc="'):
                    return line.strip()[len('desc="'):].rstrip('"')
    except OSError:
        pass
    return ''


def _title_matches(cmdline, name):
    """daemon(8) -t NAME sets its title to 'daemon: NAME[childpid]'."""
    title = ' '.join(cmdline or [])
    if not title.startswith('daemon: ' + name):
        return False
    rest = title[len('daemon: ' + name):]
    return rest == '' or rest[0] in '[ '


def find(unit):
    """(supervisor pid, program pid) for the unit; either may be None.

    The program pid is the supervisor's live child: daemon's title keeps
    naming the old child during the restart delay after a crash, so the
    title alone can't be trusted for it. Only a root-owned supervisor
    counts, so another user's process can't pose as one by copying the
    title.
    """
    name = rc_name(unit)
    if not name:
        return None, None
    try:
        import psutil
    except ImportError:
        return None, None
    for proc in psutil.process_iter(['pid', 'cmdline', 'uids']):
        try:
            if not _title_matches(proc.info.get('cmdline'), name):
                continue
            uids = proc.info.get('uids')
            if uids is None or uids.real != 0:
                continue
            children = proc.children()
            child = children[0].pid if children else None
            return proc.info['pid'], child
        except (psutil.Error, OSError):
            continue
    return None, None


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
