"""Echomail area message counts.

Found testing two BBSes: an area page listed two messages under
"1 total". EchoArea.total_messages only moves when a message is imported
from the network, so locally posted messages were never counted. The
area page, network page and terminal area manager now count messages.
"""
import os
import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

import anetbbs.config as cfg_mod


class AreaMessageCountTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls._orig_db_uri = cfg_mod.TestingConfig.SQLALCHEMY_DATABASE_URI
        cls._tmp_db = str(Path(__file__).resolve().parent / '.echomail_area_count_test.db')
        if os.path.exists(cls._tmp_db):
            os.remove(cls._tmp_db)
        cfg_mod.TestingConfig.SQLALCHEMY_DATABASE_URI = f'sqlite:///{cls._tmp_db}'
        os.environ['FLASK_ENV'] = 'testing'
        from anetbbs.web_app import create_app
        from anetbbs.models import db, User, EchomailNetwork, EchoArea, EchomailMessage
        cls.app = create_app('testing')
        cls.app.config['TESTING'] = True
        with cls.app.app_context():
            db.create_all()
            user = User(username='counter', email='counter@example.com',
                        password_hash='x', access_level=100)
            db.session.add(user)
            net = EchomailNetwork(name='CountNet', network_type='binkp', is_active=True)
            db.session.add(net)
            db.session.flush()
            # The counter says 1: one message came from the network.
            area = EchoArea(network_id=net.id, tag='COUNT_TEST', name='Count Test',
                            is_active=True, is_subscribed=True, min_access_level=10,
                            total_messages=1)
            db.session.add(area)
            db.session.flush()
            for subject, direction in (('From the net', 'inbound'), ('Posted here', 'outbound')):
                db.session.add(EchomailMessage(
                    area_id=area.id, network_id=net.id, from_name='X', to_name='All',
                    subject=subject, body='hi', direction=direction))
            db.session.commit()
            cls.user_id, cls.area_id, cls.net_id = user.id, area.id, net.id

    @classmethod
    def tearDownClass(cls):
        cfg_mod.TestingConfig.SQLALCHEMY_DATABASE_URI = cls._orig_db_uri
        for suffix in ('', '-wal', '-shm'):
            path = cls._tmp_db + suffix
            try:
                if os.path.exists(path):
                    os.remove(path)
            except PermissionError:
                if os.name != 'nt':
                    raise

    def _get(self, url):
        client = self.app.test_client()
        with client.session_transaction() as sess:
            sess['_user_id'] = str(self.user_id)
            sess['_fresh'] = True
        resp = client.get(url)
        self.assertEqual(resp.status_code, 200)
        return resp.get_data(as_text=True)

    def test_area_page_counts_every_message(self):
        page = self._get(f'/echomail/{self.area_id}')
        self.assertIn('2 total', page)

    def test_network_page_counts_every_message(self):
        page = self._get(f'/echomail/network/{self.net_id}')
        self.assertIn('2 msgs', page)


if __name__ == '__main__':
    unittest.main()
