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


if __name__ == '__main__':
    unittest.main()
