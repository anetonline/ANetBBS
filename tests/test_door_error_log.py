"""A native door's error output is kept in a log (door audit C4).

A native door's stderr was the caller's terminal and nothing else, so
when a door failed (BBS Golf over telnet/SSH: "Ask your Sysop to check
the game files") the real reason was shown once to the caller, or
cleared off the screen, and never reached the sysop. Now stderr is a
pipe: the BBS still shows it to the caller and copies it to
logs/door_<slug>_node<N>.log. DOOR_ERROR_LOG=off or DOOR_ERROR_LOG_SKIP
puts stderr back on the terminal.
"""
import os
import sys
import tempfile
import threading
import time
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

import anetbbs.config as cfg_mod
from anetbbs.games import door_runner, node_paths


def _wait(pred, timeout=15):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if pred():
            return True
        time.sleep(0.05)
    return pred()


class TeeTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp()
        self.addCleanup(__import__('shutil').rmtree, self.tmp, True)
        self.log = os.path.join(self.tmp, 'logs', 'door_x_node1.log')

    def _run(self, chunks, closed=False):
        # Feed the tee from a regular file, not a pipe. With a pipe, this
        # thread would write while the tee reads, and once another test in
        # the run has imported web_app (eventlet.monkey_patch), threads
        # are green: a write that fills the pipe blocks the whole process
        # and the tee never runs. A file reads to EOF without a writer.
        src = os.path.join(self.tmp, 'stderr.%d' % len(os.listdir(self.tmp)))
        with open(src, 'wb') as f:
            for c in chunks:
                f.write(c)
        r = os.open(src, os.O_RDONLY)
        shown = []
        sess = SimpleNamespace(_closed=closed)
        t = threading.Thread(target=door_runner._stderr_tee,
                             args=(1, r, shown.append, self.log, b'=== hdr\n'),
                             kwargs={'door_session': sess, 'slug': 'x'})
        t.start()
        t.join(5)
        self.assertFalse(t.is_alive())
        return b''.join(shown)

    def test_caller_sees_it_with_crlf_and_the_log_keeps_it(self):
        shown = self._run([b'golf.dat: Permission denied\nsecond\r\nthird'])
        self.assertEqual(shown, b'golf.dat: Permission denied\r\nsecond\r\nthird')
        with open(self.log, 'rb') as f:
            self.assertEqual(f.read(),
                             b'=== hdr\ngolf.dat: Permission denied\nsecond\r\nthird')

    def test_no_output_no_file(self):
        self._run([])
        self.assertFalse(os.path.exists(self.log))

    def test_after_hangup_it_still_logs_but_shows_nothing(self):
        shown = self._run([b'error while saving\n'], closed=True)
        self.assertEqual(shown, b'')
        self.assertIn(b'error while saving', open(self.log, 'rb').read())

    def test_one_launch_is_capped_and_a_big_log_rotates(self):
        big = b'x' * (door_runner.DOOR_ERROR_LOG_MAX + 5000)
        self._run([big])
        size = os.path.getsize(self.log)
        self.assertLess(size, door_runner.DOOR_ERROR_LOG_MAX + 200)
        self._run([b'next launch\n'])
        self.assertTrue(os.path.exists(self.log + '.1'))
        self.assertEqual(open(self.log, 'rb').read(), b'=== hdr\nnext launch\n')

    def test_a_link_in_place_of_the_log_is_not_followed(self):
        os.makedirs(os.path.dirname(self.log))
        target = os.path.join(self.tmp, 'precious')
        open(target, 'w').close()
        os.symlink(target, self.log)
        self._run([b'boom\n'])
        self.assertEqual(open(target, 'rb').read(), b'')


class WantedTests(unittest.TestCase):
    def _g(self, slug='golf', gtype='door_native'):
        return SimpleNamespace(slug=slug, game_type=gtype)

    def test_native_doors_only_and_switches(self):
        with patch.object(door_runner, 'IS_WINDOWS', False):
            with patch.dict(os.environ, {}, clear=False):
                os.environ.pop('DOOR_ERROR_LOG', None)
                os.environ.pop('DOOR_ERROR_LOG_SKIP', None)
                self.assertTrue(door_runner._door_error_log_wanted(self._g()))
                self.assertFalse(door_runner._door_error_log_wanted(
                    self._g(gtype='door_synchronet')))
            with patch.dict(os.environ, {'DOOR_ERROR_LOG': 'off'}):
                self.assertFalse(door_runner._door_error_log_wanted(self._g()))
            with patch.dict(os.environ, {'DOOR_ERROR_LOG_SKIP': 'rdq3, Golf'}):
                self.assertFalse(door_runner._door_error_log_wanted(self._g()))
                self.assertTrue(door_runner._door_error_log_wanted(self._g('lord')))

    def test_log_name(self):
        with patch.object(door_runner, '_install_root_for_logs', return_value='/x'):
            self.assertEqual(door_runner._door_error_log_path(self._g('../go lf'), 3),
                             os.path.join('/x', 'logs', 'door_golf_node3.log'))


@unittest.skipIf(os.name == 'nt', 'forks a PTY door')
class RealLaunchTests(unittest.TestCase):
    """A real native door, launched the way the BBS launches it."""

    @classmethod
    def setUpClass(cls):
        cls._orig_db_uri = cfg_mod.TestingConfig.SQLALCHEMY_DATABASE_URI
        cls.tmp = tempfile.mkdtemp()
        cfg_mod.TestingConfig.SQLALCHEMY_DATABASE_URI = \
            f'sqlite:///{os.path.join(cls.tmp, "c4.db")}'
        os.environ['FLASK_ENV'] = 'testing'
        from anetbbs.web_app import create_app
        from anetbbs.models import db, Game, User
        cls.app = create_app('testing')
        door = os.path.join(cls.tmp, 'golf.py')
        with open(door, 'w') as f:
            f.write(f'#!{sys.executable}\n'
                    'import os, sys\n'
                    'print("WELCOME TO GOLF", flush=True)\n'
                    'sys.stderr.write("open golf.dat: [Errno 30] Read-only file system\\n")\n'
                    'sys.stderr.flush()\n'
                    'print("Ask your Sysop to check the game files", flush=True)\n'
                    'sys.exit(3)\n')
        os.chmod(door, 0o755)
        with cls.app.app_context():
            u = User(username='carol', email='carol@example.com', password_hash='x')
            db.session.add(u)
            g = Game(name='Golf C4', slug='c4-golf', game_type='door_native',
                     executable_path=door, max_nodes=4)
            db.session.add(g)
            db.session.commit()
            cls.uid, cls.gid = u.id, g.id

    @classmethod
    def tearDownClass(cls):
        cfg_mod.TestingConfig.SQLALCHEMY_DATABASE_URI = cls._orig_db_uri
        __import__('shutil').rmtree(cls.tmp, True)

    def _launch(self, env):
        from anetbbs.models import Game, User, GameSession
        shown = []
        lock = threading.Lock()

        def emit(b):
            with lock:
                shown.append(b)
        install = tempfile.mkdtemp(dir=self.tmp)
        root = os.path.join(self.tmp, 'temp')
        os.makedirs(root, exist_ok=True)
        with self.app.app_context(), \
                patch.dict(os.environ, env), \
                patch.object(node_paths, 'temp_root', return_value=root), \
                patch.object(door_runner, '_install_root_for_logs',
                             return_value=install):
            sid = door_runner.launch_door_game(
                Game.query.get(self.gid), User.query.get(self.uid), emit)
            self.assertIsNotNone(sid)
            node = GameSession.query.get(sid).node_number
            log = os.path.join(install, 'logs', f'door_c4-golf_node{node}.log')
            self.assertTrue(_wait(lambda: sid not in door_runner._sessions))
            # The stderr copy runs on its own thread; give it a moment.
            _wait(lambda: b'Read-only' in b''.join(shown), 5)
            time.sleep(0.2)
        with lock:
            return b''.join(shown), log

    def test_error_reaches_the_caller_and_the_log(self):
        shown, log = self._launch({'DOOR_ERROR_LOG': 'on'})
        self.assertIn(b'WELCOME TO GOLF', shown)
        self.assertIn(b'Read-only file system\r\n', shown)
        self.assertTrue(os.path.exists(log), 'no door error log written')
        text = open(log, 'rb').read()
        self.assertIn(b'[Errno 30] Read-only file system', text)
        self.assertIn(b'c4-golf', text)
        self.assertIn(b'user carol', text)
        self.assertNotIn(b'WELCOME TO GOLF', text, 'screen output is not logged')

    def test_switched_off_stderr_is_the_terminal_again(self):
        shown, log = self._launch({'DOOR_ERROR_LOG': 'off'})
        self.assertIn(b'Read-only file system', shown)
        self.assertFalse(os.path.exists(log))


if __name__ == '__main__':
    unittest.main()
