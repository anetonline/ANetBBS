"""Windows doors get to save when the caller hangs up.

WinDoorSession.close() used to end the door's job at once, so a door
never saw carrier loss and never ran its save-on-exit code (seen with
ANetPRISM: progress since the last save was lost on a mid-battle drop).
Synchronet, on a hang-up, closes the door's line and only terminates
the door if it is still running 5 seconds later (xtrn.cpp). Now the
session hangs up the door's socket first, lets the door and anything
it started (a score sync) finish within DOOR_EXIT_GRACE_SECONDS, then
ends the job; and the session's node stays busy until the door exits.

These use stand-in processes and jobs, so they run on any platform; the
real-process checks are in test_windows_portability.py (Windows only).
"""
import os
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from tests.test_door_games_menu_layout import _fresh_app  # noqa: E402


class _Events:
    def __init__(self):
        self.log = []
        self.lock = threading.Lock()

    def add(self, name):
        with self.lock:
            self.log.append((name, time.monotonic()))

    def names(self):
        return [n for n, _ in self.log]

    def at(self, name):
        return next(t for n, t in self.log if n == name)


class _FakeSock:
    def __init__(self, events, hung_up):
        self.events, self.hung_up = events, hung_up

    def shutdown(self, how):
        self.events.add('sock.shutdown')
        self.hung_up.set()

    def close(self):
        self.events.add('sock.close')
        self.hung_up.set()


class _FakeProc:
    """Exits `save_time` seconds after its line is hung up (None: never,
    until killed)."""

    pid = 4242

    def __init__(self, events, hung_up, save_time):
        self.events, self.hung_up, self.save_time = events, hung_up, save_time
        self.dead = threading.Event()
        threading.Thread(target=self._run, daemon=True).start()

    def _run(self):
        self.hung_up.wait()
        if self.save_time is None:
            return
        time.sleep(self.save_time)
        self.events.add('door.saved')
        self.dead.set()

    def kill_now(self):
        if not self.dead.is_set():
            self.events.add('door.killed')
            self.dead.set()

    def wait(self, timeout=None):
        if not self.dead.wait(timeout):
            raise subprocess.TimeoutExpired('door', timeout)
        return 0

    def poll(self):
        return 0 if self.dead.is_set() else None

    def kill(self):
        self.kill_now()


class _FakeJob:
    """The door plus `child_time` seconds of a background child after the
    door exits."""

    def __init__(self, events, proc, child_time=0.0):
        self.events, self.proc, self.child_time = events, proc, child_time
        self.child_done = threading.Event()
        if child_time:
            threading.Thread(target=self._child, daemon=True).start()
        else:
            self.child_done.set()
        self.handle = 1

    def _child(self):
        self.proc.dead.wait()
        time.sleep(self.child_time)
        if not self.child_done.is_set():
            self.events.add('child.finished')
            self.child_done.set()

    def active_processes(self):
        return int(not self.proc.dead.is_set()) + int(not self.child_done.is_set())

    def terminate(self):
        self.events.add('job.terminate')
        self.proc.kill_now()
        self.child_done.set()

    def close(self):
        self.handle = None


def _session(save_time, child_time=0.0):
    from anetbbs.games.win_door import WinDoorSession
    events, hung_up = _Events(), threading.Event()
    proc = _FakeProc(events, hung_up, save_time)
    job = _FakeJob(events, proc, child_time)
    sess = WinDoorSession(1, proc, job, _FakeSock(events, hung_up))
    return sess, events


class HangupGraceTests(unittest.TestCase):
    def test_door_sees_hangup_and_saves_before_the_job_ends(self):
        sess, events = _session(save_time=0.5)
        sess.close()
        self.assertTrue(sess.exited.wait(5))
        names = events.names()
        self.assertEqual(names[0], 'sock.shutdown')
        self.assertIn('door.saved', names)
        self.assertNotIn('door.killed', names)
        self.assertLess(names.index('door.saved'), names.index('job.terminate'))

    def test_close_returns_without_waiting_for_the_door(self):
        sess, _ = _session(save_time=3.0)
        start = time.monotonic()
        sess.close()
        # Waiting for the door would take its whole 3 s save.
        self.assertLess(time.monotonic() - start, 2.0)
        self.assertFalse(sess.exited.is_set())
        self.assertTrue(sess.exited.wait(5))

    def test_background_child_finishes_within_the_grace_period(self):
        sess, events = _session(save_time=0.1, child_time=0.8)
        sess.close()
        self.assertTrue(sess.exited.wait(5))
        # The node can be freed as soon as the door itself is gone...
        deadline = time.monotonic() + 5
        while 'job.terminate' not in events.names() and time.monotonic() < deadline:
            time.sleep(0.05)
        # ...but the job is only ended after the child finished on its own.
        names = events.names()
        self.assertIn('child.finished', names)
        self.assertLess(names.index('child.finished'), names.index('job.terminate'))

    def test_a_door_that_ignores_the_hangup_is_ended_after_the_grace_period(self):
        from anetbbs.games import win_door
        with mock.patch.object(win_door, 'DOOR_EXIT_GRACE_SECONDS', 0.5):
            sess, events = _session(save_time=None)
            start = time.monotonic()
            sess.close()
            self.assertTrue(sess.exited.wait(5))
        names = events.names()
        self.assertIn('door.killed', names)
        self.assertGreaterEqual(events.at('job.terminate') - start, 0.45)

    def test_temp_files_removed_after_the_door_exits(self):
        tmp = tempfile.NamedTemporaryFile(delete=False)
        tmp.close()
        sess, _ = _session(save_time=0.2)
        sess.temp_files = [tmp.name]
        sess.close()
        self.assertTrue(sess.exited.wait(5))
        deadline = time.monotonic() + 2
        while os.path.exists(tmp.name) and time.monotonic() < deadline:
            time.sleep(0.05)
        self.assertFalse(os.path.exists(tmp.name))

    def test_second_close_is_ignored(self):
        sess, events = _session(save_time=0.1)
        sess.close()
        sess.close()
        self.assertTrue(sess.exited.wait(5))
        time.sleep(0.2)
        self.assertEqual(events.names().count('sock.shutdown'), 1)
        self.assertEqual(events.names().count('job.terminate'), 1)


class _SavingSession:
    """Stands in for a WinDoorSession whose door is still saving."""

    def __init__(self):
        self.exited = threading.Event()
        self.closed = 0

    def close(self):
        self.closed += 1


class NodeStaysBusyUntilDoorExitsTests(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory(ignore_cleanup_errors=True)
        self.addCleanup(self._tmp.cleanup)
        self.app = _fresh_app(str(Path(self._tmp.name) / 'a.db'))
        from anetbbs.models import db, Game, User, GameSession
        from anetbbs.games import node_manager

        def _close_db():
            # Windows can't delete the database file while it is open.
            with self.app.app_context():
                db.session.remove()
                db.engine.dispose()
        self.addCleanup(_close_db)
        with self.app.app_context():
            db.create_all()
            user = User(username='hangup', email='h@example.com')
            user.set_password('x')
            db.session.add(user)
            db.session.flush()
            game = Game(name='Grace Door', slug='grace-door-test', game_type='door32')
            db.session.add(game)
            db.session.flush()
            gs = GameSession(game_id=game.id, user_id=user.id, node_number=1,
                             status='active')
            db.session.add(gs)
            db.session.commit()
            self.session_id, self.game_id = gs.id, game.id
        node_manager._active[(self.game_id, 1)] = self.session_id
        self.addCleanup(node_manager._active.pop, (self.game_id, 1), None)

    def _status(self):
        from anetbbs.models import db, GameSession
        with self.app.app_context():
            db.session.expire_all()
            return db.session.get(GameSession, self.session_id).status

    def _node_busy(self):
        from anetbbs.games import node_manager
        return (self.game_id, 1) in node_manager._active

    def test_session_and_node_held_until_the_door_exits(self):
        from anetbbs.games import door_runner
        sess = _SavingSession()
        with door_runner._sessions_lock:
            door_runner._sessions[self.session_id] = sess
        self.addCleanup(door_runner._sessions.pop, self.session_id, None)

        door_runner._cleanup_session_safe(self.session_id, self.app)
        self.assertEqual(sess.closed, 1)
        # The socket reader and process watcher also end the session as the
        # door's line drops; that must not free the node early either.
        door_runner._cleanup_session_safe(self.session_id, self.app)
        time.sleep(0.3)
        self.assertEqual(self._status(), 'active')
        self.assertTrue(self._node_busy())

        sess.exited.set()
        deadline = time.monotonic() + 5
        while self._status() == 'active' and time.monotonic() < deadline:
            time.sleep(0.05)
        self.assertEqual(self._status(), 'completed')
        self.assertFalse(self._node_busy())
        with door_runner._sessions_lock:
            self.assertNotIn(self.session_id, door_runner._exit_pending)

    def test_session_without_a_grace_period_ends_at_once(self):
        from anetbbs.games import door_runner

        class _LinuxLike:
            def close(self):
                pass

        with door_runner._sessions_lock:
            door_runner._sessions[self.session_id] = _LinuxLike()
        door_runner._cleanup_session_safe(self.session_id, self.app)
        self.assertEqual(self._status(), 'completed')
        self.assertFalse(self._node_busy())


if __name__ == '__main__':
    unittest.main()
