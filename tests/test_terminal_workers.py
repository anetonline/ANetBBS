"""The terminal-worker supervisor (anetbbs/core/terminal_workers.py) and
the fork server workers are forked from (terminal_forkserver.py).

The real workers run whole BBS sessions; here a small stand-in worker
answers each handed-over connection with its own worker number, so the
supervisor's job can be checked on its own: hand every caller's socket
to a worker, spread callers to the least busy worker (even when they all
come from one address), restart a worker that dies, and stop cleanly.
Every pool test runs twice: workers started as new processes, and
workers forked from the fork server.
"""
import asyncio
import logging
import os
import re
import select
import signal
import socket
import sys
import tempfile
import textwrap
import threading
import time
import unittest
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from anetbbs.core import terminal_workers as tw
from anetbbs.core import terminal_forkserver as tfs

FAKE_WORKER = textwrap.dedent('''
    import os, socket, select
    chan = socket.socket(fileno=int(os.environ['ANETBBS_WORKER_FD']))
    me = os.environ['ANETBBS_WORKER_ID'].encode()
    conns = {}
    while True:
        r, _, _ = select.select([chan] + list(conns), [], [])
        for s in r:
            if s is chan:
                msg, fds, _f, _a = socket.recv_fds(chan, 64, 4)
                if msg == b'wake':
                    for c in conns:
                        c.sendall(b'woken\\n')
                for fd in fds:
                    c = socket.socket(fileno=fd)
                    c.sendall(msg + b' ' + me + b'\\n')
                    conns[c] = True
            else:
                data = s.recv(64)
                if data:
                    chan.send(data)
                else:
                    del conns[s]
                    s.close()
                    chan.send(b'done')
''')


def _eventlet_patched():
    """True if an earlier test loaded the web app in this process: its
    eventlet monkey-patching replaces socket/select, which asyncio and
    fd passing can't run on. The terminal service never loads it."""
    mod = sys.modules.get('eventlet.patcher')
    return bool(mod and mod.is_monkey_patched('socket'))


def _fork_unsafe():
    """Forking needs a process with one thread and no eventlet. In the
    CI batches earlier tests leave both behind; then the fork tests run
    in a fresh interpreter instead (CleanInterpreterRun)."""
    return _eventlet_patched() or threading.active_count() > 1


def fake_worker_main():
    """FAKE_WORKER as a function, for workers forked by the fork server."""
    chan = socket.socket(fileno=int(os.environ['ANETBBS_WORKER_FD']))
    me = os.environ['ANETBBS_WORKER_ID'].encode()
    conns = {}
    while True:
        r, _, _ = select.select([chan] + list(conns), [], [])
        for s in r:
            if s is chan:
                msg, fds, _f, _a = socket.recv_fds(chan, 64, 4)
                if msg == b'wake':
                    for c in conns:
                        c.sendall(b'woken\n')
                for fd in fds:
                    c = socket.socket(fileno=fd)
                    c.sendall(msg + b' ' + me + b'\n')
                    conns[c] = True
                continue
            data = s.recv(64)
            if data:
                chan.send(data)
            else:
                del conns[s]
                s.close()
                chan.send(b'done')


async def _until_dead(proc, timeout=10):
    deadline = time.monotonic() + timeout
    while proc.poll() is None and time.monotonic() < deadline:
        await asyncio.sleep(0.05)


def _real_subprocess():
    if _eventlet_patched():
        return sys.modules['eventlet.patcher'].original('subprocess')
    import subprocess
    return subprocess


@unittest.skipUnless(hasattr(socket, 'send_fds') and os.name == 'posix',
                     'needs socket.send_fds')
class CleanInterpreterRun(unittest.TestCase):
    """When this process can't run the pool or fork tests (eventlet
    loaded, or other threads running), run them in a fresh interpreter
    instead (they skip themselves here)."""

    def test_pool_and_fork_tests_pass_in_a_clean_interpreter(self):
        if not _fork_unsafe():
            self.skipTest('clean process; the pool and fork tests run directly')
        env = dict(os.environ, ANETBBS_POOL_TESTS_CHILD='1')
        root = str(Path(__file__).resolve().parents[1])
        out = _real_subprocess().run(
            [sys.executable, '-m', 'pytest', '-q', '-p', 'no:cacheprovider',
             '-p', 'no:warnings', '-rs', str(Path(__file__).resolve()),
             '-k', 'PoolTests or ForkResets or LogQueueFork'],
            cwd=root, env=env, capture_output=True, text=True, timeout=600)
        self.assertEqual(out.returncode, 0, out.stdout[-3000:] + out.stderr[-2000:])
        passed = re.search(r'(\d+) passed', out.stdout)
        self.assertTrue(passed and int(passed.group(1)) >= 17, out.stdout[-2000:])
        self.assertNotIn('skipped', out.stdout, out.stdout[-2000:])


@unittest.skipUnless(hasattr(socket, 'send_fds') and os.name == 'posix',
                     'needs socket.send_fds')
class TerminalWorkerPoolTests(unittest.TestCase):
    forked = False

    def setUp(self):
        if _eventlet_patched() or (self.forked and _fork_unsafe()):
            self.skipTest('run by CleanInterpreterRun in a fresh interpreter')
        fd, self.script = tempfile.mkstemp(suffix='.py')
        with os.fdopen(fd, 'w') as f:
            f.write(FAKE_WORKER)

    def tearDown(self):
        os.remove(self.script)

    def _forkserver(self):
        return None

    def _run(self, workers, body):
        async def main():
            pool = tw.WorkerPool(workers, command=[sys.executable, self.script],
                                 forkserver=self._forkserver())
            pool.add_listener('telnet', '127.0.0.1', 0)
            port = pool.listeners[0][0].getsockname()[1]
            stop = asyncio.Event()
            runner = asyncio.ensure_future(pool.run(stop))
            try:
                await asyncio.sleep(0.3)
                return await body(pool, port)
            finally:
                stop.set()
                await runner
        return asyncio.run(main())

    @staticmethod
    async def _call(port):
        reader, writer = await asyncio.open_connection('127.0.0.1', port)
        line = await asyncio.wait_for(reader.readline(), 10)
        return line.decode().split(), writer

    def test_calls_from_one_address_are_spread_over_workers(self):
        async def body(pool, port):
            calls = [await self._call(port) for _ in range(6)]
            seen = [c for c, _w in calls]
            for _c, w in calls:
                w.close()
            return seen
        seen = self._run(3, body)
        self.assertEqual([kind for kind, _ in seen], ['telnet'] * 6)
        counts = {}
        for _kind, worker in seen:
            counts[worker] = counts.get(worker, 0) + 1
        self.assertEqual(counts, {'0': 2, '1': 2, '2': 2})

    def test_a_finished_call_frees_its_worker(self):
        async def body(pool, port):
            (_, first), w1 = await self._call(port)
            (_, second), w2 = await self._call(port)
            w1.close()
            await asyncio.sleep(0.5)        # worker reports 'done'
            (_, third), w3 = await self._call(port)
            w2.close()
            w3.close()
            return first, second, third, [w.active for w in pool.workers]
        first, second, third, _ = self._run(2, body)
        self.assertNotEqual(first, second)
        self.assertEqual(third, first)      # the one that became free

    def test_a_wake_up_reaches_the_other_workers_only(self):
        async def body(pool, port):
            conns = [await asyncio.open_connection('127.0.0.1', port)
                     for _ in range(3)]
            for r, _w in conns:
                await asyncio.wait_for(r.readline(), 10)
            conns[0][1].write(b'wake')      # its worker passes this on
            got = []
            for r, _w in conns:
                try:
                    got.append(await asyncio.wait_for(r.readline(), 1))
                except asyncio.TimeoutError:
                    got.append(b'')
            active = [w.active for w in pool.workers]
            for _r, w in conns:
                w.close()
            return got, active
        got, active = self._run(3, body)
        self.assertEqual(got, [b'', b'woken\n', b'woken\n'])
        self.assertEqual(active, [1, 1, 1])

    def test_a_worker_that_dies_is_restarted(self):
        async def body(pool, port):
            old = pool.workers[0].proc.pid
            pool.workers[0].proc.kill()
            deadline = time.monotonic() + 10
            while time.monotonic() < deadline:
                await asyncio.sleep(0.2)
                w = pool.workers[0]
                if w.alive() and w.proc.pid != old:
                    break
            new = pool.workers[0].proc.pid
            answers = []
            for _ in range(2):
                (kind, worker), writer = await self._call(port)
                answers.append(worker)
                writer.close()
            return old, new, answers
        old, new, answers = self._run(2, body)
        self.assertNotEqual(old, new)
        self.assertEqual(sorted(answers), ['0', '1'])

    def test_calls_go_elsewhere_while_a_worker_is_down(self):
        async def body(pool, port):
            pool.workers[1].proc.kill()
            await _until_dead(pool.workers[1].proc)
            answers = []
            for _ in range(3):
                (kind, worker), writer = await self._call(port)
                answers.append(worker)
                writer.close()
            return answers
        self.assertEqual(self._run(2, body), ['0', '0', '0'])

    def test_stop_ends_every_worker(self):
        procs = []

        async def body(pool, port):
            procs.extend(w.proc for w in pool.workers)
        self._run(2, body)
        self.assertTrue(all(p.poll() is not None for p in procs))
        for p in procs:                     # really gone, not just reported
            with self.assertRaises(ProcessLookupError):
                os.kill(p.pid, 0)

    def test_each_worker_gets_its_share_of_password_checks(self):
        async def body(pool, port):
            return [w.proc for w in pool.workers]
        with patch.object(tw, 'usable_cpus', return_value=4), \
                patch.dict(os.environ, {}, clear=False):
            os.environ.pop('ANETBBS_AUTH_SLOTS', None)
            seen = {}
            real = tw.subprocess.Popen

            def spy(cmd, env=None, **kw):
                seen[env['ANETBBS_WORKER_ID']] = env['ANETBBS_AUTH_SLOTS']
                return real(cmd, env=env, **kw)
            with patch.object(tw.subprocess, 'Popen', side_effect=spy):
                self._run(2, body)
        self.assertEqual(seen, {'0': '2', '1': '2'})


@unittest.skipUnless(hasattr(socket, 'send_fds') and hasattr(os, 'fork')
                     and sys.platform != 'darwin', 'needs fork and send_fds')
class ForkModePoolTests(TerminalWorkerPoolTests):
    """The same pool tests with workers forked from the fork server."""
    forked = True

    def _forkserver(self):
        fs = tfs.ForkServer.start(worker_main=fake_worker_main, do_preload=False)
        self.assertIsNotNone(fs, 'fork server did not start')
        self.forkservers.append(fs)
        return fs

    def setUp(self):
        super().setUp()
        self.forkservers = []

    def tearDown(self):
        for fs in self.forkservers:
            if fs.exit_code is None:
                fs.stop()
        super().tearDown()

    def test_workers_are_forked_not_started_as_new_processes(self):
        async def body(pool, port):
            await asyncio.sleep(0.3)
            return ([type(w.proc).__name__ for w in pool.workers],
                    [os.getppid() for _ in pool.workers],
                    pool.forkserver.pid,
                    [w.proc.pid for w in pool.workers])
        with patch.object(tw.subprocess, 'Popen',
                          side_effect=AssertionError('Popen used')):
            kinds, _, fs_pid, pids = self._run(2, body)
        self.assertEqual(kinds, ['ForkedProcess', 'ForkedProcess'])
        for pid in pids:                    # children of the fork server
            with open(f'/proc/{pid}/stat') if os.path.exists(f'/proc/{pid}/stat') \
                    else open(os.devnull) as f:
                stat = f.read()
            if stat:
                self.assertEqual(int(stat.rsplit(')', 1)[1].split()[1]), fs_pid)

    def _stop_time(self, before_stop):
        """Seconds pool.stop() takes once before_stop(pool) has run, and
        whether it had to report a worker as not stopping."""
        async def body(pool, port):
            (_kind, _worker), writer = await self._call(port)
            writer.close()
            procs = [w.proc for w in pool.workers]
            before_stop(pool)
            t0 = time.monotonic()
            await pool.stop()
            return time.monotonic() - t0, [p.poll() for p in procs]
        with self.assertNoLogs(tw.logger, 'WARNING'):
            took, codes = self._run(2, body)
        self.assertNotIn(None, codes)
        return took

    def test_stop_is_quick_when_everyone_is_signalled_at_once(self):
        # `systemctl stop` sends SIGTERM to every process of the service.
        # The fork server goes too, so no report of a worker's end comes.
        def signal_all(pool):
            os.kill(pool.forkserver.pid, signal.SIGTERM)
            for w in pool.workers:
                os.kill(w.proc.pid, signal.SIGTERM)
        self.assertLess(self._stop_time(signal_all), 5)

    def test_stop_is_quick_when_only_the_supervisor_is_signalled(self):
        self.assertLess(self._stop_time(lambda pool: None), 5)

    def test_each_worker_gets_its_share_of_password_checks(self):
        async def body(pool, port):
            return None
        seen = {}
        real = tfs.ForkServer.spawn

        def spy(fs, index, env, sock):
            seen[env['ANETBBS_WORKER_ID']] = env['ANETBBS_AUTH_SLOTS']
            return real(fs, index, env, sock)
        with patch.object(tw, 'usable_cpus', return_value=4), \
                patch.dict(os.environ, {}, clear=False), \
                patch.object(tfs.ForkServer, 'spawn', spy):
            os.environ.pop('ANETBBS_AUTH_SLOTS', None)
            self._run(2, body)
        self.assertEqual(seen, {'0': '2', '1': '2'})

    def test_if_the_fork_server_dies_running_workers_keep_their_callers(self):
        async def body(pool, port):
            fs = pool.forkserver
            pids = [w.proc.pid for w in pool.workers]
            (k, first), held = await self._call(port)      # a caller stays on
            os.kill(fs.pid, signal.SIGKILL)
            deadline = time.monotonic() + 15
            while fs.state != 'failed' and time.monotonic() < deadline:
                await asyncio.sleep(0.2)
            await asyncio.sleep(0.5)
            after = [(type(w.proc).__name__, w.proc.pid, w.alive())
                     for w in pool.workers]
            held.write(b'x')                # the held caller's line still works
            await held.drain()
            answers = []
            for _ in range(2):
                (kind, worker), writer = await self._call(port)
                answers.append(worker)
                writer.close()
            # A worker that stops after that is replaced by a new process.
            victim = pool.workers[1]
            os.kill(victim.proc.pid, signal.SIGKILL)
            deadline = time.monotonic() + 15
            while time.monotonic() < deadline and not (
                    type(pool.workers[1].proc).__name__ == 'Popen'
                    and pool.workers[1].alive()):
                await asyncio.sleep(0.2)
            replaced = type(pool.workers[1].proc).__name__
            held.close()
            return fs.state, pids, after, answers, replaced
        state, pids, after, answers, replaced = self._run(2, body)
        self.assertEqual(state, 'failed')
        self.assertEqual(after, [('ForkedProcess', pids[0], True),
                                 ('ForkedProcess', pids[1], True)])
        self.assertEqual(sorted(answers), ['0', '1'])
        self.assertEqual(replaced, 'Popen')


class OrphanTrackingTests(unittest.TestCase):
    """A forked worker whose fork server stopped is watched directly."""

    def test_poll_follows_the_process_itself(self):
        child = _real_subprocess().Popen([sys.executable, '-c',
                                          'import time; time.sleep(60)'])
        try:
            proc = tfs.ForkedProcess(None, 0)
            proc.started(child.pid)
            proc.orphaned = True
            self.assertIsNone(proc.poll())
            child.kill()
            child.wait()
            deadline = time.monotonic() + 5
            while proc.poll() is None and time.monotonic() < deadline:
                time.sleep(0.05)
            self.assertEqual(proc.returncode, -1)
            self.assertIsNone(proc.pidfd)
        finally:
            if child.poll() is None:
                child.kill()
                child.wait()

    def test_a_worker_not_yet_orphaned_waits_for_the_fork_servers_report(self):
        proc = tfs.ForkedProcess(None, 0)
        proc.started(os.getpid())
        self.assertIsNone(proc.poll())
        proc._ended(3)
        self.assertEqual(proc.poll(), 3)


class WorkerParentWatchTests(unittest.TestCase):
    """terminal_worker: when to stop because the supervisor is gone."""

    def _watch(self, parent, supervisor, ppid, supervisor_alive):
        from anetbbs.core import terminal_worker as twk
        env = {'ANETBBS_SUPERVISOR_PID': str(supervisor)}
        with patch.dict(os.environ, env), \
                patch.object(twk.os, 'getppid', return_value=parent), \
                patch.object(twk, '_pidfd', return_value=None):
            worker = twk.TerminalWorker(None, None, {})
        out = {}

        async def run():
            with patch.object(twk.os, 'getppid', return_value=ppid), \
                    patch.object(twk, '_alive', return_value=supervisor_alive), \
                    patch.object(twk, 'PARENT_CHECK_SECONDS', 0.01):
                task = asyncio.ensure_future(worker._watch_parent())
                await asyncio.sleep(0.1)
                out['stopped'] = worker.stop_event.is_set()
                out['parent'] = worker.parent
                worker.stop_event.set()
                await asyncio.wait_for(task, 2)
        asyncio.run(run())
        return out

    def test_forked_worker_carries_on_when_only_the_fork_server_stops(self):
        out = self._watch(parent=500, supervisor=400, ppid=1, supervisor_alive=True)
        self.assertEqual(out, {'stopped': False, 'parent': 1})

    def test_forked_worker_stops_when_the_supervisor_is_gone(self):
        out = self._watch(parent=500, supervisor=400, ppid=1, supervisor_alive=False)
        self.assertTrue(out['stopped'])

    def test_spawned_worker_stops_when_its_parent_changes(self):
        out = self._watch(parent=400, supervisor=400, ppid=1, supervisor_alive=True)
        self.assertTrue(out['stopped'])

    def test_nothing_happens_while_the_parent_stays(self):
        out = self._watch(parent=500, supervisor=400, ppid=500, supervisor_alive=False)
        self.assertEqual(out, {'stopped': False, 'parent': 500})


@unittest.skipUnless(hasattr(os, 'fork'), 'needs fork')
class ForkResetsTests(unittest.TestCase):
    """Per-process values that a forked worker must not share with its
    parent (they were set when the module was imported)."""

    def setUp(self):
        if _fork_unsafe():
            self.skipTest('run by CleanInterpreterRun in a fresh interpreter')

    def _in_child(self, fn):
        r, w = os.pipe()
        pid = os.fork()
        if pid == 0:
            try:
                os.write(w, repr(fn()).encode())
            finally:
                os._exit(0)
        os.close(w)
        with os.fdopen(r) as f:
            out = f.read()
        os.waitpid(pid, 0)
        return out

    def test_node_message_origin_is_new_in_a_forked_worker(self):
        """Workers sharing one ORIGIN would skip each other's node chat."""
        from anetbbs.features import node_registry
        child = self._in_child(lambda: node_registry.ORIGIN)
        self.assertNotEqual(child, repr(node_registry.ORIGIN))
        self.assertIn(f':{os.getpid()}:', node_registry.ORIGIN)

    def test_msgid_nibble_is_drawn_again_in_a_forked_worker(self):
        """Two workers with one nibble could make the same MSGID."""
        from anetbbs.echomail import kludges
        parent = kludges._MSGID_NIBBLE
        with patch.object(kludges.secrets, 'randbelow',
                          return_value=(parent + 1) % 16):
            child = self._in_child(lambda: kludges._MSGID_NIBBLE)
        self.assertEqual(child, repr((parent + 1) % 16))
        self.assertEqual(kludges._MSGID_NIBBLE, parent)


class LogQueueForkTests(unittest.TestCase):
    """log_queue.pause_for_fork() / resume_after_fork()."""

    def setUp(self):
        if _fork_unsafe():
            self.skipTest('run by CleanInterpreterRun in a fresh interpreter')
        from anetbbs import log_queue
        self.lq = log_queue
        self.root = logging.getLogger()
        self.saved = (list(self.root.handlers), self.root.level, dict(log_queue._state))
        for h in self.saved[0]:
            self.root.removeHandler(h)
        self.records = []
        test = self

        class Keep(logging.Handler):
            def emit(self, record):
                test.records.append((record.getMessage(), threading.current_thread().name))
        self.handler = Keep()

    def tearDown(self):
        self.lq.flush_and_stop()
        for h in list(self.root.handlers):
            self.root.removeHandler(h)
        handlers, level, state = self.saved
        for h in handlers:
            self.root.addHandler(h)
        self.root.setLevel(level)
        self.lq._state.clear()
        self.lq._state.update(state)

    def test_pause_leaves_one_thread_and_logs_directly(self):
        self.lq.install([self.handler], level=logging.INFO)
        before = threading.active_count()
        self.assertTrue(self.lq.pause_for_fork())
        self.assertEqual(threading.active_count(), before - 1)
        logging.getLogger('x').info('while paused')
        self.assertEqual(self.records[-1], ('while paused', threading.current_thread().name))
        self.lq.resume_after_fork()
        self.assertEqual(threading.active_count(), before)
        logging.getLogger('x').info('after resume')
        self.lq.flush_and_stop()
        self.assertEqual(self.records[-1][0], 'after resume')
        self.assertNotEqual(self.records[-1][1], threading.current_thread().name)

    def test_a_forked_child_writes_its_logs_after_resuming(self):
        out = tempfile.NamedTemporaryFile(delete=False, suffix='.log')
        out.close()
        fh = logging.FileHandler(out.name)
        self.lq.install([fh], level=logging.INFO, fmt='%(message)s')
        self.lq.pause_for_fork()
        pid = os.fork()
        if pid == 0:
            try:
                self.lq.resume_after_fork()
                logging.getLogger('x').info('from the child')
                self.lq.flush_and_stop()
            finally:
                os._exit(0)
        self.lq.resume_after_fork()
        os.waitpid(pid, 0)
        self.lq.flush_and_stop()
        fh.close()
        with open(out.name) as f:
            text = f.read()
        os.remove(out.name)
        self.assertIn('from the child', text)


class StartMethodTests(unittest.TestCase):
    def test_start_method(self):
        self.assertEqual(tfs.start_method('spawn'), 'spawn')
        with patch.object(tfs.sys, 'platform', 'darwin'):
            self.assertEqual(tfs.start_method('auto'), 'spawn')
        if hasattr(os, 'fork') and sys.platform != 'darwin':
            self.assertEqual(tfs.start_method('auto'), 'fork')
            self.assertEqual(tfs.start_method('fork'), 'fork')


class WorkersWantedTests(unittest.TestCase):
    def test_values(self):
        with patch.object(tw, 'usable_cpus', return_value=4):
            self.assertEqual(tw.workers_wanted('1'), 1)
            self.assertEqual(tw.workers_wanted(''), 1)
            self.assertEqual(tw.workers_wanted('0'), 1)
            self.assertEqual(tw.workers_wanted('nonsense'), 1)
            self.assertEqual(tw.workers_wanted('999'), tw.MAX_WORKERS
                             if hasattr(socket, 'send_fds') else 1)
            if hasattr(socket, 'send_fds') and os.name == 'posix':
                self.assertEqual(tw.workers_wanted('auto'), 4)
                self.assertEqual(tw.workers_wanted('3'), 3)

    def test_auto_counts_only_usable_cpus(self):
        """In a container limited to 2 CPUs on an 8-core host, auto must
        start 2 workers, not 8."""
        from unittest.mock import mock_open
        with patch.object(tw.os, 'sched_getaffinity', create=True,
                          return_value=set(range(8))), \
                patch('builtins.open', mock_open(read_data='200000 100000\n')):
            self.assertEqual(tw.usable_cpus(), 2)
        with patch.object(tw.os, 'sched_getaffinity', create=True,
                          return_value={0, 1, 2}), \
                patch('builtins.open', mock_open(read_data='max 100000\n')):
            self.assertEqual(tw.usable_cpus(), 3)     # pinned to 3 cores
        with patch.object(tw.os, 'sched_getaffinity', create=True,
                          return_value=set(range(4))), \
                patch('builtins.open', side_effect=OSError):
            self.assertEqual(tw.usable_cpus(), 4)     # no cgroup file
        with patch.object(tw.os, 'sched_getaffinity', create=True,
                          return_value=set(range(8))), \
                patch('builtins.open', mock_open(read_data='50000 100000\n')):
            self.assertEqual(tw.usable_cpus(), 1)     # half a CPU

    def test_unset_means_one_process(self):
        with patch.dict(os.environ, {}, clear=False):
            os.environ.pop('TERMINAL_WORKERS', None)
            self.assertEqual(tw.workers_wanted(), 1)

    def test_not_available_without_send_fds(self):
        with patch.object(tw, 'socket') as fake:
            del fake.send_fds
            self.assertEqual(tw.workers_wanted('4'), 1)


if __name__ == '__main__':
    unittest.main()
