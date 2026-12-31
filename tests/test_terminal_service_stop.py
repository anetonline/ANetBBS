"""The terminal service stops promptly with callers connected.

Before: on Python 3.12+ one connected telnet or SSH caller held
`systemctl stop` (so every restart and update) up until systemd killed
the BBS, 90 s later. These start the real service, call it, and send it
SIGTERM; with terminal workers too, where that is possible.
"""
import asyncio
import os
import signal
import socket
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from anetbbs.core import stopping  # noqa: E402


def _free_port():
    with socket.socket() as s:
        s.bind(('127.0.0.1', 0))
        return s.getsockname()[1]


# TestingConfig keeps every file out of the source tree; only its database
# has to be a real one here.
SETUP = ('import os, anetbbs.config as c\n'
         'c.TestingConfig.SQLALCHEMY_DATABASE_URI = os.environ["DATABASE_URL"]\n')
MAKE_DB = SETUP + ('from anetbbs.web_app import create_app\n'
                   'from anetbbs.models import db\n'
                   'app = create_app("testing")\n'
                   'with app.app_context(): db.create_all()\n')
RUN = SETUP + 'from anetbbs.main import main\nmain()\n'


@unittest.skipIf(os.name == 'nt', 'SIGTERM is not how Windows stops the BBS')
class ServiceStopTests(unittest.TestCase):
    WORKERS = '1'
    LIMIT = 20          # the old code: never, with room for a slow machine

    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.ports = {k: _free_port()
                      for k in ('TELNET', 'SSH', 'RLOGIN', 'PETSCII40')}
        env = dict(os.environ, FLASK_ENV='testing',
                   ANETBBS_TEST_RUNTIME_DIR=tmp.name,
                   ANETBBS_LOG_FILE=f'{tmp.name}/bbs.log',
                   DATABASE_URL=f'sqlite:///{tmp.name}/t.db',
                   SSH_HOST_KEY_FILE=f'{tmp.name}/key', FTP_ENABLED='false',
                   PETSCII80_ENABLED='false', ENHANCED_ENABLED='false',
                   TERMINAL_WORKERS=self.WORKERS)
        for kind, port in self.ports.items():
            env.update({f'{kind}_ENABLED': 'true', f'{kind}_PORT': str(port),
                        f'{kind}_HOST': '127.0.0.1'})
        self.log = open(Path(tmp.name, 'out'), 'w+')
        self.addCleanup(self.log.close)
        made = subprocess.run([sys.executable, '-c', MAKE_DB], cwd=ROOT, env=env,
                              capture_output=True, text=True, timeout=180)
        self.assertEqual(made.returncode, 0, made.stderr[-2000:])
        self.proc = subprocess.Popen([sys.executable, '-c', RUN],
                                     cwd=ROOT, env=env, stdout=self.log,
                                     stderr=self.log, start_new_session=True)
        self.addCleanup(self._reap)
        for port in self.ports.values():
            self._until(lambda p=port: self._listening(p))

    def _reap(self):
        try:
            os.killpg(self.proc.pid, signal.SIGKILL)
        except ProcessLookupError:
            pass
        self.proc.wait()

    def _output(self):
        self.log.flush()
        self.log.seek(0)
        return self.log.read()

    def _until(self, ready, timeout=60):
        deadline = time.monotonic() + timeout
        while not ready():
            if self.proc.poll() is not None or time.monotonic() > deadline:
                self.fail('service not ready:\n' + self._output()[-3000:])
            time.sleep(0.1)

    @staticmethod
    def _listening(port):
        with socket.socket() as s:
            return s.connect_ex(('127.0.0.1', port)) == 0

    def _call(self, kind, hello=b''):
        s = socket.create_connection(('127.0.0.1', self.ports[kind]), 10)
        self.addCleanup(s.close)
        s.sendall(hello)
        s.settimeout(20)
        self.assertTrue(s.recv(1))          # the BBS has answered
        return s

    def _stop(self):
        started = time.monotonic()
        self.proc.send_signal(signal.SIGTERM)
        try:
            code = self.proc.wait(self.LIMIT)
        except subprocess.TimeoutExpired:
            self.fail(f'still running after {self.LIMIT}s:\n' + self._output()[-3000:])
        out = self._output()
        self.assertEqual(code, 0, out[-3000:])
        self.assertNotIn('Traceback', out)
        self.assertNotIn('did not', out)
        return time.monotonic() - started

    @staticmethod
    def _hung_up(sock):
        try:
            while sock.recv(4096):
                pass
        except ConnectionError:
            pass
        return True

    def test_with_a_caller_on_every_protocol(self):
        callers = [self._call('TELNET'), self._call('PETSCII40'),
                   self._call('RLOGIN', b'\0guest\0guest\0ansi/9600\0'),
                   self._call('SSH')]
        time.sleep(1)
        self._stop()
        for sock in callers:
            self.assertTrue(self._hung_up(sock))

    def test_with_a_logged_in_ssh_caller(self):
        import asyncssh

        async def scenario():
            conn = await asyncssh.connect(
                '127.0.0.1', self.ports['SSH'], username='nobody1',
                password='wrong-password', known_hosts=None, client_keys=[],
                config=[])
            shell = await conn.create_process(term_type='ansi', encoding=None)
            second = await conn.create_process(term_type='ansi', encoding=None)
            await asyncio.wait_for(shell.stdout.read(1), 20)
            await asyncio.wait_for(second.stdout.read(1), 20)
            await asyncio.get_running_loop().run_in_executor(None, self._stop)
            await asyncio.wait_for(conn.wait_closed(), 10)
        asyncio.run(scenario())


class WorkerServiceStopTests(ServiceStopTests):
    WORKERS = '2'


class EndSessionsTests(unittest.IsolatedAsyncioTestCase):
    async def test_a_stuck_connection_is_cut_and_never_waited_for_forever(self):
        stuck, polite = mock.Mock(), mock.Mock()
        active = {stuck, polite}
        polite.close.side_effect = lambda: active.discard(polite)
        stuck.transport.abort.side_effect = lambda: active.discard(stuck)
        with mock.patch.object(stopping, 'SESSION_GRACE', 0.1):
            await asyncio.wait_for(stopping.end_sessions(active), 5)
        stuck.transport.abort.assert_called_once_with()
        polite.transport.abort.assert_not_called()

    async def test_a_session_that_ignores_even_that_is_reported_not_awaited(self):
        with mock.patch.object(stopping, 'SESSION_GRACE', 0.05), \
                mock.patch.object(stopping, 'ABORT_GRACE', 0.05), \
                self.assertLogs(stopping.logger, 'WARNING'):
            await asyncio.wait_for(stopping.end_sessions({mock.Mock()}), 5)

    async def test_doors_that_are_saving_are_waited_for(self):
        from anetbbs.games import door_runner
        saved = threading.Event()

        def save():
            time.sleep(0.4)
            saved.set()
        threading.Thread(target=save, name='door-exit-7', daemon=True).start()
        self.assertEqual(door_runner.doors_ending(), 1)
        await stopping.wait_for_doors()
        self.assertTrue(saved.is_set())

    async def test_a_door_that_never_exits_is_not_waited_for_forever(self):
        from anetbbs.games import door_runner
        release = threading.Event()
        t = threading.Thread(target=release.wait, name='door-exit-8', daemon=True)
        t.start()
        self.assertEqual(door_runner.doors_ending(), 1)
        try:
            with mock.patch.object(stopping, 'DOOR_GRACE', 0.1), \
                    self.assertLogs(stopping.logger, 'WARNING'):
                await asyncio.wait_for(stopping.wait_for_doors(), 5)
        finally:
            release.set()
            t.join()


if __name__ == '__main__':
    unittest.main()
