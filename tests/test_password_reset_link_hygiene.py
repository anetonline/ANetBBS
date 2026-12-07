"""Password-reset link hygiene (audit after v1.1.95):
- changing the email address voids links already sent to the old one;
- one account gets at most one reset email per cooldown window;
- the admin page lists only working links, built from the configured
  public origin rather than the request's Host header.
"""
import os
import sys
import tempfile
import unittest
from datetime import datetime, timedelta
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

import anetbbs.config as cfg_mod  # noqa: E402


class ResetLinkHygieneTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls._orig_db_uri = cfg_mod.TestingConfig.SQLALCHEMY_DATABASE_URI
        cls._tmp = tempfile.TemporaryDirectory()
        cfg_mod.TestingConfig.SQLALCHEMY_DATABASE_URI = (
            'sqlite:///' + str(Path(cls._tmp.name) / 'reset.db'))
        os.environ['FLASK_ENV'] = 'testing'
        from anetbbs.web_app import create_app
        from anetbbs.models import db
        cls.app = create_app('testing')
        cls.app.config.update(TESTING=True, WTF_CSRF_ENABLED=False,
                              PUBLIC_BASE_URL='https://bbs.example.org')
        with cls.app.app_context():
            db.create_all()

    @classmethod
    def tearDownClass(cls):
        cfg_mod.TestingConfig.SQLALCHEMY_DATABASE_URI = cls._orig_db_uri
        cls._tmp.cleanup()

    def _user(self, name, admin=False):
        from anetbbs.models import db, User
        user = User(username=name, email=f'{name}@example.com', is_admin=admin)
        user.set_password('correcthorsebatterystaple')
        user.ensure_auth_version()
        db.session.add(user)
        db.session.commit()
        return user

    def _token(self, user, **kw):
        from anetbbs.models import db, PasswordResetToken
        t = PasswordResetToken(user_id=user.id, token=kw.pop('token'),
                               auth_version=kw.pop('auth_version', user.auth_version),
                               expires_at=datetime.utcnow() + timedelta(hours=1), **kw)
        db.session.add(t)
        db.session.commit()
        return t

    def test_email_change_voids_outstanding_links(self):
        with self.app.app_context():
            user = self._user('rlh1')
            tok = self._token(user, token='rlh1-tok')
            self.assertTrue(tok.is_valid)
            user.cancel_emailed_links()
            from anetbbs.models import db
            db.session.commit()
            db.session.refresh(tok)
            self.assertFalse(tok.is_valid)

    def test_second_request_within_cooldown_sends_nothing(self):
        from anetbbs.models import PasswordResetToken
        from anetbbs.web import auth
        with self.app.app_context(), self.app.test_request_context('/auth/forgot'):
            user = self._user('rlh2')
            with patch('anetbbs.mailer.smtp_enabled', return_value=False):
                auth._issue_reset_token_and_notify(user)
                auth._issue_reset_token_and_notify(user)
            self.assertEqual(PasswordResetToken.query.filter_by(user_id=user.id).count(), 1)

    def test_admin_page_lists_only_valid_links_from_configured_origin(self):
        with self.app.app_context():
            admin = self._user('rlhadmin', admin=True)
            user = self._user('rlh3')
            self._token(user, token='rlh3-live')
            self._token(user, token='rlh3-stale', auth_version='old-generation')
            admin_id = admin.id
        client = self.app.test_client()
        client.post('/auth/login', data={'username': 'rlhadmin',
                                         'password': 'correcthorsebatterystaple'})
        resp = client.get('/admin/password-resets')  # request host: localhost
        self.assertEqual(resp.status_code, 200)
        body = resp.get_data(as_text=True)
        self.assertIn('https://bbs.example.org/auth/reset/rlh3-live', body)
        self.assertNotIn('rlh3-stale', body)
        self.assertNotIn('localhost/auth/reset', body)


if __name__ == '__main__':
    unittest.main()
