"""ANetSIMS's bundled row uses the per-launch folder (door audit C7).

It was seeded with one fixed vendor/games/anetsims/door32.sys for every
caller and node: two players could overwrite each other's drop file, and
on a /home install the telnet/SSH service couldn't write it at all. Now
it is %P with %f as the argument (ANetSIMS reads the drop file named on
its command line: checked with the real binary, which saves under the
drop file's user name, and as "sysop" without one). An existing row that
still has the old defaults is moved over; one a sysop changed is kept.

Skipped where the binary isn't present (the Docker CI image doesn't
carry vendor/).
"""
import os
import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

import anetbbs.config as cfg_mod

REPO = Path(__file__).resolve().parents[1]
BINARY = REPO / 'vendor' / 'games' / 'anetsims' / 'anetsims'
OLD_PATH = str(REPO / 'vendor' / 'games' / 'anetsims' / 'door32.sys')


@unittest.skipUnless(BINARY.is_file() and os.name != 'nt',
                     'bundled ANetSIMS binary not present')
class AnetsimsSeedTests(unittest.TestCase):
    def setUp(self):
        self._orig = cfg_mod.TestingConfig.SQLALCHEMY_DATABASE_URI
        self.tmp = tempfile.mkdtemp()
        self.db = os.path.join(self.tmp, 'seed.db')
        cfg_mod.TestingConfig.SQLALCHEMY_DATABASE_URI = f'sqlite:///{self.db}'
        os.environ['FLASK_ENV'] = 'testing'

    def tearDown(self):
        cfg_mod.TestingConfig.SQLALCHEMY_DATABASE_URI = self._orig
        __import__('shutil').rmtree(self.tmp, True)

    def _app(self):
        from anetbbs.web_app import create_app
        return create_app('testing')

    def _row(self, app):
        from anetbbs.models import Game
        with app.app_context():
            g = Game.query.filter_by(slug='anetsims').first()
            return (g.drop_file_path, g.command_line_args) if g else None

    def _set(self, app, path, args):
        from anetbbs.models import db, Game
        with app.app_context():
            g = Game.query.filter_by(slug='anetsims').first()
            g.drop_file_path, g.command_line_args = path, args
            db.session.commit()

    def test_new_install(self):
        self.assertEqual(self._row(self._app()), ('%P', '%f'))

    def test_old_default_row_is_moved_over(self):
        app = self._app()
        self._set(app, OLD_PATH, None)
        self.assertEqual(self._row(self._app()), ('%P', '%f'))

    def test_a_sysop_change_is_kept(self):
        app = self._app()
        self._set(app, OLD_PATH, '--dropfile=/srv/x/door32.sys')
        self.assertEqual(self._row(self._app()),
                         (OLD_PATH, '--dropfile=/srv/x/door32.sys'))
        self._set(app, '/srv/sims/door32.sys', '')
        self.assertEqual(self._row(self._app()), ('/srv/sims/door32.sys', ''))


if __name__ == '__main__':
    unittest.main()
