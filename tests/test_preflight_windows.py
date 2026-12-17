"""Preflight on Windows: no sudo, sudoers.d or /etc/anetbbs.install
checks (none exist there); instead, whether the ANetBBS service's
supervisor, which does the privileged jobs, answers."""
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from anetbbs.web import preflight as pf  # noqa: E402


class WindowsPreflightTests(unittest.TestCase):
    def _names(self, runtime, ping):
        with tempfile.TemporaryDirectory() as d:
            Path(d, 'data').mkdir()
            cfg = {'INSTALL_DIR': d, 'SECRET_KEY': 'x' * 40, 'REGISTRY_URL': ''}
            with mock.patch.object(pf, '_RUNTIME', runtime), \
                    mock.patch.object(pf, '_check_listener', return_value=pf._check('l', 'ok')), \
                    mock.patch('anetbbs.winsvc.client.call', side_effect=ping), \
                    mock.patch.object(pf, '_check_sudo_escalation', return_value=pf._check('sudo', 'ok')) as sudo, \
                    mock.patch.object(pf, '_check_sudoers', return_value=pf._check('sudoers', 'ok')) as sudoers:
                checks = pf._run_all(cfg)
                return {c['name']: c for c in checks}, sudo.called or sudoers.called

    def test_windows_checks_the_supervisor_not_sudo(self):
        checks, sudo_checked = self._names('windows', lambda *a, **k: {'ok': True, 'pid': 42})
        self.assertFalse(sudo_checked)
        self.assertNotIn('/etc/anetbbs.install written', checks)
        self.assertEqual(checks['ANetBBS service answers the web admin']['status'], 'ok')

    def test_windows_supervisor_down_is_a_warning(self):
        from anetbbs.winsvc.client import SupervisorUnavailable
        def down(*a, **k):
            raise SupervisorUnavailable('the ANetBBS service is not running')
        checks, _ = self._names('windows', down)
        c = checks['ANetBBS service answers the web admin']
        self.assertEqual(c['status'], 'warn')
        self.assertIn('Control Center', c['fix'])

    def test_linux_keeps_its_checks(self):
        checks, sudo_checked = self._names('systemd', lambda *a, **k: {})
        self.assertTrue(sudo_checked)
        self.assertNotIn('ANetBBS service answers the web admin', checks)


if __name__ == '__main__':
    unittest.main()
