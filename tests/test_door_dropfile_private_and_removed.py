"""Drop files are private and gone once the door exits (door audit C1).

The BBSDEV.DRP spec says the BBS must restrict a drop file to the BBS
and door, and remove it after the door exits; the classic formats carry
the same details (DOOR.SYS has the caller's email). The launch folder
is now 0700, each drop file 0600, and the folder goes when the door has
exited (A1). A drop file the sysop pointed outside that folder is
deleted then too, unless the door rewrote it.
"""
import os
import stat
import sys
import tempfile
import time
import unittest
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

import anetbbs.config as cfg_mod
from anetbbs.games import door_runner, dropfile, node_paths


def _wait(pred, timeout=20):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if pred():
            return True
        time.sleep(0.05)
    return pred()


@unittest.skipIf(os.name == 'nt', 'POSIX modes')
class ModeTests(unittest.TestCase):
    def test_drop_file_is_0600_even_over_an_old_file(self):
        d = tempfile.mkdtemp()
        path = os.path.join(d, 'DOOR32.SYS')
        open(path, 'w').close()
        os.chmod(path, 0o644)
        dropfile.generate_door32({'id': 1, 'username': 'a'}, 1, output_path=path)
        self.assertEqual(stat.S_IMODE(os.stat(path).st_mode), 0o600)

    def test_a_link_in_its_place_is_not_followed(self):
        d = tempfile.mkdtemp()
        target = os.path.join(d, 'precious')
        open(target, 'w').close()
        os.symlink(target, os.path.join(d, 'DOOR32.SYS'))
        with self.assertRaises(OSError):
            dropfile.generate_door32({'id': 1, 'username': 'a'}, 1,
                                     output_path=os.path.join(d, 'DOOR32.SYS'))
        self.assertEqual(open(target).read(), '')

    def test_launch_folder_is_0700(self):
        root = tempfile.mkdtemp()
        old = os.umask(0o022)
        try:
            with patch.object(node_paths, 'temp_root', return_value=root):
                d = node_paths.ensure_launch_dir(99)
        finally:
            os.umask(old)
        self.assertEqual(stat.S_IMODE(os.stat(d).st_mode), 0o700)


@unittest.skipIf(os.name == 'nt', 'forks a PTY door')
class RealLaunchTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls._orig_db_uri = cfg_mod.TestingConfig.SQLALCHEMY_DATABASE_URI
        cls.tmp = tempfile.mkdtemp()
        cfg_mod.TestingConfig.SQLALCHEMY_DATABASE_URI = \
            f'sqlite:///{os.path.join(cls.tmp, "c1.db")}'
        os.environ['FLASK_ENV'] = 'testing'
        from anetbbs.web_app import create_app
        from anetbbs.models import db, Game, User
        cls.app = create_app('testing')
        door = os.path.join(cls.tmp, 'door.py')
        # argv: drop file, report file, "rewrite" or "keep"
        with open(door, 'w') as f:
            f.write(f'#!{sys.executable}\n'
                    'import os, stat, sys, time\n'
                    'st = os.stat(sys.argv[1])\n'
                    'folder = os.stat(os.path.dirname(sys.argv[1]))\n'
                    'open(sys.argv[2], "w").write("%o %o" % (stat.S_IMODE(st.st_mode),'
                    ' stat.S_IMODE(folder.st_mode)))\n'
                    'if sys.argv[3] == "rewrite":\n'
                    '    time.sleep(0.05)\n'
                    '    open(sys.argv[1], "a").write("door wrote this\\r\\n")\n'
                    'time.sleep(0.3)\n')
        os.chmod(door, 0o755)
        cls.outside = os.path.join(cls.tmp, 'doors', 'x')
        os.makedirs(cls.outside)
        with cls.app.app_context():
            u = User(username='dave', email='dave@example.com', password_hash='x')
            db.session.add(u)
            games = {}
            for slug, path, mode in (
                    ('c1-in', '%P', 'keep'),
                    ('c1-out', os.path.join(cls.outside, 'DOOR.SYS'), 'keep'),
                    ('c1-rw', os.path.join(cls.outside, 'CHAIN.TXT'), 'rewrite')):
                g = Game(name=slug, slug=slug, game_type='door_native',
                         executable_path=door, max_nodes=4,
                         drop_file_type={'c1-rw': 'chain.txt'}.get(slug, 'door.sys'),
                         drop_file_path=path,
                         command_line_args=f'%f {os.path.join(cls.tmp, slug + ".rep")} {mode}')
                db.session.add(g)
                db.session.commit()
                games[slug] = g.id
            cls.uid, cls.games = u.id, games

    @classmethod
    def tearDownClass(cls):
        cfg_mod.TestingConfig.SQLALCHEMY_DATABASE_URI = cls._orig_db_uri
        __import__('shutil').rmtree(cls.tmp, True)

    def _run(self, slug):
        from anetbbs.models import Game, User
        root = os.path.join(self.tmp, 'temp')
        os.makedirs(root, exist_ok=True)
        rep = os.path.join(self.tmp, slug + '.rep')
        with self.app.app_context(), \
                patch.object(node_paths, 'temp_root', return_value=root):
            sid = door_runner.launch_door_game(
                Game.query.get(self.games[slug]), User.query.get(self.uid),
                lambda _b: None)
            self.assertIsNotNone(sid)
            self.assertTrue(_wait(lambda: os.path.exists(rep)), 'door never ran')
            folder = node_paths.launch_dir(sid).rstrip(os.sep)
            self.assertTrue(_wait(lambda: sid not in door_runner._sessions))
            self.assertTrue(_wait(lambda: not os.path.exists(folder)))
        return open(rep).read().split()

    def test_inside_the_launch_folder(self):
        file_mode, folder_mode = self._run('c1-in')
        self.assertEqual((file_mode, folder_mode), ('600', '700'))

    def test_outside_path_is_removed_after_exit(self):
        file_mode, _ = self._run('c1-out')
        self.assertEqual(file_mode, '600')
        path = os.path.join(self.outside, 'DOOR.SYS')
        self.assertTrue(_wait(lambda: not os.path.exists(path), 5),
                        'drop file left behind')

    def test_outside_path_the_door_rewrote_is_kept(self):
        self._run('c1-rw')
        path = os.path.join(self.outside, 'CHAIN.TXT')
        time.sleep(0.5)
        self.assertTrue(os.path.exists(path))
        self.assertIn('door wrote this', open(path, encoding='cp437').read())


if __name__ == '__main__':
    unittest.main()
