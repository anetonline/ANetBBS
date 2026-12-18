"""FreeBSD rc.d services (anetbbs/rcd.py, deploy/freebsd/) and the web
admin's rc.d backend (ANETBBS_RUNTIME=rcd in web/control.py).

Runs on any OS: process lookups use a fake psutil, and the shipped files
(rc.d scripts, sudoers rule, newsyslog config) are checked against
anetbbs.rcd.SERVICES and the Linux systemd units, so the platforms can't
drift apart. The behavior on a real FreeBSD host (boot, restart,
rotation, the web admin's buttons) is exercised there by hand.
"""
import os
import re
import shutil
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

import anetbbs.core  # noqa: F401,E402  (control <-> session import order)
from anetbbs import rcd, runtime  # noqa: E402
from anetbbs.web import control  # noqa: E402

ROOT = Path(__file__).resolve().parents[1]
FREEBSD = ROOT / 'deploy' / 'freebsd'


class RuntimeDetectTests(unittest.TestCase):
    def test_env_wins(self):
        self.assertEqual(runtime.detect({'ANETBBS_RUNTIME': 'windows'}, 'freebsd15'), 'windows')

    def test_freebsd_is_rcd(self):
        self.assertEqual(runtime.detect({}, 'freebsd15'), 'rcd')

    def test_linux_stays_systemd(self):
        self.assertEqual(runtime.detect({}, 'linux'), 'systemd')

    def test_empty_env_value_is_ignored(self):
        self.assertEqual(runtime.detect({'ANETBBS_RUNTIME': ''}, 'linux'), 'systemd')


# ---------------------------------------------------------------- process lookup

class _FakeProc:
    def __init__(self, pid, cmdline, uid, children=(), create_time=1700000000.0):
        self.info = {'pid': pid, 'cmdline': cmdline, 'uids': SimpleNamespace(real=uid)}
        self.pid = pid
        self._children = [SimpleNamespace(pid=c) for c in children]
        self._create_time = create_time

    def children(self):
        return self._children


class _FakePsutil:
    Error = Exception

    def __init__(self, procs):
        self._procs = procs

    def process_iter(self, attrs=None):
        return iter(self._procs)

    def Process(self, pid):
        for p in self._procs:
            if p.pid == pid:
                return SimpleNamespace(create_time=lambda p=p: p._create_time)
        raise self.Error(pid)


def _with_procs(*procs):
    return mock.patch.dict(sys.modules, {'psutil': _FakePsutil(list(procs))})


class FindTests(unittest.TestCase):
    def test_supervisor_and_its_live_child(self):
        with _with_procs(_FakeProc(10, ['daemon: anetbbs_web[11]'], 0, children=[11])):
            self.assertEqual(rcd.find('anetbbs-web'), (10, 11))

    def test_child_comes_from_the_process_tree_not_the_title(self):
        # daemon(8) keeps the dead child's pid in its title during the
        # restart delay; the live child list is empty then.
        with _with_procs(_FakeProc(10, ['daemon: anetbbs_web[11]'], 0, children=[])):
            self.assertEqual(rcd.find('anetbbs-web'), (10, None))

    def test_name_prefix_doesnt_match_another_service(self):
        # 'anetbbs' must not pick up the anetbbs_web supervisor.
        with _with_procs(_FakeProc(10, ['daemon: anetbbs_web[11]'], 0, children=[11])):
            self.assertEqual(rcd.find('anetbbs'), (None, None))
        with _with_procs(_FakeProc(20, ['daemon: anetbbs[21]'], 0, children=[21]),
                         _FakeProc(10, ['daemon: anetbbs_web[11]'], 0, children=[11])):
            self.assertEqual(rcd.find('anetbbs'), (20, 21))

    def test_only_a_root_supervisor_counts(self):
        impostor = _FakeProc(30, ['daemon: anetbbs_web[31]'], 1003, children=[31])
        with _with_procs(impostor):
            self.assertEqual(rcd.find('anetbbs-web'), (None, None))

    def test_unknown_unit(self):
        with _with_procs():
            self.assertEqual(rcd.find('sshd'), (None, None))


class TailTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.path = os.path.join(self.tmp.name, 'x.log')

    def test_last_lines(self):
        Path(self.path).write_text(''.join(f'line {i}\n' for i in range(500)))
        self.assertEqual(rcd.tail(self.path, lines=3), 'line 497\nline 498\nline 499')

    def test_reads_only_the_end_of_a_big_file(self):
        Path(self.path).write_text('x' * 5000 + '\nlast\n')
        out = rcd.tail(self.path, lines=50, max_bytes=100)
        self.assertEqual(out, 'last')  # the cut-off first line is dropped


# ---------------------------------------------------------------- web admin backend

class ControlRcdTests(unittest.TestCase):
    def test_state_running(self):
        with mock.patch.object(rcd, 'find', return_value=(10, 11)), \
                mock.patch.object(rcd, 'installed', return_value=True), \
                mock.patch.object(rcd, 'started_at', return_value=1700000000.0), \
                mock.patch.object(control, '_RUNTIME', 'rcd'):
            st = control._unit_state('anetbbs-web')
        self.assertEqual((st['ActiveState'], st['SubState'], st['MainPID'], st['LoadState']),
                         ('active', 'running', '11', 'loaded'))
        self.assertTrue(st['ActiveEnterTimestamp'])

    def test_state_restart_delay_and_stopped_and_missing(self):
        with mock.patch.object(rcd, 'installed', return_value=True), \
                mock.patch.object(rcd, 'find', return_value=(10, None)):
            self.assertEqual(control._unit_state_rcd('anetbbs')['SubState'], 'auto-restart')
        with mock.patch.object(rcd, 'installed', return_value=True), \
                mock.patch.object(rcd, 'find', return_value=(None, None)):
            st = control._unit_state_rcd('anetbbs')
            self.assertEqual((st['ActiveState'], st['MainPID']), ('inactive', '0'))
        with mock.patch.object(rcd, 'installed', return_value=False), \
                mock.patch.object(rcd, 'find', return_value=(None, None)):
            self.assertEqual(control._unit_state_rcd('anetbbs-mail')['LoadState'], 'not-found')

    def test_change_uses_sudo_service_one_verbs(self):
        calls = []

        def run(cmd, **kw):
            calls.append(cmd)
            return SimpleNamespace(returncode=0, stdout='', stderr='')
        with mock.patch.object(control, '_RUNTIME', 'rcd'), \
                mock.patch.object(control, '_run_subprocess', side_effect=run):
            for action in ('start', 'stop', 'restart', 'reload'):
                self.assertTrue(control._change_state('anetbbs-binkp', action)[0])
        self.assertEqual(calls, [
            ['sudo', '-n', '/usr/sbin/service', 'anetbbs_binkp', 'onestart'],
            ['sudo', '-n', '/usr/sbin/service', 'anetbbs_binkp', 'onestop'],
            ['sudo', '-n', '/usr/sbin/service', 'anetbbs_binkp', 'onerestart'],
            ['sudo', '-n', '/usr/sbin/service', 'anetbbs_binkp', 'onerestart'],
        ])

    def test_web_restarting_itself_is_detached_and_delayed(self):
        with mock.patch.object(control.subprocess, 'Popen') as popen, \
                mock.patch.object(control, '_run_subprocess') as run:
            ok, out, _ = control._change_state_rcd('anetbbs-web', 'restart')
        self.assertTrue(ok)
        run.assert_not_called()
        argv, kw = popen.call_args
        self.assertEqual(argv[0][:3], ['/bin/sh', '-c', 'sleep 2; exec "$@"'])
        self.assertEqual(argv[0][4:], ['sudo', '-n', '/usr/sbin/service', 'anetbbs_web', 'onerestart'])
        self.assertTrue(kw['start_new_session'])
        self.assertEqual(kw['stdout'], subprocess.DEVNULL)

    def test_web_start_is_not_detached(self):
        with mock.patch.object(control.subprocess, 'Popen') as popen, \
                mock.patch.object(control, '_run_subprocess',
                                  return_value=SimpleNamespace(returncode=0, stdout='', stderr='')):
            control._change_state_rcd('anetbbs-web', 'start')
        popen.assert_not_called()

    def test_unknown_unit_or_action_refused(self):
        self.assertFalse(control._change_state_rcd('sshd', 'restart')[0])
        self.assertFalse(control._change_state_rcd('anetbbs', 'enable')[0])

    def test_logs(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        with mock.patch.object(rcd, 'LOG_DIR', tmp.name), mock.patch.object(control, '_RUNTIME', 'rcd'):
            self.assertIn('No log yet', control._read_journal('anetbbs-finger'))
            Path(tmp.name, 'anetbbs-finger.log').write_text('a\nb\nc\n')
            self.assertEqual(control._read_journal('anetbbs-finger', lines=2), 'b\nc')

    def test_display_name(self):
        with mock.patch.object(control, '_RUNTIME', 'rcd'):
            self.assertEqual(control.unit_display_name('anetbbs-mrc-bridge'), 'anetbbs_mrc_bridge')

    def test_metrics_pid(self):
        from anetbbs.web import metrics
        with mock.patch.object(control, '_RUNTIME', 'rcd'), \
                mock.patch.object(rcd, 'find', return_value=(10, 11)):
            self.assertEqual(metrics._get_main_pid('anetbbs'), 11)


class ConsoleJournalTests(unittest.TestCase):
    def _run(self, cmd):
        from anetbbs.web import admin
        with mock.patch('anetbbs.runtime.RUNTIME', 'rcd'), \
                mock.patch.object(control, '_read_journal_rcd', side_effect=lambda u, lines: f'LOG {u} {lines}'):
            return admin._run_sysop_command(cmd)

    def test_known_service(self):
        self.assertEqual(self._run('journalctl anetbbs-web'), 'LOG anetbbs-web 50')
        self.assertEqual(self._run('journalctl anetbbs-web.service'), 'LOG anetbbs-web 50')

    def test_anything_else_refused(self):
        for bad in ('journalctl ../../etc/master.passwd', 'journalctl anetbbs-x', 'journalctl sshd'):
            self.assertTrue(self._run(bad).startswith('journalctl: one of'), bad)


class PreflightRcdTests(unittest.TestCase):
    def setUp(self):
        from anetbbs.web import preflight
        self.pf = preflight
        p = mock.patch.object(preflight, '_RUNTIME', 'rcd')
        p.start()
        self.addCleanup(p.stop)

    def _sudo_check(self, returncodes, wrapper_present=True):
        rcs = iter(returncodes)
        def fake_run(argv, **kw):
            return SimpleNamespace(returncode=next(rcs), stdout='',
                                   stderr='sudo: a password is required')
        with mock.patch.object(self.pf.os.path, 'isfile', return_value=wrapper_present), \
                mock.patch.object(self.pf.subprocess, 'run', side_effect=fake_run) as run:
            c = self.pf._check_sudo_escalation({})
        return c, [ca[0][0] for ca in run.call_args_list]

    def test_probes_the_service_button_and_the_real_upgrade_command(self):
        from anetbbs.web.upgrades import build_upgrade_cmd
        c, argvs = self._sudo_check([0, 0])
        self.assertEqual(c['status'], 'ok')
        self.assertEqual(argvs[0], ['sudo', '-n', '-l', '/usr/sbin/service', 'anetbbs_web', 'onerestart'])
        self.assertEqual(argvs[1][:3], ['sudo', '-n', '-l'])
        self.assertEqual(argvs[1][3:], build_upgrade_cmd(
            '/usr/local/libexec/anetbbs/run_upgrade.sh', 'v0.0.0-preflight-probe',
            'https://example.invalid/preflight-probe.tar.gz', '0' * 64))

    def test_refused_upgrade_is_a_failure_the_install_route_stops_on(self):
        c, _ = self._sudo_check([0, 1])
        self.assertEqual(c['status'], 'fail')
        self.assertIn('/usr/local/etc/sudoers.d/anetbbs', json_dump(c))

    def test_refused_service_button_alone_is_a_warning(self):
        c, argvs = self._sudo_check([1, 0])
        self.assertEqual(c['status'], 'warn')
        self.assertEqual(len(argvs), 2)   # the upgrade is still probed

    def test_missing_wrapper_is_a_warning(self):
        c, argvs = self._sudo_check([0], wrapper_present=False)
        self.assertEqual(c['status'], 'warn')
        self.assertIn('run_upgrade.sh', json_dump(c))
        self.assertEqual(len(argvs), 1)

    def test_sudoers_path_and_no_linux_upgrade_marker(self):
        with mock.patch.object(self.pf.os.path, 'exists', return_value=False):
            c = self.pf._check_sudoers()
        self.assertIn('/usr/local/etc/sudoers.d/anetbbs', json_dump(c))
        names = []
        stub = lambda *a, **k: {'name': 'x', 'status': 'ok'}  # noqa: E731
        with mock.patch.multiple(self.pf, _check_version=stub, _check_disk=stub, _check_db=stub,
                                 _check_data_owned_by_service_user=stub,
                                 _check_sudo_escalation=stub, _check_port_consistency=stub,
                                 _check_listener=stub, _check_sudoers=stub,
                                 _check_federation_reachable=stub, _check_secret_key=stub,
                                 _check_anetbbs_install_sentinel=lambda: names.append('sentinel'),
                                 _check_upgrade_records_rcd=lambda: names.append('records'),
                                 _check_low_ports_rcd=stub):
            self.pf._run_all({})
        self.assertEqual(names, ['records'])

    def test_upgrade_records_check(self):
        with mock.patch.object(self.pf.os.path, 'isfile', return_value=False):
            self.assertEqual(self.pf._check_upgrade_records_rcd()['status'], 'warn')
        with mock.patch.object(self.pf.os.path, 'isfile', return_value=True):
            self.assertEqual(self.pf._check_upgrade_records_rcd()['status'], 'ok')


def json_dump(obj):
    import json
    return json.dumps(obj)


class RestartHintTests(unittest.TestCase):
    def test_commands(self):
        self.assertEqual(runtime.restart_command('anetbbs.service', 'rcd'),
                         'service anetbbs restart (as root)')
        self.assertEqual(runtime.restart_command('anetbbs-web', 'rcd'),
                         'service anetbbs_web restart (as root)')
        self.assertEqual(runtime.restart_command('anetbbs', 'systemd'),
                         'sudo systemctl restart anetbbs.service')
        self.assertEqual(runtime.restart_command('anetbbs.service', 'docker-compose'),
                         'docker compose restart terminal')
        self.assertEqual(runtime.restart_command('anetbbs-web', 'docker-compose'),
                         'docker compose restart web')
        self.assertIn('docker restart', runtime.restart_command('anetbbs', 'docker-single'))
        self.assertIn('Control Center', runtime.restart_command('anetbbs', 'windows'))

    def test_addons_page_text(self):
        from anetbbs.web import addons
        with mock.patch('anetbbs.runtime.RUNTIME', 'rcd'):
            out = addons._os_text('Restart: sudo systemctl restart anetbbs.service. '
                                  'Takes effect when anetbbs.service restarts.')
        self.assertNotIn('systemctl', out)
        self.assertIn('service anetbbs restart', out)
        self.assertNotIn('anetbbs.service', out)
        with mock.patch('anetbbs.runtime.RUNTIME', 'systemd'), \
                mock.patch.object(addons.os, 'name', 'posix'):
            self.assertEqual(addons._os_text('sudo systemctl restart anetbbs.service'),
                             'sudo systemctl restart anetbbs.service')


class SystemdWizardsRefuseTests(unittest.TestCase):
    def test_install_and_upgrade_wizards_point_to_the_freebsd_scripts(self):
        import contextlib
        import io
        from anetbbs.installer import upgrade, wizard
        for mod, script in ((wizard, 'install-freebsd.sh'), (upgrade, 'update-freebsd.sh')):
            err = io.StringIO()
            with mock.patch('anetbbs.runtime.RUNTIME', 'rcd'), \
                    mock.patch('builtins.input', side_effect=AssertionError('prompted')), \
                    contextlib.redirect_stderr(err):
                self.assertEqual(mod.main(), 2)
            self.assertIn(script, err.getvalue())


class ConsoleAddonRcdTests(unittest.TestCase):
    def setUp(self):
        # The add-on ships separately: the Docker image (.dockerignore)
        # has no anetbbs/addons/console, as in test_console_addon_data.
        try:
            from anetbbs.addons.console import data
        except ModuleNotFoundError:
            self.skipTest('ANetBBS Console add-on not in this tree')
        self.data = data

    def test_service_rows(self):
        found = {'anetbbs': (10, 11), 'anetbbs-web': (20, None)}
        with mock.patch.object(rcd, 'installed', side_effect=lambda u: u in found), \
                mock.patch.object(rcd, 'find', side_effect=lambda u: found.get(u, (None, None))), \
                mock.patch.object(rcd, 'description', return_value='d'), \
                mock.patch.object(rcd, 'started_at', return_value=None), \
                mock.patch.object(self.data, 'runtime', return_value='rcd'):
            rows, msg = self.data.list_services()
        self.assertIsNone(msg)
        self.assertEqual([(r['unit'], r['active'], r['sub'], r['pid']) for r in rows],
                         [('anetbbs', 'active', 'running', '11'),
                          ('anetbbs_web', 'activating', 'auto-restart', '')])

    def test_log_only_for_known_services(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        Path(tmp.name, 'anetbbs-web.log').write_text('one\ntwo\n')
        with mock.patch.object(rcd, 'LOG_DIR', tmp.name), \
                mock.patch.object(self.data, 'runtime', return_value='rcd'):
            self.assertEqual(self.data.service_journal('anetbbs_web', 1), ['two'])
            self.assertEqual(self.data.service_journal('anetbbs-web', 5), ['one', 'two'])
            self.assertEqual(self.data.service_journal('sshd', 5), ['Invalid service name.'])

    def test_runs_on_a_core_without_the_runtime_module(self):
        # The console is a separate download; an older core has no
        # anetbbs.runtime.
        with mock.patch.dict(sys.modules, {'anetbbs.runtime': None}), \
                mock.patch.dict(os.environ, {}, clear=False):
            os.environ.pop('ANETBBS_RUNTIME', None)
            self.assertEqual(self.data.runtime(), 'systemd')


class DescriptionTests(unittest.TestCase):
    def test_reads_desc_from_the_installed_script(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        shutil.copy(FREEBSD / 'rc.d' / 'anetbbs_binkp', tmp.name)
        with mock.patch.object(rcd, 'RC_DIR', tmp.name):
            self.assertEqual(rcd.description('anetbbs-binkp'), 'ANetBBS BinkP echomail mailer')
            self.assertEqual(rcd.description('anetbbs-web'), '')


# ---------------------------------------------------------------- envexec.py

class EnvexecTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.env = os.path.join(self.tmp.name, '.env')
        Path(self.env).write_text('FINGER_LISTEN_PORT=2079\nBBS_NAME="My BBS \\"Two\\""\n'
                                  'ALREADY=from-file\nSPACES=a b  c\n')

    def _run(self, *extra, env=None):
        prog = [sys.executable, '-c',
                'import os, json; print(json.dumps({k: os.environ.get(k) for k in '
                '("FINGER_LISTEN_PORT", "BBS_NAME", "ALREADY", "SPACES")}))']
        e = dict(os.environ)
        e.pop('ALREADY', None)
        e.update(env or {})
        return subprocess.run([sys.executable, str(FREEBSD / 'envexec.py'), *extra, '--', *prog],
                              capture_output=True, text=True, env=e, timeout=30)

    def test_loads_the_file_and_keeps_set_variables(self):
        import json
        r = self._run(self.env, env={'ALREADY': 'from-rc'})
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertEqual(json.loads(r.stdout), {
            'FINGER_LISTEN_PORT': '2079', 'BBS_NAME': 'My BBS "Two"',
            'ALREADY': 'from-rc', 'SPACES': 'a b  c'})

    def test_missing_file_fails(self):
        r = self._run(os.path.join(self.tmp.name, 'nope'))
        self.assertEqual(r.returncode, 1)
        self.assertIn('not found', r.stderr)

    def test_replaces_itself_keeping_the_pid(self):
        # daemon(8) watches the pid it started (envexec): the program has
        # to become that process, not run as its child.
        p = subprocess.Popen([sys.executable, str(FREEBSD / 'envexec.py'), self.env, '--',
                              sys.executable, '-c', 'import os; print(os.getpid())'],
                             stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
        out, err = p.communicate(timeout=30)
        self.assertEqual(p.returncode, 0, err)
        self.assertEqual(int(out.strip()), p.pid)


# ---------------------------------------------------------------- shipped files

def _unit_program(unit):
    """The program a Linux systemd unit starts: '-m module', 'serve.py',
    or the 'anetbbs' console script."""
    text = (ROOT / 'deploy' / f'{unit}.service').read_text()
    exec_start = re.search(r'^ExecStart=(.*)$', text, re.M).group(1)
    m = re.search(r' -m (\S+)', exec_start)
    if m:
        return '-m ' + m.group(1)
    return exec_start.split('/')[-1]


class RcdScriptTests(unittest.TestCase):
    def _script(self, name):
        return (FREEBSD / 'rc.d' / name).read_text()

    def test_one_script_per_service(self):
        # plus anetbbs_portacl, which runs no program (low-port grant)
        self.assertEqual(sorted(p.name for p in (FREEBSD / 'rc.d').iterdir()),
                         sorted([*rcd.SERVICES.values(), 'anetbbs_portacl']))

    def test_scripts_match_the_service_table(self):
        for unit, name in rcd.SERVICES.items():
            s = self._script(name)
            self.assertIn(f'# PROVIDE: {name}\n', s, name)
            self.assertIn(f'\nname={name}\n', s, name)
            self.assertIn(f'\nrcvar={name}_enable\n', s, name)
            self.assertIn(f'\nunit={unit}\n', s, name)
            self.assertIn('-t ${name}', s, name)                 # rcd.find() looks for this title
            self.assertIn('logfile="/var/log/anetbbs/${unit}.log"', s, name)
            self.assertEqual(rcd.log_path(unit), f'/var/log/anetbbs/{unit}.log')
            self.assertIn('-u ${anetbbs_service_user}', s, name)
            # <name>_user is rc.subr's own "run the command as" knob: for
            # the anetbbs service it would run daemon(8) unprivileged.
            code = '\n'.join(l for l in s.splitlines() if not l.lstrip().startswith('#'))
            self.assertNotIn('anetbbs_user', code, name)
            self.assertIn('. /etc/rc.subr', s)
            # nothing from the install folder is sourced or run as root
            self.assertNotRegex(s, r'\n\s*\.\s+"?\$\{anetbbs_dir\}')

    def test_same_programs_as_the_linux_units(self):
        for unit, name in rcd.SERVICES.items():
            s = self._script(name)
            program = re.search(r'^program="(.*)"$', s, re.M).group(1)
            want = _unit_program(unit)
            if want.startswith('-m '):
                self.assertIn(want, program, name)
            else:
                self.assertTrue(program.endswith(want), (name, program, want))

    def test_env_file_like_the_linux_units(self):
        for unit, name in rcd.SERVICES.items():
            linux_has_env = 'EnvironmentFile=' in (ROOT / 'deploy' / f'{unit}.service').read_text()
            want = 'use_env_file=YES' if linux_has_env else 'use_env_file=NO'
            self.assertIn(want, self._script(name), name)
        self.assertIn('MRC_BRIDGE_CONFIG=${anetbbs_dir}/mrc/bridge/config.json',
                      self._script('anetbbs_mrc_bridge'))

    @unittest.skipUnless((ROOT / '.git').exists() and shutil.which('git'), 'not a git checkout')
    def test_scripts_are_executable_in_git(self):
        # core.fileMode=false: the mode the release tarball gets is the
        # one in git's index, not the working tree's.
        out = subprocess.run(['git', 'ls-files', '-s', 'deploy/freebsd/rc.d'], cwd=ROOT,
                             capture_output=True, text=True, check=True).stdout
        modes = {line.split()[3].rsplit('/', 1)[1]: line.split()[0] for line in out.splitlines()}
        self.assertEqual(modes, {n: '100755' for n in [*rcd.SERVICES.values(), 'anetbbs_portacl']})

    @unittest.skipUnless(shutil.which('sh'), 'no sh')
    def test_shell_syntax(self):
        for name in rcd.SERVICES.values():
            r = subprocess.run(['sh', '-n', str(FREEBSD / 'rc.d' / name)], capture_output=True, text=True)
            self.assertEqual(r.returncode, 0, (name, r.stderr))


class SudoersTests(unittest.TestCase):
    def test_exactly_the_service_verbs(self):
        text = (FREEBSD / 'sudoers.anetbbs').read_text()
        cmds = re.findall(r'(/usr/sbin/service \S+ \S+?)(?:,|\s*$)', text, re.M)
        want = [f'/usr/sbin/service {n} {v}' for n in rcd.SERVICES.values()
                for v in ('onestart', 'onestop', 'onerestart')]
        self.assertEqual(sorted(cmds), sorted(want))
        body = '\n'.join(l for l in text.splitlines() if not l.startswith('#'))
        # The only wildcards: the two root-owned helpers' arguments.
        self.assertEqual(sorted(re.findall(r'(\S+) \*', body)),
                         ['/usr/local/libexec/anetbbs/run_restore.sh',
                          '/usr/local/libexec/anetbbs/run_upgrade.sh'])
        self.assertIn('anetbbs ALL=(root) NOPASSWD: ANETBBS_SERVICES, ANETBBS_HELPERS', text)

    def test_helpers_match_the_web_admins_paths(self):
        from anetbbs.web import privileged_paths as pp
        text = (FREEBSD / 'sudoers.anetbbs').read_text()
        for path in (pp.UPGRADE_WRAPPER, pp.RESTORE_WRAPPER):
            self.assertIn(path + ' *', text)
            self.assertTrue((FREEBSD / os.path.basename(path)).is_file(), path)

    def test_covers_every_web_admin_verb(self):
        self.assertEqual(set(control._RCD_VERBS), set(control.VALID_ACTIONS))


class NewsyslogTests(unittest.TestCase):
    def test_every_log_rotated_with_its_supervisor_pidfile(self):
        rows = [l.split() for l in (FREEBSD / 'newsyslog.anetbbs.conf').read_text().splitlines()
                if l and not l.startswith('#')]
        # logfile owner:group mode count size when flags pidfile signal
        got = {r[0]: (r[1], r[2], r[7], r[8]) for r in rows}
        want = {rcd.log_path(u): ('anetbbs:anetbbs', '640', f'/var/run/anetbbs/{n}.pid', '1')
                for u, n in rcd.SERVICES.items()}
        self.assertEqual(got, want)


if __name__ == '__main__':
    unittest.main()
