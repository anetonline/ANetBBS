"""The terminal-worker supervisor (anetbbs/core/terminal_workers.py).

The real workers run whole BBS sessions; here a small stand-in worker
answers each handed-over connection with its own worker number, so the
supervisor's job can be checked on its own: hand every caller's socket
to a worker, spread callers to the least busy worker (even when they all
come from one address), restart a worker that dies, and stop cleanly.
"""
import asyncio
import os
import socket
import sys
import tempfile
import textwrap
import time
import unittest
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from anetbbs.core import terminal_workers as tw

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
                for fd in fds:
                    c = socket.socket(fileno=fd)
                    c.sendall(msg + b' ' + me + b'\\n')
                    conns[c] = True
            else:
                if not s.recv(64):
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


def _real_subprocess():
    if _eventlet_patched():
        return sys.modules['eventlet.patcher'].original('subprocess')
    import subprocess
    return subprocess


@unittest.skipUnless(hasattr(socket, 'send_fds') and os.name == 'posix',
                     'needs socket.send_fds')
class CleanInterpreterRun(unittest.TestCase):
    """When this process has been eventlet-patched, run the pool tests
    below in a fresh interpreter instead (they skip themselves here)."""

    def test_pool_tests_pass_in_a_clean_interpreter(self):
        if not _eventlet_patched():
            self.skipTest('not eventlet-patched; the pool tests run directly')
        env = dict(os.environ, ANETBBS_POOL_TESTS_CHILD='1')
        root = str(Path(__file__).resolve().parents[1])
        out = _real_subprocess().run(
            [sys.executable, '-m', 'pytest', '-q', '-p', 'no:cacheprovider',
             '-p', 'no:warnings', str(Path(__file__).resolve()),
             '-k', 'TerminalWorkerPoolTests'],
            cwd=root, env=env, capture_output=True, text=True, timeout=300)
        self.assertEqual(out.returncode, 0, out.stdout[-3000:] + out.stderr[-2000:])
        self.assertIn('6 passed', out.stdout)


@unittest.skipUnless(hasattr(socket, 'send_fds') and os.name == 'posix',
                     'needs socket.send_fds')
class TerminalWorkerPoolTests(unittest.TestCase):
    def setUp(self):
        if _eventlet_patched():
            self.skipTest('eventlet-patched process: run by CleanInterpreterRun')
        fd, self.script = tempfile.mkstemp(suffix='.py')
        with os.fdopen(fd, 'w') as f:
            f.write(FAKE_WORKER)

    def tearDown(self):
        os.remove(self.script)

    def _run(self, workers, body):
        async def main():
            pool = tw.WorkerPool(workers, command=[sys.executable, self.script])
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
            pool.workers[1].proc.wait()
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
