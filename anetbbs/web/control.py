# anetbbs/web/control.py
"""
Sysop service control center — live status of every systemd unit AND
every TCP listener inside those units, plus restart + journal viewing.

The previous version of this file listed pre-merge units
(``anetbbs-telnet``, ``anetbbs-ssh``) that no longer exist, so the
panel showed "unknown" for half the service tree. This rewrite reflects
the current shape:

    anetbbs-web         gunicorn web + MSP + SYSTAT + federation
    anetbbs             telnet / SSH / rlogin / FTP
    anetbbs-mrc-bridge  MRC chat bridge
    anetbbs-finger      RFC 1288 finger daemon

Each unit declares the TCP ports it owns. We probe those independently
of systemctl so the sysop can tell apart "process up but listener
crashed" from "process down."

Service control uses systemctl. To make this work without prompting
for sudo, ``deploy/sudoers.anetbbs`` grants the service user permission
to run *only* anetbbs-* unit operations.

Under Docker, there's no systemd inside the container at all, so this
module dispatches on ``ANETBBS_RUNTIME`` (set in the Dockerfile, unset
on bare metal) instead:
  - ``systemd`` (default): the systemctl-based behavior above, unchanged.
  - ``docker-single``: the single-container quick-start path -- swaps
    systemctl calls for ``supervisorctl`` against the same 5-process
    supervisord (see docker/single/supervisord.conf).
  - ``docker-compose``: the multi-container path -- delegates to
    ``control_docker.py``, which talks to the Docker Engine API over
    the socket mounted into the web container.
  - ``windows``: the Windows service's own supervisor
    (anetbbs/winsvc), reached over its local control port.
"""
import os
import socket
import subprocess
import threading
import time
from datetime import datetime, timedelta

from flask import (Blueprint, render_template, redirect, url_for, flash,
                   abort, jsonify, request, current_app, Response)
from flask_login import login_required, current_user

from ..models import User, UserSession

try:
    import eventlet.tpool  # type: ignore
    _TPOOL_AVAILABLE = True
except ImportError:
    eventlet = None  # type: ignore
    _TPOOL_AVAILABLE = False


def _run_subprocess(*args, **kwargs):
    """subprocess.run(), but off eventlet's greened subprocess/os.read
    machinery when running under gunicorn+eventlet (web_app.py calls
    eventlet.monkey_patch() unconditionally). Mirrors the fix already
    live in metrics.py's sampler (v1.0b2.131), which found this exact
    pattern -- a tight sequential loop of subprocess.run() calls, one
    per known unit -- crash-looping with "Second simultaneous read on
    fileno N detected" once a transient hiccup left a read's
    fd-listener registered in eventlet's shared epoll hub past the
    point its fd number got recycled by the next call. This module has
    the identical shape: `/status.json` calls `_systemctl_read` once
    per KNOWN_UNITS entry every time the Control Center panel polls
    (every 5s while open), so the same collision risk applies here."""
    if _TPOOL_AVAILABLE:
        return eventlet.tpool.execute(subprocess.run, *args, **kwargs)
    return subprocess.run(*args, **kwargs)


from ..runtime import RUNTIME as _RUNTIME  # noqa: E402

# KNOWN_UNITS' systemd-unit names -> the short name used by the other
# two runtimes (docker-compose's service name in docker-compose.yml,
# and supervisord's [program:] name in docker/single/supervisord.conf
# -- both happen to use the same short names).
UNIT_TO_SERVICE_NAME = {
    'anetbbs-web': 'web',
    'anetbbs': 'terminal',
    'anetbbs-mrc-bridge': 'mrc-bridge',
    'anetbbs-finger': 'finger',
    'anetbbs-binkp': 'binkp',
}


# Probe-result cache: opening multiple admin tabs (or other clients)
# refreshing /status.json shouldn't multiply how often we knock on
# every listener. Each probe greets the BBS protocols and a fast
# disconnect used to spam the journal with BrokenPipeError stacks —
# fixed at the session layer in v1.0a2.31, but capping probe
# frequency is good hygiene on its own.
_PROBE_CACHE_TTL_SEC = 4.0
_probe_cache_lock = threading.Lock()
_probe_cache: dict = {}   # (host, port, proto) -> (result, expires_at)


def _probe_cached(key, fetch):
    now = time.time()
    with _probe_cache_lock:
        cached = _probe_cache.get(key)
        if cached and now < cached[1]:
            return cached[0]
    result = fetch()
    with _probe_cache_lock:
        _probe_cache[key] = (result, time.time() + _PROBE_CACHE_TTL_SEC)
    return result


control_bp = Blueprint('control', __name__, url_prefix='/admin/control')


# Service tree — each entry is one systemd unit plus the TCP listeners
# it owns. `port_key` references the Flask config key the actual port
# comes from; `port_default` is the fallback if the key isn't set.
KNOWN_UNITS = [
    {
        'unit': 'anetbbs-web',
        'label': 'Web + Federation',
        'desc': ('Flask / gunicorn web UI plus MSP (RFC 1312) instant '
                 'messaging, SYSTAT user-list, the federation hub, '
                 'and the inter-BBS directory refresher.'),
        'icon': 'bi-globe2',
        'ports': [
            {'name': 'HTTP',   'key': 'WEB_PORT',    'default': 5000, 'proto': 'tcp'},
            {'name': 'MSP',    'key': 'MSP_PORT',    'default': 18,   'proto': 'tcp', 'flag': 'MSP_ENABLED'},
            {'name': 'SYSTAT', 'key': 'SYSTAT_PORT', 'default': 11,   'proto': 'udp', 'flag': 'SYSTAT_ENABLED'},
        ],
    },
    {
        'unit': 'anetbbs',
        'label': 'Terminal Protocols',
        'desc': ('Single asyncio process serving telnet, SSH, rlogin, '
                 'PETSCII, and FTP. Each protocol is gated by its own '
                 '*_ENABLED flag in the .env file.'),
        'icon': 'bi-terminal',
        'ports': [
            {'name': 'Telnet',       'key': 'TELNET_PORT',    'default': 2233, 'proto': 'tcp', 'flag': 'TELNET_ENABLED'},
            {'name': 'SSH',          'key': 'SSH_PORT',       'default': 2234, 'proto': 'tcp', 'flag': 'SSH_ENABLED'},
            {'name': 'rlogin',       'key': 'RLOGIN_PORT',    'default': 513,  'proto': 'tcp', 'flag': 'RLOGIN_ENABLED'},
            {'name': 'PETSCII (40)', 'key': 'PETSCII40_PORT', 'default': 6400, 'proto': 'tcp', 'flag': 'PETSCII40_ENABLED'},
            {'name': 'PETSCII (80)', 'key': 'PETSCII80_PORT', 'default': 6401, 'proto': 'tcp', 'flag': 'PETSCII80_ENABLED'},
            {'name': 'FTP',          'key': 'FTP_PORT',       'default': 21,   'proto': 'tcp', 'flag': 'FTP_ENABLED'},
        ],
    },
    {
        'unit': 'anetbbs-mrc-bridge',
        'label': 'MRC Chat Bridge',
        'desc': ('Persistent client connection to the MRC network at '
                 'mrc.bottomlessabyss.net. No inbound ports — health '
                 'is purely the systemd ActiveState.'),
        'icon': 'bi-chat-dots',
        'ports': [],
    },
    {
        'unit': 'anetbbs-finger',
        'label': 'Finger (RFC 1288)',
        'desc': 'Classic finger daemon — peers can query user presence.',
        'icon': 'bi-info-circle',
        'ports': [
            {'name': 'Finger', 'key': 'FINGER_LISTEN_PORT', 'default': 79, 'proto': 'tcp'},
        ],
    },
    {
        'unit': 'anetbbs-binkp',
        'label': 'BinkP Inbound',
        'desc': ('BinkP/1.1 inbound listener — accepts incoming sessions '
                 'from remote echomail nodes that want to deliver mail to '
                 'or pull mail from this BBS.'),
        'icon': 'bi-envelope-arrow-down',
        'ports': [
            {'name': 'BinkP', 'key': 'BINKP_LISTEN_PORT', 'default': 24554, 'proto': 'tcp'},
        ],
    },
]


VALID_ACTIONS = ('start', 'stop', 'restart', 'reload')

from .access_control import require_admin_or_403 as _require_admin


def _systemctl_read(*args):
    """Run a read-only systemctl command WITHOUT sudo. ``systemctl show``,
    ``status``, etc. work for unprivileged users out of the box on
    systemd — we only need sudo for the state-changing verbs.

    Past versions of this module shelled out through ``sudo -n
    systemctl`` for every call. That broke on Ubuntu because sudo
    resolves ``systemctl`` via its own ``secure_path`` (typically
    ``/usr/bin/systemctl``) and compares it literally against the
    sudoers rule's path. Rules written against ``/bin/systemctl``
    silently didn't match → every read returned "permission denied"
    → the panel showed every service as ``unknown``. Sidestepping
    sudo for reads makes the panel robust regardless of which path
    sudo picks."""
    cmd = ['systemctl'] + list(args)
    try:
        r = _run_subprocess(cmd, capture_output=True, text=True, timeout=15)
        return r.returncode == 0, r.stdout, r.stderr
    except subprocess.TimeoutExpired:
        return False, '', 'timeout'
    except FileNotFoundError:
        return False, '', 'systemctl not found'
    except Exception as exc:  # pylint: disable=broad-except
        return False, '', str(exc)


def _systemctl_change(*args):
    """Run a state-changing systemctl command (start/stop/restart) via
    sudo so the gunicorn worker can do it without root. Requires the
    NOPASSWD entries in /etc/sudoers.d/anetbbs (auto-installed by
    install.sh/update.sh)."""
    cmd = ['sudo', '-n', 'systemctl'] + list(args)
    try:
        r = _run_subprocess(cmd, capture_output=True, text=True, timeout=15)
        return r.returncode == 0, r.stdout, r.stderr
    except subprocess.TimeoutExpired:
        return False, '', 'timeout'
    except FileNotFoundError:
        return False, '', 'systemctl not found'
    except Exception as exc:  # pylint: disable=broad-except
        return False, '', str(exc)


def _unit_state_systemd(unit):
    """Return a dict with ActiveState / SubState / ActiveEnterTimestamp /
    MainPID. Falls back to a partial dict on failure so the caller can
    always render *something*."""
    ok, out, _ = _systemctl_read(
        'show', unit,
        '--property=ActiveState,SubState,ActiveEnterTimestamp,MainPID,LoadState')
    state = {'ActiveState': 'unknown', 'SubState': '',
             'ActiveEnterTimestamp': '', 'MainPID': '0',
             'LoadState': 'unknown'}
    if not ok:
        return state
    for line in out.splitlines():
        if '=' in line:
            k, v = line.split('=', 1)
            if k in state:
                state[k] = v
    return state


def _supervisorctl(*args):
    """Run a supervisorctl command against the single-container image's
    supervisord (docker/single/supervisord.conf). Structurally mirrors
    _systemctl_read()'s subprocess pattern -- supervisorctl needs no
    sudo since supervisord itself already runs as root in that image."""
    cmd = ['supervisorctl', '-c', '/app/docker/single/supervisord.conf'] + list(args)
    try:
        r = _run_subprocess(cmd, capture_output=True, text=True, timeout=15)
        return r.returncode == 0, r.stdout, r.stderr
    except subprocess.TimeoutExpired:
        return False, '', 'timeout'
    except FileNotFoundError:
        return False, '', 'supervisorctl not found'
    except Exception as exc:  # pylint: disable=broad-except
        return False, '', str(exc)


def _unit_state_supervisor(unit):
    """Same return shape as _unit_state_systemd(), sourced from
    ``supervisorctl status <program>``. Output looks like:
        web    RUNNING   pid 123, uptime 0:05:23
        binkp  STOPPED   Not started
        finger FATAL     Exited too quickly
    """
    state = {'ActiveState': 'unknown', 'SubState': '',
             'ActiveEnterTimestamp': '', 'MainPID': '0',
             'LoadState': 'loaded'}
    program = UNIT_TO_SERVICE_NAME.get(unit)
    if not program:
        return state
    ok, out, _ = _supervisorctl('status', program)
    line = (out or '').strip()
    if not line:
        return state
    parts = line.split(None, 2)
    if len(parts) < 2:
        return state
    status_word = parts[1].upper()
    state['SubState'] = status_word.lower()
    state['ActiveState'] = 'active' if status_word == 'RUNNING' else 'inactive'
    rest = parts[2] if len(parts) > 2 else ''
    if 'pid ' in rest:
        try:
            pid_part = rest.split('pid ', 1)[1]
            state['MainPID'] = pid_part.split(',')[0].strip()
        except (IndexError, ValueError):
            pass
    return state


_WINDOWS_STATE = {
    # supervisor state -> (ActiveState, SubState), systemd's vocabulary
    'RUNNING': ('active', 'running'),
    'STARTING': ('activating', 'start'),
    'BACKOFF': ('activating', 'auto-restart'),
    'FATAL': ('failed', 'failed'),
    'STOPPED': ('inactive', 'dead'),
}


def _unit_state_windows(unit):
    """Same return shape as _unit_state_systemd(), from the Windows
    service's supervisor (anetbbs/winsvc/supervisor.py)."""
    from ..winsvc.client import call, SupervisorUnavailable
    from ..winsvc.programs import UNIT_TO_PROGRAM
    state = {'ActiveState': 'unknown', 'SubState': '',
             'ActiveEnterTimestamp': '', 'MainPID': '0',
             'LoadState': 'loaded'}
    program = UNIT_TO_PROGRAM.get(unit)
    if not program:
        state['LoadState'] = 'not-found'
        return state
    try:
        resp = call('status')
    except SupervisorUnavailable:
        return state
    for info in resp.get('programs', []):
        if info.get('name') == program:
            state['ActiveState'], state['SubState'] = _WINDOWS_STATE.get(
                info.get('state'), ('unknown', ''))
            state['MainPID'] = str(info.get('pid') or 0)
            if info.get('started_at') and info.get('state') == 'RUNNING':
                state['ActiveEnterTimestamp'] = time.strftime(
                    '%a %Y-%m-%d %H:%M:%S', time.localtime(info['started_at']))
            break
    return state


def _unit_state_rcd(unit):
    """Same return shape as _unit_state_systemd(), on FreeBSD: the rc.d
    service's daemon(8) supervisor, found by its process title (no
    privileges needed). Supervisor up with no program means it's in the
    restart delay after the program died."""
    from .. import rcd
    state = {'ActiveState': 'inactive', 'SubState': 'dead',
             'ActiveEnterTimestamp': '', 'MainPID': '0',
             'LoadState': 'loaded' if rcd.installed(unit) else 'not-found'}
    supervisor, program = rcd.find(unit)
    if supervisor and program:
        state['ActiveState'], state['SubState'] = 'active', 'running'
        state['MainPID'] = str(program)
        started = rcd.started_at(program)
        if started:
            state['ActiveEnterTimestamp'] = time.strftime(
                '%a %Y-%m-%d %H:%M:%S', time.localtime(started))
    elif supervisor:
        state['ActiveState'], state['SubState'] = 'activating', 'auto-restart'
    return state


def _unit_state_launchd(unit):
    """Same return shape as _unit_state_systemd(), on macOS, from
    `launchctl print` (no privileges needed). Loaded with no pid means
    launchd is holding it back after it exited (KeepAlive's throttle)."""
    from .. import launchd
    state = {'ActiveState': 'inactive', 'SubState': 'dead',
             'ActiveEnterTimestamp': '', 'MainPID': '0',
             'LoadState': 'loaded' if launchd.installed(unit) else 'not-found'}
    info = launchd.status(unit)
    if info['loaded'] and info['pid']:
        state['ActiveState'], state['SubState'] = 'active', 'running'
        state['MainPID'] = str(info['pid'])
        started = launchd.started_at(info['pid'])
        if started:
            state['ActiveEnterTimestamp'] = time.strftime(
                '%a %Y-%m-%d %H:%M:%S', time.localtime(started))
    elif info['loaded']:
        state['ActiveState'], state['SubState'] = 'activating', 'auto-restart'
    return state


def unit_display_name(unit):
    """What the sysop knows this service as: its program name under the
    Windows service ('web', 'terminal', ...), its rc.d name on FreeBSD,
    else the systemd unit."""
    if _RUNTIME == 'windows':
        from ..winsvc.programs import UNIT_TO_PROGRAM
        return UNIT_TO_PROGRAM.get(unit, unit)
    if _RUNTIME == 'rcd':
        from .. import rcd
        return rcd.rc_name(unit) or unit
    if _RUNTIME == 'launchd':
        from .. import launchd
        return launchd.label(unit) or unit
    return unit + '.service'


def _unit_state(unit):
    if _RUNTIME == 'windows':
        return _unit_state_windows(unit)
    if _RUNTIME == 'rcd':
        return _unit_state_rcd(unit)
    if _RUNTIME == 'launchd':
        return _unit_state_launchd(unit)
    if _RUNTIME == 'docker-compose':
        from .control_docker import unit_state as _docker_unit_state
        return _docker_unit_state(unit)
    if _RUNTIME == 'docker-single':
        return _unit_state_supervisor(unit)
    return _unit_state_systemd(unit)


def _probe_tcp_uncached(port, host='127.0.0.1', timeout=0.4):
    """Pure listener health — open a TCP connection and immediately
    close it. The BBS protocols (telnet/SSH/rlogin) greet on accept,
    so a fast probe-and-close looks like a disconnected client. We
    classify that as "listening" — it just confirmed the socket is
    accepting connections. The session layer treats the resulting
    BrokenPipe as a clean unwind (v1.0a2.31+), so this no longer
    spams the journal."""
    try:
        with socket.create_connection((host, int(port)), timeout=timeout):
            return True
    except (OSError, ValueError):
        return False


def _probe_tcp(port, host='127.0.0.1', timeout=0.4):
    return _probe_cached(
        (host, int(port), 'tcp'),
        lambda: _probe_tcp_uncached(port, host=host, timeout=timeout))


def _probe_udp_uncached(port, host='127.0.0.1', timeout=0.4):
    """UDP can't be probed by connect alone — the kernel happily accepts
    a connect() to a closed UDP socket. We fall back to checking whether
    something is bound: /proc/net/udp on Linux, else lsof (macOS has it;
    without root it lists only this account's sockets, which covers
    SYSTAT, served by this same web process). If neither can tell, we
    return None (unknown) rather than a misleading "down"."""
    try:
        # netstat-equivalent: scan /proc/net/udp for a listener on `port`
        # bound to 0.0.0.0 or 127.0.0.1.
        target = f'{int(port):04X}'
        readable = False
        for fname in ('/proc/net/udp', '/proc/net/udp6'):
            try:
                with open(fname) as f:
                    readable = True
                    for line in f.readlines()[1:]:
                        cols = line.split()
                        if len(cols) < 2:
                            continue
                        local = cols[1]
                        if local.endswith(':' + target):
                            return True
            except OSError:
                continue
        if readable:
            return False
        return _probe_udp_lsof(int(port))
    except Exception:  # pylint: disable=broad-except
        return None


def _probe_udp_lsof(port):
    """True/False from lsof for a UDP socket on `port`, None without lsof."""
    lsof = next((p for p in ('/usr/sbin/lsof', '/usr/bin/lsof', '/usr/local/bin/lsof')
                 if os.path.isfile(p)), None)
    if not lsof:
        return None
    try:
        r = subprocess.run([lsof, '-nP', f'-iUDP:{port}', '-Fn'],  # nosec B603
                           capture_output=True, text=True, timeout=3, check=False)
    except (OSError, subprocess.SubprocessError):
        return None
    # rc 1 with no output is lsof's "nothing found".
    if r.returncode not in (0, 1):
        return None
    return any(l.startswith('n') and l.endswith(f':{port}') for l in r.stdout.splitlines())


def _probe_udp(port, host='127.0.0.1', timeout=0.4):
    return _probe_cached(
        (host, int(port), 'udp'),
        lambda: _probe_udp_uncached(port, host=host, timeout=timeout))


def _resolve_port(cfg, port_spec):
    """Resolve a port dict to its effective port number."""
    if port_spec.get('key'):
        return int(cfg.get(port_spec['key'], port_spec['default']))
    return int(port_spec['default'])


def _enrich_unit(cfg, spec):
    """Bundle systemctl state + per-port probe results for one unit."""
    state = _unit_state(spec['unit'])
    active = state['ActiveState']
    is_running = active == 'active'

    ports = []
    for p in spec['ports']:
        # A protocol switched off in .env isn't expected to listen, so it
        # mustn't make a healthy service look partly down.
        if p.get('flag') and not cfg.get(p['flag'], False):
            continue
        port = _resolve_port(cfg, p)
        if p['proto'] == 'tcp':
            up = _probe_tcp(port)
        elif p['proto'] == 'udp':
            up = _probe_udp(port)
        else:
            up = None
        ports.append({
            'name': p['name'], 'port': port, 'proto': p['proto'].upper(),
            'up': up,
        })

    # Listener health summary used by the template's pill colour.
    listener_summary = 'na'
    if ports:
        tcp_results = [pp['up'] for pp in ports if pp['proto'] == 'TCP']
        if tcp_results and all(tcp_results):
            listener_summary = 'all_up'
        elif tcp_results and not any(tcp_results):
            listener_summary = 'all_down'
        elif tcp_results:
            listener_summary = 'partial'

    return {
        'unit': spec['unit'],
        'unit_display': unit_display_name(spec['unit']),
        'label': spec['label'],
        'desc': spec['desc'],
        'icon': spec.get('icon', 'bi-gear'),
        'active': active,
        'sub': state['SubState'],
        'since': state['ActiveEnterTimestamp'],
        'pid': state['MainPID'],
        'load': state['LoadState'],
        'is_running': is_running,
        'ports': ports,
        'listener_summary': listener_summary,
    }


@control_bp.route('/')
@login_required
def index():
    _require_admin()
    cfg = current_app.config
    services = [_enrich_unit(cfg, spec) for spec in KNOWN_UNITS]

    # Aggregate banner counts
    running = sum(1 for s in services if s['is_running'])
    total = len(services)
    listener_problems = sum(
        1 for s in services
        if s['listener_summary'] in ('all_down', 'partial'))

    # who.json (fetched by the template's own refreshWho() on load) is
    # the live source for the "Online" panel now -- no server-rendered
    # fallback list needed here, matching the NodeSpy panel's own
    # "Loading…" placeholder convention.
    return render_template('admin/control.html',
                           services=services,
                           runtime=_RUNTIME,
                           summary={'running': running,
                                    'total': total,
                                    'listener_problems': listener_problems})


@control_bp.route('/status.json')
@login_required
def status_json():
    """JSON snapshot of every unit + listener — drives live refresh."""
    _require_admin()
    cfg = current_app.config
    services = [_enrich_unit(cfg, spec) for spec in KNOWN_UNITS]
    return jsonify({
        'updated': datetime.utcnow().isoformat() + 'Z',
        'services': services,
    })


@control_bp.route('/metrics.json')
@login_required
def metrics_json():
    """Per-PID CPU%/RSS/thread ring-buffer snapshot for the live graphs.

    The sampler thread is started by `web_app.create_app` and runs
    inside the gunicorn worker. Returns ``available=False`` if psutil
    isn't installed so the front-end can render an explanatory pill
    instead of an empty chart."""
    _require_admin()
    from .metrics import snapshot
    return jsonify(snapshot())


@control_bp.route('/connections.json')
@login_required
def connections_json():
    """Per-protocol connection counts for the terminal-side card and
    the aggregate dashboard chip. Pulled from NodeActivity (terminal
    sessions) + UserSession (web sessions) within the last 5 min."""
    _require_admin()
    from ..models import NodeActivity
    cutoff = datetime.utcnow() - timedelta(minutes=5)
    rows = (NodeActivity.query
            .filter(NodeActivity.last_seen >= cutoff)
            .all())
    counts = {'telnet': 0, 'ssh': 0, 'rlogin': 0, 'web': 0}
    for r in rows:
        proto = (r.protocol or '').lower()
        if proto in counts:
            counts[proto] += 1
    counts['web'] = (UserSession.query
                     .filter(UserSession.last_seen >= cutoff)
                     .count())
    return jsonify({
        'updated': datetime.utcnow().isoformat() + 'Z',
        'counts': counts,
    })


def _change_state(unit, action):
    """Dispatch a start/stop/restart/reload to whichever backend this
    runtime uses. Returns (ok, out, err) in every case."""
    if _RUNTIME == 'windows':
        return _change_state_windows(unit, action)
    if _RUNTIME == 'rcd':
        return _change_state_rcd(unit, action)
    if _RUNTIME == 'launchd':
        return _change_state_launchd(unit, action)
    if _RUNTIME == 'docker-compose':
        from .control_docker import change_state as _docker_change_state
        return _docker_change_state(unit, action)
    if _RUNTIME == 'docker-single':
        program = UNIT_TO_SERVICE_NAME.get(unit)
        if not program:
            return False, '', f'no supervisor program mapped for unit {unit}'
        # supervisorctl has no separate "reload" verb -- treat it as restart.
        verb = 'restart' if action == 'reload' else action
        return _supervisorctl(verb, program)
    return _systemctl_change(action, unit)


# rc.d verbs. The one- forms act whether or not the service is enabled
# at boot in rc.conf, like systemctl start/stop/restart.
_RCD_VERBS = {'start': 'onestart', 'stop': 'onestop',
              'restart': 'onerestart', 'reload': 'onerestart'}


def _change_state_rcd(unit, action):
    """sudo service <name> one<verb>, allowed by the sudoers rule the
    FreeBSD installer writes. Stopping or restarting the web service from
    the web itself would kill the request that asked: that one runs in
    its own session with nothing tied to this process, and returns at
    once, starting two seconds later so this request's reply gets out
    first."""
    from .. import rcd
    name = rcd.rc_name(unit)
    verb = _RCD_VERBS.get(action)
    if not name or not verb:
        return False, '', f'no rc.d service for {unit} {action}'
    cmd = ['sudo', '-n', rcd.SERVICE_CMD, name, verb]
    if unit == 'anetbbs-web' and action != 'start':
        try:
            subprocess.Popen(['/bin/sh', '-c', 'sleep 2; exec "$@"', 'sh'] + cmd,
                             stdin=subprocess.DEVNULL,
                             stdout=subprocess.DEVNULL,
                             stderr=subprocess.DEVNULL,
                             start_new_session=True, close_fds=True)
        except OSError as exc:
            return False, '', str(exc)
        return True, f'{action} requested', ''
    try:
        r = _run_subprocess(cmd, capture_output=True, text=True, timeout=90)
        return r.returncode == 0, r.stdout, r.stderr
    except subprocess.TimeoutExpired:
        return False, '', 'timeout'
    except FileNotFoundError:
        return False, '', 'sudo not found (pkg install sudo)'
    except Exception as exc:  # pylint: disable=broad-except
        return False, '', str(exc)


def _change_state_launchd(unit, action):
    """sudo launchctl ..., allowed by the sudoers rule the macOS installer
    writes (launchd.sudoers_commands() lists exactly what it allows).
    Stopping or restarting the web service from the web itself would kill
    the request that asked: that one runs in its own session with nothing
    tied to this process, and returns at once, starting two seconds later
    so this request's reply gets out first."""
    from .. import launchd
    if not launchd.label(unit):
        return False, '', f'no launchd service for {unit}'
    cmd = launchd.change_command(unit, action, launchd.status(unit)['loaded'])
    if not cmd:
        return False, '', f'no launchd command for {unit} {action}'
    cmd = ['sudo', '-n'] + cmd
    if unit == 'anetbbs-web' and action != 'start':
        try:
            subprocess.Popen(['/bin/sh', '-c', 'sleep 2; exec "$@"', 'sh'] + cmd,
                             stdin=subprocess.DEVNULL,
                             stdout=subprocess.DEVNULL,
                             stderr=subprocess.DEVNULL,
                             start_new_session=True, close_fds=True)
        except OSError as exc:
            return False, '', str(exc)
        return True, f'{action} requested', ''
    try:
        r = _run_subprocess(cmd, capture_output=True, text=True, timeout=90)
        return r.returncode == 0, r.stdout, r.stderr
    except subprocess.TimeoutExpired:
        return False, '', 'timeout'


def _change_state_windows(unit, action):
    from ..winsvc.client import call, SupervisorUnavailable
    from ..winsvc.programs import UNIT_TO_PROGRAM
    program = UNIT_TO_PROGRAM.get(unit)
    if not program:
        return False, '', f'no Windows service program for unit {unit}'
    verb = 'restart' if action == 'reload' else action
    try:
        resp = call(verb, program)
    except SupervisorUnavailable as exc:
        return False, '', str(exc)
    return bool(resp.get('ok')), '', resp.get('error', '')


@control_bp.route('/service/<unit>/<action>', methods=['POST'])
@login_required
def service_action(unit, action):
    _require_admin()
    if unit not in {s['unit'] for s in KNOWN_UNITS}:
        flash(f'Unknown unit: {unit}', 'danger')
        return redirect(url_for('control.index'))
    if action not in VALID_ACTIONS:
        flash(f'Unknown action: {action}', 'danger')
        return redirect(url_for('control.index'))
    ok, out, err = _change_state(unit, action)
    if ok:
        flash(f'{action} {unit}: OK', 'success')
    else:
        # Surface the underlying error so the sysop can fix it without
        # digging through logs. Common systemd ones: "a password is
        # required" (NOPASSWD rule missing), "command not allowed"
        # (sudoers path doesn't match the resolved systemctl binary).
        flash(f'{action} {unit} failed: {err or out or "no output"}',
              'danger')
    return redirect(url_for('control.index'))


def _read_journal_systemd(unit, lines=200):
    """Return ``journalctl`` output for *unit*. We never elevate via
    sudo here — that fails under the unit's restricted capability set.
    The service user just needs read access to the system journal
    (``systemd-journal`` / ``adm`` group on Debian/Ubuntu)."""
    try:
        r = _run_subprocess(
            ['journalctl', '-u', unit, '--no-pager',
             '-n', str(int(lines))],
            capture_output=True, text=True, timeout=15)
        if r.returncode != 0:
            log = (r.stderr or r.stdout
                   or '(journalctl returned non-zero with no output)')
            if 'No journal files' in log or 'Permission' in log:
                log += (
                    '\n\nHint: the service user needs read access to the '
                    'system journal. On Debian/Ubuntu run:\n'
                    f'    sudo usermod -aG systemd-journal,adm {os.getenv("USER", "<your-username>")}\n'
                    'then restart anetbbs-web.')
            return log
        return r.stdout or '(empty)'
    except Exception as exc:  # pylint: disable=broad-except
        return f'Could not read journal: {exc}'


def _read_journal_supervisor(unit, lines=200):
    """supervisorctl tail -- the [program:] stanzas in
    docker/single/supervisord.conf all log to stdout, captured by
    `docker logs` for the whole container; supervisorctl's own tail
    only sees what it's buffered since its own start, which is good
    enough for the panel's purposes."""
    program = UNIT_TO_SERVICE_NAME.get(unit)
    if not program:
        return f'No supervisor program mapped for unit {unit}'
    ok, out, err = _supervisorctl('tail', '-{}'.format(int(lines)), program)
    if not ok:
        return err or out or '(supervisorctl tail returned no output)'
    return out or '(empty)'


def _read_journal_windows(unit, lines=200):
    from ..winsvc.client import call, SupervisorUnavailable
    from ..winsvc.programs import UNIT_TO_PROGRAM
    program = UNIT_TO_PROGRAM.get(unit)
    if not program:
        return f'No Windows service program for unit {unit}'
    try:
        resp = call('tail', program, lines=int(lines))
    except SupervisorUnavailable as exc:
        return f'Could not read the log: {exc}'
    if not resp.get('ok'):
        return resp.get('error') or '(no output)'
    return resp.get('text') or '(empty)'


def _read_journal_rcd(unit, lines=200):
    """The service's output file under /var/log/anetbbs (daemon -o)."""
    from .. import rcd
    path = rcd.log_path(unit)
    try:
        return rcd.tail(path, lines=lines) or '(empty)'
    except FileNotFoundError:
        return f'No log yet: {path} (the service has not been started).'
    except PermissionError:
        return (f'Could not read {path}: permission denied. The folder is '
                'readable by the service user\'s group: check that the web '
                'service runs as that user.')
    except OSError as exc:
        return f'Could not read {path}: {exc}'


def _read_journal_launchd(unit, lines=200):
    """The service's output file under /Library/Logs/anetbbs (the
    LaunchDaemon's StandardOutPath)."""
    from .. import launchd
    path = launchd.log_path(unit)
    try:
        return launchd.tail(path, lines=lines) or '(empty)'
    except FileNotFoundError:
        return f'No log yet: {path} (the service has not been started).'
    except OSError as exc:
        return f'Could not read {path}: {exc}'


def _read_journal(unit, lines=200):
    if _RUNTIME == 'windows':
        return _read_journal_windows(unit, lines=lines)
    if _RUNTIME == 'rcd':
        return _read_journal_rcd(unit, lines=lines)
    if _RUNTIME == 'launchd':
        return _read_journal_launchd(unit, lines=lines)
    if _RUNTIME == 'docker-compose':
        from .control_docker import read_logs as _docker_read_logs
        return _docker_read_logs(unit, lines=lines)
    if _RUNTIME == 'docker-single':
        return _read_journal_supervisor(unit, lines=lines)
    return _read_journal_systemd(unit, lines=lines)


@control_bp.route('/service/<unit>/journal')
@login_required
def service_journal(unit):
    _require_admin()
    if unit not in {s['unit'] for s in KNOWN_UNITS}:
        abort(404)
    try:
        lines = max(20, min(5000, int(request.args.get('n', 200))))
    except (TypeError, ValueError):
        lines = 200
    log = _read_journal(unit, lines=lines)
    return render_template('admin/journal.html', unit=unit, log=log,
                           lines=lines)


@control_bp.route('/service/<unit>/journal.txt')
@login_required
def service_journal_download(unit):
    """Plain-text download of the journal — sysop can keep a copy or
    paste into a bug report."""
    _require_admin()
    if unit not in {s['unit'] for s in KNOWN_UNITS}:
        abort(404)
    try:
        lines = max(20, min(20000, int(request.args.get('n', 2000))))
    except (TypeError, ValueError):
        lines = 2000
    log = _read_journal(unit, lines=lines)
    ts = datetime.utcnow().strftime('%Y%m%dT%H%M%SZ')
    filename = f'{unit}-{ts}.log'
    return Response(
        log,
        mimetype='text/plain; charset=utf-8',
        headers={'Content-Disposition': f'attachment; filename={filename}'})


# ---------------------------------------------------------------------------
# NodeSpy + who-online — unchanged from the prior revision
# ---------------------------------------------------------------------------

@control_bp.route('/nodespy.json')
@login_required
def nodespy_json():
    """JSON snapshot of all live NodeActivity rows."""
    _require_admin()
    from ..models import NodeActivity
    rows = (NodeActivity.query.order_by(NodeActivity.slot).all())
    out = []
    cutoff = datetime.utcnow() - timedelta(minutes=5)
    for r in rows:
        if r.last_seen and r.last_seen < cutoff:
            continue
        out.append({
            'slot': r.slot,
            'username': r.username,
            'protocol': r.protocol,
            'peer': r.peer or '',
            'page': r.page or '',
            'action': r.action or '',
            'started': (r.started_at.isoformat() + 'Z') if r.started_at else '',
            'last_seen': (r.last_seen.isoformat() + 'Z') if r.last_seen else '',
        })
    return jsonify(out)


def _mark_spy_watched(rows):
    """Tell these nodes' sessions a sysop is looking, so they mirror
    their screens (BBSSession only does that while watched)."""
    from ..models import db
    try:
        if any([r.mark_spy_watched() for r in rows]):
            db.session.commit()
    except Exception:
        db.session.rollback()


@control_bp.route('/nodespy/<int:slot>')
@login_required
def nodespy_view(slot):
    _require_admin()
    from ..models import NodeActivity
    cutoff = datetime.utcnow() - timedelta(minutes=5)
    row = (NodeActivity.query
           .filter(NodeActivity.slot == slot)
           .filter(NodeActivity.last_seen >= cutoff)
           .first())
    if row is None:
        abort(404)
    _mark_spy_watched([row])
    return render_template('admin/nodespy.html', node=row)


@control_bp.route('/nodespy/<int:slot>/screen.json')
@login_required
def nodespy_screen_json(slot):
    """Live screen mirror poll -- admin-only (see BBSSession._spy_tee()'s
    own docstring for why this is safe to populate here but NOT on the
    public /watch page, which never calls this route or reads
    NodeActivity.last_screen at all)."""
    _require_admin()
    from ..models import NodeActivity
    cutoff = datetime.utcnow() - timedelta(minutes=5)
    row = (NodeActivity.query
           .filter(NodeActivity.slot == slot)
           .filter(NodeActivity.last_seen >= cutoff)
           .first())
    if row is not None:
        _mark_spy_watched([row])
    if row is None or not row.last_screen:
        resp = jsonify({'ok': False})
    else:
        resp = jsonify({
            'ok': True,
            'html': row.last_screen,
            'last_seen': (row.last_seen.isoformat() + 'Z') if row.last_seen else '',
        })
    # Defensive, not a confirmed cause: this is polled every second and
    # must never be served stale by a browser or intermediate cache.
    resp.headers['Cache-Control'] = 'no-store'
    return resp


@control_bp.route('/nodespy/<int:slot>/kick', methods=['POST'])
@login_required
def nodespy_kick(slot):
    """Forcibly disconnect the terminal session at this slot."""
    _require_admin()
    from ..models import db, NodeActivity, UserActivity
    reason = (request.form.get('reason') or '').strip() \
             or 'Disconnected by sysop'

    cutoff = datetime.utcnow() - timedelta(minutes=5)
    row = (NodeActivity.query
           .filter(NodeActivity.slot == slot)
           .filter(NodeActivity.last_seen >= cutoff)
           .first())
    if row is None:
        if request.headers.get('X-Requested-With') == 'XMLHttpRequest':
            return jsonify({'ok': False,
                            'error': f'no live session at slot {slot}'}), 404
        flash(f'No live session at slot {slot}.', 'warning')
        return redirect(url_for('control.index'))

    target_user = row.username
    row.kick_requested = True
    row.kick_reason = reason[:200]

    db.session.add(UserActivity(
        user_id=current_user.id,
        activity_type='kick_node',
        details=f'slot {slot} ({target_user}): {reason}',
        ip_address=request.remote_addr,
        service='web'))
    try:
        db.session.commit()
        ok = True
        msg = (f'Kick requested for {target_user} on slot {slot}. '
               f'They will be disconnected within ~5 seconds.')
    except Exception as exc:  # pylint: disable=broad-except
        db.session.rollback()
        ok = False
        msg = f'Kick flag commit failed: {exc}'

    if request.headers.get('X-Requested-With') == 'XMLHttpRequest':
        return jsonify({'ok': ok, 'message': msg})
    flash(msg, 'success' if ok else 'danger')
    return redirect(url_for('control.index'))


@control_bp.route('/who.json')
@login_required
def who_json():
    """Live who's-online JSON — used by the auto-refreshing panel.

    Includes every UserSession row (web and terminal alike — terminal
    presence also writes here, see core/presence.py), but only WEB
    rows are kickable from here: NodeSpy already owns terminal kicks
    (a live asyncio-polled connection, not a request-driven cookie
    session), and a UserSession.kick_requested flag would silently
    never take effect against a terminal process, which never runs
    web_app.py's before_request hooks at all."""
    _require_admin()
    from ..core.presence_labels import classify
    five_min_ago = datetime.utcnow() - timedelta(minutes=5)
    rows = (UserSession.query
            .filter(UserSession.last_seen >= five_min_ago)
            .order_by(UserSession.last_seen.desc()).all())
    out = []
    for r in rows:
        u = User.query.get(r.user_id) if r.user_id else None
        protocol, _where = classify(r.page)
        out.append({
            'id': r.id,
            'username': u.username if u else '?',
            'page': r.page or '',
            'ip': r.ip_address or '',
            'agent': (r.user_agent or '')[:40],
            'last_seen': (r.last_seen.isoformat() + 'Z') if r.last_seen else '',
            'protocol': protocol,
            'kickable': protocol == 'web',
        })
    return jsonify(out)


@control_bp.route('/who/<int:session_id>/kick', methods=['POST'])
@login_required
def who_kick(session_id):
    """Forcibly log out a web UserSession. Enforced on that browser's
    NEXT HTTP request (web_app.py's track_user_session() checks
    kick_requested); already-open web channels are disconnected immediately.
    Refuses a terminal-protocol row (see who_json()'s own
    docstring) rather than silently setting a flag that would never
    be checked."""
    _require_admin()
    from ..models import db, UserActivity
    from ..core.presence_labels import classify
    reason = (request.form.get('reason') or '').strip() \
             or 'Disconnected by sysop'

    row = UserSession.query.get(session_id)
    if row is None:
        if request.headers.get('X-Requested-With') == 'XMLHttpRequest':
            return jsonify({'ok': False, 'error': 'no such session'}), 404
        flash('No such session.', 'warning')
        return redirect(url_for('control.index'))

    protocol, _where = classify(row.page)
    if protocol != 'web':
        msg = f'Session {session_id} is a {protocol} session — use NodeSpy to kick it.'
        if request.headers.get('X-Requested-With') == 'XMLHttpRequest':
            return jsonify({'ok': False, 'error': msg}), 400
        flash(msg, 'warning')
        return redirect(url_for('control.index'))

    target_user = User.query.get(row.user_id) if row.user_id else None
    target_name = target_user.username if target_user else '?'
    row.kick_requested = True
    row.kick_reason = reason[:200]
    target_user_id, target_key = row.user_id, row.session_key

    db.session.add(UserActivity(
        user_id=current_user.id,
        activity_type='kick_web_session',
        details=f'session {session_id} ({target_name}): {reason}',
        ip_address=request.remote_addr,
        service='web'))
    try:
        db.session.commit()
        ok = True
        msg = (f'Kick requested for {target_name}. Live web channels disconnected; '
               'browser logout takes effect on their next request.')
    except Exception as exc:  # pylint: disable=broad-except
        db.session.rollback()
        ok = False
        msg = f'Kick flag commit failed: {exc}'

    if ok:
        from ..web_app import socketio
        socketio.revoke_web_session(target_user_id, target_key)

    if request.headers.get('X-Requested-With') == 'XMLHttpRequest':
        return jsonify({'ok': ok, 'message': msg})
    flash(msg, 'success' if ok else 'danger')
    return redirect(url_for('control.index'))


# ---------------------------------------------------------------------------
# Windows Control Center feed (read-only)
# ---------------------------------------------------------------------------
# The Windows tray app (anetbbs/winsvc/tray.py) shows a live view of the
# board. It runs as the signed-in sysop, not through a web login, so it
# authenticates with the service's control token instead: the same 256-bit
# secret that already lets it start and stop the service, readable only by
# administrators, the service and the sysop who installed it. Only requests
# from this PC are accepted, and this route changes nothing.

def _local_token_ok():
    import hmac
    token = os.environ.get('ANETBBS_SUPERVISOR_TOKEN', '')
    if _RUNTIME != 'windows' or len(token) < 32:
        return False
    if request.environ.get('REMOTE_ADDR') not in ('127.0.0.1', '::1'):
        return False
    auth = request.headers.get('Authorization', '')
    return auth.startswith('Bearer ') and hmac.compare_digest(auth[7:].strip(), token)


def _calls_by_hour(now):
    """Calls in the last 24 hours, bucketed by local hour of day (0-23)."""
    from datetime import timezone
    from ..models import CallerLog
    from ..features.lastcallers import exclude_hidden_accounts
    hours = [0] * 24
    rows = (exclude_hidden_accounts(CallerLog.query)
            .filter(CallerLog.started_at >= now - timedelta(days=1))
            .with_entities(CallerLog.started_at).all())
    for (started,) in rows:
        if started:
            hours[started.replace(tzinfo=timezone.utc).astimezone().hour] += 1
    return hours


def _time_bank(user_id):
    """Today's time use for the node's caller: used / daily limit (minutes)."""
    from ..models import UserTimeBudget, User as _User
    user = _User.query.get(user_id) if user_id else None
    if user is None or user.is_admin:
        return {'unlimited': True}
    budget = UserTimeBudget.query.filter_by(user_id=user_id).first()
    if not budget or not (budget.daily_limit_min or 0):
        return {'unlimited': True}
    return {'unlimited': False, 'used': budget.used_today_min or 0,
            'limit': budget.daily_limit_min, 'bank': budget.bank_minutes or 0}


@control_bp.route('/local/live.json')
def local_live_json():
    if not _local_token_ok():
        abort(404)
    from ..models import db, NodeActivity
    from ..version import VERSION
    from .pulse import _activity_snapshot, _service_snapshot
    now = datetime.utcnow()
    activity = _activity_snapshot(now)
    screens = {}
    try:
        cutoff = now - timedelta(minutes=5)
        rows = NodeActivity.query.filter(NodeActivity.last_seen >= cutoff).all()
        if request.args.get('screens') == '1':
            _mark_spy_watched(rows)
        for row in rows:
            screens[row.slot] = {'html': row.last_screen or '', 'peer': row.peer or '',
                                 'bank': _time_bank(row.user_id)}
    except Exception:
        db.session.rollback()
    for node in activity['nodes']:
        node.update(screens.get(node['slot'], {'html': '', 'peer': '', 'bank': {'unlimited': True}}))
    try:
        hours = _calls_by_hour(now)
    except Exception:
        db.session.rollback()
        hours = [0] * 24
    resp = jsonify({
        'version': VERSION,
        'bbs_name': current_app.config.get('BBS_NAME', 'ANetBBS'),
        'services': _service_snapshot(),
        'calls_by_hour': hours,
        **activity,
    })
    resp.headers['Cache-Control'] = 'no-store'
    return resp
