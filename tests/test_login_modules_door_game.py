"""Tests for the 'door_game' logon/logoff module type.

The older 'door_native' module type only ran a program as a shell
command (stdout piped, no PTY, stdin not connected to the caller, 30s
limit) and never wrote a drop file, so a real door configured that way
couldn't run. 'door_game' launches a Games-list entry through
door_runner.play_door_game_telnet() -- the same launcher the menus use --
so the Game's own drop file type, working directory, node allocation and
time limit apply. These tests pin the lookup and gating; the launcher
itself is mocked.
"""
import asyncio
import os
import sys
import unittest
from pathlib import Path
from unittest.mock import AsyncMock, MagicMock, patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

import anetbbs.config as cfg_mod

from tests.test_door_games_menu_layout import _fresh_app  # noqa: E402


class _Reader:
    def __init__(self, eof=False):
        self._eof = eof

    def at_eof(self):
        return self._eof


class _Session:
    def __init__(self, access_level=10, is_admin=False, eof=False):
        self.user = {'id': 1, 'username': 'tester',
                     'access_level': access_level, 'is_admin': is_admin}
        self.reader = _Reader(eof)
        self._heartbeat_node = MagicMock()


class LoginModuleDoorGameTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls._orig_db_uri = cfg_mod.TestingConfig.SQLALCHEMY_DATABASE_URI
        cls._tmp_db = str(Path(__file__).resolve().parent
                          / '.login_module_door_game_test.db')
        os.environ['FLASK_ENV'] = 'testing'
        cls.app = _fresh_app(cls._tmp_db)

    @classmethod
    def tearDownClass(cls):
        cfg_mod.TestingConfig.SQLALCHEMY_DATABASE_URI = cls._orig_db_uri
        for suffix in ('', '-wal', '-shm'):
            path = cls._tmp_db + suffix
            if os.path.exists(path):
                os.remove(path)

    def setUp(self):
        from anetbbs.models import db, Game
        with self.app.app_context():
            for slug in ('lm-door', 'lm-hidden', 'lm-sysop'):
                Game.query.filter_by(slug=slug).delete()
            db.session.commit()
            door = Game(name='LM Door', slug='lm-door',
                        game_type='door_native', is_active=True,
                        drop_file_type='door32.sys')
            hidden = Game(name='LM Hidden', slug='lm-hidden',
                          game_type='door_native', is_active=False)
            sysop = Game(name='LM Sysop', slug='lm-sysop',
                         game_type='door_native', is_active=True,
                         min_access_level=100)
            db.session.add_all([door, hidden, sysop])
            db.session.commit()
            self.door_id = door.id

    def _run(self, session, params):
        from anetbbs.features import login_modules
        with patch('anetbbs.games.door_runner.play_door_game_telnet',
                   new=AsyncMock()) as launch:
            asyncio.run(login_modules._dispatch(session, 'door_game', params))
        return launch

    def test_launches_by_slug_through_the_shared_door_launcher(self):
        s = _Session()
        launch = self._run(s, {'slug': 'lm-door'})
        launch.assert_awaited_once()
        game, user, sess = launch.call_args.args
        self.assertEqual(game.id, self.door_id)
        self.assertIs(sess, s)
        self.assertIs(user, s.user)
        s._heartbeat_node.assert_called_once_with(action='door: LM Door')

    def test_launches_by_numeric_id(self):
        launch = self._run(_Session(), {'id': self.door_id})
        launch.assert_awaited_once()
        self.assertEqual(launch.call_args.args[0].slug, 'lm-door')

    def test_unknown_or_blank_slug_does_nothing(self):
        self._run(_Session(), {'slug': 'nope'}).assert_not_awaited()
        self._run(_Session(), {}).assert_not_awaited()

    def test_inactive_game_is_refused(self):
        self._run(_Session(), {'slug': 'lm-hidden'}).assert_not_awaited()

    def test_game_min_access_level_is_enforced(self):
        self._run(_Session(access_level=10),
                  {'slug': 'lm-sysop'}).assert_not_awaited()
        self._run(_Session(access_level=100),
                  {'slug': 'lm-sysop'}).assert_awaited_once()

    def test_games_suspended_user_is_not_launched(self):
        """Same no_games gate as menu_engine._act_door (audit after v1.1.95)."""
        from types import SimpleNamespace
        with patch('anetbbs.features.menu_engine._get_flags',
                   return_value=SimpleNamespace(no_games=True)):
            self._run(_Session(), {'slug': 'lm-door'}).assert_not_awaited()

    def test_not_launched_once_the_caller_has_hung_up(self):
        """Logoff modules run from the session's finally: block, which
        is also reached after a dropped carrier."""
        self._run(_Session(eof=True), {'slug': 'lm-door'}).assert_not_awaited()

    def test_admin_lists_offer_door_game(self):
        from anetbbs.web.login_modules_admin import MODULE_TYPES, _params_help
        from anetbbs.cfg.sections.login_modules import (
            MODULE_TYPE_CHOICES, PARAMS_HELP)
        self.assertIn('door_game', dict(MODULE_TYPES))
        self.assertIn('slug', _params_help('door_game'))
        self.assertIn('door_game', MODULE_TYPE_CHOICES)
        self.assertIn('slug', PARAMS_HELP['door_game'])
        # The old example's $NODE was never set in the environment.
        self.assertNotIn('$NODE"', _params_help('door_native'))
        self.assertIn('$BBS_NODE', _params_help('door_native'))


if __name__ == '__main__':
    unittest.main()
