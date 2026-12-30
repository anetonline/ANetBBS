"""A door's forked child never returns into BBS code.

launch_door_game() forks, and the child is a copy of the whole BBS
process: its sockets and its event loop's epoll instance are shared with
the real process. If execvp raised (a door missing, not executable, or
built for another CPU, such as an x86-64 door on a Raspberry Pi), the
exception carried the copy back into BBS code, where it ran on as a
second BBS. With terminal workers, the copy's clean-up took the worker's
sockets off the shared epoll instance, and the worker stopped hearing
new callers. Now the child always ends in exec or os._exit(127), and
says why in the door's error log.
"""
import os
import sys
import tempfile
import threading
import time
import unittest
from pathlib import Path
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


@unittest.skipIf(os.name == 'nt', 'forks a PTY door')
class DoorChildNeverReturnsTests(unittest.TestCase):

    @classmethod
    def setUpClass(cls):
        cls._orig_db_uri = cfg_mod.TestingConfig.SQLALCHEMY_DATABASE_URI
        cls.tmp = tempfile.mkdtemp()
        cfg_mod.TestingConfig.SQLALCHEMY_DATABASE_URI = \
            f'sqlite:///{os.path.join(cls.tmp, "child.db")}'
        os.environ['FLASK_ENV'] = 'testing'
        from anetbbs.web_app import create_app
        from anetbbs.models import db, Game, User
        cls.app = create_app('testing')
        # An executable file the kernel can't run: a broken ELF header
        # gives the same "Exec format error" as a door built for
        # another CPU.
        door = os.path.join(cls.tmp, 'wrongcpu')
        with open(door, 'wb') as f:
            f.write(b'\x7fELF' + b'\x00' * 60)
        os.chmod(door, 0o755)
        with cls.app.app_context():
            u = User(username='dora', email='dora@example.com', password_hash='x')
            db.session.add(u)
            g = Game(name='Wrong CPU', slug='child-wrong-cpu',
                     game_type='door_native', executable_path=door, max_nodes=4)
            db.session.add(g)
            db.session.commit()
            cls.uid, cls.gid = u.id, g.id

    @classmethod
    def tearDownClass(cls):
        cfg_mod.TestingConfig.SQLALCHEMY_DATABASE_URI = cls._orig_db_uri
        __import__('shutil').rmtree(cls.tmp, True)

    def _launch(self):
        from anetbbs.models import Game, User
        shown = []
        lock = threading.Lock()

        def emit(b):
            with lock:
                shown.append(b)
        marker = os.path.join(self.tmp, 'returned')
        install = tempfile.mkdtemp(dir=self.tmp)
        root = os.path.join(self.tmp, 'temp')
        os.makedirs(root, exist_ok=True)
        me = os.getpid()
        sid = None
        with self.app.app_context(), \
                patch.dict(os.environ, {'DOOR_ERROR_LOG': 'on'}), \
                patch.object(node_paths, 'temp_root', return_value=root), \
                patch.object(door_runner, '_install_root_for_logs',
                             return_value=install):
            try:
                sid = door_runner.launch_door_game(
                    Game.query.get(self.gid), User.query.get(self.uid), emit)
            finally:
                if os.getpid() != me:
                    # The forked child came back into the caller: the bug.
                    with open(marker, 'w') as f:
                        f.write('returned')
                    os._exit(99)
            self.assertIsNotNone(sid)
            self.assertTrue(_wait(lambda: sid not in door_runner._sessions))
        logs = os.path.join(install, 'logs')
        _wait(lambda: os.path.isdir(logs) and any(
            b'could not start' in open(os.path.join(logs, n), 'rb').read()
            for n in os.listdir(logs)), 5)
        text = b''.join(open(os.path.join(logs, n), 'rb').read()
                        for n in sorted(os.listdir(logs))) if os.path.isdir(logs) else b''
        return text, marker

    def test_a_door_built_for_another_cpu(self):
        log, marker = self._launch()
        self.assertFalse(os.path.exists(marker),
                         "the door's child returned into BBS code")
        self.assertIn(b'This door could not start', log)
        self.assertIn(b'Exec format error', log)


class ReaderNotStartedYetTests(unittest.TestCase):
    """A door that exits at once can be cleaned up between the launcher
    adding a reader thread and starting it. Joining a thread that hasn't
    started raises, which skipped closing the PTY. FreeBSD forks fast
    enough to hit this on every launch of a door that can't start."""

    def test_clean_up_waits_for_a_reader_that_is_about_to_start(self):
        master, slave = os.openpty()
        os.close(slave)
        ds = door_runner.DoorSession(1, master, 0)
        ds.exit_grace = 0
        ds.proc_gone.set()
        ds._gone = lambda: True
        reader = threading.Thread(target=lambda: None, daemon=True)
        ds.readers.append(reader)
        threading.Timer(0.2, reader.start).start()
        with self.assertNoLogs(door_runner.logger, level='ERROR'):
            ds._finish_close()
        self.assertTrue(ds.exited.is_set())
        self.assertIsNone(ds.master_fd, 'the PTY was left open')
        with self.assertRaises(OSError):
            os.fstat(master)


if __name__ == '__main__':
    unittest.main()
