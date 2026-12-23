"""Restore on an install reached through a link.

A sysop who moves the install folder to a bigger disk and links it back
(/opt/anetbbs -> /srv/anetbbs) keeps the link's path in the root-written
install record. The web admin passes each backup's resolved path
(os.path.realpath) and the system names open files by their resolved path,
so the root restore helper compared resolved paths with the unresolved
install folder: every restore and helper delete was refused, and the check
that refuses a database restore while a running service holds a different
database found nothing open and let the restore through.

These run the real helper (shimmed as in test_restore_db_detached.py) on
such an install.
"""
import os
import sys
import unittest

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import test_restore_db_live_database_url as live  # noqa: E402
from test_restore_db_detached import _make_db  # noqa: E402
from tests.platform_skips import linux_only  # noqa: E402


@linux_only
class RestoreOnLinkedInstall(live.RestoreUsesDatabaseUrl):
    # Only the tests below run here; the parent's run in their own module.
    for _name in [n for n in dir(live.RestoreUsesDatabaseUrl) if n.startswith('test_')]:
        locals()[_name] = None
    del _name

    def setUp(self):
        super().setUp()
        # Move the install to "a bigger disk" and link it back. The install
        # record (written by setUp) still names the link.
        self.linked = self.inst
        self.real = self.tmp / 'bigger-disk' / 'inst'
        self.real.parent.mkdir()
        os.rename(self.linked, self.real)
        os.symlink(self.real, self.linked)
        self.assertIn(f'INSTALL_DIR={self.linked}',
                      (self.tmp / 'anetbbs.install').read_text())
        # Paths from here on go through the link, as the services see them.
        self.inst = self.linked
        self.bk = self.linked / 'data' / 'backups' / self.bk.name
        self.resolved_bk = os.path.realpath(self.bk)
        self.assertTrue(self.resolved_bk.startswith(str(self.real)))

    def test_restore_with_the_resolved_backup_path_works(self):
        stale, live_db = self._prod_layout()
        self._prod_env('sqlite:///data/anetbbs_dev.db')
        r = self.run_helper('db', self.resolved_bk)       # what the web admin passes
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertNotIn('backup path must be', r.stderr)
        self.assertIn('detached-rc=0', self.calls_list())
        self.assertEqual(live._rows(live_db), ['alice', 'bob'])

    def test_the_link_spelling_still_works(self):
        self._prod_layout()
        self._prod_env('sqlite:///data/anetbbs_dev.db')
        r = self.run_helper('db', str(self.bk))
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)

    def test_running_service_holding_another_database_is_refused(self):
        # The open files are reported by their resolved path (/proc/<pid>/fd).
        stale, live_db = self._prod_layout()
        self._prod_env('sqlite:///data/anetbbs_dev.db')
        self._hold_open('anetbbs-web.service', stale)
        self._hold_open('anetbbs.service', live_db)
        r = self.run_helper('db', self.resolved_bk)
        self.assertNotEqual(r.returncode, 0, r.stdout)
        self.assertIn('running services hold open: anetbbs.db anetbbs_dev.db', r.stderr)
        self.assertFalse([c for c in self.calls_list() if c.startswith(('systemctl stop', 'systemd-run'))])
        self.assertEqual(live._rows(live_db), ['alice', 'bob', 'written-after-backup'])

    def test_a_backup_linked_outside_the_install_is_still_refused(self):
        outside = self.tmp / 'outside-backup'
        outside.mkdir()
        _make_db(outside / 'anetbbs.db.bak', ['planted'])
        planted = self.real / 'data' / 'backups' / 'anetbbs-backup-20261125999999'
        os.symlink(outside, planted)
        for path in (str(planted), str(self.linked / 'data' / 'backups' / planted.name)):
            with self.subTest(path=path):
                r = self.run_helper('db', path)
                self.assertNotEqual(r.returncode, 0, r.stdout)
                self.assertIn('escapes the trusted backups directory', r.stderr)
                self.assertFalse([c for c in self.calls_list()
                                  if c.startswith(('systemctl stop', 'systemd-run'))])

    def test_a_path_outside_both_spellings_is_refused(self):
        other = self.tmp / 'elsewhere' / 'data' / 'backups' / 'anetbbs-backup-20261125000000'
        other.mkdir(parents=True)
        r = self.run_helper('db', str(other))
        self.assertNotEqual(r.returncode, 0)
        self.assertIn('backup path must be', r.stderr)


if __name__ == '__main__':
    unittest.main()
