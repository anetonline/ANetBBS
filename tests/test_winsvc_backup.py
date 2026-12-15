"""Windows pre-upgrade backups and restores (anetbbs/winsvc/backup.py).

Same on-disk layout as update.sh / deploy/run_restore.sh, so these run on
any platform."""
import os
import sqlite3
import sys
import tempfile
import time
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from anetbbs.winsvc import backup as B  # noqa: E402


def _db(path, rows):
    con = sqlite3.connect(path)
    con.execute('PRAGMA journal_mode=WAL')
    con.execute('CREATE TABLE IF NOT EXISTS t (v TEXT)')
    con.execute('DELETE FROM t')
    con.executemany('INSERT INTO t VALUES (?)', [(r,) for r in rows])
    con.commit()
    return con


def _rows(path):
    con = sqlite3.connect(path)
    try:
        return [r[0] for r in con.execute('SELECT v FROM t ORDER BY v')]
    finally:
        con.close()


class _Install(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory(ignore_cleanup_errors=True)
        self.dir = self._tmp.name
        os.makedirs(os.path.join(self.dir, 'data'))
        self.db = os.path.join(self.dir, 'data', 'anetbbs.db')
        with open(os.path.join(self.dir, '.env'), 'w') as f:
            f.write('FLASK_ENV=production\nBBS_NAME=Before\n')
        with open(os.path.join(self.dir, 'VERSION'), 'w') as f:
            f.write('v1.1.98\n')

    def tearDown(self):
        self._tmp.cleanup()


class CreateTests(_Install):
    def test_nothing_to_back_up_on_a_new_install(self):
        os.remove(os.path.join(self.dir, '.env'))
        self.assertIsNone(B.create(self.dir, 'v1.1.99'))

    def test_backup_holds_env_db_and_manifest(self):
        con = _db(self.db, ['a', 'b'])          # left open: rows still in the WAL
        try:
            path = B.create(self.dir, 'v1.1.99')
        finally:
            con.close()
        self.assertRegex(os.path.basename(path), r'^anetbbs-backup-\d{14}$')
        with open(os.path.join(path, '.env.bak')) as f:
            self.assertIn('BBS_NAME=Before', f.read())
        self.assertEqual(_rows(os.path.join(path, 'anetbbs.db.bak')), ['a', 'b'])
        with open(os.path.join(path, 'MANIFEST')) as f:
            manifest = f.read()
        self.assertIn('from_version = v1.1.98', manifest)
        self.assertIn('to_version = v1.1.99', manifest)

    def test_keeps_only_the_three_newest(self):
        root = B.backup_root(self.dir)
        for stamp in ('20260101000000', '20260102000000', '20260103000000'):
            os.makedirs(os.path.join(root, f'anetbbs-backup-{stamp}'))
        B.create(self.dir, 'v1.1.99')
        names = sorted(os.listdir(root))
        self.assertEqual(len(names), 3)
        self.assertNotIn('anetbbs-backup-20260101000000', names)


class RefusalTests(_Install):
    def test_backup_names_are_checked(self):
        for bad in ('../data', 'anetbbs-backup-1', 'anetbbs-backup-20260101000000'):
            with self.assertRaises(B.RestoreError):
                B.backup_dir(self.dir, bad)

    def test_database_outside_data_is_refused(self):
        with open(os.path.join(self.dir, '.env'), 'w') as f:
            f.write('DATABASE_URL=sqlite:///C:/elsewhere/x.db\n')
        with self.assertRaises(B.RestoreError):
            B.live_db_name(self.dir)

    def test_non_sqlite_is_refused(self):
        with open(os.path.join(self.dir, '.env'), 'w') as f:
            f.write('DATABASE_URL=postgresql://h/db\n')
        with self.assertRaises(B.RestoreError):
            B.live_db_name(self.dir)

    def test_database_url_in_data_is_accepted(self):
        url = 'sqlite:///' + self.db.replace('\\', '/')
        with open(os.path.join(self.dir, '.env'), 'w') as f:
            f.write(f'FLASK_ENV=production\nDATABASE_URL={url}\n')
        self.assertEqual(B.live_db_name(self.dir), 'anetbbs.db')


class RestoreTests(_Install):
    def _backup(self, rows):
        _db(self.db, rows).close()
        return os.path.basename(B.create(self.dir, 'v1.1.99'))

    def test_env_restore(self):
        name = self._backup(['x'])
        with open(os.path.join(self.dir, '.env'), 'w') as f:
            f.write('FLASK_ENV=production\nBBS_NAME=After\n')
        B.restore_env(self.dir, name)
        with open(os.path.join(self.dir, '.env')) as f:
            self.assertIn('BBS_NAME=Before', f.read())

    def test_db_restore_swaps_and_keeps_the_previous_copy(self):
        name = self._backup(['old'])
        time.sleep(1)                       # distinct pre-restore stamp
        con = _db(self.db, ['new'])        # live WAL must not be replayed onto it
        con.close()
        calls = []
        msg = B.restore_db(self.dir, name, lambda: calls.append('stop'),
                           lambda: calls.append('start'))
        self.assertEqual(calls, ['stop', 'start'])
        self.assertIn(name, msg)
        self.assertEqual(_rows(self.db), ['old'])
        pre = [n for n in os.listdir(os.path.join(self.dir, 'data'))
               if n.startswith('anetbbs.db.pre-restore-') and '-wal' not in n and '-shm' not in n]
        self.assertEqual(len(pre), 1)
        self.assertEqual(_rows(os.path.join(self.dir, 'data', pre[0])), ['new'])

    def test_corrupt_backup_is_refused_and_nothing_stops(self):
        name = self._backup(['old'])
        with open(os.path.join(B.backup_root(self.dir), name, 'anetbbs.db.bak'), 'wb') as f:
            f.write(b'not a database' * 100)
        calls = []
        with self.assertRaises(B.RestoreError):
            B.restore_db(self.dir, name, lambda: calls.append('stop'),
                         lambda: calls.append('start'))
        self.assertEqual(calls, [])
        self.assertEqual(_rows(self.db), ['old'])

    def test_status_line_is_what_the_backups_page_reads(self):
        B.write_status(self.dir, True, 'database data\\anetbbs.db restored from x')
        with open(os.path.join(B.backup_root(self.dir), '.last-restore')) as f:
            when, status, message = f.read().strip().split(' ', 2)
        self.assertEqual(status, 'ok')
        self.assertTrue(message.startswith('database'))


class SupervisorRestoreCommandTests(_Install):
    def _sup(self):
        from anetbbs.winsvc.supervisor import Supervisor
        sup = Supervisor(install_dir=self.dir, programs={}, enabled=[],
                         write_state_file=False)
        return sup

    def test_bad_token_and_bad_names_are_refused(self):
        sup = self._sup()
        self.assertFalse(sup.handle_request({'token': 'x', 'cmd': 'restore'})['ok'])
        resp = sup.handle_request({'token': sup.token, 'cmd': 'restore',
                                   'kind': 'db', 'backup': '../../x'})
        self.assertFalse(resp['ok'])

    def test_db_restore_runs_after_the_reply(self):
        _db(self.db, ['old']).close()
        name = os.path.basename(B.create(self.dir, 'v1.1.99'))
        _db(self.db, ['new']).close()
        sup = self._sup()
        resp = sup.handle_request({'token': sup.token, 'cmd': 'restore',
                                   'kind': 'db', 'backup': name})
        self.assertTrue(resp['ok'], resp)
        status = os.path.join(B.backup_root(self.dir), '.last-restore')
        deadline = time.time() + 15
        while not os.path.exists(status) and time.time() < deadline:
            time.sleep(0.1)
        with open(status) as f:
            self.assertIn(' ok ', f.read())
        self.assertEqual(_rows(self.db), ['old'])


if __name__ == '__main__':
    unittest.main()
