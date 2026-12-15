"""The Add/Edit Game form shows Windows-specific door help on a Windows
host: a native DOOR32 door gets a real socket handle there (not the Linux
stdio sentinel the Linux help describes), and DOS doors run in DOSBox-X.
"""
import os
import shutil
import sys
import tempfile
import types
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

import anetbbs.config as cfg_mod


class GameFormWindowsHelpTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls._orig_db_uri = cfg_mod.TestingConfig.SQLALCHEMY_DATABASE_URI
        cls._tmp_dir = tempfile.mkdtemp(prefix='game_form_windows_help_')
        cls._tmp_db = os.path.join(cls._tmp_dir, 'test.db')
        cfg_mod.TestingConfig.SQLALCHEMY_DATABASE_URI = f'sqlite:///{cls._tmp_db}'
        os.environ['FLASK_ENV'] = 'testing'

        from anetbbs.web_app import create_app
        from anetbbs.models import db, User, Game
        cls.app = create_app('testing')
        cls.app.config['TESTING'] = True
        cls.app.config['WTF_CSRF_ENABLED'] = False
        with cls.app.app_context():
            db.create_all()
            admin = User(username='winhelpadmin', email='wha@example.com',
                         password_hash='x', is_admin=True, access_level=100)
            db.session.add(admin)
            game = Game(name='Windows Help Native Door', slug='windows-help-native-test',
                        game_type='door_native')
            db.session.add(game)
            db.session.commit()
            cls.admin_id = admin.id
            cls.game_id = game.id

    @classmethod
    def tearDownClass(cls):
        from anetbbs.models import db
        with cls.app.app_context():
            db.session.remove()
            db.engine.dispose()
        cfg_mod.TestingConfig.SQLALCHEMY_DATABASE_URI = cls._orig_db_uri
        # On Windows the app may still hold the file open; it is in a
        # temp folder, so leaving it there is harmless.
        shutil.rmtree(cls._tmp_dir, ignore_errors=True)

    def _get(self, url, os_name):
        from anetbbs.web import games_admin
        client = self.app.test_client()
        with client.session_transaction() as sess:
            sess['_user_id'] = str(self.admin_id)
            sess['_fresh'] = True
        with mock.patch.object(games_admin, '_os', types.SimpleNamespace(name=os_name)):
            resp = client.get(url)
        self.assertEqual(resp.status_code, 200)
        return resp.data.decode('utf-8')

    def test_windows_host_gets_windows_help(self):
        for url in (f'/admin/games/{self.game_id}/edit', '/admin/games/add'):
            html = self._get(url, 'nt')
            self.assertIn('real socket handle', html, url)
            self.assertIn('DOSBOX_X_PATH', html, url)
            self.assertIn('C:\\Doors\\LORD\\LORD.EXE', html, url)
            self.assertNotIn('Handle -1', html, url)

    def test_linux_host_keeps_linux_help(self):
        for url in (f'/admin/games/{self.game_id}/edit', '/admin/games/add'):
            html = self._get(url, 'posix')
            self.assertIn('Handle -1', html, url)
            self.assertIn('/games/LORD/LORD.EXE', html, url)
            self.assertNotIn('real socket handle', html, url)
            self.assertNotIn('DOSBOX_X_PATH', html, url)

    def test_windows_host_marks_dosemu2_linux_only_and_hides_its_linux_bits(self):
        html = self._get(f'/admin/games/{self.game_id}/edit', 'nt')
        self.assertIn('DOS Door Game (dosemu2, Linux only)', html)
        self.assertIn('dosemu2 runs only on Linux', html)
        self.assertNotIn('sudo apt install dosemu2', html)
        self.assertNotIn('Use DOSBox/dosemu2', html)
        for label in ('Mystic BBS Python Game (not on Windows yet)',
                      'Mystic BBS Pascal Script (.mps) (not on Windows yet)'):
            self.assertIn(label, html)
        self.assertIn("isn't available on Windows yet", html)
        # Types that do run on Windows are not marked.
        for label in ('Native/Script Door Game', 'DOS Door Game (DOSBox)',
                      'Synchronet JS Game', 'Built-in Python Game (in-process, e.g. ANetCRAFT)'):
            self.assertNotIn(f'{label} (not on Windows yet)', html)
            self.assertIn(label, html)

    def test_linux_host_keeps_dosemu2_details(self):
        html = self._get(f'/admin/games/{self.game_id}/edit', 'posix')
        self.assertIn('DOS Door Game (dosemu2, Linux only)', html)
        self.assertIn('sudo apt install dosemu2', html)
        self.assertIn('Use DOSBox/dosemu2', html)
        self.assertNotIn('not on Windows yet', html)
        self.assertNotIn('dosemu2 runs only on Linux', html)
        self.assertNotIn("isn't available on Windows yet", html)


class ConsoleGameFieldsTests(unittest.TestCase):
    """anetbbs-cfg's game form doesn't offer the dead "Use DOSBox/dosemu2"
    setting on Windows."""

    def _fields(self, os_name):
        import importlib
        import anetbbs.cfg.sections.games as games
        with mock.patch.object(os, 'name', os_name):
            importlib.reload(games)
        keys = [f['key'] for f in games.GAME_FIELDS]
        importlib.reload(games)
        return keys

    def test_windows_console_form_has_no_use_dosbox(self):
        self.assertNotIn('use_dosbox', self._fields('nt'))
        self.assertIn('needs_fossil_driver', self._fields('nt'))

    def test_linux_console_form_keeps_use_dosbox(self):
        self.assertIn('use_dosbox', self._fields('posix'))


if __name__ == '__main__':
    unittest.main()
