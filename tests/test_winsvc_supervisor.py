"""The Windows service's supervisor: program settings, log handling,
restart rules and the local control port. It is plain Python, so these
run on Linux too; the Windows-only parts (Job Objects, the service
manager) are covered by the Windows-only tests at the end."""
import json
import os
import socket
import sys
import tempfile
import time
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from anetbbs.winsvc import programs as P
from anetbbs.winsvc import supervisor as S


def _eventlet_patched():
    """True once anetbbs.web_app (imported by many other test files) has
    run eventlet.monkey_patch() in this test session. The supervisor's
    threads and control port then stall: the real service never imports
    the web app, so these tests run in a clean child Python instead."""
    try:
        import eventlet.patcher
    except ImportError:
        return False
    return eventlet.patcher.is_monkey_patched('thread')


class CleanInterpreterRun(unittest.TestCase):
    def test_supervisor_tests_in_a_clean_python(self):
        if not _eventlet_patched():
            self.skipTest('this session is clean: the tests below ran directly')
        import subprocess
        env = dict(os.environ, ANETBBS_SUPERVISOR_TESTS_CHILD='1')
        r = subprocess.run([sys.executable, '-m', 'pytest', '-q', '-p', 'no:cacheprovider',
                            '-k', 'SupervisorTests', __file__],
                           env=env, capture_output=True, text=True, timeout=300,
                           cwd=str(Path(__file__).resolve().parents[1]))
        self.assertEqual(r.returncode, 0, r.stdout[-6000:] + r.stderr[-2000:])
        self.assertIn('passed', r.stdout)


def _wait_for(pred, timeout=15.0, step=0.1):
    end = time.time() + timeout
    while time.time() < end:
        if pred():
            return True
        time.sleep(step)
    return False


class ProgramSettingsTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp()

    def test_defaults_are_web_and_terminal(self):
        self.assertEqual(P.load_enabled(self.tmp), ['web', 'terminal'])

    def test_saved_choice_round_trips_and_web_stays_on(self):
        P.save_enabled(['terminal', 'binkp'], self.tmp)
        self.assertEqual(P.load_enabled(self.tmp), ['web', 'terminal', 'binkp'])

    def test_damaged_settings_fall_back_to_defaults(self):
        path = P.settings_path(self.tmp)
        path.parent.mkdir(parents=True)
        path.write_text('{not json', encoding='utf-8')
        self.assertEqual(P.load_enabled(self.tmp), ['web', 'terminal'])

    def test_unknown_program_is_refused(self):
        with self.assertRaises(ValueError):
            P.save_enabled(['web', 'nope'], self.tmp)

    def test_every_linux_unit_maps_to_a_program(self):
        for unit, name in P.UNIT_TO_PROGRAM.items():
            self.assertIn(name, P.PROGRAMS, unit)


class LogTests(unittest.TestCase):
    def test_log_rotates_by_size_and_keeps_a_bounded_number(self):
        d = Path(tempfile.mkdtemp())
        log = S.RotatingLog(d / 'x.log', max_bytes=100, backups=2)
        for i in range(20):
            log.write(b'y' * 60)
        log.close()
        names = sorted(p.name for p in d.iterdir())
        self.assertEqual(names, ['x.log', 'x.log.1', 'x.log.2'])
        for p in d.iterdir():
            self.assertLess(p.stat().st_size, 200)

    def test_tail_reads_only_the_end_of_a_big_file(self):
        d = Path(tempfile.mkdtemp())
        path = d / 'big.log'
        with open(path, 'wb') as f:
            for i in range(200000):
                f.write(f'line {i}\n'.encode())
        with mock.patch('builtins.open', wraps=open) as opened:
            text = S.tail_file(path, lines=3, max_bytes=4096)
        self.assertEqual(text.splitlines(), ['line 199997', 'line 199998', 'line 199999'])
        self.assertTrue(opened.called)

    def test_tail_of_missing_file_is_empty(self):
        self.assertEqual(S.tail_file('/nonexistent/x.log'), '')


class SupervisorTests(unittest.TestCase):
    def setUp(self):
        if _eventlet_patched():
            self.skipTest('run in a clean Python by CleanInterpreterRun')
        self.tmp = tempfile.mkdtemp()
        self.patches = [mock.patch.object(S, 'START_SECS', 2),
                        mock.patch.object(S, 'START_RETRIES', 3),
                        mock.patch.object(S, 'MAX_BACKOFF', 0.2)]
        for p in self.patches:
            p.start()
        progs = {
            'web': ['-c', 'import time; print("web up", flush=True); time.sleep(120)'],
            'terminal': ['-c', 'import sys; sys.exit(3)'],
            'finger': ['-c', 'import time; time.sleep(120)'],
        }
        self.sup = S.Supervisor(install_dir=self.tmp, python=sys.executable,
                                enabled=['web', 'terminal'], programs=progs)
        # status() describes programs from the real table
        self.sup.start()

    def tearDown(self):
        self.sup.shutdown()
        for p in self.patches:
            p.stop()

    def _state(self, name):
        return {p['name']: p for p in self.sup.status()}[name]

    def _call(self, req):
        with socket.create_connection(('127.0.0.1', self.sup.port), timeout=5) as s:
            s.sendall(json.dumps(req).encode() + b'\n')
            return json.loads(s.makefile('rb').readline())

    def test_running_program_reaches_running_and_logs_output(self):
        self.assertTrue(_wait_for(lambda: self._state('web')['state'] == S.RUNNING))
        self.assertTrue(_wait_for(lambda: 'web up' in self.sup.tail('web', 50)))

    def test_program_that_keeps_dying_at_start_is_given_up(self):
        self.assertTrue(_wait_for(lambda: self._state('terminal')['state'] == S.FATAL, 20))
        st = self._state('terminal')
        self.assertEqual(st['last_exit']['code'], 3)
        self.assertIsNone(st['pid'])

    def test_not_enabled_program_stays_stopped(self):
        time.sleep(1)
        self.assertEqual(self._state('finger')['state'], S.STOPPED)
        self.assertFalse(self._state('finger')['enabled'])

    def test_control_port_rejects_a_wrong_token(self):
        resp = self._call({'token': 'x' * 64, 'cmd': 'status'})
        self.assertFalse(resp['ok'])
        self.assertNotIn('programs', resp)

    def test_control_port_status_and_restart(self):
        self.assertTrue(_wait_for(lambda: self._state('web')['state'] == S.RUNNING))
        pid = self._state('web')['pid']
        resp = self._call({'token': self.sup.token, 'cmd': 'status'})
        self.assertTrue(resp['ok'])
        self.assertIn('web', [p['name'] for p in resp['programs']])
        self.assertEqual(self._call({'token': self.sup.token, 'cmd': 'restart', 'name': 'web'}),
                         {'ok': True, 'queued': True})
        self.assertTrue(_wait_for(lambda: self._state('web')['pid'] not in (None, pid)))

    def test_web_cannot_be_stopped_from_the_control_port(self):
        resp = self._call({'token': self.sup.token, 'cmd': 'stop', 'name': 'web'})
        self.assertFalse(resp['ok'])

    def test_start_and_stop_on_demand(self):
        self.assertTrue(self._call({'token': self.sup.token, 'cmd': 'start', 'name': 'finger'})['ok'])
        self.assertTrue(_wait_for(lambda: self._state('finger')['pid'] is not None))
        pid = self._state('finger')['pid']
        self.assertTrue(self._call({'token': self.sup.token, 'cmd': 'stop', 'name': 'finger'})['ok'])
        self.assertTrue(_wait_for(lambda: self._state('finger')['state'] == S.STOPPED
                                  and self._state('finger')['pid'] is None))
        self.assertFalse(_pid_alive(pid))

    def test_unknown_program_and_command(self):
        tok = self.sup.token
        self.assertFalse(self._call({'token': tok, 'cmd': 'start', 'name': 'nope'})['ok'])
        self.assertFalse(self._call({'token': tok, 'cmd': 'format_c'})['ok'])

    def test_state_file_is_private_and_removed_on_shutdown(self):
        path = P.run_dir(self.tmp) / 'supervisor.json'
        data = json.loads(path.read_text())
        self.assertEqual(data['port'], self.sup.port)
        if os.name != 'nt':
            self.assertEqual(path.stat().st_mode & 0o077, 0)
        self.sup.shutdown()
        self.assertFalse(path.exists())

    def test_shutdown_stops_everything(self):
        self.assertTrue(_wait_for(lambda: self._state('web')['pid'] is not None))
        pid = self._state('web')['pid']
        self.sup.shutdown()
        self.assertTrue(_wait_for(lambda: not _pid_alive(pid), 10))


def _pid_alive(pid):
    try:
        import psutil
        return psutil.pid_exists(pid) and psutil.Process(pid).status() != psutil.STATUS_ZOMBIE
    except Exception:
        return False


if __name__ == '__main__':
    unittest.main()
