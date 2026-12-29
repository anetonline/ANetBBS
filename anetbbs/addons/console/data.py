"""Data access for the console. No Textual imports here, so every
function is unit-testable with a plain Flask app context.

Node, stats and kick logic is reused from the stock anetbbs-monitor
(anetbbs/monitor/app.py) rather than copied, so all three sysop views
(web NodeSpy, in-BBS Node Monitor, the two terminal tools) stay on the
same rules.
"""
import os
import re
import shutil
import subprocess
from collections import deque
from dataclasses import dataclass
from datetime import datetime, timedelta
from html.parser import HTMLParser


@dataclass
class NodeRow:
    slot: int
    username: str = ''
    protocol: str = ''
    peer: str = ''
    doing: str = ''
    online_for: str = ''
    idle: str = ''
    state: str = 'waiting'   # waiting | active | afk | stale


def fmt_delta(td):
    secs = max(0, int(td.total_seconds()))
    hours, rem = divmod(secs, 3600)
    mins, s = divmod(rem, 60)
    return f"{hours}:{mins:02d}:{s:02d}" if hours else f"{mins}:{s:02d}"


def fmt_hms(seconds):
    secs = max(0, int(seconds or 0))
    hours, rem = divmod(secs, 3600)
    mins, _s = divmod(rem, 60)
    return f"{hours}h {mins:02d}m"


def fmt_bytes(n):
    n = float(max(0, int(n or 0)))
    for unit in ('B', 'KB', 'MB', 'GB'):
        if n < 1024 or unit == 'GB':
            return f"{int(n)} {unit}" if unit == 'B' else f"{n:.1f} {unit}"
        n /= 1024.0
    return f"{n:.1f} GB"


def node_rows(now=None):
    """One NodeRow per configured slot, empty slots included."""
    from anetbbs.monitor.app import (
        fetch_live_nodes, _bbs_nodes, _AFK_ACTION_PREFIXES,
        STALE_WARNING_SECONDS, ONLINE_CUTOFF_MINUTES)
    now = now or datetime.utcnow()
    live = fetch_live_nodes()
    total = max([_bbs_nodes()] + list(live.keys()))
    rows = []
    for slot in range(1, total + 1):
        n = live.get(slot)
        if n is None:
            rows.append(NodeRow(slot=slot))
            continue
        doing = n.action or n.page or ''
        idle_td = now - n.last_seen if n.last_seen else timedelta(0)
        if doing.startswith(_AFK_ACTION_PREFIXES):
            state = 'afk'
        elif idle_td.total_seconds() >= ONLINE_CUTOFF_MINUTES * 60 - STALE_WARNING_SECONDS:
            state = 'stale'
        else:
            state = 'active'
        rows.append(NodeRow(
            slot=slot, username=n.username or '?', protocol=(n.protocol or '').upper(),
            peer=n.peer or '', doing=doing,
            online_for=fmt_delta(now - n.started_at) if n.started_at else '',
            idle=fmt_delta(idle_td), state=state))
    return rows


def calls_per_hour(hours=24, now=None):
    """Logon counts per hour, oldest first, for the dashboard sparkline."""
    from anetbbs.models import db, CallerLog
    now = now or datetime.utcnow()
    start = (now - timedelta(hours=hours - 1)).replace(minute=0, second=0, microsecond=0)
    buckets = [0] * hours
    for (started,) in (db.session.query(CallerLog.started_at)
                       .filter(CallerLog.started_at >= start)):
        if started is None:
            continue
        idx = int((started - start).total_seconds() // 3600)
        if 0 <= idx < hours:
            buckets[idx] += 1
    return buckets


def dashboard_snapshot(stats=True):
    """The dashboard's data. stats=False skips the totals and the 24-hour
    graph ('stats' and 'hourly' are None): those count whole tables."""
    from anetbbs.monitor.app import fetch_stats
    nodes = node_rows()
    return {
        'nodes': nodes,
        'online': sum(1 for n in nodes if n.username),
        'total_slots': len(nodes),
        'stats': fetch_stats() if stats else None,
        'hourly': calls_per_hour() if stats else None,
    }


def kick(slot, reason):
    from anetbbs.monitor.app import kick_node
    return kick_node(slot, reason)


def recent_callers(limit=300):
    from anetbbs.core.tz import fmt_eastern
    from anetbbs.models import CallerLog
    rows = (CallerLog.query.order_by(CallerLog.started_at.desc())
            .limit(limit).all())
    return [(fmt_eastern(c.started_at, '%Y-%m-%d %H:%M'), c.username or '',
             (c.service or '').upper(), c.ip_address or '', c.country or '',
             fmt_hms(c.duration_seconds) if c.duration_seconds else '',
             c.origin_bbs or 'local') for c in rows]


# ── Node spy ─────────────────────────────────────────────────────────

def node_screen_html(slot):
    """The admin NodeSpy screen snapshot for a live slot (HTML written
    by core/session.py's _spy_tee), or None."""
    from anetbbs.models import NodeActivity, db
    from anetbbs.monitor.app import ONLINE_CUTOFF_MINUTES
    cutoff = datetime.utcnow() - timedelta(minutes=ONLINE_CUTOFF_MINUTES)
    row = (NodeActivity.query.filter(NodeActivity.slot == slot)
           .filter(NodeActivity.last_seen >= cutoff).first())
    if row is None:
        return None
    # The session mirrors its screen only while someone is watching.
    try:
        if row.mark_spy_watched():
            db.session.commit()
    except Exception:
        db.session.rollback()
    return row.last_screen or ''


_COLOR_RE = re.compile(r'(?<![-\w])color\s*:\s*(#[0-9a-fA-F]{6})')
_BG_RE = re.compile(r'background-color\s*:\s*(#[0-9a-fA-F]{6})')


class _SpyParser(HTMLParser):
    """Turns the snapshot's <span style=...>/<br> HTML into
    (text, fg, bg) runs. Only the tags cells_to_html() writes are
    understood; anything else is ignored as text-free markup."""

    def __init__(self):
        super().__init__(convert_charrefs=True)
        self.runs = []
        self._stack = [(None, None)]

    def handle_starttag(self, tag, attrs):
        if tag == 'br':
            self.runs.append(('\n', None, None))
        elif tag == 'span':
            style = dict(attrs).get('style') or ''
            fg = _COLOR_RE.search(style)
            bg = _BG_RE.search(style)
            self._stack.append((fg.group(1) if fg else None, bg.group(1) if bg else None))

    def handle_endtag(self, tag):
        if tag == 'span' and len(self._stack) > 1:
            self._stack.pop()

    def handle_data(self, data):
        fg, bg = self._stack[-1]
        self.runs.append((data, fg, bg))


def parse_spy_html(html):
    """Returns a list of (text, fg, bg) runs. The stored snapshot is
    trimmed from the front (session.py keeps the last 4000 chars), so it
    can start mid-tag or mid-row: everything before the first complete
    row break is dropped instead of being shown as stray markup."""
    if not html:
        return []
    first_br = html.find('<br>')
    if first_br != -1 and not html.startswith('<span') and not html.startswith('<br>'):
        html = html[first_br + len('<br>'):]
    p = _SpyParser()
    p.feed(html)
    p.close()
    return p.runs


# ── systemd services ─────────────────────────────────────────────────

SERVICE_PATTERN = 'anetbbs*'


def runtime():
    """The service manager. The console is a separate download, so it
    may run on an older core that has no anetbbs.runtime."""
    try:
        from anetbbs.runtime import RUNTIME
        return RUNTIME
    except ImportError:
        return os.environ.get('ANETBBS_RUNTIME') or 'systemd'


def _run(cmd, timeout=6):
    return subprocess.run(cmd, capture_output=True, text=True, timeout=timeout)


def _windows_services():
    """The ANetBBS service's programs, from its supervisor."""
    from anetbbs.winsvc.client import call, SupervisorUnavailable
    try:
        resp = call('status', timeout=5)
    except SupervisorUnavailable as exc:
        return [], str(exc)
    if not resp.get('ok'):
        return [], resp.get('error') or 'the ANetBBS service refused the request'
    rows = []
    for prog in resp.get('programs', []):
        memory = ''
        if prog.get('pid'):
            try:
                import psutil
                memory = fmt_bytes(psutil.Process(prog['pid']).memory_info().rss)
            except Exception:
                pass
        started = prog.get('started_at')
        rows.append({
            'unit': prog['name'],
            'description': prog.get('description', ''),
            'active': 'active' if prog.get('state') == 'RUNNING' else 'inactive',
            'sub': prog.get('state', '').lower(),
            'pid': str(prog['pid']) if prog.get('pid') else '',
            'memory': memory,
            'since': (datetime.fromtimestamp(started).strftime('%Y-%m-%d %H:%M:%S')
                      if started and prog.get('pid') else ''),
        })
    return rows, None


def _windows_log(unit, lines):
    from anetbbs.winsvc import programs as P
    if unit not in P.PROGRAMS and unit != 'service':
        return ['Invalid program name.']
    path = P.log_dir() / f'{unit}.log'
    try:
        with open(path, 'rb') as f:
            f.seek(0, os.SEEK_END)
            f.seek(max(0, f.tell() - 256 * 1024))
            text = f.read().decode('utf-8', errors='replace')
    except OSError as exc:
        return [f'Cannot read {path}: {exc}']
    return text.splitlines()[-int(lines):]


def _rcd_services():
    """FreeBSD: the anetbbs rc.d services, from their daemon(8)
    supervisors (no subprocess)."""
    from anetbbs import rcd
    rows = []
    for unit, name in rcd.SERVICES.items():
        if not rcd.installed(unit):
            continue
        sup, child = rcd.find(unit)
        memory = since = ''
        if child:
            try:
                import psutil
                memory = fmt_bytes(psutil.Process(child).memory_info().rss)
            except Exception:
                pass
            started = rcd.started_at(child)
            if started:
                since = datetime.fromtimestamp(started).strftime('%Y-%m-%d %H:%M:%S')
        rows.append({
            'unit': name,
            'description': rcd.description(unit),
            'active': 'active' if child else ('activating' if sup else 'inactive'),
            'sub': 'running' if child else ('auto-restart' if sup else 'dead'),
            'pid': str(child) if child else '',
            'memory': memory,
            'since': since,
        })
    if not rows:
        return [], 'No anetbbs rc.d services are installed.'
    return sorted(rows, key=lambda r: r['unit']), None


def _rcd_log(name, lines):
    from anetbbs import rcd
    unit = next((u for u, n in rcd.SERVICES.items() if n == name or u == name), None)
    if unit is None:
        return ['Invalid service name.']
    path = rcd.log_path(unit)
    try:
        return rcd.tail(path, lines=int(lines)).splitlines()
    except FileNotFoundError:
        return [f'No log yet at {path}.']
    except PermissionError:
        return [f'Cannot read {path}: run the console as root or as the anetbbs user.']
    except OSError as exc:
        return [f'Cannot read {path}: {exc}']


def _launchd_services():
    """macOS: the anetbbs LaunchDaemons, from `launchctl print` (which
    needs no root)."""
    from anetbbs import launchd
    rows = []
    for unit in launchd.SERVICES:
        if not launchd.installed(unit):
            continue
        info = launchd.status(unit)
        pid = info['pid']
        memory = since = ''
        if pid:
            try:
                import psutil
                memory = fmt_bytes(psutil.Process(pid).memory_info().rss)
            except Exception:
                pass
            started = launchd.started_at(pid)
            if started:
                since = datetime.fromtimestamp(started).strftime('%Y-%m-%d %H:%M:%S')
        if pid:
            active, sub = 'active', 'running'
        elif info['loaded']:
            # Loaded with no process: launchd is holding it back between
            # restarts (KeepAlive's throttle) after it exited.
            active, sub = 'activating', 'auto-restart'
        else:
            active, sub = 'inactive', 'dead'
        rows.append({
            'unit': unit,
            'description': launchd.description(unit),
            'active': active,
            'sub': sub,
            'pid': str(pid) if pid else '',
            'memory': memory,
            'since': since,
        })
    if not rows:
        return [], 'No anetbbs LaunchDaemons are installed.'
    return sorted(rows, key=lambda r: r['unit']), None


def _launchd_log(unit, lines):
    from anetbbs import launchd
    if unit not in launchd.SERVICES:
        return ['Invalid service name.']
    path = launchd.log_path(unit)
    try:
        return launchd.tail(path, lines=int(lines)).splitlines()
    except FileNotFoundError:
        return [f'No log yet at {path}.']
    except PermissionError:
        return [f'Cannot read {path}: run the console with sudo, as an admin account, '
                'or as the _anetbbs account.']
    except OSError as exc:
        return [f'Cannot read {path}: {exc}']


def list_services():
    """Returns (rows, message). rows is a list of dicts; message is set
    when systemd is unavailable (Docker) or the query failed. On Windows
    the rows are the ANetBBS service's programs; on FreeBSD its rc.d
    services; on macOS its LaunchDaemons."""
    if os.name == 'nt':
        return _windows_services()
    if runtime() == 'rcd':
        return _rcd_services()
    if runtime() == 'launchd':
        return _launchd_services()
    if not shutil.which('systemctl'):
        return [], 'systemd is not available on this host.'
    try:
        units = _run(['systemctl', 'list-units', '--type=service', '--all',
                      '--plain', '--no-legend', '--no-pager', SERVICE_PATTERN])
    except (OSError, subprocess.TimeoutExpired) as exc:
        return [], f'systemctl failed: {exc}'
    names = [line.split()[0] for line in units.stdout.splitlines() if line.strip()]
    if not names:
        return [], 'No anetbbs* services found.'
    props = 'Id,Description,ActiveState,SubState,MainPID,MemoryCurrent,ActiveEnterTimestamp'
    try:
        show = _run(['systemctl', 'show', '--no-pager', '-p', props] + names)
    except (OSError, subprocess.TimeoutExpired) as exc:
        return [], f'systemctl failed: {exc}'
    return parse_systemctl_show(show.stdout), None


def parse_systemctl_show(text):
    rows = []
    for block in text.strip().split('\n\n'):
        d = {}
        for line in block.splitlines():
            k, _, v = line.partition('=')
            d[k] = v
        if not d.get('Id'):
            continue
        mem = d.get('MemoryCurrent', '')
        rows.append({
            'unit': d['Id'],
            'description': d.get('Description', ''),
            'active': d.get('ActiveState', ''),
            'sub': d.get('SubState', ''),
            'pid': d.get('MainPID', '') if d.get('MainPID') not in ('', '0') else '',
            'memory': fmt_bytes(int(mem)) if mem.isdigit() else '',
            'since': d.get('ActiveEnterTimestamp', ''),
        })
    return sorted(rows, key=lambda r: r['unit'])


def service_journal(unit, lines=200):
    """Recent journal lines for one unit, or an explanation of why they
    can't be read (journal access needs the adm/systemd-journal group)."""
    if not re.fullmatch(r'[A-Za-z0-9@._:-]+', unit or ''):
        return ['Invalid unit name.']
    if os.name == 'nt':
        return _windows_log(unit, lines)
    if runtime() == 'rcd':
        return _rcd_log(unit, lines)
    if runtime() == 'launchd':
        return _launchd_log(unit, lines)
    if not shutil.which('journalctl'):
        return ['journalctl is not available on this host.']
    try:
        r = _run(['journalctl', '-u', unit, '-n', str(int(lines)), '--no-pager',
                  '-o', 'short-iso'], timeout=10)
    except (OSError, subprocess.TimeoutExpired) as exc:
        return [f'journalctl failed: {exc}']
    out = r.stdout.splitlines()
    if r.returncode != 0 or not out:
        err = r.stderr.strip() or 'No journal entries visible.'
        return [err, '', 'Journal access usually needs membership in the '
                'systemd-journal or adm group.']
    return out


# ── Log follower ─────────────────────────────────────────────────────

class LogFollower:
    """Bounded tail -f for bbs.log. Reads at most max_read bytes per
    poll and keeps at most `keep` lines, so a huge or fast-growing log
    can't balloon memory (the v1.0.54 bbs.log OOM lesson)."""

    def __init__(self, path, keep=5000, max_read=512 * 1024):
        self.path = path
        self.lines = deque(maxlen=keep)
        self.max_read = max_read
        self._pos = None
        self._partial = ''
        self._inode = None

    def initial(self, count=2000):
        from anetbbs.monitor.app import tail_lines
        st = os.stat(self.path)
        self._inode = st.st_ino
        self._pos = st.st_size
        lines = tail_lines(self.path, target_lines=count)[-count:]
        self.lines.extend(lines)
        return lines

    def poll(self):
        """Returns newly appended complete lines (possibly empty).
        Handles rotation (inode change) and truncation by restarting
        at the top of the new file."""
        try:
            st = os.stat(self.path)
        except OSError:
            return []
        if self._pos is None or st.st_ino != self._inode or st.st_size < self._pos:
            self._inode = st.st_ino
            self._pos = 0
            self._partial = ''
        if st.st_size == self._pos:
            return []
        with open(self.path, 'rb') as f:
            f.seek(self._pos)
            data = f.read(self.max_read)
        self._pos += len(data)
        text = self._partial + data.decode('utf-8', errors='replace')
        parts = text.split('\n')
        self._partial = parts.pop()
        if len(self._partial) > 64 * 1024:   # runaway line with no newline
            parts.append(self._partial)
            self._partial = ''
        new = [p.rstrip('\r') for p in parts]
        self.lines.extend(new)
        return new


def default_log_path(config):
    from anetbbs.config import get_config
    return (config.get('LOG_FILE') or getattr(get_config(), 'LOG_FILE', None)
            or os.path.join(config.get('BASE_DIR', '.'), 'bbs.log'))


LEVEL_RE = re.compile(r' - (DEBUG|INFO|WARNING|ERROR|CRITICAL) - ')


_LOG_LINE_RE = re.compile(
    r'^\d{4}-\d\d-\d\d (\d\d:\d\d:\d\d)[,.]\d+ - ([\w.]+) - (\w+) - (.*)$')


def compact_log_line(line):
    """'2026-12-01 10:38:00,123 - anetbbs.echomail.binkp - WARNING - x'
    -> '10:38:00 W binkp: x' for the narrow dashboard panel. Lines in any
    other shape (tracebacks, continuation lines) come back unchanged."""
    m = _LOG_LINE_RE.match(line)
    if not m:
        return line
    clock, logger, level, msg = m.groups()
    return f"{clock} {level[:1]} {logger.rsplit('.', 1)[-1]}: {msg}"


def log_level(line):
    m = LEVEL_RE.search(line)
    return m.group(1) if m else ''
