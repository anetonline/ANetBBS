"""Restore DB must restore the database the BBS actually uses.

Real defect found on a live host: deploy/run_restore.sh always restored
data/anetbbs.db. That host sets DATABASE_URL to data/anetbbs_dev.db, so
Restore DB overwrote an unused file, recorded "ok", and left the live
database unrestored -- a false recovery report. The runtime rehearsal had
passed because it used the default configuration, where the two coincide.

The host also runs its units under two identities: the service account
and the login account (mrc-bridge, finger), the latter reaching the
database through the service group. A restore that forced mode 0600
would lock those units out.

These tests reuse the shimmed copy of the real helper from
test_restore_db_detached.py (only the root-owned config path is
substituted) with production's configuration.
"""
import os
import re
import sqlite3
import stat
import subprocess
import sys
import textwrap
import unittest
from pathlib import Path

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import test_restore_db_detached as base  # noqa: E402
from test_restore_db_detached import _make_db, ROOT  # noqa: E402


def _rows(path):
    c = sqlite3.connect(path)
    try:
        return [r[0] for r in c.execute('select name from users order by id')]
    finally:
        c.close()


from tests.platform_skips import linux_only  # noqa: E402


@linux_only
class RestoreUsesDatabaseUrl(base.RestoreDbDetached):
    # Reuse the base fixture only; its own tests run in their own module.
    test_restore_detaches_stops_all_swaps_and_restarts = None
    test_corrupt_backup_refused_before_anything_stops = None
    test_symlinked_backup_db_refused = None

    def _prod_env(self, url):
        (self.inst / '.env').write_text(
            'FLASK_ENV=production\nSECRET_KEY=x\n' + (f'DATABASE_URL={url}\n' if url is not None else ''))

    def _prod_layout(self):
        data = self.inst / 'data'
        stale = data / 'anetbbs.db'
        live = data / 'anetbbs_dev.db'
        _make_db(stale, ['stale-unused-file'])
        _make_db(live, ['alice', 'bob', 'written-after-backup'], wal=True)
        # What update.sh's snapshot really contains: copies of BOTH files.
        _make_db(self.bk / 'anetbbs.db.bak', ['stale-unused-file'])
        _make_db(self.bk / 'anetbbs_dev.db.bak', ['alice', 'bob'])
        return stale, live

    def _restore_ok(self):
        r = self.run_helper('db', str(self.bk))
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        detached = (self.tmp / 'calls.log.detached').read_text()
        self.assertIn('detached-rc=0', self.calls_list(), detached)
        return detached

    def test_absolute_database_url_restores_the_live_database(self):
        stale, live = self._prod_layout()
        stale_before = stale.read_bytes()
        self._prod_env(f'sqlite:///{live}')            # sqlite:////abs/path form
        log = self._restore_ok()
        self.assertEqual(_rows(live), ['alice', 'bob'])          # the live DB was restored
        self.assertEqual(stale.read_bytes(), stale_before)       # the unused file untouched
        self.assertIn('live database: data/anetbbs_dev.db', log)
        names = [p.name for p in (self.inst / 'data').iterdir()]
        self.assertTrue(any(n.startswith('anetbbs_dev.db.pre-restore-') for n in names), names)
        self.assertFalse(any(n.startswith('anetbbs.db.pre-restore-') for n in names), names)
        status = (self.inst / 'data' / 'backups' / '.last-restore').read_text()
        self.assertRegex(status, r' ok database data/anetbbs_dev\.db restored from ')

    def test_relative_database_url_restores_the_live_database(self):
        stale, live = self._prod_layout()
        self._prod_env('sqlite:///data/anetbbs_dev.db')   # relative to WorkingDirectory
        self._restore_ok()
        self.assertEqual(_rows(live), ['alice', 'bob'])
        self.assertEqual(_rows(stale), ['stale-unused-file'])

    def _refused(self, msg):
        r = self.run_helper('db', str(self.bk))
        self.assertNotEqual(r.returncode, 0, r.stdout)
        self.assertIn(msg, r.stderr)
        self.assertFalse([c for c in self.calls_list() if c.startswith(('systemctl stop', 'systemd-run'))])
        return r

    def _show(self, prop, text):
        d = self.tmp / 'show'
        d.mkdir(exist_ok=True)
        (d / prop).write_text(text + '\n')
        self.env['SHOW_DIR'] = str(d)

    def test_duplicate_or_exported_database_url_is_refused(self):
        stale, live = self._prod_layout()
        for text in (f'FLASK_ENV=production\nDATABASE_URL=sqlite:///{stale}\nDATABASE_URL=sqlite:///{live}\n',
                     f'FLASK_ENV=production\nexport DATABASE_URL="sqlite:///{live}"\n'):
            with self.subTest(text=text):
                (self.inst / '.env').write_text(text)
                self._refused("assigned more than once or with 'export'")

    def test_default_without_database_url(self):
        # main.py/serve.py use data/anetbbs.db without DATABASE_URL whatever FLASK_ENV
        # says; get_config() users switch to anetbbs_dev.db outside production.
        (self.inst / '.env').write_text('FLASK_ENV=production\n')
        r = self.run_helper('db', str(self.bk))       # empty backup: fails, but names the target
        self.assertIn('no anetbbs.db.bak', r.stderr)
        for text in ('FLASK_ENV=development\n', 'SECRET_KEY=x\n'):
            with self.subTest(text=text):
                (self.inst / '.env').write_text(text)
                self._refused('FLASK_ENV is not production')

    def test_anetbbs_db_url_is_refused(self):
        stale, live = self._prod_layout()
        self._prod_env(f'sqlite:///{live}')
        with open(self.inst / '.env', 'a') as fh:
            fh.write(f'ANETBBS_DB_URL=sqlite:///{stale}\n')
        self._refused('ANETBBS_DB_URL is set in .env')
        self._prod_env(f'sqlite:///{live}')
        self._show('Environment', f'ANETBBS_DB_URL=sqlite:///{stale}')
        self._refused('ANETBBS_DB_URL or FLASK_ENV is set in anetbbs.service')

    def test_other_environment_file_is_refused(self):
        stale, live = self._prod_layout()
        self._prod_env(f'sqlite:///{live}')
        self._show('EnvironmentFiles', '/etc/anetbbs/extra.env (ignore_errors=no)')
        self._refused('reads an environment file other than')

    def test_serve_py_unit_with_other_database_is_refused(self):
        stale, live = self._prod_layout()
        self._prod_env(f'sqlite:///{live}')
        self._show('ExecStart', f'{{ path=/usr/bin/python3 ; argv[]=/usr/bin/python3 {self.inst}/deploy/serve.py ; }}')
        self._refused('runs deploy/serve.py, which uses data/anetbbs.db')

    def _hold_open(self, unit, path):
        """A real process holding PATH open, listed in UNIT's fake cgroup."""
        p = subprocess.Popen([sys.executable, '-c',
                              'import sqlite3,sys,time; c=sqlite3.connect(sys.argv[1]); '
                              'c.execute("select 1").fetchall(); f=open(sys.argv[1],"rb"); '
                              'print("ready",flush=True); time.sleep(60)', str(path)],
                             stdout=subprocess.PIPE, text=True)
        self.addCleanup(p.kill)
        self.assertEqual(p.stdout.readline().strip(), 'ready')
        d = self.cgroot / unit
        d.mkdir(exist_ok=True)
        with open(d / 'cgroup.procs', 'a') as fh:
            fh.write(f'{p.pid}\n')

    def test_running_service_holding_another_database_is_refused(self):
        stale, live = self._prod_layout()
        self._prod_env(f'sqlite:///{live}')
        self._hold_open('anetbbs-web.service', stale)     # web really uses the stale file
        self._hold_open('anetbbs.service', live)
        self._refused('running services hold open: anetbbs.db anetbbs_dev.db')
        self.assertEqual(_rows(live), ['alice', 'bob', 'written-after-backup'])

    def test_running_services_holding_the_resolved_database_proceed(self):
        stale, live = self._prod_layout()
        self._prod_env(f'sqlite:///{live}')
        self._hold_open('anetbbs-web.service', live)
        self._hold_open('anetbbs-mrc-bridge.service', live)
        sub = self.inst / 'data' / 'mrc'
        sub.mkdir()
        _make_db(sub / 'bridge.db', ['x'])
        self._hold_open('anetbbs-mrc-bridge.service', sub / 'bridge.db')   # nested: not the BBS database
        self._restore_ok()
        self.assertEqual(_rows(live), ['alice', 'bob'])

    def test_backup_without_the_live_database_is_refused_before_anything_stops(self):
        live = self.inst / 'data' / 'anetbbs_dev.db'
        _make_db(live, ['live'])
        _make_db(self.bk / 'anetbbs.db.bak', ['wrong-file'])     # only the unused DB in the backup
        self._prod_env(f'sqlite:///{live}')
        r = self.run_helper('db', str(self.bk))
        self.assertNotEqual(r.returncode, 0)
        self.assertIn('no copy of the live database', r.stderr)
        self.assertFalse([c for c in self.calls_list() if c.startswith(('systemctl stop', 'systemd-run'))])
        self.assertEqual(_rows(live), ['live'])
        self.assertFalse((self.inst / 'data' / 'backups' / '.last-restore').exists())

    def test_unresolvable_targets_are_refused_without_leaking_the_url(self):
        outside = self.tmp / 'elsewhere.db'
        _make_db(outside, ['x'])
        cases = {
            'postgresql://bbs:hunter2-secret@db.example/bbs': 'only a SQLite database',
            f'sqlite:///{outside}': 'not directly in',
            f'sqlite:///{self.inst}/data/../data/anetbbs_dev.db': 'not directly in',
            f'sqlite:///{self.inst}/data/sub/x.db': 'not directly in',
            f'sqlite:///{self.inst}/data/anetbbs_dev.db?mode=ro': 'query options',
            f'sqlite:///{self.inst}/data/.hidden': 'unexpected database file name',
        }
        for url, msg in cases.items():
            with self.subTest(url=url):
                self._prod_env(url)
                r = self.run_helper('db', str(self.bk))
                self.assertNotEqual(r.returncode, 0)
                self.assertIn(msg, r.stderr)
                self.assertNotIn('hunter2', r.stdout + r.stderr)
                self.assertFalse([c for c in self.calls_list() if c.startswith(('systemctl stop', 'systemd-run'))])

    def test_database_url_from_a_unit_drop_in_is_refused(self):
        # A unit-level DATABASE_URL the helper cannot see in .env: refuse, never guess.
        self._prod_env(None)
        self._show('Environment', 'SECRET_KEY=y DATABASE_URL=sqlite:////x/y.db')
        _make_db(self.bk / 'anetbbs.db.bak', ['y'])
        self._refused('is set in anetbbs.service, not only in .env')

    def test_mixed_identity_modes(self):
        """Production: data/ files 0777, a second account in the service group.
        Restored DB keeps group read/write (0660) and loses world access;
        stricter originals stay as strict."""
        for before, after in ((0o777, 0o660), (0o664, 0o660), (0o640, 0o640), (0o600, 0o600)):
            with self.subTest(before=oct(before)):
                for p in (self.inst / 'data').glob('anetbbs_dev.db*'):
                    p.unlink()
                live = self.inst / 'data' / 'anetbbs_dev.db'
                _make_db(live, ['live'])
                os.chmod(live, before)
                (self.bk / 'anetbbs_dev.db.bak').unlink(missing_ok=True)
                _make_db(self.bk / 'anetbbs_dev.db.bak', ['restored'])
                self._prod_env('sqlite:///data/anetbbs_dev.db')
                self.calls.unlink(missing_ok=True)
                self._restore_ok()
                self.assertEqual(stat.S_IMODE(os.stat(live).st_mode), after)
                self.assertEqual(os.stat(live).st_gid, os.getgid())
                self.assertEqual(_rows(live), ['restored'])
                self.assertTrue(any('runuser -u svcuser -- chgrp' in c for c in self.calls_list()))

    def test_env_restore_keeps_group_read_drops_world(self):
        for before, after in ((0o644, 0o640), (0o666, 0o640), (0o640, 0o640), (0o600, 0o600)):
            with self.subTest(before=oct(before)):
                env = self.inst / '.env'
                env.write_text('FLASK_ENV=production\nSECRET_KEY=live\n')
                os.chmod(env, before)
                (self.bk / '.env.bak').write_text('FLASK_ENV=production\nSECRET_KEY=restored\n')
                r = self.run_helper('env', str(self.bk))
                self.assertEqual(r.returncode, 0, r.stderr)
                self.assertEqual(stat.S_IMODE(os.stat(env).st_mode), after)
                self.assertIn('SECRET_KEY=restored', env.read_text())


class HelperMatchesConfigPy(base.RestoreDbDetached):
    """Drift guard: on the same generated .env, the helper either refuses or
    resolves exactly the file anetbbs/config.py's get_config() uses."""
    test_restore_detaches_stops_all_swaps_and_restarts = None
    test_corrupt_backup_refused_before_anything_stops = None
    test_symlinked_backup_db_refused = None

    SCRIPT = textwrap.dedent('''
        import os, sys
        sys.path.insert(0, sys.argv[1])
        from anetbbs import config
        print(os.path.basename(config.get_config(os.environ.get('FLASK_ENV') or None).SQLALCHEMY_DATABASE_URI))
    ''')

    def _config_py(self, env):
        e = {k: v for k, v in os.environ.items() if k not in ('FLASK_ENV', 'DATABASE_URL', 'ANETBBS_DB_URL')}
        e['DATABASE_URL'] = ''          # '' = unset for config.py; blocks the checkout's .env
        e.update(env)
        out = subprocess.run([sys.executable, '-c', self.SCRIPT, str(ROOT)], env=e,
                             capture_output=True, text=True, timeout=60)
        self.assertEqual(out.returncode, 0, out.stderr)
        return out.stdout.strip().splitlines()[-1]

    def test_helper_and_config_py_agree(self):
        data = self.inst / 'data'
        matrix = [
            {'FLASK_ENV': 'production'},
            {'FLASK_ENV': 'development'},
            {},
            {'FLASK_ENV': 'production', 'DATABASE_URL': f'sqlite:///{data}/anetbbs_dev.db'},
            {'FLASK_ENV': 'development', 'DATABASE_URL': f'sqlite:///{data}/custom.db'},
            {'FLASK_ENV': 'production', 'DATABASE_URL': 'sqlite:///data/anetbbs_dev.db'},
        ]
        for env in matrix:
            with self.subTest(env=env):
                (self.inst / '.env').write_text(''.join(f'{k}={v}\n' for k, v in env.items()) or 'SECRET_KEY=x\n')
                r = self.run_helper('db', str(self.bk))   # empty backup: names its target or refuses
                m = re.search(r'no copy of the live database \(no (\S+)\.bak', r.stderr) or \
                    re.search(r'no (\S+)\.bak in', r.stderr)
                if not m:
                    self.assertIn('restore by hand', r.stderr)   # refused: acceptable, never a guess
                    continue
                want = self._config_py({k: (v if not v.startswith('sqlite:///data/')
                                            else f'sqlite:///{self.inst}/{v[len("sqlite:///"):]}')
                                        for k, v in env.items()})
                self.assertEqual(m.group(1), want, r.stderr)


if __name__ == '__main__':
    unittest.main()
