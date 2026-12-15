"""The Control Center on the Windows build: its CPU and memory charts were
empty because the sampler looked up each service's process with systemctl,
which Windows doesn't have, and the page named the services by their
systemd units. The PID now comes from the Windows service's supervisor and
the page names each service by its program name there."""
import os
import shutil
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

import anetbbs.config as cfg_mod


class SamplerPidTests(unittest.TestCase):
    def test_windows_pid_comes_from_the_supervisor(self):
        from anetbbs.web import control, metrics
        with mock.patch.object(control, '_RUNTIME', 'windows'), \
                mock.patch.object(control, '_unit_state_windows',
                                  return_value={'MainPID': '4321'}) as state, \
                mock.patch.object(metrics.subprocess, 'run') as run:
            self.assertEqual(metrics._get_main_pid('anetbbs'), 4321)
        state.assert_called_once_with('anetbbs')
        run.assert_not_called()

    def test_stopped_windows_program_has_no_pid(self):
        from anetbbs.web import control, metrics
        with mock.patch.object(control, '_RUNTIME', 'windows'), \
                mock.patch.object(control, '_unit_state_windows',
                                  return_value={'MainPID': '0'}):
            self.assertIsNone(metrics._get_main_pid('anetbbs-web'))

    def test_systemd_still_uses_systemctl(self):
        from anetbbs.web import control, metrics
        done = mock.Mock(stdout='MainPID=77\n')
        with mock.patch.object(control, '_RUNTIME', 'systemd'), \
                mock.patch.object(metrics, '_TPOOL_AVAILABLE', False), \
                mock.patch.object(metrics.subprocess, 'run', return_value=done) as run:
            self.assertEqual(metrics._get_main_pid('anetbbs-web'), 77)
        self.assertEqual(run.call_args[0][0][:2], ['systemctl', 'show'])


class PageNamesTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls._orig_db_uri = cfg_mod.TestingConfig.SQLALCHEMY_DATABASE_URI
        cls._tmp_dir = tempfile.mkdtemp(prefix='cc_names_')
        cfg_mod.TestingConfig.SQLALCHEMY_DATABASE_URI = (
            f'sqlite:///{os.path.join(cls._tmp_dir, "t.db")}')
        os.environ['FLASK_ENV'] = 'testing'
        from anetbbs.web_app import create_app
        from anetbbs.models import db, User
        cls.app = create_app('testing')
        cls.app.config['TESTING'] = True
        cls.app.config['WTF_CSRF_ENABLED'] = False
        with cls.app.app_context():
            db.create_all()
            u = User(username='ccnamesop', email='ccn@example.com', password_hash='x',
                     is_admin=True, access_level=100)
            db.session.add(u)
            db.session.commit()
            cls.admin_id = u.id

    @classmethod
    def tearDownClass(cls):
        from anetbbs.models import db
        with cls.app.app_context():
            db.session.remove()
            db.engine.dispose()
        cfg_mod.TestingConfig.SQLALCHEMY_DATABASE_URI = cls._orig_db_uri
        shutil.rmtree(cls._tmp_dir, ignore_errors=True)

    def _page(self, runtime, state):
        from anetbbs.web import control
        client = self.app.test_client()
        with client.session_transaction() as sess:
            sess['_user_id'] = str(self.admin_id)
            sess['_fresh'] = True
        with mock.patch.object(control, '_RUNTIME', runtime), \
                mock.patch.object(control, '_unit_state', return_value=state), \
                mock.patch.object(control, '_probe_tcp', return_value=True), \
                mock.patch.object(control, '_probe_udp', return_value=True):
            r = client.get('/admin/control/')
        self.assertEqual(r.status_code, 200)
        return r.get_data(as_text=True)

    STATE = {'ActiveState': 'active', 'SubState': 'running', 'ActiveEnterTimestamp': '',
             'MainPID': '10', 'LoadState': 'loaded'}

    def test_windows_page_uses_program_names(self):
        html = self._page('windows', self.STATE)
        self.assertIn('<div class="scc-unit">terminal</div>', html)
        self.assertIn('<div class="scc-unit">web</div>', html)
        self.assertNotIn('.service</div>', html)
        self.assertNotIn('sudo -n systemctl', html)

    def test_linux_page_keeps_unit_names(self):
        html = self._page('systemd', self.STATE)
        self.assertIn('<div class="scc-unit">anetbbs-web.service</div>', html)
        self.assertIn('sudo -n systemctl', html)


if __name__ == '__main__':
    unittest.main()
