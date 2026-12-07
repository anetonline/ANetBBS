"""With sign-up approval (NUV) and email verification both on, clicking
the emailed link must verify the address but leave the account waiting
for sysop approval (owner decision, audit after v1.1.95). Before, both
gates shared User.is_verified, so the link approved the account and
logged it straight in.
"""
import os
import sys
import tempfile
import unittest
from datetime import datetime, timedelta
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

import anetbbs.config as cfg_mod  # noqa: E402


class NuvEmailVerifyTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls._orig_db_uri = cfg_mod.TestingConfig.SQLALCHEMY_DATABASE_URI
        cls._tmp = tempfile.TemporaryDirectory()
        cfg_mod.TestingConfig.SQLALCHEMY_DATABASE_URI = (
            'sqlite:///' + str(Path(cls._tmp.name) / 'nuv_ev.db'))
        os.environ['FLASK_ENV'] = 'testing'
        from anetbbs.web_app import create_app
        from anetbbs.models import db
        cls.app = create_app('testing')
        cls.app.config.update(TESTING=True, WTF_CSRF_ENABLED=False)
        with cls.app.app_context():
            db.create_all()

    @classmethod
    def tearDownClass(cls):
        cfg_mod.TestingConfig.SQLALCHEMY_DATABASE_URI = cls._orig_db_uri
        cls._tmp.cleanup()

    def _user_with_token(self, name):
        from anetbbs.models import db, User, EmailVerifyToken
        with self.app.app_context():
            user = User(username=name, email=f'{name}@example.com', is_verified=False)
            user.set_password('correcthorsebatterystaple')
            db.session.add(user)
            db.session.flush()
            db.session.add(EmailVerifyToken(user_id=user.id, token=name + '-token',
                                            expires_at=datetime.utcnow() + timedelta(hours=1)))
            db.session.commit()
            return user.id

    def test_link_verifies_email_but_keeps_account_pending_under_nuv(self):
        from anetbbs.models import db, User
        self.app.config['NUV_ENABLED'] = True
        self.app.config['REGISTRATION_REQUIRE_VERIFIED_EMAIL'] = False
        uid = self._user_with_token('nuvev1')
        client = self.app.test_client()
        resp = client.get('/auth/verify/nuvev1-token', follow_redirects=False)
        self.assertEqual(resp.status_code, 302)
        with client.session_transaction() as sess:
            self.assertNotIn('_user_id', sess)
        with self.app.app_context():
            user = db.session.get(User, uid)
            self.assertTrue(user.email_verified)
            self.assertFalse(user.is_verified)
        resp = self.app.test_client().post('/auth/login', data={
            'username': 'nuvev1', 'password': 'correcthorsebatterystaple'},
            follow_redirects=True)
        self.assertIn(b'awaiting sysop approval', resp.data)

    def test_link_still_activates_when_nuv_is_off(self):
        from anetbbs.models import db, User
        self.app.config['NUV_ENABLED'] = False
        self.app.config['REGISTRATION_REQUIRE_VERIFIED_EMAIL'] = False
        uid = self._user_with_token('nuvev2')
        self.app.test_client().get('/auth/verify/nuvev2-token')
        with self.app.app_context():
            user = db.session.get(User, uid)
            self.assertTrue(user.email_verified and user.is_verified)


if __name__ == '__main__':
    unittest.main()
