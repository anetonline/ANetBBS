"""Terminal workers: spread telnet/SSH/rlogin/PETSCII callers over CPU cores.

One Python process runs every caller's session on one event loop, so a
busy BBS is limited to one CPU core. With TERMINAL_WORKERS set above 1,
the `anetbbs` service becomes a supervisor plus that many worker
processes:

* The supervisor keeps the listening sockets. It accepts each
  connection and hands the socket to a worker over a Unix socket
  (socket.send_fds), so a caller's first bytes (an SSH client's
  version line, telnet negotiation) are never read by the wrong
  process.
* Each call goes to the worker with the fewest callers (workers report
  each call's end). Routing by address would put everyone behind one
  address on one core: the web terminal, telnet gateways, a household.
  Per-address login limits and the auto-ban are counted in the
  database instead (features/rate_limit.py shared_check), so they hold
  across workers.
* Workers run sessions exactly as the single process does. SSH key
  exchange happens in the worker, on its own core.
* Workers are forked from a preloaded fork server where that is safe
  (terminal_forkserver.py), so they share most of their memory; else
  each is started as a new process.
* A worker that exits is restarted (with a growing delay if it keeps
  failing). Its callers are disconnected, as they would be by a crash
  of the single process.
* Node numbers, node chat and menu messages are shared through the
  database (features/node_registry.py); Who's Online, NodeSpy and kick
  already were.

Needs socket.send_fds (Linux, FreeBSD, macOS). On Windows the setting is
ignored and the single process is used.
"""
import asyncio
import logging
import os
import signal
import socket
import subprocess
import sys
import time

from ..features import node_registry
from .stopping import STOP_GRACE

logger = logging.getLogger(__name__)

MAX_WORKERS = 16
KINDS = ('telnet', 'ssh', 'rlogin', 'petscii40', 'petscii80')


def usable_cpus():
    """CPUs this process may actually use: the cores it is allowed to
    run on (taskset, Docker --cpuset-cpus) and the cgroup v2 CPU limit
    (Docker --cpus, systemd CPUQuota=), not every core on the host."""
    try:
        n = len(os.sched_getaffinity(0))
    except (AttributeError, OSError):
        n = os.cpu_count() or 1
    try:
        with open('/sys/fs/cgroup/cpu.max') as f:
            quota, period = f.read().split()[:2]
        if quota != 'max':
            limit = -(-int(quota) // int(period))      # round up
            n = min(n, max(1, limit))
    except (OSError, ValueError):
        pass
    return max(1, n)


def workers_wanted(value=None):
    """TERMINAL_WORKERS as a number of worker processes; 1 means the
    single process. 'auto' means one per usable CPU core (up to 8)."""
    raw = (os.environ.get('TERMINAL_WORKERS', '1') if value is None
           else str(value)).strip().lower()
    if raw == 'auto':
        n = min(8, usable_cpus())
    else:
        try:
            n = int(raw or '1')
        except ValueError:
            logger.warning('TERMINAL_WORKERS=%r is not a number; using 1', raw)
            n = 1
    n = max(1, min(MAX_WORKERS, n))
    if n > 1 and not (hasattr(socket, 'send_fds') and os.name == 'posix'):
        logger.warning('TERMINAL_WORKERS needs Linux, FreeBSD or macOS; '
                       'using one process')
        n = 1
    return n


def listen_sockets(host, port, backlog=100):
    """Bind the way asyncio.start_server does: every address `host`
    resolves to (all interfaces for '' / None / 0.0.0.0 / ::)."""
    infos = socket.getaddrinfo(host or None, port, socket.AF_UNSPEC,
                               socket.SOCK_STREAM, 0, socket.AI_PASSIVE)
    socks, seen = [], set()
    try:
        for family, type_, proto, _name, addr in infos:
            key = (family, addr[:2])
            if key in seen:
                continue
            seen.add(key)
            s = socket.socket(family, type_, proto)
            socks.append(s)
            s.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
            if family == socket.AF_INET6 and hasattr(socket, 'IPPROTO_IPV6'):
                s.setsockopt(socket.IPPROTO_IPV6, socket.IPV6_V6ONLY, 1)
            s.bind(addr)
            s.listen(backlog)
            s.setblocking(False)
    except Exception:
        for s in socks:
            s.close()
        raise
    return socks


class _Worker:
    def __init__(self, index):
        self.index = index
        self.proc = None
        self.chan = None
        self.started = 0.0
        self.failures = 0
        self.restart_at = 0.0
        self.active = 0             # callers this worker has now

    def alive(self):
        return self.proc is not None and self.proc.poll() is None


class WorkerPool:
    """The supervisor side: worker processes and the accept loops."""

    def __init__(self, count, env_extra=None, command=None, forkserver=None):
        self.count = count
        self.forkserver = forkserver
        self.workers = [_Worker(i) for i in range(count)]
        self.listeners = []          # (socket, kind)
        self.stopping = False
        self.env_extra = dict(env_extra or {})
        self.command = command or [sys.executable, '-m',
                                   'anetbbs.core.terminal_worker']
        self._tasks = []
        self._loop = None
        self._next = 0              # tie-breaker, round robin

    # -- processes ----------------------------------------------------

    def _worker_env(self, w):
        """What a worker gets on top of this process's environment."""
        env = dict(self.env_extra)
        env['ANETBBS_WORKER_ID'] = str(w.index)
        env['ANETBBS_SUPERVISOR_PID'] = str(os.getpid())
        if 'ANETBBS_AUTH_SLOTS' not in os.environ:
            env.setdefault('ANETBBS_AUTH_SLOTS',
                           str(max(1, usable_cpus() // self.count)))
        return env

    def _spawn(self, w):
        parent, child = socket.socketpair(socket.AF_UNIX, socket.SOCK_DGRAM)
        fs = self.forkserver
        try:
            if fs is not None and fs.usable():
                w.proc = fs.spawn(w.index, self._worker_env(w), child)
            else:
                env = os.environ.copy()
                env.update(self._worker_env(w))
                env['ANETBBS_WORKER_FD'] = str(child.fileno())
                w.proc = subprocess.Popen(self.command, env=env,
                                          pass_fds=(child.fileno(),))
        except Exception:
            parent.close()
            raise
        finally:
            child.close()
        parent.setblocking(False)
        self._close_chan(w)
        w.chan = parent
        w.active = 0
        w.started = time.monotonic()
        if self._loop is not None:
            self._loop.add_reader(parent.fileno(), self._on_report, w)
        if w.proc.pid is not None:          # a forked one is logged on its report
            logger.info('Terminal worker %d started (pid %d)', w.index, w.proc.pid)

    def _forked_started(self, proc):
        logger.info('Terminal worker %d started (pid %d, forked)',
                    proc.index, proc.pid)

    def _close_chan(self, w):
        if w.chan is None:
            return
        if self._loop is not None:
            try:
                self._loop.remove_reader(w.chan.fileno())
            except Exception:
                pass
        w.chan.close()
        w.chan = None

    def _on_report(self, w):
        """A worker reports b'done' when one of its calls ends, and
        b'wake' when it stored a node message for the others."""
        while w.chan is not None:
            try:
                msg = w.chan.recv(64)
            except (BlockingIOError, InterruptedError):
                return
            except OSError:
                return
            if msg == b'done':
                w.active = max(0, w.active - 1)
            elif msg == b'wake':
                self.wake_workers(but=w)
                node_registry.wake()        # Enhanced Client callers are here

    def wake_workers(self, but=None):
        """Have the workers read new node messages now. A lost wake-up
        only means the message waits for the next poll."""
        for w in self.workers:
            if w is not but and w.chan is not None:
                try:
                    w.chan.send(b'wake')
                except OSError:
                    pass

    def start_workers(self):
        for w in self.workers:
            self._spawn(w)

    def _check_forkserver(self):
        fs = self.forkserver
        if fs is None or fs.state == 'failed' or fs.alive():
            return
        logger.warning('Terminal worker fork server stopped (exit %s); running '
                       'workers carry on, new ones will be started as new '
                       'processes', fs.exit_code)
        fs.fail()

    def _check_workers(self):
        self._check_forkserver()
        now = time.monotonic()
        for w in self.workers:
            if w.proc is None or w.alive():
                continue
            if w.restart_at == 0.0:
                code = w.proc.returncode
                quick = now - w.started < 60
                w.failures = w.failures + 1 if quick else 1
                delay = min(30.0, 2 ** (w.failures - 1))
                w.restart_at = now + delay
                logger.warning('Terminal worker %d (pid %s) exited with %s; '
                               'restarting in %.0fs', w.index, w.proc.pid,
                               code, delay)
            if now >= w.restart_at and not self.stopping:
                w.restart_at = 0.0
                try:
                    self._spawn(w)
                except Exception:
                    logger.exception('Terminal worker %d could not start',
                                     w.index)
                    w.restart_at = now + 30

    async def _watch(self):
        while not self.stopping:
            self._check_workers()
            await asyncio.sleep(1)

    # -- connections ----------------------------------------------------

    def add_listener(self, kind, host, port):
        for s in listen_sockets(host, port):
            self.listeners.append((s, kind))
        logger.info('Terminal workers: %s on %s:%d', kind, host, port)

    def _candidates(self):
        """Running workers, fewest callers first (round robin on ties)."""
        n = self.count
        order = [(self._next + i) % n for i in range(n)]
        self._next = (self._next + 1) % n
        live = [self.workers[i] for i in order
                if self.workers[i].alive() and self.workers[i].chan is not None]
        return sorted(live, key=lambda w: w.active)   # stable: keeps order

    def dispatch(self, kind, conn, addr):
        """Hand an accepted connection to a worker; True on success."""
        ip = addr[0] if isinstance(addr, tuple) and addr else ''
        try:
            for w in self._candidates():
                try:
                    socket.send_fds(w.chan, [kind.encode()], [conn.fileno()])
                    w.active += 1
                    return True
                except (BlockingIOError, InterruptedError):
                    continue          # that worker is backed up; try the next
                except OSError as exc:
                    logger.warning('Terminal worker %d unreachable: %s',
                                   w.index, exc)
                    continue
            logger.error('No terminal worker could take a %s call from %s',
                         kind, ip)
            return False
        finally:
            conn.close()              # the worker has its own copy

    async def _accept(self, lsock, kind):
        loop = asyncio.get_running_loop()
        while not self.stopping:
            try:
                conn, addr = await loop.sock_accept(lsock)
            except asyncio.CancelledError:
                return
            except OSError as exc:
                if self.stopping:
                    return
                logger.warning('accept on %s failed: %s', kind, exc)
                await asyncio.sleep(0.1)
                continue
            self.dispatch(kind, conn, addr)

    async def run(self, stop_event):
        """Run until stop_event is set, then stop the workers."""
        self._loop = asyncio.get_running_loop()
        fs = self.forkserver
        if fs is not None and fs.state != 'failed':
            fs.on_started = self._forked_started
            fs.loop = self._loop
            self._loop.add_reader(fs.sock.fileno(), fs.on_readable)
        loop = self._loop
        node_registry.set_notifier(
            lambda: loop.call_soon_threadsafe(self.wake_workers))
        self.start_workers()
        self._tasks = [asyncio.ensure_future(self._accept(s, k))
                       for s, k in self.listeners]
        self._tasks.append(asyncio.ensure_future(self._watch()))
        try:
            await stop_event.wait()
        finally:
            await self.stop()

    async def stop(self, grace=STOP_GRACE + 5):
        self.stopping = True
        node_registry.set_notifier(None)
        for t in self._tasks:
            t.cancel()
        for s, _k in self.listeners:
            s.close()
        for w in self.workers:
            if w.alive():
                w.proc.send_signal(signal.SIGTERM)
        # `systemctl stop` signals the fork server too, and once that is gone
        # nobody reports that a forked worker ended: look for ourselves.
        for w in self.workers:
            if hasattr(w.proc, 'watch_directly'):       # a ForkedProcess
                w.proc.watch_directly()
        deadline = time.monotonic() + grace
        while time.monotonic() < deadline and any(w.alive() for w in self.workers):
            await asyncio.sleep(0.1)
        for w in self.workers:
            if w.alive():
                logger.warning('Terminal worker %d did not stop; killing it',
                               w.index)
                w.proc.kill()
            self._close_chan(w)
        fs = self.forkserver
        if fs is not None and fs.state != 'failed':
            fs.stop()
        logger.info('Terminal workers stopped')
