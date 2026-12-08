"""Anti-spam checks on the public network join form (/join/).

Automated junk applications were reaching the hub's review queue: the
form only had CSRF (bots load the page first, so it passes) and a per-IP
rate limit (bots rotate IPs). anetbbs/web/network_join.py now adds a
honeypot field and a signed minimum-fill-time token. TestingConfig turns
the checks off (like CSRF); these tests turn them back on.
"""
import os
import re
import sys
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

import anetbbs.config as cfg_mod

T0 = 1_800_000_000


class NetworkJoinSpamTests(unittest.TestCase):

    @classmethod
    def setUpClass(cls):
        cls._orig_db_uri = cfg_mod.TestingConfig.SQLALCHEMY_DATABASE_URI
        cls._orig_join_dir = getattr(cfg_mod.TestingConfig, 'NETWORK_JOIN_DIR', None)
        cls._tmp_db = str(Path(__file__).resolve().parent / '.network_join_spam_test.db')
        if os.path.exists(cls._tmp_db):
            os.remove(cls._tmp_db)
        cfg_mod.TestingConfig.SQLALCHEMY_DATABASE_URI = f'sqlite:///{cls._tmp_db}'
        os.environ['FLASK_ENV'] = 'testing'
        cls.join_dir = tempfile.mkdtemp()

        from anetbbs.web_app import create_app
        from anetbbs.models import db, NetworkJoinConfig
        cls.app = create_app('testing')
        cls.app.config['TESTING'] = True
        cls.app.config['REGISTRY_MODE_ENABLED'] = True
        cls.app.config['NETWORK_JOIN_DIR'] = cls.join_dir
        cls.app.config['JOIN_FORM_SPAM_CHECKS'] = True
        with cls.app.app_context():
            db.create_all()
            cfg = NetworkJoinConfig.get()
            cfg.enabled = True
            cfg.network_name = 'TestNet'
            cfg.rules_text = 'Rules.'
            db.session.commit()

    @classmethod
    def tearDownClass(cls):
        from anetbbs.models import db
        with cls.app.app_context():
            db.session.remove()
            db.engine.dispose()
        cfg_mod.TestingConfig.SQLALCHEMY_DATABASE_URI = cls._orig_db_uri
        for suffix in ('', '-wal', '-shm'):
            if os.path.exists(cls._tmp_db + suffix):
                os.remove(cls._tmp_db + suffix)
        import shutil
        shutil.rmtree(cls.join_dir, ignore_errors=True)

    def setUp(self):
        self.app.config['JOIN_FORM_SPAM_CHECKS'] = True
        # Fresh table each test, so the per-IP rate limit never trips.
        from anetbbs.models import db, NetworkJoinRequest
        with self.app.app_context():
            NetworkJoinRequest.query.delete()
            db.session.commit()
        self.now = T0
        self._time_patch = mock.patch('anetbbs.web.network_join.time',
                                      SimpleNamespace(time=lambda: self.now))
        self._time_patch.start()
        self._notify_patch = mock.patch('anetbbs.features.notify.notify_admins')
        self.notify = self._notify_patch.start()

    def tearDown(self):
        self._time_patch.stop()
        self._notify_patch.stop()

    def _count(self):
        from anetbbs.models import NetworkJoinRequest
        with self.app.app_context():
            return NetworkJoinRequest.query.count()

    def _get_form(self, client):
        body = client.get('/join/').get_data(as_text=True)
        m = re.search(r'name="form_ts"[^>]*value="([^"]+)"', body) or \
            re.search(r'value="([^"]+)"[^>]*name="form_ts"', body)
        return body, (m.group(1) if m else None)

    def _data(self, form_ts, **extra):
        data = {'name': 'Real Sysop', 'bbs_name': 'Real BBS',
                'email': 'sysop@example.com', 'binkp_ftn_address': '1:1/123',
                'rules_ack': 'y', 'homepage': ''}
        if form_ts is not None:
            data['form_ts'] = form_ts
        data.update(extra)
        return data

    def test_form_renders_hidden_honeypot_and_timestamp(self):
        body, ts = self._get_form(self.app.test_client())
        self.assertIsNotNone(ts)
        self.assertIn('name="homepage"', body)
        self.assertIn('left:-10000px', body)
        self.assertIn('tabindex="-1"', body)

    def test_human_submission_is_saved_and_notified(self):
        client = self.app.test_client()
        _, ts = self._get_form(client)
        before = self._count()
        self.now = T0 + 60
        resp = client.post('/join/', data=self._data(ts, bbs_name='Human BBS'))
        self.assertEqual(resp.status_code, 200)
        self.assertIn('Application Submitted', resp.get_data(as_text=True))
        self.assertEqual(self._count(), before + 1)
        self.notify.assert_called_once()

    def test_honeypot_filled_fakes_success_saves_nothing(self):
        client = self.app.test_client()
        _, ts = self._get_form(client)
        before = self._count()
        self.now = T0 + 60
        resp = client.post('/join/', data=self._data(ts, homepage='http://spam.example'))
        self.assertEqual(resp.status_code, 200)
        self.assertIn('Application Submitted', resp.get_data(as_text=True))
        self.assertEqual(self._count(), before)
        self.notify.assert_not_called()

    def test_too_fast_refused_with_retry_message(self):
        client = self.app.test_client()
        _, ts = self._get_form(client)
        before = self._count()
        self.now = T0 + 1
        resp = client.post('/join/', data=self._data(ts))
        body = resp.get_data(as_text=True)
        self.assertIn('submitted too quickly', body)
        self.assertNotIn('Application Submitted', body)
        self.assertEqual(self._count(), before)
        self.notify.assert_not_called()

    def test_missing_timestamp_fakes_success_saves_nothing(self):
        client = self.app.test_client()
        before = self._count()
        resp = client.post('/join/', data=self._data(None))
        self.assertIn('Application Submitted', resp.get_data(as_text=True))
        self.assertEqual(self._count(), before)
        self.notify.assert_not_called()

    def test_forged_timestamp_saves_nothing(self):
        from itsdangerous import URLSafeTimedSerializer
        client = self.app.test_client()
        forged = URLSafeTimedSerializer('not-the-secret', salt='network-join-form-ts').dumps(T0)
        before = self._count()
        self.now = T0 + 60
        client.post('/join/', data=self._data(forged))
        self.assertEqual(self._count(), before)
        self.notify.assert_not_called()

    def test_expired_form_asks_to_resubmit(self):
        client = self.app.test_client()
        _, ts = self._get_form(client)
        before = self._count()
        # itsdangerous reads the real clock for max_age, so move it too.
        with mock.patch('itsdangerous.timed.time.time', return_value=T0 + 25 * 3600):
            self.now = T0 + 25 * 3600
            resp = client.post('/join/', data=self._data(ts))
        self.assertIn('expired', resp.get_data(as_text=True))
        self.assertEqual(self._count(), before)

    def test_checks_off_accepts_plain_post(self):
        self.app.config['JOIN_FORM_SPAM_CHECKS'] = False
        client = self.app.test_client()
        before = self._count()
        client.post('/join/', data=self._data(None, bbs_name='Unchecked BBS'))
        self.assertEqual(self._count(), before + 1)


if __name__ == '__main__':
    unittest.main()
