"""Fork server: start terminal workers as copies of one preloaded process.

A worker started as a new Python process (subprocess) loads all of
ANetBBS itself: about 80 MB of its own on a Raspberry Pi before any
caller arrives, paid again by every worker. Instead, the `anetbbs`
process forks this fork server at start-up, before it starts any other
thread. The fork server loads what workers use (the terminal code, the
database models, the spell-check dictionary), then forks each worker
from itself. A forked worker shares all of that with the fork server
and the main process until it changes it, and gc.freeze() keeps the
garbage collector from touching (and so copying) the preloaded objects.
On a Pi 3 a forked worker needs about 15 MB of its own instead of 80,
and it starts at once instead of after 20 seconds of loading.

Forking is only safe from a process with a single thread, so the main
process pauses its logging thread around the fork, and the fork server
itself never starts a thread. Not used on macOS (system libraries
there are not safe to use in a forked child), on Windows (no fork), or
with TERMINAL_WORKER_START=spawn; the pool then starts each worker as
a new process, as before.

Messages on the control socket (one datagram each):
  supervisor -> fork server: "spawn <json>" with the worker's socket
                             attached, or "quit"
  fork server -> supervisor: "ready", "pid <index> <pid>",
                             "exit <pid> <exit code>", "failed <index>"
"""
import gc
import importlib
import json
import logging
import os
import pkgutil
import select
import signal
import socket
import sys
import threading
import time

logger = logging.getLogger(__name__)

# The packages terminal sessions use. Everything in them is imported
# once here, so every worker shares it.
PRELOAD_PACKAGES = ('anetbbs.core', 'anetbbs.features', 'anetbbs.games',
                    'anetbbs.echomail', 'anetbbs.messaging')
# Never imported here: the web application (it monkey-patches the
# standard library for eventlet) and command-line entry points.
PRELOAD_SKIP = ('anetbbs.web_app', '.__main__')
READY_TIMEOUT = 180          # preloading takes about 15 s on a Pi 3


def start_method(value=None):
    """'fork' or 'spawn': how terminal workers are started.
    TERMINAL_WORKER_START=spawn forces new processes (troubleshooting)."""
    raw = (os.environ.get('TERMINAL_WORKER_START', 'auto') if value is None
           else str(value)).strip().lower()
    if raw == 'spawn':
        return 'spawn'
    if not hasattr(os, 'fork') or os.name != 'posix' or sys.platform == 'darwin':
        return 'spawn'
    return 'fork'


def set_process_name(name):
    """Name this process for top and ps (all of them would otherwise be
    'anetbbs' or 'python3'). Linux: the 15-character name `top`, `htop`
    and `ps -o comm` show. FreeBSD: the title `ps` shows. Best effort."""
    try:
        import ctypes
        import ctypes.util
        libc = ctypes.CDLL(ctypes.util.find_library('c'), use_errno=True)
        if sys.platform.startswith('linux'):
            libc.prctl(15, name.encode()[:15], 0, 0, 0)     # PR_SET_NAME
        elif 'bsd' in sys.platform:
            libc.setproctitle(b'%s', name.encode())
    except Exception:
        pass


# -- the fork server process ---------------------------------------------

def preload():
    """Import what workers use and build the shared database setup."""
    loaded = 0
    importlib.import_module('anetbbs.core.terminal_worker')
    for name in PRELOAD_PACKAGES:
        try:
            pkg = importlib.import_module(name)
            infos = list(pkgutil.walk_packages(pkg.__path__, name + '.',
                                               onerror=lambda _n: None))
        except Exception as exc:
            logger.debug('fork server: %s not preloaded: %s', name, exc)
            continue
        for info in infos:
            if any(s in info.name for s in PRELOAD_SKIP):
                continue
            try:
                importlib.import_module(info.name)
                loaded += 1
            except Exception as exc:          # optional extras may be absent
                logger.debug('fork server: %s not preloaded: %s', info.name, exc)
    try:
        from anetbbs.features.node_registry import _app
        app = _app()
        from sqlalchemy.orm import configure_mappers
        configure_mappers()
        from anetbbs.models import db
        with app.app_context():
            db.engine.dispose()     # no database connection is inherited
    except Exception as exc:
        logger.warning('fork server: database setup not preloaded: %s', exc)
    try:
        from anetbbs.spelling import get_spellchecker
        get_spellchecker()          # the 11 MB dictionary, shared
    except Exception:
        pass
    return loaded


def _after_fork_child_db():
    """In a forked worker: drop any database pool inherited from the
    fork server without closing the fork server's connections."""
    try:
        from anetbbs.features.node_registry import _app
        from anetbbs.models import db
        with _app().app_context():
            db.engine.dispose(close=False)
    except Exception:
        pass


def _run_worker(sock, env, fd, worker_main):
    """In the forked child: become the worker, never return."""
    code = 0
    try:
        sock.close()
        signal.signal(signal.SIGTERM, signal.SIG_DFL)
        signal.signal(signal.SIGINT, signal.SIG_DFL)
        signal.signal(signal.SIGCHLD, signal.SIG_DFL)
        os.environ.update(env)
        os.environ['ANETBBS_WORKER_FD'] = str(fd)
        from anetbbs import log_queue
        log_queue.resume_after_fork()
        _after_fork_child_db()
        worker_main()
    except SystemExit as exc:
        code = exc.code if isinstance(exc.code, int) else 1
    except BaseException:
        logger.exception('Terminal worker crashed')
        code = 1
    finally:
        try:
            from anetbbs import log_queue
            log_queue.flush_and_stop()
        finally:
            os._exit(code)


def serve(sock, worker_main=None, do_preload=True):
    """The fork server's loop. Returns its exit code."""
    parent = os.getppid()
    set_process_name('anetbbs-fork')
    signal.signal(signal.SIGINT, signal.SIG_IGN)   # the supervisor decides
    signal.signal(signal.SIGTERM, lambda *_: sys.exit(0))
    if do_preload:
        t0 = time.monotonic()
        n = preload()
        logger.info('Terminal worker fork server ready: %d modules preloaded '
                    'in %.1fs', n, time.monotonic() - t0)
    if worker_main is None:
        from anetbbs.core.terminal_worker import main as worker_main
    if threading.active_count() > 1:
        logger.warning('Fork server has %d threads; workers will be started '
                       'as new processes instead', threading.active_count())
        _send(sock, b'nofork')
        return 0
    gc.collect()
    gc.freeze()
    _send(sock, b'ready')
    children = set()
    while True:
        while children:
            try:
                pid, status = os.waitpid(-1, os.WNOHANG)
            except ChildProcessError:
                children.clear()
                break
            if pid == 0:
                break
            children.discard(pid)
            _send(sock, b'exit %d %d' % (pid, os.waitstatus_to_exitcode(status)))
        if os.getppid() != parent:          # the supervisor is gone
            for pid in children:
                _kill(pid, signal.SIGTERM)
            return 0
        try:
            ready, _, _ = select.select([sock], [], [], 1.0)
        except InterruptedError:
            continue
        if not ready:
            continue
        try:
            msg, fds, _f, _a = socket.recv_fds(sock, 4096, 4)
        except (BlockingIOError, InterruptedError):
            continue
        except OSError:
            return 1
        if msg == b'quit' or not msg:
            for fd in fds:
                os.close(fd)
            for pid in children:
                _kill(pid, signal.SIGTERM)
            return 0
        if not msg.startswith(b'spawn ') or len(fds) != 1:
            for fd in fds:
                os.close(fd)
            continue
        req = json.loads(msg[6:])
        try:
            pid = os.fork()
        except OSError as exc:
            logger.error('Could not fork terminal worker %s: %s', req['index'], exc)
            os.close(fds[0])
            _send(sock, b'failed %d' % req['index'])
            continue
        if pid == 0:
            _run_worker(sock, req['env'], fds[0], worker_main)
        os.close(fds[0])
        children.add(pid)
        _send(sock, b'pid %d %d' % (req['index'], pid))


def _send(sock, data):
    try:
        sock.send(data)
    except OSError:
        pass


def _kill(pid, sig):
    try:
        os.kill(pid, sig)
    except OSError:
        pass


# -- the supervisor's side -------------------------------------------------

class ForkedProcess:
    """Stands in for subprocess.Popen for a worker forked by the fork
    server: poll() and returncode are fed by the fork server's reports.
    If the fork server stops, its workers carry on with their callers
    (orphaned: no longer anyone's child we can wait for), and poll()
    watches the process itself."""

    def __init__(self, server, index):
        self.server = server
        self.index = index
        self.pid = None
        self.pidfd = None
        self.orphaned = False
        self.returncode = None
        self.requested = time.monotonic()

    def started(self, pid):
        from anetbbs.core.terminal_worker import _pidfd
        self.pid = pid
        self.pidfd = _pidfd(pid)

    def _ended(self, code):
        self.returncode = code
        if self.pidfd is not None:
            try:
                os.close(self.pidfd)
            except OSError:
                pass
            self.pidfd = None

    def watch_directly(self):
        """From now on poll() looks at the process itself instead of
        waiting for the fork server's report."""
        self.orphaned = True

    def poll(self):
        if self.returncode is None:
            if self.pid is None:
                if time.monotonic() - self.requested > READY_TIMEOUT:
                    self._ended(-1)         # never started
            elif self.orphaned:
                from anetbbs.core.terminal_worker import _alive
                if not _alive(self.pid, self.pidfd):
                    self._ended(-1)         # exit code unknown
        return self.returncode

    def send_signal(self, sig):
        if self.pid is not None and self.returncode is None:
            _kill(self.pid, sig)

    def terminate(self):
        self.send_signal(signal.SIGTERM)

    def kill(self):
        self.send_signal(signal.SIGKILL)


class ForkServer:
    """Handle on the fork server process, held by the worker pool."""

    def __init__(self, pid, sock):
        self.pid = pid
        self.sock = sock
        self.state = 'starting'        # starting | ready | failed
        self.started = time.monotonic()
        self.procs = {}                # pid -> ForkedProcess
        self.pending = {}              # worker index -> ForkedProcess
        self.on_started = None         # callback(ForkedProcess)
        self.exit_code = None
        self.loop = None               # event loop reading self.sock, if any

    @classmethod
    def start(cls, worker_main=None, do_preload=True):
        """Fork the fork server from this process. Call before this
        process starts threads of its own. None if it can't be done."""
        if start_method() != 'fork':
            return None
        from anetbbs import log_queue
        paused = log_queue.pause_for_fork()
        try:
            if threading.active_count() > 1:
                logger.warning('Terminal workers: %d threads running before '
                               'the fork server could start; starting workers '
                               'as new processes', threading.active_count())
                return None
            parent_sock, child_sock = socket.socketpair(socket.AF_UNIX,
                                                        socket.SOCK_DGRAM)
            pid = os.fork()
            if pid == 0:                    # the fork server
                code = 1
                try:
                    # Logging stays paused here: the fork server has no
                    # threads and writes its few log lines directly.
                    parent_sock.close()
                    code = serve(child_sock, worker_main, do_preload)
                except SystemExit as exc:           # SIGTERM
                    code = exc.code if isinstance(exc.code, int) else 0
                except BaseException:
                    logger.exception('Terminal worker fork server failed')
                finally:
                    os._exit(code)
            child_sock.close()
            parent_sock.setblocking(False)
            return cls(pid, parent_sock)
        finally:
            if paused:
                log_queue.resume_after_fork()

    def usable(self):
        if self.state == 'failed':
            return False
        if self.state == 'starting' and \
                time.monotonic() - self.started > READY_TIMEOUT:
            logger.warning('Terminal worker fork server did not get ready; '
                           'starting workers as new processes')
            self.fail()
            return False
        return self.alive()

    def alive(self):
        if self.exit_code is not None:
            return False
        try:
            pid, status = os.waitpid(self.pid, os.WNOHANG)
        except ChildProcessError:
            self.exit_code = -1
            return False
        if pid == 0:
            return True
        self.exit_code = os.waitstatus_to_exitcode(status)
        return False

    def spawn(self, index, env, worker_sock):
        """Ask for worker `index`; returns its ForkedProcess."""
        proc = ForkedProcess(self, index)
        payload = json.dumps({'index': index, 'env': env}).encode()
        socket.send_fds(self.sock, [b'spawn ' + payload], [worker_sock.fileno()])
        self.pending[index] = proc
        return proc

    def on_readable(self):
        """Read the fork server's reports (called by the event loop)."""
        while True:
            try:
                msg = self.sock.recv(256)
            except (BlockingIOError, InterruptedError):
                return
            except OSError:
                self.fail()
                return
            if not msg:
                return
            parts = msg.split()
            if parts[0] == b'ready':
                self.state = 'ready'
            elif parts[0] == b'nofork':
                self.fail()
            elif parts[0] == b'pid' and len(parts) == 3:
                proc = self.pending.pop(int(parts[1]), None)
                if proc is not None:
                    proc.started(int(parts[2]))
                    self.procs[proc.pid] = proc
                    if self.on_started:
                        self.on_started(proc)
            elif parts[0] == b'exit' and len(parts) == 3:
                proc = self.procs.pop(int(parts[1]), None)
                if proc is not None:
                    proc._ended(int(parts[2]))
            elif parts[0] == b'failed' and len(parts) == 2:
                proc = self.pending.pop(int(parts[1]), None)
                if proc is not None:
                    proc._ended(-1)

    def fail(self):
        """Stop using the fork server. Workers it already started keep
        running with their callers (see ForkedProcess); workers still to
        come are started as new processes. A fork server that is still
        there is killed outright: asked to quit, it would stop its
        workers too."""
        self.state = 'failed'
        for proc in self.pending.values():
            proc._ended(-1)
        for proc in self.procs.values():
            proc.watch_directly()
        self.procs.clear()
        self.pending.clear()
        if self.alive():
            _kill(self.pid, signal.SIGKILL)
            try:
                os.waitpid(self.pid, 0)
            except ChildProcessError:
                pass
            self.exit_code = -9
        self._close_sock()

    def _close_sock(self):
        if self.loop is not None:
            try:
                self.loop.remove_reader(self.sock.fileno())
            except Exception:
                pass
            self.loop = None
        try:
            self.sock.close()
        except OSError:
            pass

    def stop(self, wait=5.0):
        if self.exit_code is None:
            _send(self.sock, b'quit')
            deadline = time.monotonic() + wait
            while time.monotonic() < deadline and self.alive():
                time.sleep(0.05)
            if self.alive():
                _kill(self.pid, signal.SIGKILL)
                try:
                    os.waitpid(self.pid, 0)
                except ChildProcessError:
                    pass
                self.exit_code = -9
        self._close_sock()
