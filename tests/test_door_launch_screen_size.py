"""One screen size per launch (door audit C3).

The PTY and COLUMNS/LINES were always 80x25, while CHAIN.TXT and
BBSDEV.DRP said the caller's size, or 80x24 when unknown. Now a native
door over telnet/SSH gets the caller's size everywhere, and DOS doors,
Synchronet JS and Mystic doors and web launches get 80x25 everywhere.
"""
import json
import os
import sys
import tempfile
import time
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

import anetbbs.config as cfg_mod
from anetbbs.games import door_runner, node_paths
from anetbbs.games.door_runner import _launch_screen


def _g(gtype='door_native', slug='golf'):
    return SimpleNamespace(game_type=gtype, slug=slug)


class LaunchScreenTests(unittest.TestCase):
    def test_native_over_telnet_gets_the_callers_size(self):
        self.assertEqual(_launch_screen(_g(), (132, 37)), (132, 37))

    def test_everything_else_is_80x25(self):
        for gtype in ('door_dos', 'door_dosemu', 'door_synchronet',
                      'door_mystic', 'door_mystic_mps'):
            self.assertEqual(_launch_screen(_g(gtype), (132, 37)), (80, 25), gtype)
        self.assertEqual(_launch_screen(_g(), None), (80, 25))   # web

    def test_nonsense_sizes_fall_back(self):
        for bad in ((0, 0), (-1, 24), (5000, 24), ('x', 1), (80,)):
            self.assertEqual(_launch_screen(_g(), bad), (80, 25), bad)

    def test_force_list(self):
        with patch.dict(os.environ, {'DOOR_FORCE_80X25': 'lord, Golf'}):
            self.assertEqual(_launch_screen(_g(), (132, 37)), (80, 25))
            self.assertEqual(_launch_screen(_g(slug='rdq3'), (132, 37)), (132, 37))


@unittest.skipIf(os.name == 'nt', 'forks a PTY door')
class RealLaunchTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls._orig_db_uri = cfg_mod.TestingConfig.SQLALCHEMY_DATABASE_URI
        cls.tmp = tempfile.mkdtemp()
        cfg_mod.TestingConfig.SQLALCHEMY_DATABASE_URI = \
            f'sqlite:///{os.path.join(cls.tmp, "c3.db")}'
        os.environ['FLASK_ENV'] = 'testing'
        from anetbbs.web_app import create_app
        from anetbbs.models import db, Game, User
        cls.app = create_app('testing')
        door = os.path.join(cls.tmp, 'door.py')
        with open(door, 'w') as f:
            f.write(f'#!{sys.executable}\n'
                    'import json, os, sys\n'
                    'lines = open(sys.argv[1], encoding="cp437", newline="").read().split("\\r\\n")\n'
                    'size = os.get_terminal_size(0)\n'
                    'json.dump({"pty": [size.columns, size.lines],'
                    ' "env": [os.environ["COLUMNS"], os.environ["LINES"]],'
                    ' "drop": [lines[8], lines[9]]}, open(sys.argv[2], "w"))\n')
        os.chmod(door, 0o755)
        with cls.app.app_context():
            u = User(username='erin', email='erin@example.com', password_hash='x')
            db.session.add(u)
            g = Game(name='C3', slug='c3-door', game_type='door_native',
                     executable_path=door, max_nodes=4, drop_file_type='chain.txt',
                     drop_file_path='%P',
                     command_line_args=f'%f {os.path.join(cls.tmp, "out.json")}')
            db.session.add(g)
            db.session.commit()
            cls.uid, cls.gid = u.id, g.id

    @classmethod
    def tearDownClass(cls):
        cfg_mod.TestingConfig.SQLALCHEMY_DATABASE_URI = cls._orig_db_uri
        __import__('shutil').rmtree(cls.tmp, True)

    def _run(self, window_size):
        self.shown = []
        from anetbbs.models import Game, User
        out = os.path.join(self.tmp, 'out.json')
        if os.path.exists(out):
            os.unlink(out)
        root = os.path.join(self.tmp, 'temp')
        os.makedirs(root, exist_ok=True)
        with self.app.app_context(), \
                patch.object(node_paths, 'temp_root', return_value=root):
            sid = door_runner.launch_door_game(
                Game.query.get(self.gid), User.query.get(self.uid),
                self.shown.append, window_size=window_size)
            self.assertIsNotNone(sid)
            deadline = time.monotonic() + 15
            while time.monotonic() < deadline and not (
                    os.path.exists(out) and os.path.getsize(out)):
                time.sleep(0.05)
            deadline = time.monotonic() + 15
            while sid in door_runner._sessions and time.monotonic() < deadline:
                time.sleep(0.05)
        if not os.path.exists(out):
            self.fail("door wrote nothing; it showed: %r" % b"".join(self.shown)[-600:])
        return json.load(open(out))

    def test_callers_size_agrees_everywhere(self):
        got = self._run((132, 37))
        self.assertEqual(got, {'pty': [132, 37], 'env': ['132', '37'],
                               'drop': ['132', '37']})

    def test_web_launch_is_80x25_everywhere(self):
        got = self._run(None)
        self.assertEqual(got, {'pty': [80, 25], 'env': ['80', '25'],
                               'drop': ['80', '25']})


if __name__ == '__main__':
    unittest.main()
