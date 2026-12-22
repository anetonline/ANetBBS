"""macOS launchd support: names, state from `launchctl print`, control
commands, and the runtime branches that use them.

The `launchctl print` text here is shaped like what real Apple Silicon
Macs printed (tools/macos/probe_launchd.sh on GitHub's macOS runners):
a running service shows `state = running` and `pid = N`; one that keeps
failing shows `state = spawn scheduled` and a `last exit code` with no pid.
"""
import os
import subprocess
import tempfile
import unittest
from types import SimpleNamespace
from unittest import mock

from anetbbs import launchd, runtime

RUNNING = """system/online.a-net.anetbbs-web = {
\tactive count = 1
\tpath = /Library/LaunchDaemons/online.a-net.anetbbs-web.plist
\ttype = LaunchDaemon
\tstate = running

\tprogram = /usr/local/anetbbs/.venv/bin/python
\tusername = _anetbbs
\truns = 3
\tpid = 2306
\tlast exit code = (never exited)
}
"""

SPAWN_SCHEDULED = """system/online.a-net.anetbbs-web = {
\tstate = spawn scheduled
\tprogram = /usr/local/anetbbs/.venv/bin/python
\tusername = _anetbbs
\truns = 1
\tlast exit code = 78: EX_CONFIG
}
"""


def _runner(stdout='', returncode=0, calls=None):
    def run(cmd, **kwargs):
        if calls is not None:
            calls.append(cmd)
        return SimpleNamespace(returncode=returncode, stdout=stdout, stderr='')
    return run


class RuntimeDetectTests(unittest.TestCase):
    def test_macos_is_launchd(self):
        self.assertEqual(runtime.detect({}, 'darwin'), 'launchd')

    def test_others_unchanged(self):
        self.assertEqual(runtime.detect({}, 'linux'), 'systemd')
        self.assertEqual(runtime.detect({}, 'freebsd15'), 'rcd')
        self.assertEqual(runtime.detect({'ANETBBS_RUNTIME': 'docker-compose'}, 'darwin'),
                         'docker-compose')

    def test_restart_hint_names_the_launchctl_command(self):
        self.assertEqual(runtime.restart_command('anetbbs-web', runtime='launchd'),
                         'sudo launchctl kickstart -k system/online.a-net.anetbbs-web')
        self.assertEqual(runtime.restart_command('anetbbs.service', runtime='launchd'),
                         'sudo launchctl kickstart -k system/online.a-net.anetbbs')


class LaunchdModuleTests(unittest.TestCase):
    def test_every_service_has_a_label_and_description(self):
        self.assertEqual(set(launchd.SERVICES),
                         {'anetbbs', 'anetbbs-web', 'anetbbs-mrc-bridge',
                          'anetbbs-finger', 'anetbbs-binkp', 'anetbbs-mail'})
        for unit, name in launchd.SERVICES.items():
            self.assertEqual(name, 'online.a-net.' + unit)
            self.assertTrue(launchd.description(unit))
        self.assertIsNone(launchd.label('sshd'))

    def test_paths(self):
        self.assertEqual(launchd.plist_path('anetbbs-web'),
                         '/Library/LaunchDaemons/online.a-net.anetbbs-web.plist')
        self.assertEqual(launchd.log_path('anetbbs-web'), '/Library/Logs/anetbbs/anetbbs-web.log')

    def test_running_service(self):
        info = launchd.status('anetbbs-web', run=_runner(RUNNING))
        self.assertEqual(info, {'loaded': True, 'state': 'running', 'pid': 2306,
                                'last_exit': '(never exited)'})
        self.assertEqual(launchd.find('anetbbs-web', run=_runner(RUNNING)), (None, 2306))

    def test_service_launchd_holds_back(self):
        info = launchd.status('anetbbs-web', run=_runner(SPAWN_SCHEDULED))
        self.assertTrue(info['loaded'])
        self.assertIsNone(info['pid'])
        self.assertEqual(info['last_exit'], '78: EX_CONFIG')

    def test_unknown_to_launchd_is_not_loaded(self):
        # launchctl print exits 113 for a service it doesn't have.
        info = launchd.status('anetbbs-web', run=_runner('', returncode=113))
        self.assertEqual(info['loaded'], False)
        self.assertIsNone(info['pid'])

    def test_launchctl_missing_or_hung_is_not_loaded(self):
        def missing(cmd, **kwargs):
            raise FileNotFoundError(cmd[0])

        def hung(cmd, **kwargs):
            raise subprocess.TimeoutExpired(cmd, 10)
        self.assertFalse(launchd.status('anetbbs', run=missing)['loaded'])
        self.assertFalse(launchd.status('anetbbs', run=hung)['loaded'])

    def test_status_reads_without_sudo(self):
        calls = []
        launchd.status('anetbbs-binkp', run=_runner(RUNNING, calls=calls))
        self.assertEqual(calls, [['/bin/launchctl', 'print', 'system/online.a-net.anetbbs-binkp']])

    def test_change_commands(self):
        t = 'system/online.a-net.anetbbs'
        plist = '/Library/LaunchDaemons/online.a-net.anetbbs.plist'
        self.assertEqual(launchd.change_command('anetbbs', 'stop', True),
                         ['/bin/launchctl', 'bootout', t])
        self.assertEqual(launchd.change_command('anetbbs', 'restart', True),
                         ['/bin/launchctl', 'kickstart', '-k', t])
        self.assertEqual(launchd.change_command('anetbbs', 'reload', True),
                         ['/bin/launchctl', 'kickstart', '-k', t])
        self.assertEqual(launchd.change_command('anetbbs', 'start', True),
                         ['/bin/launchctl', 'kickstart', t])
        # Stopped (booted out): start and restart bring it back.
        for action in ('start', 'restart'):
            self.assertEqual(launchd.change_command('anetbbs', action, False),
                             ['/bin/launchctl', 'bootstrap', 'system', plist])
        self.assertIsNone(launchd.change_command('anetbbs', 'enable', True))

    def test_sudo_rule_allows_exactly_the_commands_used(self):
        for unit in launchd.SERVICES:
            allowed = set(launchd.sudoers_commands(unit))
            used = {' '.join(launchd.change_command(unit, a, loaded))
                    for a in ('start', 'stop', 'restart', 'reload')
                    for loaded in (True, False)}
            self.assertEqual(used, allowed, unit)

    def test_tail_reads_only_the_end(self):
        with tempfile.NamedTemporaryFile('w', delete=False) as f:
            f.write('x' * 100 + '\n' + '\n'.join(f'line {i}' for i in range(50)))
        self.addCleanup(os.remove, f.name)
        self.assertEqual(launchd.tail(f.name, lines=2), 'line 48\nline 49')
        self.assertEqual(launchd.tail(f.name, lines=1, max_bytes=20), 'line 49')


class ControlCenterLaunchdTests(unittest.TestCase):
    """The Control Center's launchd branches, with launchctl faked."""

    def setUp(self):
        from anetbbs.web import control
        self.control = control
        p = mock.patch.object(control, '_RUNTIME', 'launchd')
        p.start()
        self.addCleanup(p.stop)

    def test_running_state(self):
        with mock.patch.object(launchd, 'status',
                               return_value={'loaded': True, 'state': 'running',
                                             'pid': 4321, 'last_exit': ''}), \
                mock.patch.object(launchd, 'installed', return_value=True), \
                mock.patch.object(launchd, 'started_at', return_value=None):
            state = self.control._unit_state('anetbbs-web')
        self.assertEqual((state['ActiveState'], state['SubState'], state['MainPID'],
                          state['LoadState']), ('active', 'running', '4321', 'loaded'))

    def test_held_back_and_stopped_states(self):
        with mock.patch.object(launchd, 'installed', return_value=True), \
                mock.patch.object(launchd, 'status',
                                  return_value={'loaded': True, 'state': 'spawn scheduled',
                                                'pid': None, 'last_exit': '78: EX_CONFIG'}):
            self.assertEqual(self.control._unit_state('anetbbs')['SubState'], 'auto-restart')
        with mock.patch.object(launchd, 'installed', return_value=False), \
                mock.patch.object(launchd, 'status',
                                  return_value={'loaded': False, 'state': '',
                                                'pid': None, 'last_exit': ''}):
            state = self.control._unit_state('anetbbs')
        self.assertEqual((state['ActiveState'], state['LoadState']), ('inactive', 'not-found'))

    def test_display_name_is_the_label(self):
        self.assertEqual(self.control.unit_display_name('anetbbs-binkp'),
                         'online.a-net.anetbbs-binkp')

    def test_restart_runs_sudo_launchctl(self):
        calls = []

        def fake_run(cmd, **kwargs):
            calls.append(cmd)
            return SimpleNamespace(returncode=0, stdout='', stderr='')
        with mock.patch.object(launchd, 'status',
                               return_value={'loaded': True, 'state': 'running',
                                             'pid': 1, 'last_exit': ''}), \
                mock.patch.object(self.control, '_run_subprocess', side_effect=fake_run):
            ok, _out, _err = self.control._change_state('anetbbs-binkp', 'restart')
        self.assertTrue(ok)
        self.assertEqual(calls, [['sudo', '-n', '/bin/launchctl', 'kickstart', '-k',
                                  'system/online.a-net.anetbbs-binkp']])

    def test_web_restarting_itself_is_detached(self):
        with mock.patch.object(launchd, 'status',
                               return_value={'loaded': True, 'state': 'running',
                                             'pid': 1, 'last_exit': ''}), \
                mock.patch.object(self.control.subprocess, 'Popen') as popen, \
                mock.patch.object(self.control, '_run_subprocess') as run:
            ok, out, _err = self.control._change_state('anetbbs-web', 'restart')
        self.assertTrue(ok)
        self.assertIn('requested', out)
        run.assert_not_called()
        args = popen.call_args[0][0]
        self.assertEqual(args[-6:], ['sudo', '-n', '/bin/launchctl', 'kickstart', '-k',
                                     'system/online.a-net.anetbbs-web'])
        self.assertTrue(popen.call_args[1]['start_new_session'])

    def test_unknown_unit_is_refused(self):
        ok, _out, err = self.control._change_state('sshd', 'restart')
        self.assertFalse(ok)
        self.assertIn('sshd', err)

    def test_journal_reads_the_log_file(self):
        with tempfile.TemporaryDirectory() as d:
            with mock.patch.object(launchd, 'LOG_DIR', d):
                self.assertIn('No log yet', self.control._read_journal('anetbbs'))
                with open(os.path.join(d, 'anetbbs.log'), 'w') as f:
                    f.write('one\ntwo\n')
                self.assertEqual(self.control._read_journal('anetbbs', lines=1), 'two')


class InstallerGuardTests(unittest.TestCase):
    def test_linux_wizards_refuse_on_macos(self):
        from anetbbs.installer import upgrade, wizard
        with mock.patch('anetbbs.runtime.RUNTIME', 'launchd'), \
                mock.patch('sys.stderr') as err:
            self.assertEqual(wizard.main(), 2)
            self.assertEqual(upgrade.main(), 2)
        printed = ''.join(c.args[0] for c in err.write.call_args_list)
        self.assertIn('install-macos.sh', printed)
        self.assertIn('update-macos.sh', printed)


if __name__ == '__main__':
    unittest.main()
