"""A bridge that can't check logins must say so in its log, not answer as
if the visitor's login had expired."""
import asyncio
import unittest
from types import SimpleNamespace
from unittest import mock

from mrc.bridge import bbs_auth, main


class LoginCheckErrorTests(unittest.TestCase):
    def _connect(self, error):
        app = object.__new__(main.BridgeApp)
        request = SimpleNamespace(cookies={'session': 'x'}, remote='127.0.0.1', headers={})
        with mock.patch.object(main, 'bind_bbs_cookie_auth', side_effect=error):
            return asyncio.run(app.handle_websocket(request))

    def test_expired_login_is_401(self):
        with self.assertNoLogs('mrc_bridge', 'ERROR'):
            self.assertEqual(self._connect(bbs_auth.InvalidBBSCookie('expired')).status, 401)

    def test_unreadable_settings_are_503_and_logged(self):
        with self.assertLogs(main.logger, 'ERROR') as log:
            r = self._connect(PermissionError(13, 'Permission denied', '/x/.env'))
        self.assertEqual(r.status, 503)
        self.assertIn('/x/.env', log.output[0])

    def test_database_error_refuses_and_is_logged(self):
        with mock.patch.object(bbs_auth, '_identifier_is_current', side_effect=OSError('no database')), \
                self.assertLogs('mrc_bridge', 'ERROR') as log:
            self.assertFalse(bbs_auth.BBSCookieAuth('1').is_current())
        self.assertIn('no database', log.output[0])


if __name__ == '__main__':
    unittest.main()
