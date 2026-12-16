# anetbbs/winsvc/supervisor.py
"""Keeps the BBS programs running, like supervisord does in the Docker image.

Restart policy follows docker/single/supervisord.conf: a program that dies
within START_SECS of starting counts as a failed start; after
START_RETRIES failed starts in a row it is left stopped (FATAL) instead of
looping forever. A program that ran longer than that is simply restarted.

Each program's output goes to logs/<name>.log, rotated at LOG_MAX_BYTES
with LOG_BACKUPS old copies, so a chatty or crash-looping program can't
fill the disk (a 6 GB runaway log once froze a real host).

On Windows every program runs in its own Job Object, so stopping it also
ends anything it started (doors, DOSBox-X). Windows has no SIGTERM for a
windowless process, so a stop is immediate, like systemd's final SIGKILL.

A control port on 127.0.0.1 accepts one JSON request per connection:
{"token": ..., "cmd": "status" | "start" | "stop" | "restart" |
"restart_all" | "tail" | "enable" | "disable" | "ping", "name": ...}.
The port and token are written to data/run/supervisor.json, readable only
by administrators and the service account; programs the supervisor starts
get them in ANETBBS_SUPERVISOR_PORT / ANETBBS_SUPERVISOR_TOKEN.
"""
import hmac
import json
import logging
import os
import secrets
import socket
import socketserver
import subprocess
import sys
import threading
import time
from pathlib import Path

from . import programs as P

logger = logging.getLogger('anetbbs.winsvc')

IS_WINDOWS = os.name == 'nt'
START_SECS = 3
START_RETRIES = 10
MAX_BACKOFF = 30
LOG_MAX_BYTES = 10 * 1024 * 1024
LOG_BACKUPS = 3
TAIL_MAX_BYTES = 256 * 1024
REQUEST_MAX_BYTES = 64 * 1024

STOPPED, STARTING, RUNNING, BACKOFF, FATAL = 'STOPPED', 'STARTING', 'RUNNING', 'BACKOFF', 'FATAL'


class RotatingLog:
    """Append-only log file that rotates by size. Thread-safe."""

    def __init__(self, path, max_bytes=LOG_MAX_BYTES, backups=LOG_BACKUPS):
        self.path = Path(path)
        self.max_bytes = max_bytes
        self.backups = backups
        self._lock = threading.Lock()
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self._f = open(self.path, 'ab')

    def write(self, data: bytes):
        with self._lock:
            if self._f is None:
                return
            self._f.write(data)
            self._f.flush()
            if self._f.tell() >= self.max_bytes:
                self._rotate()

    def _rotate(self):
        self._f.close()
        for i in range(self.backups, 0, -1):
            src = self.path.with_name(f'{self.path.name}.{i - 1}') if i > 1 else self.path
            dst = self.path.with_name(f'{self.path.name}.{i}')
            try:
                if src.exists():
                    os.replace(src, dst)
            except OSError:
                pass
        self._f = open(self.path, 'ab')

    def close(self):
        with self._lock:
            if self._f is not None:
                self._f.close()
                self._f = None


def tail_file(path, lines=200, max_bytes=TAIL_MAX_BYTES):
    """Last `lines` lines of a file, reading at most max_bytes from its end."""
    lines = max(1, min(int(lines), 5000))
    try:
        with open(path, 'rb') as f:
            f.seek(0, os.SEEK_END)
            size = f.tell()
            f.seek(max(0, size - max_bytes))
            data = f.read()
    except FileNotFoundError:
        return ''
    text = data.decode('utf-8', errors='replace')
    return '\n'.join(text.splitlines()[-lines:])


class Program:
    def __init__(self, name, argv):
        self.name = name
        self.argv = argv
        self.state = STOPPED
        self.proc = None
        self.job = None
        self.log = None
        self.started_at = None
        self.failures = 0
        self.next_start = 0.0
        self.last_exit = None
        self.want_running = False

    def info(self):
        return {
            'name': self.name,
            'description': P.PROGRAMS[self.name][0],
            'state': self.state,
            'pid': self.proc.pid if self.proc and self.proc.poll() is None else None,
            'started_at': self.started_at,
            'uptime': (time.time() - self.started_at) if self.state == RUNNING and self.started_at else 0,
            'last_exit': self.last_exit,
            'failures': self.failures,
        }


class Supervisor:
    def __init__(self, install_dir=None, python=None, enabled=None, programs=None,
                 extra_env=None, write_state_file=True):
        self.install_dir = Path(install_dir or P.INSTALL_DIR)
        self.python = python or console_python()
        table = programs if programs is not None else {n: v[1] for n, v in P.PROGRAMS.items()}
        self.programs = {name: Program(name, argv) for name, argv in table.items()}
        self._enabled_override = enabled
        self.extra_env = dict(extra_env or {})
        self.write_state_file = write_state_file
        self.token = secrets.token_hex(32)
        self.port = None
        self._lock = threading.RLock()
        self._stop = threading.Event()
        self._server = None
        self._threads = []

    # ── lifecycle ────────────────────────────────────────────────────────
    def start(self):
        self._start_control_server()
        enabled = (self._enabled_override if self._enabled_override is not None
                   else P.load_enabled(self.install_dir))
        with self._lock:
            for name in enabled:
                if name in self.programs:
                    self.programs[name].want_running = True
                    self.programs[name].next_start = 0.0
        t = threading.Thread(target=self._monitor, name='winsvc-monitor', daemon=True)
        t.start()
        self._threads.append(t)
        logger.info('Supervisor started; programs: %s', ', '.join(enabled))

    def shutdown(self):
        self._stop.set()
        with self._lock:
            for prog in self.programs.values():
                prog.want_running = False
                self._kill(prog)
                prog.state = STOPPED
        if self._server:
            self._server.shutdown()
            self._server.server_close()
        self._remove_state_file()
        logger.info('Supervisor stopped')

    def wait(self, timeout=None):
        return self._stop.wait(timeout)

    # ── program control ──────────────────────────────────────────────────
    def _env(self):
        env = dict(os.environ)
        env.update({
            'ANETBBS_RUNTIME': 'windows' if IS_WINDOWS else env.get('ANETBBS_RUNTIME', 'supervisor'),
            'ANETBBS_SUPERVISOR_PORT': str(self.port or ''),
            'ANETBBS_SUPERVISOR_TOKEN': self.token,
            'PYTHONUNBUFFERED': '1',
            'PYTHONIOENCODING': 'utf-8',
        })
        if IS_WINDOWS:
            # Python's UTF-8 mode: files opened without an encoding are UTF-8,
            # as on Linux, instead of the Windows ANSI code page (cp1252),
            # which can't hold characters ANetBBS writes (box drawing, arrows).
            env['PYTHONUTF8'] = '1'
            # No nginx proxies /mrcws here: browsers reach the MRC bridge
            # on its own port (anetbbs/web/mrc_web.py).
            env.setdefault('MRC_BRIDGE_LISTEN_HOST', '0.0.0.0')
        env.update(self.extra_env)
        return env

    def _spawn(self, prog):
        argv = [self.python] + list(prog.argv)
        if prog.log is None:
            prog.log = RotatingLog(P.log_dir(self.install_dir) / f'{prog.name}.log')
        prog.log.write(f'\n==== {time.strftime("%Y-%m-%d %H:%M:%S")} starting {prog.name}: '
                       f'{" ".join(argv)}\n'.encode('utf-8'))
        kwargs = dict(cwd=str(self.install_dir), env=self._env(), stdin=subprocess.DEVNULL,
                      stdout=subprocess.PIPE, stderr=subprocess.STDOUT)
        job = None
        if IS_WINDOWS:
            from anetbbs.games.win_door import _Job, _resume, CREATE_SUSPENDED
            kwargs['creationflags'] = (subprocess.CREATE_NO_WINDOW
                                       | subprocess.CREATE_NEW_PROCESS_GROUP
                                       | CREATE_SUSPENDED)
            proc = subprocess.Popen(argv, **kwargs)
            try:
                job = _Job()
                job.assign(proc._handle)
                _resume(proc.pid)
            except Exception:
                proc.kill()
                if job:
                    job.close()
                raise
        else:
            kwargs['start_new_session'] = True
            proc = subprocess.Popen(argv, **kwargs)
        prog.proc, prog.job = proc, job
        prog.started_at = time.time()
        prog.state = STARTING
        t = threading.Thread(target=self._pump, args=(prog, proc), daemon=True,
                             name=f'winsvc-log-{prog.name}')
        t.start()
        logger.info('Started %s (pid %d)', prog.name, proc.pid)

    @staticmethod
    def _pump(prog, proc):
        log = prog.log
        try:
            for chunk in iter(lambda: proc.stdout.read1(65536), b''):
                log.write(chunk)
        except (OSError, ValueError):
            pass

    def _kill(self, prog):
        proc, job = prog.proc, prog.job
        if proc is None:
            return
        try:
            if job is not None:
                job.terminate()
            elif proc.poll() is None:
                if IS_WINDOWS:
                    proc.kill()
                else:
                    import signal
                    try:
                        os.killpg(proc.pid, signal.SIGTERM)
                    except ProcessLookupError:
                        pass
                    try:
                        proc.wait(10)
                    except subprocess.TimeoutExpired:
                        os.killpg(proc.pid, signal.SIGKILL)
            proc.wait(15)
        except Exception as exc:  # never let one stuck program block the rest
            logger.warning('Stopping %s: %s', prog.name, exc)
        finally:
            if job is not None:
                job.close()
            prog.proc, prog.job = None, None
            if prog.log:
                prog.log.write(f'==== {time.strftime("%Y-%m-%d %H:%M:%S")} stopped {prog.name}\n'.encode())

    def _monitor(self):
        while not self._stop.is_set():
            with self._lock:
                now = time.time()
                for prog in self.programs.values():
                    self._check(prog, now)
            self._stop.wait(0.5)

    def _check(self, prog, now):
        proc = prog.proc
        if proc is not None:
            code = proc.poll()
            if code is None:
                if prog.state == STARTING and now - prog.started_at >= START_SECS:
                    prog.state = RUNNING
                    prog.failures = 0
                return
            # It exited on its own.
            ran = now - (prog.started_at or now)
            prog.last_exit = {'code': code, 'at': now, 'ran_secs': round(ran, 1)}
            if prog.job is not None:
                prog.job.terminate()   # anything it left behind
                prog.job.close()
            prog.proc, prog.job = None, None
            logger.warning('%s exited with code %s after %.1fs', prog.name, code, ran)
            if prog.log:
                prog.log.write(f'==== {time.strftime("%Y-%m-%d %H:%M:%S")} {prog.name} exited '
                               f'with code {code}\n'.encode())
            if not prog.want_running:
                prog.state = STOPPED
                return
            if ran < START_SECS:
                prog.failures += 1
                if prog.failures >= START_RETRIES:
                    prog.state = FATAL
                    prog.want_running = False
                    logger.error('%s failed to start %d times; giving up until restarted',
                                 prog.name, prog.failures)
                    return
            else:
                prog.failures = 0
            prog.state = BACKOFF
            prog.next_start = now + min(MAX_BACKOFF, 2 ** prog.failures)
            return
        if prog.want_running and now >= prog.next_start:
            try:
                self._spawn(prog)
            except Exception as exc:
                prog.failures += 1
                prog.last_exit = {'code': None, 'at': now, 'error': str(exc)}
                logger.error('Could not start %s: %s', prog.name, exc)
                if prog.failures >= START_RETRIES:
                    prog.state, prog.want_running = FATAL, False
                else:
                    prog.state = BACKOFF
                    prog.next_start = now + min(MAX_BACKOFF, 2 ** prog.failures)

    def start_program(self, name):
        with self._lock:
            prog = self.programs[name]
            prog.want_running = True
            prog.failures = 0
            prog.next_start = 0.0
            if prog.state == FATAL:
                prog.state = STOPPED

    def stop_program(self, name):
        with self._lock:
            prog = self.programs[name]
            prog.want_running = False
            self._kill(prog)
            prog.state = STOPPED

    def restart_program(self, name):
        with self._lock:
            self.stop_program(name)
            self.start_program(name)

    def restart_all(self):
        with self._lock:
            names = [n for n, p in self.programs.items() if p.want_running or p.proc]
            for n in names:
                self.stop_program(n)
            for n in names:
                self.start_program(n)

    def set_enabled(self, name, on):
        enabled = set(P.load_enabled(self.install_dir))
        (enabled.add if on else enabled.discard)(name)
        P.save_enabled(sorted(enabled), self.install_dir)
        (self.start_program if on else self.stop_program)(name)
        if name == 'mrc-bridge':
            self._sync_mrc_flag(on)

    def _sync_mrc_flag(self, on):
        """The terminal and web programs offer MRC chat only while
        MRC_BRIDGE_ENABLED is true in .env, which setup wrote from the
        programs picked at install time. Keep it in step with the bridge
        and restart the programs that read it (connected callers drop,
        as with Restart BBS)."""
        from .setup import read_env, set_env_value
        want = 'true' if on else 'false'
        if read_env(self.install_dir).get('MRC_BRIDGE_ENABLED', 'true').lower() == want:
            return
        try:
            set_env_value(self.install_dir, 'MRC_BRIDGE_ENABLED', want)
        except OSError:
            logger.exception('Could not set MRC_BRIDGE_ENABLED in .env')
            return
        logger.info('MRC_BRIDGE_ENABLED=%s; restarting terminal and web', want)
        with self._lock:
            for n in ('terminal', 'web'):
                prog = self.programs.get(n)
                if prog and (prog.want_running or prog.proc):
                    self.restart_program(n)

    def status(self):
        enabled = set(P.load_enabled(self.install_dir)) if self._enabled_override is None \
            else set(self._enabled_override)
        with self._lock:
            out = []
            for prog in self.programs.values():
                info = prog.info()
                info['enabled'] = prog.name in enabled
                out.append(info)
            return out

    def board_info(self):
        """Ports and name from .env, for the tray app, which may not read .env."""
        from .setup import read_env, wanted_firewall
        env = read_env(self.install_dir)

        def port(key, default):
            try:
                return int(env.get(key, default))
            except ValueError:
                return default
        return {
            'name': env.get('BBS_NAME', 'ANetBBS'),
            'web_port': port('WEB_PORT', 5000),
            'telnet_port': port('TELNET_PORT', 2233),
            'ssh_port': port('SSH_PORT', 2234),
            'telnet': env.get('TELNET_ENABLED', 'true').lower() == 'true',
            'ssh': env.get('SSH_ENABLED', 'true').lower() == 'true',
            'registry_url': env.get('REGISTRY_URL') or 'https://bbs.a-net.fyi',
            # Blank turns GitHub off, so only a missing key means the default.
            'update_github_repo': (env['UPDATE_GITHUB_REPO'] if 'UPDATE_GITHUB_REPO' in env
                                   else 'anetonline/ANetBBS'),
            'firewall': wanted_firewall(self.install_dir),
        }

    def tail(self, name, lines=200):
        return tail_file(P.log_dir(self.install_dir) / f'{name}.log', lines)

    # ── control port ─────────────────────────────────────────────────────
    def handle_request(self, req):
        if not isinstance(req, dict) or not hmac.compare_digest(
                str(req.get('token', '')), self.token):
            return {'ok': False, 'error': 'bad token'}
        cmd = req.get('cmd')
        name = req.get('name')
        if cmd == 'ping':
            return {'ok': True, 'pid': os.getpid()}
        if cmd == 'status':
            return {'ok': True, 'programs': self.status(), 'board': self.board_info()}
        if cmd == 'restore':
            return self.restore(req.get('kind'), req.get('backup'))
        if cmd in ('start', 'stop', 'restart', 'tail', 'enable', 'disable'):
            if name not in self.programs:
                return {'ok': False, 'error': f'unknown program {name!r}'}
        if cmd == 'tail':
            return {'ok': True, 'text': self.tail(name, req.get('lines', 200))}
        actions = {
            'start': lambda: self.start_program(name),
            'stop': lambda: self.stop_program(name),
            'restart': lambda: self.restart_program(name),
            'restart_all': self.restart_all,
            'enable': lambda: self.set_enabled(name, True),
            'disable': lambda: self.set_enabled(name, False),
        }
        if cmd not in actions:
            return {'ok': False, 'error': f'unknown command {cmd!r}'}
        if name == 'web' and cmd in ('stop', 'disable'):
            return {'ok': False, 'error': 'the web program hosts the admin; restart it instead'}
        # Run it after replying: restarting "web" kills the process asking.
        threading.Thread(target=self._run_action, args=(cmd, name, actions[cmd]),
                         daemon=True).start()
        return {'ok': True, 'queued': True}

    def restore(self, kind, backup):
        """Admin -> Backups' Restore buttons (Linux: deploy/run_restore.sh).
        .env is copied at once and takes effect on the next restart, as on
        Linux. The database swap needs every program stopped, the web
        admin asking included, so it runs after this reply."""
        from . import backup as B
        try:
            if kind == 'env':
                return {'ok': True, 'message': B.restore_env(str(self.install_dir), backup)}
            if kind != 'db':
                return {'ok': False, 'error': 'unknown restore kind'}
            # Refuse what can be refused now, while the admin is listening.
            B.backup_dir(str(self.install_dir), backup)
            B.live_db_name(str(self.install_dir))
        except B.RestoreError as exc:
            return {'ok': False, 'error': str(exc)}
        threading.Thread(target=self._restore_db, args=(backup,), daemon=True,
                         name='winsvc-restore').start()
        return {'ok': True, 'message': 'the BBS restarts in a few seconds'}

    def _restore_db(self, backup):
        from . import backup as B
        time.sleep(0.5)                     # let the reply reach the web admin
        with self._lock:
            names = [n for n, p in self.programs.items() if p.want_running or p.proc]

        def stop_all():
            for n in names:
                self.stop_program(n)

        def start_all():
            for n in names:
                self.start_program(n)
        try:
            msg = B.restore_db(str(self.install_dir), backup, stop_all, start_all)
            B.write_status(str(self.install_dir), True, msg)
            logger.info('Restore: %s', msg)
        except Exception as exc:
            logger.exception('Database restore from %s failed', backup)
            try:
                B.write_status(str(self.install_dir), False, str(exc))
            except OSError:
                pass

    @staticmethod
    def _run_action(cmd, name, fn):
        time.sleep(0.2)
        try:
            fn()
        except Exception:
            logger.exception('Control action %s %s failed', cmd, name or '')

    def _start_control_server(self):
        sup = self

        class Handler(socketserver.StreamRequestHandler):
            timeout = 10

            def handle(self):
                try:
                    line = self.rfile.readline(REQUEST_MAX_BYTES)
                    req = json.loads(line.decode('utf-8'))
                    resp = sup.handle_request(req)
                except (ValueError, UnicodeDecodeError):
                    resp = {'ok': False, 'error': 'bad request'}
                except Exception as exc:
                    logger.exception('control request failed')
                    resp = {'ok': False, 'error': str(exc)}
                try:
                    self.wfile.write(json.dumps(resp).encode('utf-8') + b'\n')
                except OSError:
                    pass

        class Server(socketserver.ThreadingTCPServer):
            daemon_threads = True
            allow_reuse_address = False

            def server_bind(self):
                if IS_WINDOWS:
                    self.socket.setsockopt(socket.SOL_SOCKET, socket.SO_EXCLUSIVEADDRUSE, 1)
                super().server_bind()

        self._server = Server(('127.0.0.1', 0), Handler)
        self.port = self._server.server_address[1]
        t = threading.Thread(target=self._server.serve_forever, name='winsvc-control', daemon=True)
        t.start()
        self._threads.append(t)
        if self.write_state_file:
            self._write_state_file()

    def _write_state_file(self):
        d = P.run_dir(self.install_dir)
        d.mkdir(parents=True, exist_ok=True)
        path = d / 'supervisor.json'
        tmp = d / 'supervisor.json.tmp'
        with open(tmp, 'w', encoding='utf-8') as f:
            json.dump({'port': self.port, 'token': self.token, 'pid': os.getpid()}, f)
        if IS_WINDOWS:
            restrict_to_admins(tmp, readers=P.load_operators(self.install_dir))
        else:
            os.chmod(tmp, 0o600)
        os.replace(tmp, path)

    def _remove_state_file(self):
        try:
            (P.run_dir(self.install_dir) / 'supervisor.json').unlink()
        except OSError:
            pass


def console_python():
    """python.exe next to the running interpreter. The service itself runs
    under pythonw.exe (no window); its programs need python.exe so their
    output reaches the log pipe."""
    exe = sys.executable
    if os.path.basename(exe).lower() == 'pythonw.exe':
        sibling = os.path.join(os.path.dirname(exe), 'python.exe')
        if os.path.exists(sibling):
            return sibling
    return exe


def restrict_to_admins(path, readers=()):
    """Let only SYSTEM, Administrators, the account running this and the
    given extra SIDs (read only) open `path`."""
    me = _current_user_sid()
    grants = ['*S-1-5-18:F', '*S-1-5-32-544:F'] + ([f'*{me}:F'] if me else [])
    grants += [f'*{sid}:R' for sid in readers if sid != me]
    subprocess.run(['icacls', str(path), '/inheritance:r', '/grant:r'] + grants,
                   stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, check=True,
                   creationflags=getattr(subprocess, 'CREATE_NO_WINDOW', 0))


def _current_user_sid():
    """String SID of the account running this process (Windows only)."""
    import ctypes
    from ctypes import wintypes
    advapi = ctypes.WinDLL('advapi32', use_last_error=True)
    k32 = ctypes.WinDLL('kernel32', use_last_error=True)
    k32.GetCurrentProcess.restype = wintypes.HANDLE
    advapi.OpenProcessToken.argtypes = (wintypes.HANDLE, wintypes.DWORD, ctypes.POINTER(wintypes.HANDLE))
    advapi.GetTokenInformation.argtypes = (wintypes.HANDLE, ctypes.c_int, wintypes.LPVOID,
                                           wintypes.DWORD, ctypes.POINTER(wintypes.DWORD))
    advapi.ConvertSidToStringSidW.argtypes = (wintypes.LPVOID, ctypes.POINTER(wintypes.LPWSTR))
    k32.CloseHandle.argtypes = (wintypes.HANDLE,)
    k32.LocalFree.argtypes = (wintypes.HLOCAL,)
    TOKEN_QUERY, TokenUser = 0x0008, 1
    tok = wintypes.HANDLE()
    if not advapi.OpenProcessToken(k32.GetCurrentProcess(), TOKEN_QUERY, ctypes.byref(tok)):
        return None
    try:
        size = wintypes.DWORD()
        advapi.GetTokenInformation(tok, TokenUser, None, 0, ctypes.byref(size))
        buf = ctypes.create_string_buffer(size.value)
        if not advapi.GetTokenInformation(tok, TokenUser, buf, size, ctypes.byref(size)):
            return None
        sid_ptr = ctypes.cast(buf, ctypes.POINTER(wintypes.LPVOID))[0]
        out = wintypes.LPWSTR()
        if not advapi.ConvertSidToStringSidW(sid_ptr, ctypes.byref(out)):
            return None
        try:
            return out.value
        finally:
            k32.LocalFree(ctypes.cast(out, wintypes.HLOCAL))
    finally:
        k32.CloseHandle(tok)
