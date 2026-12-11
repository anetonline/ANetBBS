"""Windows portability guards (Windows port, first pass).

Each test pins one problem found by running ANetBBS on a real Windows 10
x64 machine. They run on Linux too: most are static checks of the source
tree, so a change that would break Windows fails here, in the normal
suite, before anyone tries it on Windows.
"""
import asyncio
import logging
import os
import re
import tempfile
import time
import unittest
from pathlib import Path
from unittest import mock

_PKG = Path(__file__).resolve().parents[1] / 'anetbbs'


def _sources():
    for path in sorted(_PKG.rglob('*.py')):
        yield path, path.read_text(encoding='utf-8')


class NoEventletBrokenFdopenTests(unittest.TestCase):
    """eventlet.monkey_patch() swaps os.fdopen for a 'green pipe' that
    raises NotImplementedError for ordinary files on Windows. The web
    process (and anything importing web_app) is monkey-patched, so on
    Windows this made the first-run admin password file unwritable and a
    fresh install got no sysop account. Builtin open(fd, ...) is the same
    io.open call underneath and eventlet leaves it alone."""

    def test_no_os_fdopen_calls_in_package(self):
        offenders = []
        for path, text in _sources():
            for lineno, line in enumerate(text.splitlines(), 1):
                code = line.split('#', 1)[0]
                if re.search(r'\bos\.fdopen\s*\(', code):
                    offenders.append(f'{path.relative_to(_PKG.parent)}:{lineno}')
        self.assertEqual(offenders, [], 'use open(fd, ...) instead of os.fdopen(fd, ...)')


class NoModuleLevelFcntlImportTests(unittest.TestCase):
    """fcntl doesn't exist on Windows. A module-level `import fcntl` in
    anything the web app loads at startup crashed it there. File locking
    goes through anetbbs.features.file_lock, which picks flock or msvcrt.
    """

    # Modules that only ever run on Linux, or that guard the import.
    _ALLOWED = {
        'anetbbs/features/file_lock.py',  # the portable helper itself
    }

    def test_no_unguarded_fcntl_import(self):
        offenders = []
        for path, text in _sources():
            rel = path.relative_to(_PKG.parent).as_posix()
            if rel in self._ALLOWED:
                continue
            for lineno, line in enumerate(text.splitlines(), 1):
                if re.match(r'(import fcntl\b|from fcntl import)', line):
                    offenders.append(f'{rel}:{lineno}')
        self.assertEqual(offenders, [],
                         'use anetbbs.features.file_lock instead of a top-level fcntl import')


class FileLockTests(unittest.TestCase):
    def setUp(self):
        from anetbbs.features import file_lock
        self.file_lock = file_lock
        self.tmp = tempfile.TemporaryDirectory()
        self.path = os.path.join(self.tmp.name, 'x.lock')

    def tearDown(self):
        self.tmp.cleanup()

    def _open(self):
        return os.open(self.path, os.O_CREAT | os.O_RDWR, 0o600)

    def test_try_lock_is_exclusive_until_unlocked(self):
        a, b = self._open(), self._open()
        try:
            self.assertTrue(self.file_lock.try_lock_exclusive(a))
            self.assertFalse(self.file_lock.try_lock_exclusive(b))
            self.file_lock.unlock(a)
            self.assertTrue(self.file_lock.try_lock_exclusive(b))
            self.file_lock.unlock(b)
        finally:
            os.close(a)
            os.close(b)

    def test_lock_exclusive_waits_for_holder(self):
        a, b = self._open(), self._open()
        waits = []
        try:
            self.assertTrue(self.file_lock.try_lock_exclusive(a))

            def fake_wait():
                waits.append(1)
                self.file_lock.unlock(a)   # holder lets go while we wait

            with mock.patch.object(self.file_lock, '_wait', fake_wait):
                self.file_lock.lock_exclusive(b)
            self.assertEqual(len(waits), 1)
            self.file_lock.unlock(b)
        finally:
            os.close(a)
            os.close(b)


class ConsoleScriptPathTests(unittest.TestCase):
    """pip names console scripts `name.exe` on Windows. The bundled
    anetbbs-cfg door looked for the bare name and was never found."""

    def test_windows_gets_exe_suffix(self):
        from anetbbs import web_app
        with mock.patch.object(web_app.os, 'name', 'nt'):
            self.assertTrue(web_app._console_script_path('anetbbs-cfg').endswith('anetbbs-cfg.exe'))

    def test_posix_has_no_suffix(self):
        from anetbbs import web_app
        with mock.patch.object(web_app.os, 'name', 'posix'):
            self.assertTrue(web_app._console_script_path('anetbbs-cfg').endswith(os.sep + 'anetbbs-cfg'))


class HangupIsNotAnErrorTests(unittest.TestCase):
    """On Windows every normal caller hangup surfaced from wait_closed()
    as WinError 10053 (ConnectionAbortedError) and was logged at ERROR."""

    def _run(self, exc):
        from anetbbs import main

        class FakeWriter:
            transport = None
            def get_extra_info(self, _): return ('192.0.2.1', 1234)
            def is_closing(self): return False
            def close(self): pass
            async def wait_closed(self): raise exc

        class FakeSession:
            def __init__(self, *a, **k): pass
            async def start(self): pass

        server = main.BBSServer()
        with mock.patch.object(main, 'BBSSession', FakeSession), \
                mock.patch.object(main, 'ChatManager', mock.MagicMock()), \
                mock.patch.object(main.ServiceLocator, 'register'), \
                self.assertLogs(main.logger, level='DEBUG') as logs:
            asyncio.run(server.handle_connection(None, FakeWriter()))
        return logs.records

    def test_connection_aborted_logs_at_debug(self):
        recs = self._run(ConnectionAbortedError(10053, 'aborted'))
        self.assertTrue(any(r.levelno == logging.DEBUG and 'already closed' in r.getMessage()
                            for r in recs))
        self.assertFalse([r for r in recs if r.levelno >= logging.ERROR])

    def test_other_close_failures_still_log_error(self):
        recs = self._run(RuntimeError('boom'))
        self.assertTrue(any(r.levelno == logging.ERROR and 'Error closing connection' in r.getMessage()
                            for r in recs))


class WindowsCursesRequirementTests(unittest.TestCase):
    def test_windows_curses_is_windows_only(self):
        reqs = (_PKG.parent / 'requirements.txt').read_text().splitlines()
        lines = [l for l in reqs if l.startswith('windows-curses')]
        self.assertEqual(len(lines), 1)
        self.assertIn('sys_platform == "win32"', lines[0])


class DoorRunnerImportTests(unittest.TestCase):
    def test_pty_modules_only_imported_off_windows(self):
        text = (_PKG / 'games' / 'door_runner.py').read_text()
        for mod in ('pty', 'fcntl', 'termios'):
            self.assertNotRegex(text, rf'(?m)^import {mod}\b')
            self.assertRegex(text, rf'(?m)^if not IS_WINDOWS:\n(    import \w+\n)*    import {mod}\n')


class Door32HandleTests(unittest.TestCase):
    """DOOR32.SYS on Windows names the door's socket the way Synchronet
    does: comm type 2 on line 1, the socket handle on line 2."""

    def _write(self, **kw):
        import tempfile
        from types import SimpleNamespace
        from anetbbs.games.dropfile import write_drop_file
        with tempfile.TemporaryDirectory() as d:
            path = os.path.join(d, 'DOOR32.SYS')
            game = SimpleNamespace(drop_file_type='door32.sys', drop_file_path=path,
                                   game_type='door_native', slug='t', id=1)
            user = {'id': 7, 'username': 'Cyberwolf', 'is_admin': False}
            with mock.patch('anetbbs.games.dropfile.os.makedirs'):
                out = write_drop_file(user, game, 3, 45, 'Test BBS', **kw)
            with open(out, encoding='cp437') as f:
                return f.read().splitlines()

    def test_socket_handle_written(self):
        lines = self._write(comm_handle=1234)
        self.assertEqual(lines[:2], ['2', '1234'])

    def test_linux_default_is_stdio_convention(self):
        lines = self._write()
        self.assertEqual(lines[:2], ['2', '-1'])


class DoorEnvTests(unittest.TestCase):
    def test_env_goes_into_the_given_mapping_only(self):
        from types import SimpleNamespace
        from anetbbs.games.door_runner import _apply_door_env
        env = {}
        game = SimpleNamespace(slug='anetprism', id=4, drop_file_type='door32.sys',
                               synchronet_exec_dir=None)
        user = {'id': 7, 'username': 'Cyberwolf', 'is_admin': False, 'login_count': 9}
        before = dict(os.environ)
        with mock.patch('anetbbs.games.node_paths.door_data_dir', return_value='/x'):
            _apply_door_env(env, game, user, 3, 45, 'Test BBS', '/d/DOOR32.SYS')
        self.assertEqual(dict(os.environ), before)
        self.assertEqual(env['BBS_USERNAME'], 'Cyberwolf')
        self.assertEqual(env['BBS_NODE_NUMBER'], '3')
        self.assertEqual(env['BBS_TIME_LEFT'], '45')
        self.assertEqual(env['BBS_DOOR_DATA_DIR'], '/x')
        self.assertEqual(env['SBBS_NODE_NUM'], '3')


class PassthruPairTests(unittest.TestCase):
    def test_pair_carries_bytes_both_ways(self):
        from anetbbs.games.win_door import make_passthru_pair
        bbs, door = make_passthru_pair()
        try:
            self.assertTrue(door.get_inheritable())
            self.assertFalse(bbs.get_inheritable())
            bbs.sendall(b'\x1b[2Jkey')
            self.assertEqual(door.recv(64), b'\x1b[2Jkey')
            door.sendall(b'\xff\xdb screen')
            self.assertEqual(bbs.recv(64), b'\xff\xdb screen')
        finally:
            bbs.close()
            door.close()


class CrlfTextWriteTests(unittest.TestCase):
    """Files whose content already ends lines with \\r\\n must be opened
    with newline='': in text mode Windows turns each \\n into \\r\\n, so
    the file gets \\r\\r\\n (doors misread drop files, ANSI art breaks)."""

    ROOT = Path(__file__).resolve().parent.parent / 'anetbbs'
    # (module, function name or None for the whole module)
    TARGETS = [
        ('games/dropfile.py', None),
        ('web/ansi_editor.py', 'save_to_disk'),
        ('features/mrc_chat.py', '_download_chat_log'),
    ]

    @staticmethod
    def _text_writes(node):
        import ast
        for n in ast.walk(node):
            if not (isinstance(n, ast.Call) and getattr(n.func, 'id', None) == 'open'):
                continue
            mode = n.args[1].value if len(n.args) > 1 and isinstance(n.args[1], ast.Constant) else None
            for k in n.keywords:
                if k.arg == 'mode' and isinstance(k.value, ast.Constant):
                    mode = k.value.value
            if isinstance(mode, str) and any(c in mode for c in 'wa') and 'b' not in mode:
                yield n

    def test_crlf_writers_disable_newline_translation(self):
        import ast
        for rel, func in self.TARGETS:
            tree = ast.parse((self.ROOT / rel).read_text(encoding='utf-8'))
            scopes = [tree] if func is None else [
                n for n in ast.walk(tree)
                if isinstance(n, (ast.FunctionDef, ast.AsyncFunctionDef)) and n.name == func]
            self.assertTrue(scopes, f'{rel}: {func} not found')
            calls = [c for sc in scopes for c in self._text_writes(sc)]
            self.assertTrue(calls, f'{rel}: no text-mode write found')
            for c in calls:
                self.assertIn('newline', [k.arg for k in c.keywords],
                              f'{rel}:{c.lineno} text write without newline=')


class ListenPortTests(unittest.TestCase):
    """A server bind must refuse a port another program is listening on.
    On Windows SO_REUSEADDR allowed it, and a DOS door's bridge took the
    web server's port 5000."""

    def test_dos_bridge_skips_a_port_in_use(self):
        import socket
        from anetbbs.games.dos_bridge import DosBridge
        web = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        web.bind(('0.0.0.0', 0))
        web.listen(1)
        busy = web.getsockname()[1]
        bridge = DosBridge()
        try:
            with mock.patch.object(DosBridge, 'BASE_PORT', busy), \
                    mock.patch.object(DosBridge, 'MAX_PORT', busy + 20):
                port = bridge.start()
            self.assertNotEqual(port, busy)
        finally:
            bridge.stop()
            web.close()


@unittest.skipUnless(os.name == 'nt', 'Windows door launching')
class WindowsDoorLaunchTests(unittest.TestCase):
    """A real child process gets only the door socket, by handle number,
    and dies with its job."""

    CHILD = (
        'import socket, subprocess, sys, time\n'
        'h = int(sys.argv[1])\n'
        's = socket.socket(fileno=h)\n'
        's.sendall(b"hello from door ")\n'
        'data = s.recv(64)\n'
        'if data == b"stay":\n'
        '    subprocess.Popen([sys.executable, "-c", "import time; time.sleep(60)"])\n'
        '    s.sendall(b"staying")\n'
        '    time.sleep(60)\n'
        's.sendall(b"got " + data)\n'
    )

    def _start(self):
        import sys, threading
        from anetbbs.games.win_door import (make_passthru_pair, spawn_door,
                                            socket_reader, process_watcher)
        bbs, door = make_passthru_pair()
        proc, job = spawn_door([sys.executable, '-c', self.CHILD, str(door.fileno())],
                               os.getcwd(), dict(os.environ), door)
        door.close()
        out, ended, done = [], threading.Event(), threading.Event()
        threading.Thread(target=socket_reader, args=(1, bbs, out.append, ended.set, done),
                         daemon=True).start()
        threading.Thread(target=process_watcher, args=(1, proc, bbs, ended.set, done),
                         daemon=True).start()
        return bbs, proc, job, out, ended

    def test_door_talks_over_inherited_socket(self):
        bbs, proc, job, out, ended = self._start()
        time.sleep(1.5)
        bbs.sendall(b'Q')
        self.assertTrue(ended.wait(20))
        self.assertEqual(b''.join(out), b'hello from door got Q')
        self.assertEqual(proc.wait(5), 0)
        job.close()
        bbs.close()

    def test_closing_session_kills_door_and_its_children(self):
        import psutil
        from anetbbs.games.win_door import WinDoorSession
        bbs, proc, job, out, ended = self._start()
        time.sleep(1.5)
        bbs.sendall(b'stay')
        deadline = time.time() + 20
        while b'staying' not in b''.join(out) and time.time() < deadline:
            time.sleep(0.1)
        kids = psutil.Process(proc.pid).children(recursive=True)
        self.assertTrue(kids)
        WinDoorSession(1, proc, job, bbs).close()
        self.assertTrue(ended.wait(10))
        gone, alive = psutil.wait_procs(kids, timeout=10)
        self.assertEqual(alive, [])


if __name__ == '__main__':
    unittest.main()
