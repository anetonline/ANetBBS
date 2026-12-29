# anetbbs/winsvc/tray.py
"""ANetBBS Control Center: the Windows tray icon and its window.

    pythonw -m anetbbs.winsvc.tray [--minimized] [--open-web]

Runs as the signed-in sysop, without administrator rights. It controls
the service through the rights setup.py granted the installing account
(start/stop on the service, read access to the control token), and
shows the Control Center (anetbbs/winsvc/cc/) in the sysop's default
browser (an app window when that browser can make one; open_app_window),
served from 127.0.0.1 by this process. Being served from here rather
than by the BBS's own web server is what lets the window open, and
start the BBS, while the BBS is stopped.

The local server only accepts requests that carry this run's random
token (a cookie set from the one-time URL the window opens with).
State-changing calls must also send an X-Control-Center header, which a
web page on another site cannot add without a CORS preflight this server
never approves.
"""
import hmac
import json
import mimetypes
import os
import re
import secrets
import subprocess
import sys
import threading
import time
import urllib.error
import urllib.request
from http import cookies
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs, urlparse

from . import programs as P

CC_DIR = Path(__file__).resolve().parent / 'cc'
ICON = P.INSTALL_DIR / 'deploy' / 'windows' / 'anetbbs.ico'
ICON_STOPPED = P.INSTALL_DIR / 'deploy' / 'windows' / 'anetbbs-stopped.ico'
APPDATA = Path(os.environ.get('LOCALAPPDATA') or Path.home()) / 'ANetBBS'
INSTANCE_FILE = APPDATA / 'tray.json'
_NO_WINDOW = getattr(subprocess, 'CREATE_NO_WINDOW', 0)

# Web admin pages the Control Center links to for full editing.
WEB_ADMIN = {
    'users': '/admin/users', 'doors': '/admin/games/list', 'messages': '/admin/boards',
    'files': '/admin/file-areas', 'networks': '/admin/echomail', 'backups': '/admin/backups',
    'settings': '/admin/settings', 'services': '/admin/control', 'admin': '/admin',
    'nodespy': '/admin/control/nodespy/',
}


# ── talking to the service ────────────────────────────────────────────────

class Backend:
    def __init__(self):
        self._lock = threading.Lock()
        self._fw_lock = threading.Lock()   # one firewall read at a time
        self.last = {}

    @staticmethod
    def service_state():
        if os.name != 'nt':
            return 'RUNNING'
        from . import scm
        return scm.query_state()

    def state(self, screens=False):
        # screens: the Control Center page is open and shows node screens,
        # so the BBS should mirror them. The tray's own 5 s refresh only
        # needs the node list.
        from .client import call, SupervisorUnavailable
        out = {'service': self.service_state(), 'programs': [], 'board': None, 'live': None,
               'web_admin': WEB_ADMIN, 'error': None, 'firewall': None}
        if out['service'] == 'RUNNING':
            try:
                resp = call('status', timeout=5)
                out['programs'] = resp.get('programs', [])
                out['board'] = resp.get('board')
            except SupervisorUnavailable as exc:
                out['error'] = str(exc)
            if out['board']:
                out['live'] = self._live(out['board']['web_port'], screens)
                out['firewall'] = self.firewall_check(out['board'].get('firewall'))
        with self._lock:
            self.last = out
        return out

    _fw_cache = (0.0, None)
    FW_CHECK_SECONDS = 30
    FW_RETRY_SECONDS = 10

    @staticmethod
    def read_firewall_rules():
        """The ANetBBS rules Windows Firewall has now: {name: (proto, port,
        remote, enabled)}, or None if they can't be read."""
        if os.name != 'nt':
            return None
        script = (
            "Get-NetFirewallRule -DisplayName 'ANetBBS *' -EA SilentlyContinue | "
            "Where-Object { [string]$_.Direction -eq 'Inbound' } | "
            "ForEach-Object { $p = $_ | Get-NetFirewallPortFilter; $a = $_ | Get-NetFirewallAddressFilter; "
            "[pscustomobject]@{ n = $_.DisplayName; proto = [string]$p.Protocol; "
            "port = (@($p.LocalPort) -join ','); remote = (@($a.RemoteAddress) -join ','); "
            "on = [string]$_.Enabled } } | ConvertTo-Json -Compress")
        try:
            r = subprocess.run(['powershell', '-NoProfile', '-NonInteractive', '-Command', script],
                               capture_output=True, text=True, timeout=60, creationflags=_NO_WINDOW)
        except (OSError, subprocess.SubprocessError):
            return None
        if r.returncode != 0:
            return None
        text = r.stdout.strip()
        if not text:
            return {}
        try:
            rows = json.loads(text)
        except ValueError:
            return None
        if isinstance(rows, dict):
            rows = [rows]
        return {row['n']: (row['proto'].upper(), row['port'], row['remote'].lower(), row['on'] == 'True')
                for row in rows if isinstance(row, dict) and 'n' in row}

    def firewall_check(self, wanted):
        """Compare the rules the BBS needs (from the service) with the real
        ones. {'ok', 'reach', 'missing': [...], 'extra': [...]} or None.

        Reading the rules runs PowerShell, which can take many seconds, and
        both the tray's timer and the open window ask every few seconds: so
        only one read runs at a time (the others use the last result), and
        a failed read is remembered too, not retried on every call."""
        if not wanted:
            return None
        stamp, have = self._fw_cache
        if have is None:
            ttl = self.FW_RETRY_SECONDS if stamp else 0
        elif not compare_firewall(wanted, have)['ok']:
            ttl = self.FW_RETRY_SECONDS   # being fixed, probably: notice soon
        else:
            ttl = self.FW_CHECK_SECONDS
        if time.time() - stamp >= ttl and self._fw_lock.acquire(blocking=False):
            try:
                have = self.read_firewall_rules()
                self._fw_cache = (time.time(), have)
            finally:
                self._fw_lock.release()
        if have is None:
            return None
        return compare_firewall(wanted, have)

    @staticmethod
    def _live(web_port, screens=False):
        from .client import _endpoint, SupervisorUnavailable
        try:
            _, token = _endpoint()
        except SupervisorUnavailable:
            return None
        req = urllib.request.Request(f'http://127.0.0.1:{int(web_port)}/admin/control/local/live.json'
                                     + ('?screens=1' if screens else ''),
                                     headers={'Authorization': f'Bearer {token}'})
        try:
            with urllib.request.urlopen(req, timeout=5) as r:  # nosec B310 -- fixed http://127.0.0.1 URL
                return json.loads(r.read(8 * 1024 * 1024))
        except (OSError, ValueError, urllib.error.URLError):
            return None

    def action(self, name, program=None):
        """Run one Control Center action. Returns (ok, message)."""
        from .client import call, SupervisorUnavailable
        if name in ('start', 'stop', 'restart'):
            if os.name != 'nt':
                return False, 'Only on Windows'
            from . import scm
            try:
                if name in ('stop', 'restart'):
                    if not scm.stop():
                        return False, 'The BBS did not stop in time'
                if name in ('start', 'restart'):
                    if not scm.start():
                        return False, 'The BBS did not start; see the service log'
            except RuntimeError as exc:
                return False, _friendly_sc_error(str(exc))
            return True, {'start': 'The BBS is starting', 'stop': 'The BBS is shut down',
                          'restart': 'The BBS restarted'}[name]
        verbs = {'restart_services': ('restart_all', None), 'program_restart': ('restart', program),
                 'program_start': ('start', program), 'program_stop': ('stop', program),
                 'program_enable': ('enable', program), 'program_disable': ('disable', program)}
        if name not in verbs:
            return False, 'Unknown action'
        verb, prog = verbs[name]
        if prog is not None and prog not in P.PROGRAMS:
            return False, 'Unknown service'
        try:
            resp = call(verb, prog)
        except SupervisorUnavailable as exc:
            return False, str(exc)
        return bool(resp.get('ok')), resp.get('error') or 'Done'

    def _registry(self):
        board = (self.last or {}).get('board') or {}
        return board.get('registry_url') or None

    def _github_repo(self):
        from .updater import DEFAULT_GITHUB_REPO
        board = (self.last or {}).get('board') or {}
        return board.get('update_github_repo', DEFAULT_GITHUB_REPO)

    def update_check(self):
        from . import updater
        try:
            info = updater.check(self._registry(), github_repo=self._github_repo())
        except (updater.UpdateError, OSError) as exc:
            return {'ok': False, 'message': str(exc)}
        with self._lock:
            self._update_info = info
        return {'ok': True, 'current': info['current'], 'latest': info['latest'],
                'newer': info['newer'], 'has_installer': bool(info['installer']),
                'source': info.get('source') or ''}

    def update_install(self):
        """Download, verify and start the installer. True when it started."""
        from . import updater
        with self._lock:
            info = getattr(self, '_update_info', None)
        if not info:
            return False, 'Check for updates first'
        if not info.get('installer'):
            return False, 'This release has no Windows installer on the update server yet'
        try:
            locked = updater.download_and_verify(info)
        except (updater.UpdateError, OSError) as exc:
            return False, str(exc)
        if not updater.launch_installer(locked):
            return False, 'The update was cancelled'
        return True, f"Installing {info['latest']}: the BBS restarts by itself when it is done"

    @staticmethod
    def log(program, lines=200):
        from .client import call, SupervisorUnavailable
        if program not in P.PROGRAMS:
            return ''
        try:
            resp = call('tail', program, lines=lines)
        except SupervisorUnavailable as exc:
            return f'({exc})'
        return resp.get('text', '')


def compare_firewall(wanted, have):
    """wanted: {'reach', 'rules': [[name, proto, port], ...]} from the
    service; have: read_firewall_rules(). Each missing or wrong rule is
    listed by name (with its port), and rules the BBS no longer needs too."""
    remote = 'any' if wanted.get('reach') == 'internet' else 'localsubnet'
    missing, names = [], set()
    for name, proto, port in wanted.get('rules', []):
        names.add(name)
        got = have.get(name)
        if not got or got[0] != proto or got[1] != port or got[2] != remote or not got[3]:
            missing.append(f'{name[len("ANetBBS "):]} ({proto} {port})')
    extra = [n[len('ANetBBS '):] for n in have if n not in names]
    return {'ok': not missing and not extra, 'reach': wanted.get('reach', 'lan'),
            'missing': missing, 'extra': extra}


def _friendly_sc_error(text):
    if 'Access is denied' in text or ' 5:' in text:
        return ('Windows refused: this account may not control the ANetBBS service. '
                'Run the Control Center as an administrator once, or reinstall ANetBBS from this account.')
    return text


# ── the local web server behind the window ────────────────────────────────

class ControlServer:
    def __init__(self, backend):
        self.backend = backend
        self.token = secrets.token_urlsafe(32)
        self.on_quit = None   # set by the tray icon: closes the tray app
        server = self

        class Handler(BaseHTTPRequestHandler):
            server_version = 'ANetBBS-ControlCenter'

            def log_message(self, *a):  # keep pythonw quiet
                pass

            def _authed(self):
                c = cookies.SimpleCookie(self.headers.get('Cookie', ''))
                got = c['cc'].value if 'cc' in c else ''
                return hmac.compare_digest(got, server.token)

            def _send(self, code, body=b'', ctype='application/json', extra=None):
                self.send_response(code)
                self.send_header('Content-Type', ctype)
                self.send_header('Content-Length', str(len(body)))
                self.send_header('Cache-Control', 'no-store')
                self.send_header('X-Content-Type-Options', 'nosniff')
                self.send_header('X-Frame-Options', 'DENY')
                self.send_header('Content-Security-Policy',
                                 "default-src 'self'; style-src 'self' 'unsafe-inline'; "
                                 "img-src 'self' data:; frame-src 'self' about:; "
                                 "connect-src 'self'; frame-ancestors 'none'")
                for k, v in (extra or {}).items():
                    self.send_header(k, v)
                self.end_headers()
                if self.command != 'HEAD':
                    self.wfile.write(body)

            def _json(self, obj, code=200):
                self._send(code, json.dumps(obj).encode('utf-8'))

            def do_GET(self):
                url = urlparse(self.path)
                if url.path == '/open':
                    key = parse_qs(url.query).get('k', [''])[0]
                    if not hmac.compare_digest(key, server.token):
                        return self._send(403, b'forbidden', 'text/plain')
                    return self._send(302, b'', 'text/plain', {
                        'Location': '/',
                        'Set-Cookie': f'cc={server.token}; HttpOnly; SameSite=Strict; Path=/'})
                if not self._authed():
                    return self._send(403, b'Open the Control Center from the ANetBBS tray icon.',
                                      'text/plain; charset=utf-8')
                if url.path == '/api/state':
                    return self._json(server.backend.state(screens=True))
                if url.path == '/api/log':
                    q = parse_qs(url.query)
                    lines = int((q.get('lines') or ['200'])[0] or 200)
                    return self._json({'text': server.backend.log((q.get('name') or [''])[0],
                                                                  max(10, min(lines, 2000)))})
                rel = 'index.html' if url.path in ('', '/') else url.path.lstrip('/')
                path = (CC_DIR / rel).resolve()
                if CC_DIR not in path.parents or not path.is_file():
                    return self._send(404, b'not found', 'text/plain')
                ctype = mimetypes.guess_type(path.name)[0] or 'application/octet-stream'
                if ctype.startswith('text/') or ctype in ('application/javascript',):
                    ctype += '; charset=utf-8'
                return self._send(200, path.read_bytes(), ctype)

            def do_POST(self):
                if not self._authed() or self.headers.get('X-Control-Center') != '1':
                    return self._send(403, b'forbidden', 'text/plain')
                length = min(int(self.headers.get('Content-Length') or 0), 65536)
                try:
                    body = json.loads(self.rfile.read(length) or b'{}')
                except ValueError:
                    return self._json({'ok': False, 'message': 'bad request'}, 400)
                url = urlparse(self.path)
                if url.path == '/api/action':
                    ok, msg = server.backend.action(str(body.get('action', '')), body.get('program'))
                    return self._json({'ok': ok, 'message': msg})
                if url.path == '/api/open-web':
                    open_web_admin(server.backend, str(body.get('page', 'admin')),
                                   str(body.get('suffix', '')))
                    return self._json({'ok': True})
                if url.path == '/api/update/check':
                    return self._json(server.backend.update_check())
                if url.path == '/api/update/install':
                    ok, msg = server.backend.update_install()
                    if ok and server.on_quit:
                        # The installer replaces the Python this runs on;
                        # it starts the tray again when it is done.
                        threading.Timer(1.0, server.on_quit).start()
                    return self._json({'ok': ok, 'message': msg})
                if url.path == '/api/firewall':
                    argv = [sys.executable.replace('pythonw.exe', 'python.exe'), '-m',
                            'anetbbs.winsvc', 'firewall']
                    if body.get('reach') in ('lan', 'internet'):
                        argv.append(body['reach'])   # otherwise: same reach, rules brought up to date
                    elevate(argv)
                    server.backend._fw_cache = (0.0, None)   # check again on the next refresh
                    return self._json({'ok': True, 'message': 'Confirm the Windows prompt to change the firewall'})
                return self._send(404, b'not found', 'text/plain')

        self.httpd = ThreadingHTTPServer(('127.0.0.1', 0), Handler)
        self.httpd.daemon_threads = True
        self.port = self.httpd.server_address[1]
        threading.Thread(target=self.httpd.serve_forever, daemon=True, name='cc-http').start()

    def open_url(self):
        return f'http://127.0.0.1:{self.port}/open?k={self.token}'


# Browsers that open a frameless app window with --app (Chromium-based).
APP_WINDOW_BROWSERS = {'chrome.exe', 'msedge.exe', 'brave.exe', 'vivaldi.exe', 'chromium.exe'}


def _command_exe(command):
    """The program path at the start of a registry shell command line."""
    command = (command or '').strip()
    if command.startswith('"'):
        return command[1:].split('"', 1)[0]
    return command.split(' ', 1)[0]


def default_browser():
    """Path of the sysop's default web browser, or None if Windows doesn't say."""
    if sys.platform != 'win32':
        return None
    import winreg
    for scheme in ('https', 'http'):
        try:
            with winreg.OpenKey(winreg.HKEY_CURRENT_USER,
                                r'Software\Microsoft\Windows\Shell\Associations\UrlAssociations'
                                rf'\{scheme}\UserChoice') as k:
                prog_id = winreg.QueryValueEx(k, 'ProgId')[0]
            with winreg.OpenKey(winreg.HKEY_CLASSES_ROOT, rf'{prog_id}\shell\open\command') as k:
                exe = _command_exe(winreg.QueryValueEx(k, '')[0])
        except OSError:
            continue
        if exe and os.path.isfile(exe):
            return exe
    return None


def window_profile(exe_name):
    """The browser profile folder the Control Center's app window uses."""
    return APPDATA / ('window' if exe_name == 'msedge.exe' else 'window-' + exe_name[:-4])


def open_app_window(url, browser=None):
    """Show `url` in the sysop's default browser: as a frameless app window
    with its own profile when that browser supports one (Chrome, Edge,
    Brave, Vivaldi), else as an ordinary window of that browser (Firefox)."""
    browser = browser if browser is not None else default_browser()
    name = (browser or '').replace('\\', '/').rsplit('/', 1)[-1].lower()
    if name in APP_WINDOW_BROWSERS:
        profile = window_profile(name)
        profile.mkdir(parents=True, exist_ok=True)
        subprocess.Popen([browser, f'--app={url}', f'--user-data-dir={profile}',
                          '--window-size=1440,920', '--no-first-run', '--no-default-browser-check'],
                         creationflags=_NO_WINDOW)
    else:
        import webbrowser
        webbrowser.open(url)


def is_window_browser(exe_name, command_line):
    """True for the main process of a browser showing a Control Center app
    window: it runs with that window's own profile (helper processes carry
    --type=; the sysop's everyday browser uses its usual profile)."""
    exe_name = exe_name.lower()
    if exe_name not in APP_WINDOW_BROWSERS or '--type=' in command_line:
        return False
    profile = re.escape(str(window_profile(exe_name)))
    return re.search(r'--user-data-dir="?' + profile + r'(?=["\s\\/]|$)',
                     command_line, re.IGNORECASE) is not None


def _browser_processes():
    """(pid, exe name, command line) of the app-window browsers running (Windows)."""
    import ctypes
    from ctypes import wintypes as W
    k32 = ctypes.WinDLL('kernel32', use_last_error=True)
    ntdll = ctypes.WinDLL('ntdll')

    class PROCESSENTRY32W(ctypes.Structure):
        _fields_ = [('dwSize', W.DWORD), ('cntUsage', W.DWORD), ('th32ProcessID', W.DWORD),
                    ('th32DefaultHeapID', ctypes.c_void_p), ('th32ModuleID', W.DWORD),
                    ('cntThreads', W.DWORD), ('th32ParentProcessID', W.DWORD),
                    ('pcPriClassBase', W.LONG), ('dwFlags', W.DWORD), ('szExeFile', W.WCHAR * 260)]

    class UNICODE_STRING(ctypes.Structure):
        _fields_ = [('Length', W.USHORT), ('MaximumLength', W.USHORT), ('Buffer', ctypes.c_void_p)]

    k32.CreateToolhelp32Snapshot.restype = W.HANDLE
    k32.OpenProcess.restype = W.HANDLE
    ntdll.NtQueryInformationProcess.argtypes = [W.HANDLE, ctypes.c_int, ctypes.c_void_p,
                                                W.ULONG, ctypes.POINTER(W.ULONG)]
    snap = k32.CreateToolhelp32Snapshot(0x2, 0)   # TH32CS_SNAPPROCESS
    if snap in (None, W.HANDLE(-1).value):
        return []
    found = []
    try:
        entry = PROCESSENTRY32W()
        entry.dwSize = ctypes.sizeof(entry)
        ok = k32.Process32FirstW(snap, ctypes.byref(entry))
        while ok:
            name = entry.szExeFile.lower()
            if name in APP_WINDOW_BROWSERS:
                h = k32.OpenProcess(0x1000, False, entry.th32ProcessID)   # QUERY_LIMITED_INFORMATION
                if h:
                    try:
                        buf = ctypes.create_string_buffer(65536)
                        size = W.ULONG(0)
                        # 60 = ProcessCommandLineInformation (Windows 8.1 and later)
                        if ntdll.NtQueryInformationProcess(h, 60, buf, len(buf), ctypes.byref(size)) == 0:
                            us = UNICODE_STRING.from_buffer(buf)
                            if us.Buffer:
                                found.append((entry.th32ProcessID, name,
                                              ctypes.wstring_at(us.Buffer, us.Length // 2)))
                    finally:
                        k32.CloseHandle(h)
            ok = k32.Process32NextW(snap, ctypes.byref(entry))
    finally:
        k32.CloseHandle(snap)
    return found


def close_stale_windows(timeout=8.0):
    """Close Control Center windows left from a tray that has gone (an
    update closes the tray; its window can't reach the new one, which has
    its own port and key). Called only when no other tray runs, so every
    such window is stale. Each closes as if its X was clicked; one still
    there after `timeout` seconds is ended."""
    if os.name != 'nt':
        return 0
    import ctypes
    from ctypes import wintypes as W
    pids = [pid for pid, name, cmd in _browser_processes() if is_window_browser(name, cmd)]
    if not pids:
        return 0
    u32, k32 = ctypes.WinDLL('user32'), ctypes.WinDLL('kernel32')
    k32.OpenProcess.restype = W.HANDLE
    WNDENUMPROC = ctypes.WINFUNCTYPE(W.BOOL, W.HWND, W.LPARAM)

    def close(hwnd, _):
        pid = W.DWORD()
        u32.GetWindowThreadProcessId(hwnd, ctypes.byref(pid))
        if pid.value in pids:
            u32.PostMessageW(hwnd, 0x0010, 0, 0)   # WM_CLOSE
        return True
    u32.EnumWindows(WNDENUMPROC(close), 0)
    deadline = time.monotonic() + timeout
    for pid in pids:
        h = k32.OpenProcess(0x0001 | 0x00100000, False, pid)   # TERMINATE | SYNCHRONIZE
        if not h:
            continue
        try:
            left = max(0, int((deadline - time.monotonic()) * 1000))
            if k32.WaitForSingleObject(h, left) != 0:   # not WAIT_OBJECT_0: still running
                k32.TerminateProcess(h, 1)
                k32.WaitForSingleObject(h, 3000)
        finally:
            k32.CloseHandle(h)
    return len(pids)


def open_web_admin(backend, page='admin', suffix=''):
    import webbrowser
    board = (backend.last or {}).get('board') or {}
    port = int(board.get('web_port') or 5000)
    path = WEB_ADMIN.get(page, '/admin') + ''.join(c for c in suffix if c.isalnum() or c in '/-_')
    webbrowser.open(f'http://127.0.0.1:{port}{path}')


def elevate(argv):
    """Run argv as administrator (Windows shows its consent prompt)."""
    import ctypes
    params = subprocess.list2cmdline(argv[1:])
    ctypes.windll.shell32.ShellExecuteW(None, 'runas', argv[0], params, str(P.INSTALL_DIR), 0)


# ── single instance ───────────────────────────────────────────────────────

def _other_instance():
    try:
        data = json.loads(INSTANCE_FILE.read_text(encoding='utf-8'))
        port, key = int(data['port']), str(data['key'])
    except (OSError, ValueError, KeyError):
        return None
    try:
        urllib.request.urlopen(f'http://127.0.0.1:{port}/open?k=bad', timeout=2)  # nosec B310 -- fixed http://127.0.0.1 URL
    except urllib.error.HTTPError as exc:
        if exc.code == 403:  # it's ours, alive, and refused the wrong key
            return f'http://127.0.0.1:{port}/open?k={key}'
    except OSError:
        pass
    return None


def _write_instance(server):
    APPDATA.mkdir(parents=True, exist_ok=True)
    tmp = INSTANCE_FILE.with_suffix('.tmp')
    tmp.write_text(json.dumps({'port': server.port, 'key': server.token, 'pid': os.getpid()}),
                   encoding='utf-8')
    os.replace(tmp, INSTANCE_FILE)


# ── tray icon (Win32 via ctypes) ─────────────────────────────────────────

MENU_OPEN, MENU_START, MENU_RESTART, MENU_SERVICES, MENU_STOP, MENU_WEB, MENU_QUIT = range(1, 8)


class TrayIcon:
    def __init__(self, server, backend):
        import ctypes
        from ctypes import wintypes as W
        self.ct, self.W = ctypes, W
        self.server, self.backend = server, backend
        self._refreshing = threading.Lock()
        self.u32 = ctypes.WinDLL('user32', use_last_error=True)
        self.sh = ctypes.WinDLL('shell32', use_last_error=True)
        k32 = ctypes.WinDLL('kernel32')
        u = self.u32
        LRESULT = ctypes.c_ssize_t
        self.WNDPROC = ctypes.WINFUNCTYPE(LRESULT, W.HWND, W.UINT, W.WPARAM, W.LPARAM)
        u.DefWindowProcW.restype = LRESULT
        u.DefWindowProcW.argtypes = (W.HWND, W.UINT, W.WPARAM, W.LPARAM)
        u.CreateWindowExW.restype = W.HWND
        u.CreateWindowExW.argtypes = (W.DWORD, W.LPCWSTR, W.LPCWSTR, W.DWORD, ctypes.c_int, ctypes.c_int,
                                      ctypes.c_int, ctypes.c_int, W.HWND, W.HMENU, W.HINSTANCE, W.LPVOID)
        u.LoadImageW.restype = W.HANDLE
        u.LoadImageW.argtypes = (W.HINSTANCE, W.LPCWSTR, W.UINT, ctypes.c_int, ctypes.c_int, W.UINT)
        u.CreatePopupMenu.restype = W.HMENU
        u.AppendMenuW.argtypes = (W.HMENU, W.UINT, ctypes.c_size_t, W.LPCWSTR)
        u.TrackPopupMenu.argtypes = (W.HMENU, W.UINT, ctypes.c_int, ctypes.c_int, ctypes.c_int, W.HWND, W.LPVOID)
        u.DestroyMenu.argtypes = (W.HMENU,)
        u.SetForegroundWindow.argtypes = (W.HWND,)
        u.GetCursorPos.argtypes = (ctypes.POINTER(W.POINT),)
        u.PostMessageW.argtypes = (W.HWND, W.UINT, W.WPARAM, W.LPARAM)
        u.RegisterWindowMessageW.restype = W.UINT
        u.SetTimer.argtypes = (W.HWND, ctypes.c_size_t, W.UINT, W.LPVOID)

        class WNDCLASSEXW(ctypes.Structure):
            _fields_ = [('cbSize', W.UINT), ('style', W.UINT), ('lpfnWndProc', self.WNDPROC),
                        ('cbClsExtra', ctypes.c_int), ('cbWndExtra', ctypes.c_int), ('hInstance', W.HINSTANCE),
                        ('hIcon', W.HICON), ('hCursor', W.HANDLE), ('hbrBackground', W.HBRUSH),
                        ('lpszMenuName', W.LPCWSTR), ('lpszClassName', W.LPCWSTR), ('hIconSm', W.HICON)]

        class NOTIFYICONDATAW(ctypes.Structure):
            _fields_ = [('cbSize', W.DWORD), ('hWnd', W.HWND), ('uID', W.UINT), ('uFlags', W.UINT),
                        ('uCallbackMessage', W.UINT), ('hIcon', W.HICON), ('szTip', W.WCHAR * 128),
                        ('dwState', W.DWORD), ('dwStateMask', W.DWORD), ('szInfo', W.WCHAR * 256),
                        ('uVersion', W.UINT), ('szInfoTitle', W.WCHAR * 64), ('dwInfoFlags', W.DWORD),
                        ('guidItem', ctypes.c_byte * 16), ('hBalloonIcon', W.HICON)]
        self.NOTIFYICONDATAW = NOTIFYICONDATAW
        self.sh.Shell_NotifyIconW.argtypes = (W.DWORD, ctypes.POINTER(NOTIFYICONDATAW))

        self.WM_TRAY = 0x8000 + 1
        self.WM_REFRESHED = 0x8000 + 2
        self.WM_QUITAPP = 0x8000 + 3
        self.WM_TASKBARCREATED = u.RegisterWindowMessageW('TaskbarCreated')
        self._proc = self.WNDPROC(self._wndproc)
        hinst = k32.GetModuleHandleW(None)
        wc = WNDCLASSEXW()
        wc.cbSize = ctypes.sizeof(WNDCLASSEXW)
        wc.lpfnWndProc = self._proc
        wc.hInstance = hinst
        wc.lpszClassName = 'ANetBBSTray'
        u.RegisterClassExW(ctypes.byref(wc))
        self.hwnd = u.CreateWindowExW(0, 'ANetBBSTray', 'ANetBBS', 0, 0, 0, 0, 0, None, None, hinst, None)
        self.icons = {}
        for key, path in (('on', ICON), ('off', ICON_STOPPED if ICON_STOPPED.exists() else ICON)):
            self.icons[key] = u.LoadImageW(None, str(path), 1, 16, 16, 0x10)  # IMAGE_ICON, LR_LOADFROMFILE
        self.state = None
        self.fatal_seen = set()
        self._add()
        server.on_quit = lambda: u.PostMessageW(self.hwnd, self.WM_QUITAPP, 0, 0)
        u.SetTimer(self.hwnd, 1, 5000, None)
        self._refresh_async()

    def _nid(self, flags):
        nid = self.NOTIFYICONDATAW()
        nid.cbSize = self.ct.sizeof(self.NOTIFYICONDATAW)
        nid.hWnd = self.hwnd
        nid.uID = 1
        nid.uFlags = flags
        return nid

    def _add(self):
        nid = self._nid(0x1 | 0x2 | 0x4)  # NIF_MESSAGE | NIF_ICON | NIF_TIP
        nid.uCallbackMessage = self.WM_TRAY
        nid.hIcon = self.icons['off']
        nid.szTip = 'ANetBBS'
        self.sh.Shell_NotifyIconW(0, self.ct.byref(nid))  # NIM_ADD

    def _update(self):
        running = self.state == 'RUNNING'
        nid = self._nid(0x2 | 0x4)
        nid.hIcon = self.icons['on' if running else 'off']
        nid.szTip = {'RUNNING': 'ANetBBS: on the air', 'STOPPED': 'ANetBBS: shut down',
                     None: 'ANetBBS: service not installed'}.get(self.state, f'ANetBBS: {self.state}')
        self.sh.Shell_NotifyIconW(1, self.ct.byref(nid))  # NIM_MODIFY

    def balloon(self, title, text):
        nid = self._nid(0x10)  # NIF_INFO
        nid.szInfoTitle = title[:63]
        nid.szInfo = text[:255]
        nid.dwInfoFlags = 0x2  # NIIF_WARNING
        self.sh.Shell_NotifyIconW(1, self.ct.byref(nid))

    def _refresh_async(self):
        # The timer fires every 5 s; a refresh can take longer (it reads
        # the firewall), so don't start another while one is running.
        if not self._refreshing.acquire(blocking=False):
            return

        def work():
            try:
                self._refresh(self.backend.state())
            except Exception:
                pass
            finally:
                self._refreshing.release()
        threading.Thread(target=work, daemon=True).start()

    def _refresh(self, st):
        prev, self.state = self.state, st['service']
        if prev == 'RUNNING' and self.state not in ('RUNNING', 'STOP_PENDING') and not self._quiet:
            self.pending_balloon = ('ANetBBS stopped', 'The BBS service is no longer running.')
        fw = st.get('firewall')
        if fw and not fw['ok'] and self._fw_ok is not False:
            self.pending_balloon = ('ANetBBS: firewall needs updating',
                                    'A service you run has no open port yet. '
                                    'Open the Control Center and choose Update firewall.')
        if fw:
            self._fw_ok = fw['ok']
        for p in st.get('programs', []):
            if p['state'] == 'FATAL' and p['name'] not in self.fatal_seen:
                self.fatal_seen.add(p['name'])
                self.pending_balloon = ('ANetBBS: a service keeps failing',
                                        f"{p['description']} could not start. Open the Control Center for its log.")
            elif p['state'] != 'FATAL':
                self.fatal_seen.discard(p['name'])
        self.u32.PostMessageW(self.hwnd, self.WM_REFRESHED, 0, 0)

    _quiet = False
    _fw_ok = None
    pending_balloon = None

    def _menu(self):
        u = self.u32
        running = self.state == 'RUNNING'
        m = u.CreatePopupMenu()
        GRAY = 0x1
        u.AppendMenuW(m, 0, MENU_OPEN, 'Open Control Center')
        u.AppendMenuW(m, 0x800, 0, None)  # separator
        u.AppendMenuW(m, GRAY if running else 0, MENU_START, 'Start BBS')
        u.AppendMenuW(m, 0 if running else GRAY, MENU_RESTART, 'Restart BBS')
        u.AppendMenuW(m, 0 if running else GRAY, MENU_SERVICES, 'Restart services')
        u.AppendMenuW(m, 0 if running else GRAY, MENU_STOP, 'Shut Down BBS')
        u.AppendMenuW(m, 0x800, 0, None)
        u.AppendMenuW(m, 0 if running else GRAY, MENU_WEB, 'Open web admin')
        u.AppendMenuW(m, 0, MENU_QUIT, 'Close the tray icon (the BBS keeps running)')
        pt = self.W.POINT()
        u.GetCursorPos(self.ct.byref(pt))
        u.SetForegroundWindow(self.hwnd)
        cmd = u.TrackPopupMenu(m, 0x100 | 0x80, pt.x, pt.y, 0, self.hwnd, None)  # RETURNCMD|NONOTIFY
        u.DestroyMenu(m)
        self._do(cmd)

    def _do(self, cmd):
        if cmd == MENU_OPEN:
            open_app_window(self.server.open_url())
        elif cmd == MENU_WEB:
            open_web_admin(self.backend)
        elif cmd == MENU_QUIT:
            self.quit()
        elif cmd in (MENU_START, MENU_RESTART, MENU_SERVICES, MENU_STOP):
            action = {MENU_START: 'start', MENU_RESTART: 'restart', MENU_SERVICES: 'restart_services',
                      MENU_STOP: 'stop'}[cmd]

            def work():
                self._quiet = True
                ok, msg = self.backend.action(action)
                self._quiet = False
                if not ok:
                    self.pending_balloon = ('ANetBBS', msg)
                self._refresh_async()
            threading.Thread(target=work, daemon=True).start()

    def _wndproc(self, hwnd, msg, wparam, lparam):
        if msg == self.WM_TRAY:
            event = lparam & 0xFFFF
            if event == 0x0203:      # WM_LBUTTONDBLCLK
                self._do(MENU_OPEN)
            elif event == 0x0205:    # WM_RBUTTONUP
                self._menu()
            return 0
        if msg == self.WM_REFRESHED:
            self._update()
            if self.pending_balloon:
                title, text = self.pending_balloon
                self.pending_balloon = None
                self.balloon(title, text)
            return 0
        if msg == self.WM_QUITAPP:
            self.quit()
            return 0
        if msg == 0x0113:            # WM_TIMER
            self._refresh_async()
            return 0
        if msg == self.WM_TASKBARCREATED:  # Explorer restarted: put the icon back
            self._add()
            self._update()
            return 0
        return self.u32.DefWindowProcW(hwnd, msg, wparam, lparam)

    def run(self):
        msg = self.W.MSG()
        while self.u32.GetMessageW(self.ct.byref(msg), None, 0, 0) > 0:
            self.u32.TranslateMessage(self.ct.byref(msg))
            self.u32.DispatchMessageW(self.ct.byref(msg))

    def quit(self):
        self.sh.Shell_NotifyIconW(2, self.ct.byref(self._nid(0)))  # NIM_DELETE
        self.u32.PostQuitMessage(0)


def main(argv=None):
    args = sys.argv[1:] if argv is None else argv
    backend = Backend()
    if '--open-web' in args:
        try:
            backend.state()
        except Exception:
            pass
        open_web_admin(backend)
        return 0
    other = _other_instance()
    if other:
        if '--minimized' not in args:
            open_app_window(other)
        return 0
    server = ControlServer(backend)
    _write_instance(server)
    # No other tray runs, so any Control Center window still open belongs
    # to one that has gone (after an update): close it before opening ours,
    # or the browser would hand our window to that old process.
    try:
        close_stale_windows()
    except Exception:   # never keep the tray from starting
        pass
    if '--minimized' not in args:
        open_app_window(server.open_url())
    if os.name != 'nt' or '--no-tray' in args:
        try:
            while True:
                time.sleep(3600)
        except KeyboardInterrupt:
            return 0
    TrayIcon(server, backend).run()
    return 0


if __name__ == '__main__':
    sys.exit(main())
