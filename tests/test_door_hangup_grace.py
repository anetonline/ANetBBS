"""A hung-up Linux door gets to save before it is ended (door audit A2).

DoorSession.close() used to SIGTERM the door's process group at once.
OpenDoors has no SIGTERM handler, so an OpenDoors door died on the spot
and never ran its exit code (od_before_exit, the player's save). It
treats a hang-up as lost carrier instead: it blocks SIGHUP and polls
for it pending (ODKrnl.c / ODCom.c, kComMethodStdIO). close() now sends
SIGHUP, waits up to DOOR_EXIT_GRACE_SECONDS for the door to exit, then
SIGTERM and SIGKILL, and the node stays busy until the door has gone,
as Windows doors already did (test_win_door_hangup_grace.py).

The child processes here are real, in their own session like a real
launch. One copies OpenDoors' method exactly.
"""
import os
import pty
import signal
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

# Blocks SIGHUP and polls for it, as OpenDoors' stdio carrier check does.
OPENDOORS_LIKE = r'''
import os, signal, sys, time
signal.pthread_sigmask(signal.SIG_BLOCK, {signal.SIGHUP})
open(sys.argv[1] + '.ready', 'w').close()
while signal.SIGHUP not in signal.sigpending():
    time.sleep(0.05)
time.sleep(0.3)                       # saving takes a moment
with open(sys.argv[1], 'w') as f:
    f.write('saved')
'''

IGNORES_EVERYTHING = r'''
import signal, sys, time
for s in (signal.SIGHUP, signal.SIGTERM):
    signal.signal(s, signal.SIG_IGN)
open(sys.argv[1] + '.ready', 'w').close()
time.sleep(60)
'''


def _wait_for(path, seconds=10):
    deadline = time.monotonic() + seconds
    while not os.path.exists(path) and time.monotonic() < deadline:
        time.sleep(0.05)
    return os.path.exists(path)


@unittest.skipIf(os.name == 'nt', 'POSIX signals')
class HangupGraceTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp()
        self.out = os.path.join(self.tmp, 'save')

    def tearDown(self):
        import shutil
        shutil.rmtree(self.tmp, True)

    def _start(self, code):
        proc = subprocess.Popen([sys.executable, '-c', code, self.out],
                                start_new_session=True)
        self.addCleanup(self._kill, proc)
        self.assertTrue(_wait_for(self.out + '.ready'), 'test door did not start')
        return proc

    @staticmethod
    def _kill(proc):
        if proc.poll() is None:
            try:
                os.killpg(proc.pid, signal.SIGKILL)
            except OSError:
                pass
            proc.wait()

    def test_an_opendoors_style_door_saves_on_hangup(self):
        from anetbbs.games.door_runner import DoorSession
        proc = self._start(OPENDOORS_LIKE)
        session = DoorSession(1, -1, proc.pid)
        session.close()
        self.assertTrue(session.exited.wait(10), 'door never finished')
        with open(self.out) as f:
            self.assertEqual(f.read(), 'saved')

    def test_close_returns_at_once(self):
        from anetbbs.games.door_runner import DoorSession
        proc = self._start(OPENDOORS_LIKE)
        session = DoorSession(2, -1, proc.pid)
        t0 = time.monotonic()
        session.close()
        self.assertLess(time.monotonic() - t0, 0.2)
        self.assertFalse(session.exited.is_set(), 'still saving: not exited yet')
        session.exited.wait(10)

    def test_a_door_that_ignores_the_hangup_is_ended_after_the_grace(self):
        from anetbbs.games.door_runner import DoorSession
        proc = self._start(IGNORES_EVERYTHING)
        session = DoorSession(3, -1, proc.pid)
        session.exit_grace = 1.0
        t0 = time.monotonic()
        session.close()
        time.sleep(0.5)
        self.assertTrue(proc.poll() is None and not session.exited.is_set(),
                        'given its grace period first')
        self.assertTrue(session.exited.wait(10))
        self.assertGreaterEqual(time.monotonic() - t0, 1.0)
        self.assertIsNotNone(proc.poll(), 'killed in the end')

    def test_second_close_is_ignored(self):
        from anetbbs.games.door_runner import DoorSession
        proc = self._start(OPENDOORS_LIKE)
        session = DoorSession(4, -1, proc.pid)
        with patch('anetbbs.games.door_runner.threading.Thread') as T:
            session.close()
            session.close()
        self.assertEqual(T.call_count, 1)
        os.killpg(proc.pid, signal.SIGKILL)

    def test_dosbox_is_not_signalled_on_hangup(self):
        # Its line is the TCP bridge; SIGHUP would end DOSBox itself.
        from anetbbs.games.door_runner import DoorSession
        proc = self._start(OPENDOORS_LIKE)
        session = DoorSession(5, -1, proc.pid)
        session.hangup_signal = None
        session.exit_grace = 1.0
        session.close()
        time.sleep(0.6)
        self.assertFalse(os.path.exists(self.out), 'no SIGHUP was sent')
        self.assertTrue(session.exited.wait(10))

    def test_no_signal_after_the_door_was_reaped(self):
        # Once the leader is reaped its id can be reused: hands off.
        from anetbbs.games.door_runner import DoorSession
        session = DoorSession(6, -1, 999999)
        session.proc_gone.set()
        with patch('anetbbs.games.door_runner.os.killpg') as kp:
            session.close()
            self.assertTrue(session.exited.wait(5))
        kp.assert_not_called()


@unittest.skipIf(os.name == 'nt', 'POSIX PTY')
class OutputAfterHangupTests(unittest.TestCase):
    def test_drained_but_not_shown(self):
        from anetbbs.games import door_runner
        master, slave = pty.openpty()
        code = ('import signal, sys, time\n'
                'signal.signal(signal.SIGHUP, lambda *a: (print("GOODBYE" * 2000, flush=True),'
                ' sys.exit(0)))\n'
                'print("HELLO", flush=True)\n'
                'time.sleep(30)\n')
        proc = subprocess.Popen([sys.executable, '-c', code], stdin=slave, stdout=slave,
                                stderr=slave, start_new_session=True)
        os.close(slave)
        self.addCleanup(lambda: proc.poll() is None and os.killpg(proc.pid, signal.SIGKILL))
        session = door_runner.DoorSession(7, master, proc.pid)
        shown = []
        with patch.object(door_runner, '_cleanup_session_safe'):
            t = threading.Thread(target=door_runner._pty_reader,
                                 args=(7, master, shown.append),
                                 kwargs={'door_session': session}, daemon=True)
            session.readers.append(t)
            t.start()
            deadline = time.monotonic() + 10
            while b'HELLO' not in b''.join(shown) and time.monotonic() < deadline:
                time.sleep(0.05)
            self.assertIn(b'HELLO', b''.join(shown))
            session.close()
            self.assertTrue(session.exited.wait(10))
            t.join(5)
        self.assertNotIn(b'GOODBYE', b''.join(shown))
        self.assertEqual(proc.wait(5), 0, 'its 16 KB goodbye did not block it')
        self.assertIsNone(session.master_fd, 'fd closed once the reader had finished')


class NodeStaysBusyTests(unittest.TestCase):
    def test_session_finishes_only_after_the_door_has_gone(self):
        from anetbbs.games import door_runner
        session = door_runner.DoorSession(8, -1, 999998)
        finished = []
        release = threading.Event()

        def fake_close():
            session._closed = True
            threading.Thread(target=lambda: (release.wait(10), session.exited.set()),
                             daemon=True).start()
        session.close = fake_close
        with door_runner._sessions_lock:
            door_runner._sessions[8] = session
        with patch.object(door_runner, '_finish_session', side_effect=finished.append):
            door_runner._cleanup_session(8)
            time.sleep(0.3)
            self.assertEqual(finished, [], 'node still busy while the door exits')
            self.assertNotIn(8, door_runner._sessions, 'the caller is released at once')
            release.set()
            deadline = time.monotonic() + 5
            while not finished and time.monotonic() < deadline:
                time.sleep(0.05)
        self.assertEqual(finished, [8])


@unittest.skipIf(os.name == 'nt', 'POSIX signals')
class ForeignDoorTests(unittest.TestCase):
    """A door owned by another process (web admin disconnecting a
    telnet caller's door) is escalated by PID, safely."""

    def test_escalates_after_the_grace(self):
        from datetime import datetime
        from anetbbs.games.door_runner import _escalate_foreign_door
        tmp = tempfile.mkdtemp()
        out = os.path.join(tmp, 'x')
        proc = subprocess.Popen([sys.executable, '-c', IGNORES_EVERYTHING, out],
                                start_new_session=True)
        self.addCleanup(lambda: proc.poll() is None and os.killpg(proc.pid, signal.SIGKILL))
        self.assertTrue(_wait_for(out + '.ready'))
        reaper = threading.Thread(target=proc.wait, daemon=True)  # the "owning process"
        reaper.start()
        _escalate_foreign_door(9, proc.pid, datetime.utcnow(), 0.5)
        reaper.join(5)
        self.assertIsNotNone(proc.returncode)

    def test_a_reused_pid_is_left_alone(self):
        from datetime import datetime, timedelta
        from anetbbs.games.door_runner import _escalate_foreign_door, _same_door_process
        proc = subprocess.Popen([sys.executable, '-c', 'import time; time.sleep(30)'],
                                start_new_session=True)
        self.addCleanup(lambda: proc.poll() is None and os.killpg(proc.pid, signal.SIGKILL))
        long_ago = datetime.utcnow() - timedelta(days=2)
        import importlib.util
        if importlib.util.find_spec('psutil') is None:
            self.skipTest('needs psutil')
        self.assertFalse(_same_door_process(proc.pid, long_ago))
        with patch('anetbbs.games.door_runner.os.killpg') as kp:
            _escalate_foreign_door(10, proc.pid, long_ago, 0)
        kp.assert_not_called()


if __name__ == '__main__':
    unittest.main()
