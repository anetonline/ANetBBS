"""The FreeBSD root-run helpers behind the web admin's Upgrade and Backups
pages (deploy/freebsd/run_upgrade.sh, run_restore.sh) and how the
installer and updater set them up.

They run as root on FreeBSD, so they are POSIX sh with FreeBSD's tools:
GNU-only syntax there fails at run time (a ``chmod MODE -- FILE`` once
stopped a database restore halfway), and the static checks below keep it
out. The helpers themselves were exercised on FreeBSD 15.1: a signed web
upgrade, each refusal, and .env and database restores through the web
admin, including a forced failure that the exit trap rolled back.
"""
import re
import shutil
import subprocess
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
FREEBSD = ROOT / 'deploy' / 'freebsd'
HELPERS = ('run_upgrade.sh', 'run_restore.sh')


def _code(text):
    """The script without comment lines."""
    return '\n'.join(l for l in text.splitlines() if not l.lstrip().startswith('#'))


class HelperScriptTests(unittest.TestCase):
    def test_posix_sh_syntax_and_executable(self):
        for name in HELPERS:
            p = FREEBSD / name
            r = subprocess.run(['sh', '-n', str(p)], capture_output=True, text=True)
            self.assertEqual(r.returncode, 0, (name, r.stderr))
            self.assertTrue(p.read_text().startswith('#!/bin/sh\n'), name)

    # The Docker CI image has neither git nor .git.
    @unittest.skipUnless((ROOT / '.git').exists() and shutil.which('git'), 'not a git checkout')
    def test_executable_in_git(self):
        for name in HELPERS:
            p = FREEBSD / name
            mode = subprocess.run(['git', 'ls-files', '-s', str(p)], cwd=ROOT,
                                  capture_output=True, text=True).stdout.split()[:1]
            if mode:   # tracked: git must keep it executable for the release tarball
                self.assertEqual(mode[0], '100755', name)

    def test_no_gnu_or_bash_only_syntax(self):
        bad = {
            r'\bchmod\s+("?\$\w+"?|[0-7]{3,4})\s+--': 'BSD chmod takes no -- after the mode',
            r'\bstat\s+-c\b': 'GNU stat (FreeBSD: stat -f)',
            r'\bsha256sum\b': 'GNU sha256sum (FreeBSD: sha256 -q)',
            r'\bflock\b': 'flock(1) is not in FreeBSD base (lockf)',
            r'\bsystemd-run\b|\bsystemctl\b': 'systemd',
            r'--remove-destination': 'GNU cp option',
            r'\[\[\s': 'bash [[ ]] test',
            r'\bmapfile\b|\breadarray\b': 'bash builtin',
            r'\blocal\s': 'local is not POSIX',
            r'<\(': 'process substitution',
            r'\bsed\s+-i\s+[^"\'\s]': 'GNU sed -i (FreeBSD needs sed -i "")',
        }
        for name in HELPERS:
            code = _code((FREEBSD / name).read_text())
            for pat, why in bad.items():
                self.assertIsNone(re.search(pat, code), f'{name}: {why}')

    def test_trusts_only_roots_records(self):
        up = (FREEBSD / 'run_upgrade.sh').read_text()
        for needle in ('sysrc -n anetbbs_dir', 'sysrc -n anetbbs_service_user',
                       '/usr/local/etc/anetbbs/install.conf', '/var/db/anetbbs/release-state',
                       'release-signers', 'release-revoked-keys', 'release-denylist'):
            self.assertIn(needle, up)
        self.assertNotIn('.env', _code(up))   # nothing from the service user's config
        rs = (FREEBSD / 'run_restore.sh').read_text()
        self.assertIn('sysrc -n anetbbs_dir', rs)

    def test_upgrade_moves_forward_only_and_needs_the_freebsd_updater(self):
        up = _code((FREEBSD / 'run_upgrade.sh').read_text())
        self.assertIn('[ "$(_vcmp "$VERSION" "$INSTALLED")" = 1 ]', up)
        self.assertIn('update-freebsd.sh', up)
        self.assertIn('ANETBBS_UPGRADE_RUN=1', up)
        self.assertIn('lockf -s -t 0 "$LOCK"', up)
        self.assertIn('daemon -f', up)

    def test_upgrade_vcmp(self):
        script = (FREEBSD / 'run_upgrade.sh').read_text()
        fn = re.search(r'^_vcmp\(\) \{.*?^\}', script, re.S | re.M).group(0)
        for a, b, want in (('v1.2.4', 'v1.2.3', '1'), ('v1.2.3', 'v1.2.3', '0'),
                           ('v1.2.10', 'v1.2.9', '1'), ('v1.10.0', 'v1.9.9', '1'), ('v1.2.3', 'v2.0.0', '-1')):
            out = subprocess.run(['sh', '-c', fn + f'\n_vcmp {a} {b}'], capture_output=True, text=True).stdout.strip()
            self.assertEqual(out, want, (a, b))

    def test_url_scheme_rules(self):
        script = (FREEBSD / 'run_upgrade.sh').read_text()
        fn = re.search(r'^_url_scheme\(\) \{.*?^\}', script, re.S | re.M).group(0)

        def scheme(url):
            r = subprocess.run(['sh', '-c', fn + '\n_url_scheme "$1" .tar.gz', 'sh', url],
                               capture_output=True, text=True)
            return r.stdout.strip() if r.returncode == 0 else None
        self.assertEqual(scheme('https://bbs.example/ANetBBS-v1.2.4.tar.gz'), 'https')
        self.assertEqual(scheme('http://127.0.0.1:8099/dl/ANetBBS-v1.2.4.tar.gz'), 'http')
        self.assertEqual(scheme('http://localhost/x.tar.gz'), 'http')
        for bad in ('http://192.168.1.88/x.tar.gz', 'ftp://h/x.tar.gz', 'https://h/x.zip',
                    'https://h/a$(id).tar.gz', 'https://user@h/x.tar.gz', 'https://h/a;b.tar.gz'):
            self.assertIsNone(scheme(bad), bad)

    def test_database_restore_reverts_on_any_exit(self):
        rs = _code((FREEBSD / 'run_restore.sh').read_text())
        trap = rs.index("trap '[ \"$_DONE\" = 1 ] || { _DONE=1; _revert;")
        moved = rs.index('if as_service mv -f -- "$DST$_x" "$PRE$_x"')
        self.assertLess(trap, moved)                      # armed before anything is moved
        self.assertLess(rs.index('_DONE=1\n        _start_units'), rs.rindex('_status ok'))
        self.assertIn('_fail() { _DONE=1;', rs)           # explicit failures already reverted


class SetupTests(unittest.TestCase):
    def setUp(self):
        self.common = (FREEBSD / 'common.sh').read_text()
        self.install = (ROOT / 'install-freebsd.sh').read_text()
        self.update = (ROOT / 'update-freebsd.sh').read_text()

    def test_paths_match_the_web_admin(self):
        from anetbbs.web import privileged_paths as pp
        from anetbbs.web import preflight
        self.assertEqual(pp.WRAPPER_DIR, re.search(r'^WRAPPER_DIR=(\S+)', self.common, re.M).group(1))
        self.assertIn(preflight.RCD_INSTALL_CONF, self.common.replace('$TRUST_DIR', '/usr/local/etc/anetbbs'))
        self.assertEqual(preflight.RCD_RELEASE_STATE,
                         re.search(r'^RELEASE_STATE=(\S+)', self.common, re.M).group(1))
        self.assertIn('/usr/local/etc/anetbbs/install.conf', (FREEBSD / 'run_upgrade.sh').read_text())

    def test_both_scripts_install_the_helpers_after_the_sudo_rule(self):
        for text in (self.install, self.update):
            self.assertLess(text.index('\ninstall_sudoers\n'), text.index('\nsetup_web_upgrade\n'))

    def test_update_records_the_release_only_after_the_health_check(self):
        u = self.update
        self.assertLess(u.index('if $CRITICAL_FAILED; then'), u.index('record_release "$NEW_VERSION" || exit 1'))
        self.assertIn('Web upgrades only move forward', u)
        self.assertLess(u.index('release_state_read'), u.index('Step 2/9'))

    def test_update_backs_up_and_rolls_back_the_helpers(self):
        self.assertIn('cp -p "$WRAPPER_DIR/$_w" "$ROLLBACK_DIR/$_w"', self.update)
        self.assertIn('cp -p "$ROLLBACK_DIR/$_w" "$WRAPPER_DIR/$_w"', self.update)

    def test_uninstall_removes_helpers_trust_and_locks(self):
        uni = self.install[self.install.index('Removing nginx site'):self.install.index('ANetBBS has been uninstalled')]
        for needle in ('"$WRAPPER_DIR"', '"$TRUST_DIR"', '/var/db/anetbbs',
                       '/var/run/anetbbs-upgrade.lock', '/var/run/anetbbs-restore.lock'):
            self.assertIn(needle, uni)

    def test_signed_upgrades_are_the_default(self):
        fn = self.common[self.common.index('write_install_conf() {'):self.common.index('install_release_trust() {')]
        self.assertIn('_req=yes; _by=default', fn)
        self.assertIn('[ "$_req" = no ] && [ "$_by" = operator ]', fn)


if __name__ == '__main__':
    unittest.main()
