"""The macOS install pieces: install-macos.sh, update-macos.sh and
deploy/macos/ (shared functions, root-run helpers, sudo rule, log trimming).

They run on macOS, as root, with macOS's own tools (BSD stat, sed, cp;
bash 3.2; launchctl), so GNU-only syntax fails there at run time. These
static checks keep it out and keep the scripts in step with
anetbbs/launchd.py and the web admin. The scripts themselves run for real
on GitHub's Apple Silicon Macs (the install job in .github/workflows/
macos.yml): a full install, the service buttons' sudo rule, a database
restore, an update, log trimming and an uninstall.
"""
import os
import plistlib
import re
import shutil
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

from anetbbs import launchd

ROOT = Path(__file__).resolve().parent.parent
MACOS = ROOT / 'deploy' / 'macos'
SCRIPTS = {
    'install-macos.sh': ROOT / 'install-macos.sh',
    'update-macos.sh': ROOT / 'update-macos.sh',
    'common.sh': MACOS / 'common.sh',
    'run_upgrade.sh': MACOS / 'run_upgrade.sh',
    'run_restore.sh': MACOS / 'run_restore.sh',
    'rotate_logs.sh': MACOS / 'rotate_logs.sh',
}
EXECUTABLE = ('install-macos.sh', 'update-macos.sh', 'run_upgrade.sh', 'run_restore.sh',
              'rotate_logs.sh')
ROOT_HELPERS = ('run_upgrade.sh', 'run_restore.sh', 'rotate_logs.sh')


def _code(text):
    """The script without comment lines."""
    return '\n'.join(l for l in text.splitlines() if not l.lstrip().startswith('#'))


def _var(text, name):
    m = re.search(rf'^{name}=("?)([^"\n]*)\1$', text, re.M)
    return m.group(2) if m else None


class ScriptTests(unittest.TestCase):
    def test_syntax(self):
        for name, p in SCRIPTS.items():
            r = subprocess.run(['bash', '-n', str(p)], capture_output=True, text=True)
            self.assertEqual(r.returncode, 0, (name, r.stderr))
        # The root helpers are POSIX sh: launchd and sudo run them with /bin/sh.
        for name in ROOT_HELPERS:
            p = SCRIPTS[name]
            self.assertTrue(p.read_text().startswith('#!/bin/sh\n'), name)
            r = subprocess.run(['sh', '-n', str(p)], capture_output=True, text=True)
            self.assertEqual(r.returncode, 0, (name, r.stderr))

    # The Docker CI image has neither git nor .git.
    @unittest.skipUnless((ROOT / '.git').exists() and shutil.which('git'), 'not a git checkout')
    def test_executable_in_git(self):
        for name in EXECUTABLE:
            p = SCRIPTS[name]
            mode = subprocess.run(['git', 'ls-files', '-s', str(p)], cwd=ROOT,
                                  capture_output=True, text=True).stdout.split()[:1]
            if mode:   # tracked: git must keep it executable for the release tarball
                self.assertEqual(mode[0], '100755', name)

    def test_no_gnu_or_linux_only_syntax(self):
        bad = {
            r'\bchmod\s+("?\$\w+"?|[0-7]{3,4})\s+--': 'BSD chmod takes no -- after the mode',
            r'\bstat\s+-c\b': 'GNU stat (macOS: stat -f)',
            r'\bsha256sum\b': 'GNU sha256sum (macOS: shasum -a 256)',
            r'\bflock\b|\blockf\b': 'not on macOS (shlock)',
            r'\bsystemd-run\b|\bsystemctl\b|\bjournalctl\b': 'systemd',
            r'--remove-destination': 'GNU cp option',
            r'\bsed\s+-i\s+[^\'"\s]': "GNU sed -i (macOS needs sed -i '')",
            r'\bsysrc\b|\bprocstat\b|\bsockstat\b|\bpw\s+user': 'FreeBSD tool',
            r'\bdaemon\s+-f\b': 'FreeBSD daemon(8)',
            r'\bpkg\s+install\b': 'FreeBSD pkg',
            r'\bfetch\s+-q\b': 'FreeBSD fetch',
            r'\bsetsid\s': 'no setsid(1) on macOS (perl POSIX::setsid)',
            r'\bmapfile\b|\breadarray\b|\bdeclare\s+-A\b': 'not in bash 3.2',
            r'\$\{\w+,,\}|\$\{\w+\^\^\}': 'case conversion is bash 4',
        }
        for name, p in SCRIPTS.items():
            code = _code(p.read_text())
            for pat, why in bad.items():
                self.assertIsNone(re.search(pat, code), f'{name}: {why}: {pat}')
        # The same BSD chmod mistake in the FreeBSD updater it was made from.
        for p in (ROOT / 'update-freebsd.sh', ROOT / 'install-freebsd.sh'):
            self.assertNotRegex(_code(p.read_text()), r'\bchmod\s+("?\$\w+"?|[0-7]{3,4})\s+--', p.name)
        for name in ROOT_HELPERS:
            code = _code(SCRIPTS[name].read_text())
            for pat, why in {r'\[\[\s': 'bash [[ ]]', r'\blocal\s': 'local is not POSIX',
                             r'<\(': 'process substitution'}.items():
                self.assertIsNone(re.search(pat, code), f'{name}: {why}')

    def test_rsync_is_homebrews(self):
        # sudo resets PATH, and macOS's /usr/bin/rsync is openrsync, which
        # lacks options these use: every call goes through $RSYNC.
        for name in ('install-macos.sh', 'update-macos.sh'):
            code = _code(SCRIPTS[name].read_text())
            self.assertIn('RSYNC=$BREW_PREFIX/bin/rsync', code)
            for line in code.splitlines():
                if re.search(r'(^|[;(&|]|\bthen|\bdo)\s*(as_service\s+)?rsync\s', line):
                    self.fail(f'{name}: bare rsync: {line.strip()}')

    def test_brew_never_runs_as_root(self):
        common = SCRIPTS['common.sh'].read_text()
        self.assertIn('as_brew() { (cd / && sudo -u "$BREW_USER" -H -- "$BREW" "$@"); }', common)
        for name in ('install-macos.sh', 'update-macos.sh', 'common.sh'):
            code = _code(SCRIPTS[name].read_text())
            for line in code.splitlines():
                if re.search(r'(^|[;(&|]|\bthen|\bdo)\s*(env\s+\S+=\S+\s+)*"\$BREW"\s', line) \
                        and 'as_brew()' not in line:
                    self.fail(f'{name}: brew called directly: {line.strip()}')
            for line in code.splitlines():
                # brew named in a message is fine; brew run as a command is not.
                if re.match(r'\s*(sudo\s+)?brew\s', line):
                    self.fail(f'{name}: brew run directly: {line.strip()}')

    def test_homebrew_required_and_apple_silicon_only(self):
        common = SCRIPTS['common.sh'].read_text()
        self.assertIn('[ "$(uname -m)" != arm64 ]', common)
        self.assertIn('https://brew.sh', common)
        for name in ('install-macos.sh', 'update-macos.sh'):
            self.assertIn('require_homebrew', SCRIPTS[name].read_text(), name)
        # It never installs Homebrew itself.
        for name, p in SCRIPTS.items():
            self.assertNotIn('install.sh)"', p.read_text(), name)
            self.assertNotIn('Homebrew/install', p.read_text(), name)


class WorkflowTests(unittest.TestCase):
    WORKFLOW = ROOT / '.github' / 'workflows' / 'macos.yml'

    # The Docker CI image leaves .github/ out.
    @unittest.skipUnless(WORKFLOW.exists(), 'no .github/ here')
    def test_install_job_checks_can_fail(self):
        # bash -e ignores a failing "! command" and all but the last
        # command of an && list: a check written either way never fails.
        text = self.WORKFLOW.read_text()
        job = text[text.index('\n  install:\n'):]
        for line in job.replace('\\\n', ' ').splitlines():
            code = line.split('#', 1)[0].strip()
            self.assertFalse(code.startswith('! '), line)
            # "&& break" ends a retry loop; it is not a check.
            if code.startswith('[ ') and '&&' in code and not code.endswith('&& break'):
                self.fail(f'&& list as a check: {line}')
        self.assertIn('. tools/macos/ci_lib.sh', job)
        for mode in ('production', 'behind', 'test'):
            self.assertIn(mode, job)

    def test_ci_helpers_parse(self):
        r = subprocess.run(['bash', '-n', str(ROOT / 'tools' / 'macos' / 'ci_lib.sh')],
                           capture_output=True, text=True)
        self.assertEqual(r.returncode, 0, r.stderr)


class ManualGuideTests(unittest.TestCase):
    """docs/INSTALL-MACOS-MANUAL.md is run on GitHub's Macs through
    tools/macos/doc_steps.py: each section CI runs must still give a
    script that parses."""
    GUIDE = ROOT / 'docs' / 'INSTALL-MACOS-MANUAL.md'

    def _script(self, section):
        r = subprocess.run([sys.executable, str(ROOT / 'tools' / 'macos' / 'doc_steps.py'),
                            str(self.GUIDE), section], capture_output=True, text=True)
        self.assertEqual(r.returncode, 0, r.stderr)
        p = subprocess.run(['bash', '-n'], input=r.stdout, capture_output=True, text=True)
        self.assertEqual(p.returncode, 0, p.stderr)
        return r.stdout

    def test_sections_ci_runs(self):
        try_out = self._script('Try it without root')
        # The two long-running commands start in the background.
        self.assertEqual(try_out.count('echo $! >> "$DOC_PIDS"'), 2)
        by_hand = self._script('Install it by hand')
        self.assertIn('install-macos.sh" --service binkp on', by_hand)
        self.assertNotIn('vX.Y.Z', by_hand)      # the download is a console block
        self._script('Removing it')

    def test_root_only_folder_is_never_entered(self):
        # $SRC is under /var/root, which only root may enter.
        self.assertNotIn('cd "$SRC"', self.GUIDE.read_text())


class AsServiceTests(unittest.TestCase):
    """as_service never hands the service account a working directory it
    may not enter (a real failure: Homebrew's rsync stopped the update's
    code snapshot with "getcwd(): Permission denied" when update-macos.sh
    ran from a release unpacked in a home folder)."""

    def _cwd_seen(self, start, install_dir):
        script = f'''
            . "{MACOS}/common.sh"
            sudo() {{ pwd; }}
            SERVICE_USER=_anetbbs; INSTALL_DIR="{install_dir}"
            cd "{start}" && as_service true
        '''
        r = subprocess.run(['bash', '-c', script], capture_output=True, text=True)
        self.assertEqual(r.returncode, 0, r.stderr)
        return r.stdout.strip()

    def test_private_folder_becomes_root(self):
        tmp = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, tmp, True)
        home = os.path.join(tmp, 'home', 'sysop', 'ANetBBS-v1.2.9')
        inst = os.path.join(tmp, 'anetbbs')
        os.makedirs(home)
        os.makedirs(os.path.join(inst, 'data'))
        self.assertEqual(self._cwd_seen(home, inst), '/')
        # A caller that moved into the install folder (git pull, schema
        # checks) keeps it.
        self.assertEqual(self._cwd_seen(inst, inst), inst)
        self.assertEqual(self._cwd_seen(os.path.join(inst, 'data'), inst), os.path.join(inst, 'data'))
        self.assertEqual(self._cwd_seen('/tmp', inst), '/tmp')
        # A private folder somewhere under /tmp is not trusted.
        self.assertEqual(self._cwd_seen(os.path.dirname(home), inst), '/')
        # Not fooled by a folder whose name merely starts the same.
        os.makedirs(inst + '-old')
        self.assertEqual(self._cwd_seen(inst + '-old', inst), '/')

    def test_status_and_stdin_pass_through(self):
        script = f'''
            . "{MACOS}/common.sh"
            sudo() {{ shift 4; "$@"; }}
            SERVICE_USER=_anetbbs; INSTALL_DIR=/nonexistent
            cd "{ROOT}"
            out=$(printf 'hi\\n' | as_service cat); [ "$out" = hi ] || exit 9
            as_service sh -c 'exit 7'; echo "rc=$?"
        '''
        r = subprocess.run(['bash', '-c', script], capture_output=True, text=True)
        self.assertEqual(r.stdout.strip(), 'rc=7', r.stderr)


class AgreementTests(unittest.TestCase):
    """The scripts, the sudo rule and the web admin name the same things."""

    def setUp(self):
        self.common = SCRIPTS['common.sh'].read_text()

    def test_services_and_paths_match_launchd_module(self):
        self.assertEqual(sorted(_var(self.common, 'SERVICES').split()), sorted(launchd.SERVICES))
        self.assertEqual(_var(self.common, 'PLIST_DIR'), launchd.PLIST_DIR)
        self.assertEqual(_var(self.common, 'LOG_DIR'), launchd.LOG_DIR)
        for name in ('run_restore.sh',):
            text = SCRIPTS[name].read_text()
            self.assertEqual(sorted(_var(text, 'SERVICES').split()), sorted(launchd.SERVICES), name)
            self.assertEqual(_var(text, 'PLIST_DIR'), launchd.PLIST_DIR, name)

    def test_sudo_rule_is_exactly_what_launchd_runs(self):
        text = (MACOS / 'sudoers.anetbbs').read_text()
        alias = re.search(r'Cmnd_Alias ANETBBS_SERVICES = \\\n(.*?)\n\n', text, re.S).group(1)
        listed = [c.strip().rstrip(',').strip() for c in alias.replace('\\\n', '\n').splitlines()]
        listed = [c for c in listed if c]
        wanted = [c for u in launchd.SERVICES for c in launchd.sudoers_commands(u)]
        self.assertEqual(listed, wanted)
        # Every command change_command() can produce is in the rule.
        for unit in launchd.SERVICES:
            for action in ('start', 'stop', 'restart'):
                for loaded in (True, False):
                    cmd = ' '.join(launchd.change_command(unit, action, loaded))
                    self.assertIn(cmd, listed, (unit, action, loaded))
        self.assertRegex(text, r'(?m)^_anetbbs ALL=\(root\) NOPASSWD: ANETBBS_SERVICES, ANETBBS_HELPERS$')
        self.assertEqual(_var(self.common, 'DEF_SERVICE_USER'), '_anetbbs')

    @unittest.skipUnless(shutil.which('visudo'), 'no visudo')
    def test_sudo_rule_parses(self):
        r = subprocess.run(['visudo', '-cf', str(MACOS / 'sudoers.anetbbs')],
                           capture_output=True, text=True)
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)

    def test_helper_paths_match_the_web_admin(self):
        from anetbbs.web import preflight, privileged_paths
        self.assertEqual(_var(self.common, 'WRAPPER_DIR'), privileged_paths.WRAPPER_DIR)
        self.assertIn(privileged_paths.UPGRADE_WRAPPER, (MACOS / 'sudoers.anetbbs').read_text())
        self.assertIn(privileged_paths.RESTORE_WRAPPER, (MACOS / 'sudoers.anetbbs').read_text())
        self.assertEqual(self.common.split('INSTALL_CONF=')[1].split()[0], '$TRUST_DIR/install.conf')
        self.assertEqual(_var(self.common, 'TRUST_DIR') + '/install.conf', preflight.RCD_INSTALL_CONF)
        self.assertEqual(_var(self.common, 'RELEASE_STATE'), preflight.RCD_RELEASE_STATE)
        self.assertEqual(preflight.LAUNCHD_SUDOERS, _var(self.common, 'SUDOERS_FILE'))
        up = SCRIPTS['run_upgrade.sh'].read_text()
        self.assertEqual(_var(up, 'UPGRADE_LOG'), '$LOG_DIR/upgrade.log')
        self.assertEqual(os.path.dirname(privileged_paths.ROOT_UPGRADE_LOG), _var(up, 'LOG_DIR'))

    def test_web_admin_names_the_mac_scripts(self):
        from anetbbs.web import upgrades
        self.assertEqual(upgrades.UPDATER['launchd'], 'update-macos.sh')
        text = (ROOT / 'anetbbs' / 'web' / 'backups_admin.py').read_text()
        self.assertIn("'launchd': ('update-macos.sh', 'deploy/macos/run_restore.sh', 'anetbbs-web')", text)


class HelperTests(unittest.TestCase):
    def test_trust_only_roots_records(self):
        for name in ('run_upgrade.sh', 'run_restore.sh'):
            text = SCRIPTS[name].read_text()
            code = _code(text)
            self.assertIn('[ "$(uname -s)" = Darwin ]', code, name)
            self.assertIn('_root_file "$CONF"', code, name)
            self.assertIn('INSTALL_DIR=$(_kv "$CONF" INSTALL_DIR)', code, name)
            self.assertIn('SERVICE_USER=$(_kv "$CONF" SERVICE_USER)', code, name)
            self.assertIn("grep -qxE '/[A-Za-z0-9._/-]+'", code, name)

    def test_start_from_root_not_the_callers_folder(self):
        for name in ('run_upgrade.sh', 'run_restore.sh'):
            code = _code(SCRIPTS[name].read_text())
            self.assertIn('export PATH\ncd /\n', code, name)

    def test_detach_into_a_new_session(self):
        # launchd stops a stopped job's whole process group: the upgrade
        # and the database restore stop the web service that started them.
        for name in ('run_upgrade.sh', 'run_restore.sh'):
            code = _code(SCRIPTS[name].read_text())
            self.assertIn("/usr/bin/perl -MPOSIX -e 'POSIX::setsid(); exec @ARGV or exit 127'", code, name)
            self.assertIn('shlock -f "$LOCK" -p $$', code, name)

    def test_upgrade_runs_the_mac_updater_forward_only(self):
        up = _code(SCRIPTS['run_upgrade.sh'].read_text())
        self.assertIn('/bin/bash update-macos.sh --install-dir "$INSTALL_DIR"', up)
        self.assertIn('is not newer than the installed', up)
        self.assertIn('shasum -a 256', up)
        self.assertIn('ssh-keygen -Y verify', up)

    def test_restore_reverts_on_any_exit_and_finds_open_files_with_lsof(self):
        rs = _code(SCRIPTS['run_restore.sh'].read_text())
        self.assertIn('_revert; _status fail "restore stopped unexpectedly', rs)
        self.assertIn('lsof -nP -Fn -u "$SERVICE_USER"', rs)
        self.assertIn('_in_data_dir "$_f" || continue', rs)
        # A database set in a LaunchDaemon rather than .env is refused.
        self.assertIn('<key>(DATABASE_URL|ANETBBS_DB_URL|FLASK_ENV)</key>', rs)

    def test_root_helper_logs_live_in_a_root_owned_folder(self):
        # /Library/Logs/anetbbs belongs to the service user (launchd needs
        # that): root must never write there.
        for name in ('run_upgrade.sh', 'run_restore.sh'):
            code = _code(SCRIPTS[name].read_text())
            self.assertNotIn('/Library/Logs', code, name)
            self.assertIn('/var/log/anetbbs', code, name)


class PlistTests(unittest.TestCase):
    """write_plist from common.sh, run with plutil/chown stubbed out."""

    def _plists(self):
        tmp = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, tmp, True)
        script = f'''
            set -e
            . "{MACOS}/common.sh"
            plutil() {{ return 0; }}; chown() {{ return 0; }}
            PLIST_DIR="{tmp}"; INSTALL_DIR=/usr/local/anetbbs; SERVICE_USER=_anetbbs
            for u in $SERVICES; do write_plist "$u"; done
        '''
        r = subprocess.run(['bash', '-c', script], capture_output=True, text=True)
        self.assertEqual(r.returncode, 0, r.stderr)
        out = {}
        for unit in launchd.SERVICES:
            with open(os.path.join(tmp, unit + '.plist'), 'rb') as f:
                out[unit] = plistlib.load(f)
        return out

    def test_every_service(self):
        plists = self._plists()
        py = '/usr/local/anetbbs/venv/bin/python'
        env_prefix = [py, '/usr/local/anetbbs/deploy/macos/envexec.py', '/usr/local/anetbbs/.env', '--']
        programs = {
            'anetbbs': ['/usr/local/anetbbs/venv/bin/anetbbs'],
            'anetbbs-web': [py, '/usr/local/anetbbs/deploy/serve.py'],
            'anetbbs-mrc-bridge': [py, '-m', 'mrc.bridge.main'],
            'anetbbs-finger': [py, '-m', 'anetbbs.core.finger_server'],
            'anetbbs-binkp': [py, '-m', 'anetbbs.echomail.binkp_server'],
            'anetbbs-mail': [py, '-m', 'anetbbs.mail.smtp_server'],
        }
        for unit, p in plists.items():
            self.assertEqual(p['Label'], launchd.label(unit))
            self.assertEqual(p['ProgramArguments'], env_prefix + programs[unit], unit)
            self.assertEqual(p['UserName'], '_anetbbs')
            self.assertEqual(p['GroupName'], '_anetbbs')
            self.assertEqual(p['WorkingDirectory'], '/usr/local/anetbbs')
            self.assertTrue(p['KeepAlive'] and p['RunAtLoad'])
            self.assertEqual(p['StandardOutPath'], launchd.log_path(unit))
            self.assertEqual(p['StandardErrorPath'], launchd.log_path(unit))
            # launchd's own PATH has no Homebrew: node, dosbox, lrzsz live there.
            self.assertTrue(p['EnvironmentVariables']['PATH'].startswith('/opt/homebrew/bin:'))
            self.assertEqual(p['EnvironmentVariables']['HOME'], '/usr/local/anetbbs')
            # macOS's default of 256 open files is too few for a busy BBS.
            self.assertGreaterEqual(p['SoftResourceLimits']['NumberOfFiles'], 4096)
            self.assertNotIn('DATABASE_URL', p['EnvironmentVariables'])
        self.assertEqual(plists['anetbbs-mrc-bridge']['EnvironmentVariables']['MRC_BRIDGE_CONFIG'],
                         '/usr/local/anetbbs/mrc/bridge/config.json')


class InstallerTests(unittest.TestCase):
    def setUp(self):
        self.inst = SCRIPTS['install-macos.sh'].read_text()
        self.upd = SCRIPTS['update-macos.sh'].read_text()

    def test_install_dir_and_user_are_validated(self):
        self.assertIn("grep -qxE '/[A-Za-z0-9._/-]+'", self.inst)
        self.assertIn("grep -qxE '/[A-Za-z0-9._/-]+'", self.upd)
        # An existing account is used only if it is a hidden service account.
        self.assertIn('[ "$_uid" -lt 300 ] || [ "$_uid" -gt 499 ] || [ "$_shell" != /usr/bin/false ]', self.inst)

    def test_update_records_the_release_only_after_the_health_check(self):
        i = self.upd.index('if $CRITICAL_FAILED; then')
        self.assertGreater(self.upd.index('record_release "$NEW_VERSION"'), i)

    def test_update_backs_up_and_rolls_back_the_system_files(self):
        self.assertIn('cp -p "$PLIST_DIR/$f.plist" "$ROLLBACK_DIR/$f.plist"', self.upd)
        self.assertIn('cp -p "$ROLLBACK_DIR/$f.plist" "$PLIST_DIR/$f.plist"', self.upd)
        self.assertIn('cp -p "$ROLLBACK_DIR/sudoers" "$SUDOERS_FILE"', self.upd)

    def test_uninstall_removes_everything_it_installed(self):
        part = self.inst[self.inst.index('if [ "$MODE" = uninstall ]; then'):]
        part = part[:part.index('exit 0\nfi')]
        for item in ('$SERVICES $LOGROTATE_LABEL $NGINX_LABEL $CERTBOT_LABEL', '"$SUDOERS_FILE"',
                     '"$LOG_DIR" /var/log/anetbbs /var/db/anetbbs "$WRAPPER_DIR" "$TRUST_DIR"',
                     'delete_service_user "$UNI_USER"', 'rm -f "$NGINX_SITE"'):
            self.assertIn(item, part)

    def test_signed_upgrades_are_the_default(self):
        common = SCRIPTS['common.sh'].read_text()
        self.assertIn('_req=yes; _by=default', common)

    def test_nginx_site_needs_no_change_to_homebrews_nginx_conf(self):
        # Homebrew's nginx.conf includes servers/*; the site goes there.
        self.assertEqual(_var(SCRIPTS['common.sh'].read_text(), 'NGINX_SITE'),
                         '$BREW_PREFIX/etc/nginx/servers/anetbbs.conf')
        self.assertNotIn('$NGINX_CONF', _code(self.inst))


class RotateLogsTests(unittest.TestCase):
    """rotate_logs.sh with BSD stat stood in by a GNU-stat shim (Linux CI)."""

    @unittest.skipUnless(shutil.which('stat') and shutil.which('gzip'), 'no stat/gzip')
    def test_trims_big_logs_and_keeps_seven(self):
        if subprocess.run(['stat', '-f', '%z', '/'], capture_output=True).returncode == 0 \
                and subprocess.run(['stat', '-f', '%z', '/'], capture_output=True, text=True).stdout.strip().isdigit():
            stat_shim = None   # BSD stat already
        else:
            stat_shim = '#!/bin/sh\n[ "$1" = -f ] || exit 2\ncase "$2" in %z) exec /usr/bin/stat -c %s "$3" ;; %u) exec /usr/bin/stat -c %u "$3" ;; esac\nexit 2\n'
        tmp = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, tmp, True)
        script = (MACOS / 'rotate_logs.sh').read_text()
        if stat_shim:
            (tmp / 'bin').mkdir()
            (tmp / 'bin' / 'stat').write_text(stat_shim)
            os.chmod(tmp / 'bin' / 'stat', 0o755)
            script = script.replace('PATH=/usr/bin:/bin:/usr/sbin:/sbin', f'PATH={tmp}/bin:/usr/bin:/bin:/usr/sbin:/sbin')
        rot = tmp / 'rotate.sh'
        rot.write_text(script)
        logs = tmp / 'logs'
        logs.mkdir()
        (logs / 'small.log').write_text('x' * 10)
        os.symlink('/etc/hosts', logs / 'link.log')
        env = dict(os.environ, ANETBBS_LOG_LIMIT='1000')
        for n in range(10):
            with open(logs / 'svc.log', 'a') as f:
                f.write(f'round {n} ' + 'y' * 2000 + '\n')
            r = subprocess.run(['sh', str(rot), str(logs)], env=env, capture_output=True, text=True)
            self.assertEqual(r.returncode, 0, r.stderr)
        self.assertEqual((logs / 'svc.log').stat().st_size, 0)
        self.assertEqual(sorted(p.name for p in logs.glob('svc.log.*.gz')),
                         [f'svc.log.{i}.gz' for i in range(1, 8)])
        self.assertEqual((logs / 'small.log').read_text(), 'x' * 10)
        self.assertTrue((logs / 'link.log').is_symlink())
        import gzip
        self.assertIn('round 9 ', gzip.open(logs / 'svc.log.1.gz', 'rt').read())
        self.assertIn('round 3 ', gzip.open(logs / 'svc.log.7.gz', 'rt').read())
        r = subprocess.run(['sh', str(rot)], capture_output=True, text=True)
        self.assertEqual(r.returncode, 2)


if __name__ == '__main__':
    unittest.main()
