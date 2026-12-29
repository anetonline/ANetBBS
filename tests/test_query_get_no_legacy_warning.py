"""Model.query.get() behaves as before but no longer issues SQLAlchemy's
legacy-API warning, whose stack walk was about 5% of the terminal
server's CPU under load."""
import os
import sys
import tempfile
import unittest
import warnings
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

import anetbbs.config as cfg_mod
from sqlalchemy.exc import LegacyAPIWarning


class QueryGetTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls._orig = cfg_mod.TestingConfig.SQLALCHEMY_DATABASE_URI
        cls._tmp = tempfile.TemporaryDirectory()
        cfg_mod.TestingConfig.SQLALCHEMY_DATABASE_URI = f'sqlite:///{cls._tmp.name}/q.db'
        os.environ['FLASK_ENV'] = 'testing'
        from anetbbs.web_app import create_app
        from anetbbs.models import db, User
        cls.app = create_app('testing')
        with cls.app.app_context():
            db.create_all()
            u = User(username='qget', email='qget@example.com', is_active=True)
            u.set_password('password12345')
            db.session.add(u)
            db.session.commit()
            cls.uid = u.id

    @classmethod
    def tearDownClass(cls):
        from anetbbs.models import db
        with cls.app.app_context():
            db.session.remove()
            db.engine.dispose()
        cfg_mod.TestingConfig.SQLALCHEMY_DATABASE_URI = cls._orig
        cls._tmp.cleanup()

    def test_get_finds_rows_and_returns_none_for_missing(self):
        from anetbbs.models import User
        with self.app.app_context():
            self.assertEqual(User.query.get(self.uid).username, 'qget')
            self.assertIsNone(User.query.get(987654))

    def test_get_issues_no_legacy_warning(self):
        from anetbbs.models import db, User
        with self.app.app_context():
            db.session.expunge_all()
            with warnings.catch_warnings(record=True) as caught:
                warnings.simplefilter('always')
                User.query.get(self.uid)
            legacy = [w for w in caught if issubclass(w.category, LegacyAPIWarning)]
            self.assertEqual(legacy, [])

    def test_get_with_a_filter_still_refuses(self):
        """Same guard as Query.get(): it ignores filters, so it refuses them."""
        from anetbbs.models import User
        with self.app.app_context():
            with self.assertRaises(Exception):
                User.query.filter(User.username == 'x').get(self.uid)


if __name__ == '__main__':
    unittest.main()
