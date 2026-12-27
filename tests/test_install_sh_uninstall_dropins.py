"""install.sh --uninstall removes the systemd drop-ins ANetBBS manages, and
a fresh install drops a stale door write-folder drop-in.

update.sh writes managed drop-ins into /etc/systemd/system/<unit>.service.d/
(10-security-hardening.conf, 20-door-write-paths.conf, ...). The uninstall
used to delete only the unit files, so the folders stayed behind. After an
uninstall and a fresh install, the old 20-door-write-paths.conf still granted
the previous install's DOOR_WRITE_PATHS on top of the new unit's list.

The uninstall's service loop is cut out of install.sh and run for real in
bash, with systemctl stubbed and /etc/systemd/system pointed at a temp
folder.
"""
import os
import shutil
import subprocess
import tempfile
import unittest

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
INSTALL = open(os.path.join(ROOT, 'install.sh'), encoding='utf-8').read()

MANAGED = ('10-security-hardening.conf', '20-anetbbs-hardening-v2.conf',
           '20-door-write-paths.conf', '20-nonewprivileges-override.conf')


def _uninstall_loop():
    start = INSTALL.index('    for svc in anetbbs-web anetbbs anetbbs-telnet')
    end = INSTALL.index('    systemctl daemon-reload', start)
    return INSTALL[start:end]


@unittest.skipUnless(shutil.which('bash'), 'needs bash')
class UninstallDropinTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp(prefix='anetbbs_uninst_')
        self.units = os.path.join(self.tmp, 'systemd')
        os.makedirs(self.units)

    def tearDown(self):
        shutil.rmtree(self.tmp, ignore_errors=True)

    def _unit(self, svc, dropins=()):
        open(os.path.join(self.units, svc + '.service'), 'w').write('[Service]\n')
        if dropins:
            d = os.path.join(self.units, svc + '.service.d')
            os.makedirs(d, exist_ok=True)
            for name in dropins:
                open(os.path.join(d, name), 'w').write('[Service]\n')

    def _run(self):
        script = (
            'set -euo pipefail\n'
            'systemctl() { :; }\n'
            'warn() { echo "WARN $*"; }\n'
            + _uninstall_loop().replace('/etc/systemd/system', self.units)
            + '\n'
        )
        return subprocess.run(['bash', '-c', script], capture_output=True, text=True, timeout=30)

    def test_managed_dropins_and_their_folders_go(self):
        self._unit('anetbbs', MANAGED)
        self._unit('anetbbs-web', ('10-security-hardening.conf', '20-door-write-paths.conf'))
        self._unit('anetbbs-binkp')
        r = self._run()
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertEqual(os.listdir(self.units), [],
                         'unit files and managed drop-in folders should all be gone')

    def test_a_sysops_own_override_is_kept(self):
        self._unit('anetbbs', ('20-door-write-paths.conf', 'override.conf'))
        r = self._run()
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        d = os.path.join(self.units, 'anetbbs.service.d')
        self.assertEqual(os.listdir(d), ['override.conf'])
        self.assertIn('Kept', r.stdout)
        self.assertFalse(os.path.exists(os.path.join(self.units, 'anetbbs.service')))

    def test_nothing_to_remove_is_fine(self):
        r = self._run()
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)


class FreshInstallStaleDropinTests(unittest.TestCase):
    def test_fresh_install_removes_a_stale_door_paths_dropin_before_starting(self):
        reload = INSTALL.index('# ─── Reload and start')
        before = INSTALL[:reload]
        for svc in ('anetbbs', 'anetbbs-web'):
            self.assertIn('/etc/systemd/system/%s.service.d/20-door-write-paths.conf' % svc,
                          before[before.rindex('rm -f /etc/systemd/system/anetbbs.service.d'):])


if __name__ == '__main__':
    unittest.main()
