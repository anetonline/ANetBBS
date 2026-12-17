"""install-freebsd.sh kept in step with install.sh, and the low-port
grant for FreeBSD (anetbbs/portacl.py, the anetbbs_portacl rc.d script
and its preflight check).

Runs on any OS. The installer itself is exercised on a real FreeBSD host
by hand: a fresh install, ports below 1024, a reboot.
"""
import os
import re
import shutil
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from anetbbs import portacl, rcd  # noqa: E402

ROOT = Path(__file__).resolve().parents[1]
LINUX = (ROOT / 'install.sh').read_text()
FREEBSD = (ROOT / 'install-freebsd.sh').read_text()
COMMON = (ROOT / 'deploy/freebsd/common.sh').read_text()
UPDATE = (ROOT / 'update-freebsd.sh').read_text()
LINUX_UPDATE = (ROOT / 'update.sh').read_text()
SCRIPTS = {'install-freebsd.sh': FREEBSD, 'update-freebsd.sh': UPDATE,
           'deploy/freebsd/common.sh': COMMON}


def _env_keys(script):
    body = re.search(r'<< ?ENVEOF\n(.*?)\nENVEOF', script, re.S).group(1)
    return {m.group(1) for m in re.finditer(r'^([A-Z][A-Z0-9_]*)=', body, re.M)}


class InstallerParityTests(unittest.TestCase):
    def test_same_env_keys_as_linux(self):
        self.assertEqual(_env_keys(FREEBSD), _env_keys(LINUX))

    def test_same_data_dirs_as_linux(self):
        def dirs(script):
            m = re.search(r'^for d in (data .*?); do', script, re.S | re.M)
            return set(m.group(1).replace('\\\n', ' ').split())
        self.assertEqual(dirs(FREEBSD), dirs(LINUX))

    def test_installs_every_rcd_service(self):
        listed = re.search(r'^SERVICES="([^"]*)"', COMMON, re.M).group(1).split()
        self.assertEqual(sorted(listed), sorted(rcd.SERVICES.values()))

    def test_same_mrc_config_keys_as_linux(self):
        def keys(script):
            body = re.search(r"config = \{\n(.*?)\n\}", script, re.S).group(1)
            return set(re.findall(r'^\s*"([a-z_]+)":', body, re.M))
        self.assertEqual(keys(FREEBSD), keys(LINUX))
        self.assertIn('ANETBBS/FreeBSD.$(uname -m)/$MRC_CLIENT_COMPAT_VERSION', FREEBSD)
        compat = re.compile(r'^MRC_CLIENT_COMPAT_VERSION="([^"]+)"', re.M)
        self.assertEqual(compat.search(FREEBSD).group(1), compat.search(LINUX).group(1))

    def test_same_admin_outcomes_as_linux(self):
        for word in ('CREATED', 'UPDATED', 'PRESERVED', 'STRAY_ADMIN_REMOVED'):
            self.assertIn(f"print('{word}')", FREEBSD, word)
            self.assertIn(f"print('{word}')", LINUX, word)

    def test_same_flags_as_linux(self):
        for flag in ('--defaults', '--force', '--uninstall'):
            self.assertIn(flag, LINUX)
            self.assertIn(f'{flag})', FREEBSD, flag)

    def test_reinstall_trust_override_shared(self):
        self.assertIn('ANETBBS_REINSTALL_TRUSTS_SERVICE_ACCOUNT', LINUX)
        self.assertIn('ANETBBS_REINSTALL_TRUSTS_SERVICE_ACCOUNT', FREEBSD)

    def test_console_scripts_linked(self):
        for name in ('anetbbs-cfg', 'anetbbs-monitor', 'anetbbs-console'):
            self.assertIn(name, FREEBSD)

    def test_posix_sh_only(self):
        for name, text in SCRIPTS.items():
            if not name.startswith('deploy/'):
                self.assertTrue(text.startswith('#!/bin/sh\n'), name)
                self.assertIn('. "$SOURCE_DIR/deploy/freebsd/common.sh"', text, name)
            code = '\n'.join(l for l in text.splitlines() if not l.lstrip().startswith('#'))
            for bashism in ('[[ ', 'local ', 'declare ', 'source ', '<<<', 'echo -e',
                            'read -rp', '&>', '${!', 'shopt', '$((10#'):
                self.assertNotIn(bashism, code, (name, bashism))

    @unittest.skipUnless(shutil.which('sh'), 'no sh')
    def test_shell_syntax(self):
        for path in [ROOT / n for n in SCRIPTS] + [ROOT / 'deploy/freebsd/rc.d/anetbbs_portacl']:
            r = subprocess.run(['sh', '-n', str(path)], capture_output=True, text=True)
            self.assertEqual(r.returncode, 0, (path.name, r.stderr))

    @unittest.skipUnless((ROOT / '.git').exists() and shutil.which('git'), 'not a git checkout')
    def test_installer_executable_in_git(self):
        out = subprocess.run(['git', 'ls-files', '-s', 'install-freebsd.sh', 'update-freebsd.sh',
                              'deploy/freebsd/rc.d/anetbbs_portacl'], cwd=ROOT,
                             capture_output=True, text=True, check=True).stdout
        self.assertEqual([line.split()[0] for line in out.splitlines()], ['100755'] * 3)

    def test_program_never_run_as_root(self):
        # Python only runs as root through the stdlib-only portacl.py,
        # isolated (-I); everything from the install dir runs as the user.
        for name, text in SCRIPTS.items():
            for line in text.replace('\\\n', ' ').splitlines():
                if re.search(r'"\$(VENV_DIR/bin/(pip|python)|PYTHON)"', line) and 'as_service' not in line:
                    self.assertIn('portacl.py', line, (name, line))
                    self.assertIn('-I', line, (name, line))


class UpdaterParityTests(unittest.TestCase):
    def _excludes(self, text, marker):
        return set(re.findall(r"--exclude='?([^'\s\\]+)'?", text[text.index(marker):][:3000]))

    def test_code_sync_excludes_match_linux(self):
        linux = self._excludes(LINUX_UPDATE, 'Syncing files from')
        freebsd = set(re.findall(r'--exclude=(\S+)', UPDATE[UPDATE.index('CODE_EXCLUDES='):].split('"')[1]))
        # the Linux sync's excludes are a subset of the snapshot/rollback set FreeBSD uses for all three
        self.assertLessEqual(linux, freebsd)
        snapshot = self._excludes(LINUX_UPDATE, 'Snapshotting current application code')
        self.assertEqual(snapshot, freebsd)

    def test_same_safety_aborts(self):
        for path in ('data/anetbbs_dev.db', 'data/uploads', 'data/avatars', 'data/echomail',
                     'data/personal_pages', 'data/ftp_root'):
            self.assertIn(path, LINUX_UPDATE, path)
            self.assertIn(path, UPDATE, path)
        self.assertIn('-gt 500', UPDATE)

    def test_same_trust_switches(self):
        for name in ('ANETBBS_ALLOW_SERVICE_OWNED_SOURCE', 'ANETBBS_EXPECTED_VERSION',
                     'ANETBBS_ALLOW_LETSENCRYPT_GROUP'):
            self.assertIn(name, LINUX_UPDATE, name)
            self.assertIn(name, UPDATE, name)

    def test_backs_up_before_stopping(self):
        self.assertLess(UPDATE.index('Step 2/9'), UPDATE.index('Step 3/9'))
        for what in ('.env.bak', 'anetbbs.db.bak', 'anetbbs_dev.db.bak', '/code/', 'MANIFEST'):
            self.assertIn(what, UPDATE, what)
            self.assertIn(what, LINUX_UPDATE, what)

    def test_rolls_back_everything_it_backed_up(self):
        rollback = UPDATE[UPDATE.index('if $CRITICAL_FAILED; then'):]
        for what in ('.env.bak', 'anetbbs.db.bak', 'anetbbs_dev.db.bak', '$BACKUP_DIR/code/',
                     'rc.$f', '/sudoers', '/newsyslog'):
            self.assertIn(what, rollback, what)

    def test_uninstall_removes_what_install_and_update_create(self):
        block = FREEBSD[FREEBSD.index('if [ "$MODE" = uninstall ]'):FREEBSD.index('# ---------------------------------------------------------------- questions')]
        for what in ('"$SUDOERS_FILE"', '"$NEWSYSLOG_FILE"', '"$NGINX_SITE"', 'include anetbbs.conf',
                     '/var/run/anetbbs', '/var/log/anetbbs', 'VAR_DIR_PLACEHOLDER',
                     'anetbbs_portacl onestop', 'mac_portacl_load', 'pw userdel', '/usr/local/bin/$n',
                     'renewal-hooks/deploy/anetbbs-ssl-cert-perms.sh'):
            what = what.replace('VAR_DIR_PLACEHOLDER', re.search(r'^VAR_DIR=(\S+)', UPDATE, re.M).group(1))
            self.assertIn(what, block, what)

    def test_web_upgrade_points_here(self):
        upgrades = (ROOT / 'anetbbs/web/upgrades.py').read_text()
        self.assertIn('update-freebsd.sh', upgrades)


class DbSchemaTests(unittest.TestCase):
    def test_adds_missing_columns_only(self):
        import sqlalchemy as sa
        from anetbbs.installer import dbschema
        md = sa.MetaData()
        sa.Table('t', md, sa.Column('id', sa.Integer, primary_key=True),
                 sa.Column('name', sa.String(20)),
                 sa.Column('flag', sa.Boolean, nullable=False, default=True),
                 sa.Column('count', sa.Integer, nullable=False, default=0),
                 sa.Column('note', sa.Text, default="it's"),
                 sa.Column('strict', sa.String, nullable=False))      # no default
        sa.Table('new_table', md, sa.Column('id', sa.Integer, primary_key=True))
        with tempfile.TemporaryDirectory() as d:
            path = os.path.join(d, 'x.db')
            import sqlite3
            c = sqlite3.connect(path)
            c.execute('create table t (id integer primary key, name text)')
            c.execute("insert into t (name) values ('kept')")
            c.commit(); c.close()
            added = dbschema.add_missing_columns(path, md)
            self.assertEqual(added, ['t.flag', 't.count', 't.note', 't.strict'])
            c = sqlite3.connect(path)
            row = c.execute('select name, flag, count, note, strict from t').fetchone()
            tables = {r[0] for r in c.execute("select name from sqlite_master where type='table'")}
            c.close()
            self.assertEqual(row, ('kept', 1, 0, "it's", None))
            self.assertNotIn('new_table', tables)      # create_all() makes new tables
            self.assertEqual(dbschema.add_missing_columns(path, md), [])   # idempotent

    def test_runs_against_the_real_models(self):
        import sqlite3
        from anetbbs.installer import dbschema
        from anetbbs.models import db
        with tempfile.TemporaryDirectory() as d:
            path = os.path.join(d, 'x.db')
            c = sqlite3.connect(path)
            c.execute('create table users (id integer primary key, username text)')
            c.commit(); c.close()
            added = dbschema.add_missing_columns(path, db.metadata)
            self.assertIn('users.is_admin', added)
            self.assertTrue(all(a.startswith('users.') for a in added))


class PortaclModuleTests(unittest.TestCase):
    def test_stdlib_only(self):
        src = (ROOT / 'anetbbs/portacl.py').read_text()
        imports = re.findall(r'^(?:from (\S+) import|import (\S+)$)', src, re.M)
        imports = [a or b for a, b in imports]
        self.assertEqual(imports, ['sys'])

    def test_defaults_match_config(self):
        cfg = (ROOT / 'anetbbs/config.py').read_text()
        for enable_key, enable_default, port_key, port_default, _ in portacl.LISTENERS:
            m = re.search(rf"os\.environ\.get\('{port_key}', '(\d+)'\)", cfg)
            self.assertIsNotNone(m, port_key)
            self.assertEqual(int(m.group(1)), port_default, port_key)
            if enable_key and enable_key not in portacl.SERVICE_GATED:
                m = re.search(rf"os\.environ\.get\('{enable_key}', '(\w+)'\)", cfg)
                self.assertIsNotNone(m, enable_key)
                self.assertEqual(m.group(1), enable_default, enable_key)

    def test_gated_services_exist(self):
        for name in portacl.SERVICE_GATED.values():
            self.assertIn(name, rcd.SERVICES.values())

    def test_default_install(self):
        env = {'MSP_ENABLED': 'true', 'SYSTAT_ENABLED': 'true', 'WEB_PORT': '5000'}
        self.assertEqual(portacl.low_ports(env, {'anetbbs_web', 'anetbbs_finger'}),
                         [('tcp', 18), ('tcp', 79), ('udp', 11)])

    def test_services_decide_finger_and_mail(self):
        env = {'FINGER_ENABLED': 'true', 'MAIL_ENABLED': 'false', 'MSP_ENABLED': 'false',
               'SYSTAT_ENABLED': 'false'}
        self.assertEqual(portacl.low_ports(env, {'anetbbs_mail'}), [('tcp', 25)])
        self.assertEqual(portacl.low_ports(env, set()), [])
        self.assertEqual(portacl.low_ports(env), [('tcp', 79)])   # no rc.conf known: .env

    def test_optional_listeners(self):
        env = {'MSP_ENABLED': 'false', 'SYSTAT_ENABLED': 'false', 'FTP_ENABLED': 'true',
               'RLOGIN_ENABLED': 'True', 'TELNET_PORT': '23', 'WEB_PORT': '80'}
        self.assertEqual(portacl.low_ports(env, set()),
                         [('tcp', 21), ('tcp', 23), ('tcp', 80), ('tcp', 513)])

    def test_disabled_and_high_ports_left_out(self):
        env = {'MSP_ENABLED': 'false', 'SYSTAT_ENABLED': 'false', 'TELNET_ENABLED': 'false',
               'TELNET_PORT': '23', 'FTP_ENABLED': 'true', 'FTP_PORT': '2121',
               'SSH_PORT': 'abc'}
        self.assertEqual(portacl.low_ports(env, set()), [])

    def test_read_env(self):
        with tempfile.NamedTemporaryFile('w', suffix='.env', delete=False) as f:
            f.write('# comment\nFTP_ENABLED=true\nexport FTP_PORT="2121"\n'
                    "BBS_NAME='A B'\nRLOGIN_PORT=513 # old\nnot a line\n")
        try:
            env = portacl.read_env(f.name)
        finally:
            os.unlink(f.name)
        self.assertEqual(env, {'FTP_ENABLED': 'true', 'FTP_PORT': '2121',
                               'BBS_NAME': 'A B', 'RLOGIN_PORT': '513'})

    def test_spec_round_trip(self):
        ports = [('tcp', 21), ('udp', 11)]
        self.assertEqual(portacl.spec(ports), 'tcp:21 udp:11')
        self.assertEqual(portacl.parse_spec('tcp:21 udp:11 bad tcp:x'), ports)

    def test_granted_only_for_this_uid(self):
        rules = 'uid:1002:tcp:70,uid:1003:tcp:21,uid:1003:udp:11,gid:1003:tcp:79,uid:10030:tcp:80'
        self.assertEqual(portacl.granted(rules, 1003), [('tcp', 21), ('udp', 11)])
        self.assertEqual(portacl.granted('', 1003), [])

    @unittest.skipUnless(shutil.which('python3'), 'no python3')
    def test_command_line(self):
        with tempfile.NamedTemporaryFile('w', suffix='.env', delete=False) as f:
            f.write('MSP_ENABLED=false\nSYSTAT_ENABLED=false\nFTP_ENABLED=true\n')
        try:
            run = lambda *a: subprocess.run(  # noqa: E731
                [sys.executable, '-I', str(ROOT / 'anetbbs/portacl.py'), 'ports', f.name, *a],
                capture_output=True, text=True, check=True).stdout.strip()
            self.assertEqual(run('-'), 'tcp:21')
            self.assertEqual(run('-', 'anetbbs_finger'), 'tcp:21 tcp:79')
            self.assertEqual(run(), 'tcp:21 tcp:79')       # FINGER_ENABLED defaults on
        finally:
            os.unlink(f.name)


class PortaclRcScriptTests(unittest.TestCase):
    SCRIPT = (ROOT / 'deploy/freebsd/rc.d/anetbbs_portacl').read_text()

    def test_runs_before_every_service(self):
        before = re.search(r'^# BEFORE: (.*)$', self.SCRIPT, re.M).group(1).split()
        self.assertEqual(sorted(before), sorted(rcd.SERVICES.values()))

    def test_reservedhigh_only_after_enforcing_check(self):
        start = self.SCRIPT.index('anetbbs_portacl_start()')
        lowered = self.SCRIPT.index('net.inet.ip.portrange.reservedhigh=0', start)
        enforcing = self.SCRIPT.index('security.mac.portacl.enabled', start)
        self.assertLess(enforcing, lowered)

    def test_keeps_other_rules(self):
        self.assertIn('grep -v -e "^uid:${_uid}:"', self.SCRIPT)
        self.assertIn('"$(_other_rules)"', self.SCRIPT)


class LowPortPreflightTests(unittest.TestCase):
    def _run(self, cfg, rules, reservedhigh='0', enabled=('anetbbs_web',), uid=1003):
        from anetbbs.web import preflight

        def fake_sysctl(name):
            return {'security.mac.portacl.rules': rules,
                    'net.inet.ip.portrange.reservedhigh': reservedhigh}.get(name)
        with mock.patch.object(preflight, '_sysctl', fake_sysctl), \
                mock.patch.object(preflight, '_rc_enabled', lambda n: n in enabled), \
                mock.patch.object(preflight.os, 'getuid', return_value=uid):
            return preflight._check_low_ports_rcd(cfg)

    def test_all_granted(self):
        r = self._run({'MSP_ENABLED': True, 'SYSTAT_ENABLED': True},
                      'uid:1003:tcp:18,uid:1003:udp:11')
        self.assertEqual(r['status'], 'ok', r)

    def test_new_port_not_granted(self):
        r = self._run({'MSP_ENABLED': False, 'SYSTAT_ENABLED': False, 'FTP_ENABLED': True,
                       'FTP_PORT': 21}, 'uid:1003:tcp:79')
        self.assertEqual(r['status'], 'fail', r)
        self.assertIn('tcp:21', r['detail'])
        self.assertIn('--ports', r['fix'])

    def test_rule_for_another_user_does_not_count(self):
        r = self._run({'MSP_ENABLED': False, 'SYSTAT_ENABLED': False},
                      'uid:1002:tcp:79', enabled=('anetbbs_finger',))
        self.assertEqual(r['status'], 'fail', r)

    def test_module_not_loaded(self):
        r = self._run({'MSP_ENABLED': True}, None)
        self.assertEqual(r['status'], 'fail', r)
        self.assertIn('not loaded', r['detail'])

    def test_reservedhigh_still_root_only(self):
        r = self._run({'MSP_ENABLED': True, 'SYSTAT_ENABLED': False},
                      'uid:1003:tcp:18', reservedhigh='1023')
        self.assertEqual(r['status'], 'fail', r)
        self.assertIn('service anetbbs_portacl restart', r['fix'])

    def test_nothing_low(self):
        r = self._run({'MSP_ENABLED': False, 'SYSTAT_ENABLED': False}, None)
        self.assertEqual(r['status'], 'ok', r)

    def test_only_on_rcd(self):
        from anetbbs.web import preflight
        checks = [n for n in dir(preflight) if n.startswith('_check')]
        for runtime, expected in (('systemd', False), ('rcd', True)):
            stubs = {n: mock.MagicMock(return_value={}) for n in checks}
            with mock.patch.multiple(preflight, **stubs), \
                    mock.patch.object(preflight, '_RUNTIME', runtime):
                preflight._run_all({})
            self.assertEqual(stubs['_check_low_ports_rcd'].called, expected, runtime)

if __name__ == '__main__':
    unittest.main()
