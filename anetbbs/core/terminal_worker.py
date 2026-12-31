"""One terminal worker process (see terminal_workers.py).

Started by the supervisor with ANETBBS_WORKER_ID and ANETBBS_WORKER_FD
(its end of a Unix datagram socket). Each datagram is a protocol name
('telnet', 'ssh', ...) with one accepted connection attached; the
worker runs that caller's session exactly as the single process would.
"""
import asyncio
import logging
import os
import signal
import socket

# Same start-up as the single process: database path, logging.
from anetbbs import main as _main
from anetbbs.features import node_registry

logger = logging.getLogger('anetbbs.worker')

PARENT_CHECK_SECONDS = 2


def _pidfd(pid):
    """A pidfd for pid (Linux), so a reused process number can't be
    mistaken for it later. None where there are none."""
    if not pid or not hasattr(os, 'pidfd_open'):
        return None
    try:
        return os.pidfd_open(pid)
    except OSError:
        return None


def _alive(pid, pidfd=None):
    """Is process pid still running? pidfd (from _pidfd) when there is one."""
    if pidfd is not None:
        import select
        try:
            return not select.select([pidfd], [], [], 0)[0]   # readable = exited
        except (OSError, ValueError):
            return False
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    return True


class TerminalWorker:
    def __init__(self, chan, config_class, configs):
        self.chan = chan
        self.config_class = config_class
        self.configs = configs
        self.servers = {}
        self.ssh_options = None
        self.ssh_conns = set()
        self.tasks = set()
        self.stop_event = asyncio.Event()
        self.parent = os.getppid()
        # The supervisor (the main anetbbs process). A forked worker's
        # parent is the fork server, so the parent changing only means
        # the supervisor is gone when the supervisor itself is.
        try:
            self.supervisor = int(os.environ.get('ANETBBS_SUPERVISOR_PID') or 0)
        except ValueError:
            self.supervisor = 0
        self._supervisor_fd = _pidfd(self.supervisor)

    def _server(self, kind):
        if kind not in self.servers:
            c = self.configs
            if kind == 'telnet':
                self.servers[kind] = _main.BBSServer(c['bbs'])
            elif kind == 'rlogin':
                from anetbbs.core.rlogin_server import RloginServer
                self.servers[kind] = RloginServer({**c['bbs'], **c['rlogin']})
            elif kind in ('petscii40', 'petscii80'):
                from anetbbs.core.petscii_server import PetsciiServer
                width = 40 if kind == 'petscii40' else 80
                self.servers[kind] = PetsciiServer({**c['bbs'], **c[kind]},
                                                   width=width)
        return self.servers.get(kind)

    async def handle(self, kind, sock):
        try:
            await self._handle(kind, sock)
        finally:
            # Tell the supervisor this call is over (it routes new calls
            # to the worker with the fewest).
            try:
                self.chan.send(b'done')
            except OSError:
                pass

    async def _handle(self, kind, sock):
        try:
            if kind == 'ssh':
                from anetbbs.core.ssh_server import (start_ssh_on_socket,
                                                     worker_ssh_options)
                if self.ssh_options is None:
                    self.ssh_options = worker_ssh_options(
                        self.config_class.SSH_HOST_KEY_FILE, self.configs['bbs'])
                try:
                    conn = await start_ssh_on_socket(sock, self.ssh_options)
                except Exception as exc:
                    # Failed logins, scanners and hang-ups during key
                    # exchange end here, as they do in the listener.
                    logger.debug('SSH connection ended before login: %s', exc)
                    return
                self.ssh_conns.add(conn)
                await conn.wait_closed()
                self.ssh_conns.discard(conn)
                return
            server = self._server(kind)
            if server is None:
                logger.warning('Unknown connection kind %r', kind)
                sock.close()
                return
            reader, writer = await asyncio.open_connection(sock=sock)
            await server.handle_connection(reader, writer)
        except Exception:
            logger.exception('%s connection failed', kind)

    def _on_readable(self):
        while True:
            try:
                msg, fds, _flags, _addr = socket.recv_fds(self.chan, 64, 8)
            except (BlockingIOError, InterruptedError):
                return
            except OSError as exc:
                logger.error('Supervisor channel failed: %s', exc)
                self.stop_event.set()
                return
            if msg == b'wake':
                node_registry.wake()
                continue
            kind = msg.decode(errors='replace')
            for fd in fds:
                sock = socket.socket(fileno=fd)
                sock.setblocking(False)
                task = asyncio.ensure_future(self.handle(kind, sock))
                self.tasks.add(task)
                task.add_done_callback(self.tasks.discard)
            if not msg and not fds:
                return

    def _wake_others(self):
        """Ask the supervisor to have the other workers read a message
        this one stored. Lost ones wait for the next poll."""
        try:
            self.chan.send(b'wake')
        except OSError:
            pass

    def _supervisor_alive(self):
        if not self.supervisor or self.supervisor == self.parent:
            return False                 # our parent was the supervisor
        return _alive(self.supervisor, self._supervisor_fd)

    async def _watch_parent(self):
        # Datagram sockets don't report the other end closing, so check
        # that the supervisor is still there.
        while not self.stop_event.is_set():
            ppid = os.getppid()
            if ppid != self.parent:
                if self._supervisor_alive():
                    # Our parent was the fork server, and it stopped. Its
                    # callers stay on this worker; carry on.
                    logger.warning('Terminal worker fork server is gone; '
                                   'this worker carries on')
                    self.parent = ppid
                else:
                    logger.warning('Supervisor is gone; stopping')
                    self.stop_event.set()
                    return
            await asyncio.sleep(PARENT_CHECK_SECONDS)

    async def run(self):
        loop = asyncio.get_running_loop()
        loop.add_reader(self.chan.fileno(), self._on_readable)
        node_registry.set_notifier(
            lambda: loop.call_soon_threadsafe(self._wake_others))
        watch = asyncio.ensure_future(self._watch_parent())
        await self.stop_event.wait()
        node_registry.set_notifier(None)
        loop.remove_reader(self.chan.fileno())
        watch.cancel()
        from anetbbs.core.stopping import end_sessions, wait_for_doors
        ending = [end_sessions(s.active_connections)
                  for s in self.servers.values()]
        if self.ssh_options is not None:
            from anetbbs.core.ssh_server import active_connections
            ending.append(end_sessions(active_connections))
        await asyncio.gather(*ending, return_exceptions=True)
        await wait_for_doors()
        for conn in list(self.ssh_conns):
            conn.abort()
        for t in list(self.tasks):
            t.cancel()
        await asyncio.gather(*self.tasks, return_exceptions=True)


def main():
    from anetbbs.config import get_config
    worker_id = os.environ.get('ANETBBS_WORKER_ID', '?')
    from anetbbs.core.terminal_forkserver import set_process_name
    set_process_name(f'anetbbs-wrk{worker_id}')
    chan = socket.socket(fileno=int(os.environ['ANETBBS_WORKER_FD']))
    chan.setblocking(False)
    config_class = get_config(os.environ.get('FLASK_ENV', 'development'))
    configs = _main.server_configs(config_class)
    logging.getLogger('asyncore').setLevel(logging.ERROR)

    loop = asyncio.new_event_loop()
    asyncio.set_event_loop(loop)
    worker = TerminalWorker(chan, config_class, configs)
    for sig in (signal.SIGTERM, signal.SIGINT):
        loop.add_signal_handler(sig, worker.stop_event.set)
    try:
        from anetbbs.core.loop_monitor import LoopStallMonitor
        LoopStallMonitor(loop).start()
    except Exception as exc:
        logger.warning('Event-loop stall monitor not started: %s', exc)
    logger.info('Terminal worker %s ready (pid %d)', worker_id, os.getpid())
    try:
        loop.run_until_complete(worker.run())
    finally:
        # systemd and the supervisor both send SIGTERM; a second one
        # arriving after the loop has closed must not print a traceback.
        for sig in (signal.SIGTERM, signal.SIGINT):
            loop.remove_signal_handler(sig)
            signal.signal(sig, signal.SIG_IGN)
        # End the background tasks (node-message poller, kick watchdogs)
        # so none is reported as destroyed while still pending.
        pending = [t for t in asyncio.all_tasks(loop) if not t.done()]
        for t in pending:
            t.cancel()
        if pending:
            loop.run_until_complete(asyncio.wait(pending, timeout=5))
        loop.run_until_complete(loop.shutdown_asyncgens())
        loop.close()
        logger.info('Terminal worker %s stopped', worker_id)


if __name__ == '__main__':
    main()
