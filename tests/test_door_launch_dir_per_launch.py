"""Each door launch gets its own scratch folder (door audit A1).

Node numbers are counted per game (node_manager.allocate_node), so the
first caller in two different games are both "node 1". %P used to be
<DATA_DIR>/temp/node1/ for both, so a second launch could overwrite the
first's drop file before that door had read it, and hand it another
caller's name, access level, time and (on Windows) socket handle. %P is
now <DATA_DIR>/temp/s<GameSession id, base 36>/, and the DOSBox E: /
dosemu I: drives use the same folder.

The launch test at the bottom runs two real door processes from two
different games at the same time through launch_door_game().
"""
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
from anetbbs.games import node_paths


class _TempRoot(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp()
        self.root = os.path.join(self.tmp, 'temp')
        os.makedirs(self.root)
        p = patch.object(node_paths, 'temp_root', return_value=self.root)
        p.start()
        self.addCleanup(p.stop)
        import shutil
        self.addCleanup(shutil.rmtree, self.tmp, True)


class LaunchDirTests(_TempRoot):
    def test_one_folder_per_session_with_a_trailing_separator(self):
        self.assertEqual(node_paths.launch_dir(1), os.path.join(self.root, 's1') + os.sep)
        self.assertEqual(node_paths.launch_dir(36), os.path.join(self.root, 's10') + os.sep)
        self.assertNotEqual(node_paths.launch_dir(7), node_paths.launch_dir(8))

    def test_never_longer_than_the_node_folder_it_replaces(self):
        # OpenDoors truncates a -D path at 59 bytes: no working path may grow.
        for sid in (1, 35, 36, 1295, 46655, 36 ** 4 - 1):
            self.assertLessEqual(len(node_paths.launch_dir(sid)),
                                 len(node_paths.node_dir(1)), sid)

    def test_percent_p_is_the_launch_folder_when_given(self):
        user = {'id': 1, 'username': 'alice'}
        ctx = node_paths.build_token_context(user=user, node_number=1,
                                             launch_dir=node_paths.launch_dir(5))
        self.assertEqual(ctx['%P'], node_paths.launch_dir(5))
        self.assertEqual(node_paths.expand_tokens('%PDOOR32.SYS', ctx),
                         os.path.join(self.root, 's5', 'DOOR32.SYS'))
        # Unchanged without one.
        ctx = node_paths.build_token_context(user=user, node_number=3)
        self.assertEqual(ctx['%P'], node_paths.node_dir(3))

    def test_remove_only_touches_that_launch_folder(self):
        d = node_paths.ensure_launch_dir(9)
        open(os.path.join(d, 'DOOR.SYS'), 'w').close()
        node1 = os.path.join(self.root, 'node1')
        os.makedirs(node1)
        node_paths.remove_launch_dir(9)
        self.assertFalse(os.path.exists(d))
        self.assertTrue(os.path.isdir(node1))
        node_paths.remove_launch_dir(9)  # already gone: no error

    def test_remove_does_not_follow_a_link(self):
        target = os.path.join(self.tmp, 'precious')
        os.makedirs(target)
        open(os.path.join(target, 'keep'), 'w').close()
        os.symlink(target, node_paths.launch_dir(10).rstrip(os.sep))
        node_paths.remove_launch_dir(10)
        self.assertTrue(os.path.exists(os.path.join(target, 'keep')))


class DosDrivesFollowPercentPTests(_TempRoot):
    def test_scratch_drive_is_the_percent_p_folder(self):
        from anetbbs.games.door_runner import _scratch_host_dir
        ctx = {'%P': node_paths.launch_dir(11)}
        self.assertEqual(_scratch_host_dir(ctx, 1), os.path.join(self.root, 'sb'))  # 11 in base 36
        # Direct calls with no context keep the node folder.
        self.assertEqual(_scratch_host_dir(None, 2), os.path.join(self.root, 'node2'))

    def test_dosemu_com1_files_differ_between_two_games_on_node_1(self):
        from anetbbs.games.door_runner import _dosemu_com1_paths
        a = _dosemu_com1_paths(os.path.join(self.root, 's1'), 1)
        b = _dosemu_com1_paths(os.path.join(self.root, 's2'), 1)
        self.assertNotEqual(a[0], b[0])
        self.assertNotEqual(a[1], b[1])

    def test_dosbox_mounts_the_launch_folder_as_e(self):
        from anetbbs.games.door_runner import _build_dos_command
        game_dir = os.path.join(self.tmp, 'lord')
        os.makedirs(game_dir)
        exe = os.path.join(game_dir, 'LORD.EXE')
        open(exe, 'w').close()
        game = SimpleNamespace(
            slug='lord', game_type='door_dos', executable_path=exe,
            working_directory=game_dir, command_line_args='-D%f',
            needs_fossil_driver=False, use_dosbox=True, drop_file_type='door.sys')
        ldir = node_paths.ensure_launch_dir(12)
        ctx = node_paths.build_token_context(user={'id': 1, 'username': 'a'},
                                             node_number=1, launch_dir=ldir)
        ctx['%f'] = os.path.join(ldir, 'DOOR.SYS')
        temp_files = []
        bindir = os.path.join(self.tmp, 'bin')
        os.makedirs(bindir)
        fake = os.path.join(bindir, 'dosbox-staging')
        with open(fake, 'w') as f:
            f.write('#!/bin/sh\nexit 0\n')
        os.chmod(fake, 0o755)
        with patch.dict(os.environ, {'PATH': bindir + os.pathsep + os.environ.get('PATH', '')}):
            try:
                _build_dos_command(game, 1, game_dir, token_ctx=ctx, bridge_port=5000,
                                   temp_files_out=temp_files)
            except (FileNotFoundError, OSError) as exc:
                self.skipTest(f'no DOSBox setup here: {exc}')
        conf = ''.join(open(f).read() for f in temp_files if f.endswith('.conf'))
        self.addCleanup(lambda: [os.path.exists(f) and os.unlink(f) for f in temp_files])
        self.assertIn(f'mount e "{ldir.rstrip(os.sep)}"', conf)
        self.assertNotIn('node1', conf)


@unittest.skipIf(os.name == 'nt', 'forks a PTY door')
class TwoGamesAtOnceTests(unittest.TestCase):
    """Two different games, both on node 1, running at the same time."""

    @classmethod
    def setUpClass(cls):
        cls._orig_db_uri = cfg_mod.TestingConfig.SQLALCHEMY_DATABASE_URI
        cls.tmp = tempfile.mkdtemp()
        cls._tmp_db = os.path.join(cls.tmp, 'launch.db')
        cfg_mod.TestingConfig.SQLALCHEMY_DATABASE_URI = f'sqlite:///{cls._tmp_db}'
        os.environ['FLASK_ENV'] = 'testing'
        from anetbbs.web_app import create_app
        from anetbbs.models import db, Game, User
        cls.app = create_app('testing')
        cls.app.config['TESTING'] = True
        door = os.path.join(cls.tmp, 'door.py')
        with open(door, 'w') as f:
            f.write(f'#!{sys.executable}\n'
                    'import sys, time\n'
                    'time.sleep(0.5)  # a slow door: the other launch writes meanwhile\n'
                    'data = open(sys.argv[1]).read()\n'
                    'with open(sys.argv[2], "w") as out:\n'
                    '    out.write(sys.argv[1] + "\\n" + data)\n'
                    'time.sleep(30)\n')
        os.chmod(door, 0o755)
        with cls.app.app_context():
            cls.users, cls.games = [], []
            for name in ('alice', 'bob'):
                u = User(username=name, email=f'{name}@example.com', password_hash='x')
                db.session.add(u)
                g = Game(name=f'Game {name}', slug=f'a1-{name}', game_type='door_native',
                         executable_path=door, max_nodes=4,
                         command_line_args=f'%f {os.path.join(cls.tmp, name + ".out")}',
                         drop_file_type='door32.sys', drop_file_path='%PDOOR32.SYS')
                db.session.add(g)
                db.session.commit()
                cls.users.append(u.id)
                cls.games.append(g.id)

    @classmethod
    def tearDownClass(cls):
        cfg_mod.TestingConfig.SQLALCHEMY_DATABASE_URI = cls._orig_db_uri
        import shutil
        shutil.rmtree(cls.tmp, True)

    def test_each_door_reads_its_own_caller(self):
        from anetbbs.games import door_runner
        from anetbbs.models import Game, User
        root = os.path.join(self.tmp, 'temp')
        os.makedirs(root, exist_ok=True)
        with self.app.app_context(), \
                patch.object(node_paths, 'temp_root', return_value=root):
            sids = []
            for uid, gid in zip(self.users, self.games):
                sid = door_runner.launch_door_game(
                    Game.query.get(gid), User.query.get(uid), lambda _b: None)
                self.assertIsNotNone(sid)
                sids.append(sid)
            for sid in sids:
                self.addCleanup(door_runner._cleanup_session_safe, sid, self.app)
            from anetbbs.models import GameSession
            self.assertEqual([GameSession.query.get(s).node_number for s in sids], [1, 1],
                             'both games start at node 1: the case that used to collide')

            outs = {}
            deadline = time.monotonic() + 15
            for name in ('alice', 'bob'):
                path = os.path.join(self.tmp, name + '.out')
                while not os.path.exists(path) and time.monotonic() < deadline:
                    time.sleep(0.1)
                with open(path) as f:
                    outs[name] = f.read()
            data_a = outs['alice'].split('\n', 1)[1]
            data_b = outs['bob'].split('\n', 1)[1]
            self.assertNotIn('bob', data_a, "alice's door was handed bob's drop file")
            self.assertIn('alice', data_a)
            self.assertIn('bob', data_b)
            self.assertNotIn('alice', data_b)
            drop_a = outs['alice'].splitlines()[0]
            drop_b = outs['bob'].splitlines()[0]
            self.assertNotEqual(drop_a, drop_b)
            self.assertEqual(os.path.dirname(drop_a) + os.sep, node_paths.launch_dir(sids[0]))

            # The launch folder goes once the door has exited and the
            # session has ended (the door is hung up and given time first).
            for sid in sids:
                door_runner._cleanup_session(sid)
            deadline = time.monotonic() + 20
            for sid in sids:
                while os.path.exists(node_paths.launch_dir(sid)) and time.monotonic() < deadline:
                    time.sleep(0.1)
                self.assertFalse(os.path.exists(node_paths.launch_dir(sid)))


if __name__ == '__main__':
    unittest.main()
