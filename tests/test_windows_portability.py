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

REPO = Path(__file__).resolve().parent.parent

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


class FtpAreaTreeTests(unittest.TestCase):
    """The FTP root links each file area's folder in. On Windows the
    service may not create symlinks (WinError 1314), so no area showed up
    over FTP; there it uses directory junctions."""

    def test_tree_links_areas_and_rebuild_keeps_files(self):
        from types import SimpleNamespace
        from anetbbs.ftp.server import _build_symlink_tree, _is_area_link
        with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as d:
            store = os.path.join(d, 'files', 'test')
            os.makedirs(store)
            with open(os.path.join(store, 'hello.txt'), 'w') as f:
                f.write('hi')
            area = SimpleNamespace(tag='ANN.FILES.TEST', storage_path=store,
                                   is_active=True, is_sysop_only=False)
            root = os.path.join(d, 'ftp_root', 'users')
            self.assertEqual(_build_symlink_tree(root, [area], mode='user'), 1)
            link = os.path.join(root, 'ANN.FILES.TEST')
            self.assertTrue(_is_area_link(link))
            self.assertEqual(os.listdir(link), ['hello.txt'])
            # A rebuild drops the old link, never the area's files.
            self.assertEqual(_build_symlink_tree(root, [area], mode='user'), 1)
            self.assertTrue(os.path.isfile(os.path.join(store, 'hello.txt')))
            self.assertEqual(_build_symlink_tree(root, [], mode='user'), 0)
            self.assertFalse(os.path.exists(link))
            self.assertTrue(os.path.isfile(os.path.join(store, 'hello.txt')))


class ConfigToolOverSshOnWindowsTests(unittest.TestCase):
    """anetbbs-cfg is curses; on Windows curses draws through the console
    API, which can't reach a remote caller (a sysop saw only a blank
    screen). Over SSH on Windows the menu explains where to run it
    instead of starting it."""

    def test_windows_explains_instead_of_launching(self):
        import types
        from anetbbs.features import bbs_ui
        written = []

        class _Session:
            presence = types.SimpleNamespace(protocol='ssh')
            async def write(self, text):
                written.append(text)
            async def read_line(self, prompt=''):
                return ''
        ui = types.SimpleNamespace(session=_Session())
        with mock.patch.object(bbs_ui.os, 'name', 'nt'), \
                mock.patch('anetbbs.games.door_runner.play_door_game_telnet') as play:
            asyncio.run(bbs_ui._sysop_cfg_tool(ui))
        play.assert_not_called()
        self.assertIn('runs on the server itself', ''.join(written))


class SynchronetShimEncodingTests(unittest.TestCase):
    """The Synchronet JS shim holds non-ASCII text (arrows, box drawing).
    Written with Windows' default code page (cp1252) it failed with
    "'charmap' codec can't encode character", so no JS door could start."""

    def test_compat_script_is_written_as_utf8(self):
        from types import SimpleNamespace
        from anetbbs.games.synchronet_compat import write_compat_script
        game = SimpleNamespace(slug='t', name='T', synchronet_script_path='t.js',
                               synchronet_exec_dir=None, msgbase_area_id=None,
                               working_directory=None, id=1)
        path = write_compat_script(game, {'username': 'u', 'id': 1}, 1, 'BBS')
        try:
            text = Path(path).read_text(encoding='utf-8')
            self.assertIn('\u2192', text)   # the character that failed
        finally:
            os.unlink(path)

    def test_combined_door_script_is_written_as_utf8(self):
        src = (REPO / 'anetbbs' / 'games' / 'door_runner.py').read_text(encoding='utf-8')
        call = re.search(r"NamedTemporaryFile\(mode='w', suffix='_synchronet_run\.js',[^)]*\)", src)
        self.assertIsNotNone(call)
        self.assertIn("encoding='utf-8'", call.group(0))
        self.assertIn("open(compat_path, 'r', encoding='utf-8')", src)


class SynchronetShimPipeStdioTests(unittest.TestCase):
    """On Windows a JS door's stdin/stdout are pipes, not a terminal.
    Node wrote to the pipe in the background, so a screen queued before a
    blocking key read never reached the caller (LORD sat on a blank
    screen), and stty-based timed reads don't exist. ANETBBS_PIPE_STDIO=1
    selects the Windows path on any platform."""

    DOOR = (
        'console.print("hello from door\\r\\n");\n'
        'var k = console.getkey();\n'
        'console.print("got " + k + "\\r\\n");\n'
        'var t0 = Date.now();\n'
        'var k2 = console.inkey(0, 700);\n'
        'console.print("timeout [" + k2 + "] " + (Date.now() - t0 >= 600) + "\\r\\n");\n'
        'var k3 = console.inkey(0, 5000);\n'
        'console.print("then [" + k3 + "]\\r\\n");\n'
        'js.on_exit("console.print(\'hook\\\\r\\\\n\')");\n'
        'exit(3);\n'
        'console.print("NOT REACHED\\r\\n");\n'
    )

    HARNESS = (
        'import os, subprocess, sys, threading, time\n'
        'node, run = sys.argv[1], sys.argv[2]\n'
        'p = subprocess.Popen([node, run], stdin=subprocess.PIPE, stdout=subprocess.PIPE,\n'
        '                     stderr=subprocess.DEVNULL, bufsize=0)\n'
        'out = bytearray()\n'
        'def reader():\n'
        '    while True:\n'
        '        data = os.read(p.stdout.fileno(), 4096)\n'
        '        if not data:\n'
        '            return\n'
        '        out.extend(data)\n'
        't = threading.Thread(target=reader, daemon=True); t.start()\n'
        'deadline = time.time() + 20\n'
        'while b"hello from door" not in out and time.time() < deadline:\n'
        '    time.sleep(0.05)\n'
        '# The screen must arrive while the door waits for a key.\n'
        'if b"hello from door" not in out:\n'
        '    p.kill(); sys.exit("no screen before the first key")\n'
        'p.stdin.write(b"Q"); p.stdin.flush()\n'
        'time.sleep(2)\n'
        'p.stdin.write(b"Z"); p.stdin.flush()\n'
        'try:\n'
        '    p.wait(20)   # exit() must end the door despite the blocked reader\n'
        'except subprocess.TimeoutExpired:\n'
        '    p.kill(); sys.exit("door did not exit")\n'
        't.join(5)\n'
        'sys.stdout.buffer.write(bytes(out))\n'
    )

    def test_pipe_io_prompt_timeout_and_exit(self):
        import shutil, subprocess, sys, json
        from types import SimpleNamespace
        node = shutil.which('node')
        if not node:
            self.skipTest('Node.js not installed')
        from anetbbs.games.synchronet_compat import write_compat_script
        with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as d:
            door = os.path.join(d, 'door.js')
            with open(door, 'w', encoding='utf-8') as f:
                f.write(self.DOOR)
            game = SimpleNamespace(slug='t', name='T', synchronet_script_path=door,
                                   synchronet_exec_dir=d, msgbase_area_id=None,
                                   working_directory=None, id=1)
            compat_path = write_compat_script(game, {'username': 'u', 'id': 1}, 1, 'BBS')
            try:
                with open(compat_path, encoding='utf-8') as f:
                    compat = f.read().split('// === Execute the actual game ===')[0]
            finally:
                os.unlink(compat_path)
            run = os.path.join(d, 'run.js')
            with open(run, 'w', encoding='utf-8') as f:
                f.write(compat + '\nload(' + json.dumps(door) + ');\n')
            # Drive it from a clean child Python: once a test has imported
            # anetbbs.web_app, eventlet has patched threads and pipes in
            # this process, which breaks this harness (not the door).
            harness = os.path.join(d, 'harness.py')
            with open(harness, 'w', encoding='utf-8') as f:
                f.write(self.HARNESS)
            env = dict(os.environ, ANETBBS_PIPE_STDIO='1')
            # Output to files, not pipes: pipes hang under eventlet on Windows.
            out_path, err_path = os.path.join(d, 'out.bin'), os.path.join(d, 'err.txt')
            with open(out_path, 'wb') as fo, open(err_path, 'wb') as fe:
                code = subprocess.call([sys.executable, harness, node, run], cwd=d, env=env,
                                       stdin=subprocess.DEVNULL, stdout=fo, stderr=fe,
                                       timeout=90)
            with open(err_path, 'rb') as f:
                self.assertEqual(code, 0, f.read().decode('utf-8', 'replace'))
            with open(out_path, 'rb') as f:
                out = f.read()
            text = bytes(out).decode('cp437')
            self.assertIn('got Q', text)
            self.assertIn('timeout [] true', text)
            self.assertIn('then [Z]', text)
            self.assertIn('hook', text)
            self.assertNotIn('NOT REACHED', text)

    def test_opt_out_keeps_the_exit_code(self):
        """ANETBBS_PIPE_STDIO=0 (headless TW2 maintenance): Node's own exit,
        so the exit code reaches the caller. With the pipe layer, Windows
        reported 1 for a clean exit(0) and the maintenance looked failed."""
        import shutil, subprocess
        from types import SimpleNamespace
        node = shutil.which('node')
        if not node:
            self.skipTest('Node.js not installed')
        from anetbbs.games.synchronet_compat import write_compat_script
        with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as d:
            door = os.path.join(d, 'door.js')
            with open(door, 'w', encoding='utf-8') as f:
                f.write('// headless\n')
            game = SimpleNamespace(slug='t', name='T', synchronet_script_path=door,
                                   synchronet_exec_dir=d, msgbase_area_id=None,
                                   working_directory=None, id=1)
            compat_path = write_compat_script(game, {'username': 'u', 'id': 1}, 1, 'BBS')
            try:
                with open(compat_path, encoding='utf-8') as f:
                    compat = f.read().split('// === Execute the actual game ===')[0]
            finally:
                os.unlink(compat_path)
            run = os.path.join(d, 'run.js')
            with open(run, 'w', encoding='utf-8') as f:
                f.write(compat + '\nprocess.exit(7);\n')
            env = dict(os.environ, ANETBBS_PIPE_STDIO='0')
            with open(os.path.join(d, 'out.txt'), 'wb') as fo:
                code = subprocess.call([node, run], cwd=d, env=env, stdin=subprocess.DEVNULL,
                                       stdout=fo, stderr=subprocess.STDOUT, timeout=60)
            self.assertEqual(code, 7)


@unittest.skipUnless(os.name == 'nt', 'Windows door launching')
class WindowsStdioRelayTests(unittest.TestCase):
    """win_stdio_door.py: a stdin/stdout door behind the DOOR32 socket."""

    CHILD = (
        'import sys\n'
        'sys.stdout.buffer.write(b"line1\\nline2\\r\\n"); sys.stdout.flush()\n'
        'data = sys.stdin.buffer.read(1)\n'
        'if data == b"w":\n'
        '    import time; time.sleep(60)\n'
        'sys.stdout.buffer.write(b"got " + data); sys.stdout.flush()\n'
    )

    def _start(self, onlcr):
        import sys, threading
        from anetbbs.games.door_runner import _windows_stdio_relay
        from anetbbs.games.win_door import (make_passthru_pair, spawn_door,
                                            socket_reader, process_watcher)
        bbs, door = make_passthru_pair()
        cmd = _windows_stdio_relay([sys.executable, '-c', self.CHILD], door.fileno(), onlcr)
        env = dict(os.environ)
        env['PYTHONPATH'] = str(REPO)
        proc, job = spawn_door(cmd, str(REPO), env, door)
        door.close()
        out, ended, done = [], threading.Event(), threading.Event()
        threading.Thread(target=socket_reader, args=(1, bbs, out.append, ended.set, done),
                         daemon=True).start()
        threading.Thread(target=process_watcher, args=(1, proc, bbs, ended.set, done),
                         daemon=True).start()
        return bbs, proc, job, out, ended

    def test_output_input_and_onlcr(self):
        bbs, proc, job, out, ended = self._start(onlcr=True)
        time.sleep(2)
        bbs.sendall(b'Q')
        self.assertTrue(ended.wait(20))
        # Bare \n becomes \r\n (as a Linux terminal does); \r\n stays as
        # ONLCR leaves it (\r\r\n), and keystrokes reach the door raw.
        self.assertEqual(b''.join(out), b'line1\r\nline2\r\r\ngot Q')
        job.close()
        bbs.close()

    def test_bytes_pass_through_untouched_without_onlcr(self):
        bbs, proc, job, out, ended = self._start(onlcr=False)
        time.sleep(2)
        bbs.sendall(b'Q')
        self.assertTrue(ended.wait(20))
        self.assertEqual(b''.join(out), b'line1\nline2\r\ngot Q')
        job.close()
        bbs.close()

    def test_hangup_ends_the_door(self):
        import psutil
        from anetbbs.games.win_door import WinDoorSession
        bbs, proc, job, out, ended = self._start(onlcr=False)
        time.sleep(2)
        bbs.sendall(b'w')
        time.sleep(1)
        kids = psutil.Process(proc.pid).children(recursive=True)
        self.assertTrue(kids)   # the door under the relay
        sess = WinDoorSession(1, proc, job, bbs)
        with mock.patch('anetbbs.games.win_door.DOOR_EXIT_GRACE_SECONDS', 2.0):
            sess.close()
            self.assertTrue(ended.wait(10))
            self.assertTrue(sess.exited.wait(15))
        gone, alive = psutil.wait_procs(kids, timeout=10)
        self.assertEqual(alive, [])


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
        'if data in (b"save", b"sync"):\n'
        '    s.sendall(b"saving" if data == b"save" else b"syncing")\n'
        '    while s.recv(64):\n'
        '        pass\n'
        '    if data == b"save":\n'
        '        time.sleep(1)\n'
        '        open(sys.argv[2], "w").write("saved after hang-up")\n'
        '    else:\n'
        '        subprocess.Popen([sys.executable, "-c", "import sys, time; time.sleep(2); '
        'open(sys.argv[1], \'w\').write(\'synced\')", sys.argv[2]])\n'
        '    sys.exit(0)\n'
        's.sendall(b"got " + data)\n'
    )

    def _start(self, *extra):
        import sys, threading
        from anetbbs.games.win_door import (make_passthru_pair, spawn_door,
                                            socket_reader, process_watcher)
        bbs, door = make_passthru_pair()
        proc, job = spawn_door([sys.executable, '-c', self.CHILD, str(door.fileno()), *extra],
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
        sess = WinDoorSession(1, proc, job, bbs)
        # This door ignores the hang-up, so it is ended after the grace period.
        with mock.patch('anetbbs.games.win_door.DOOR_EXIT_GRACE_SECONDS', 2.0):
            sess.close()
            self.assertTrue(sess.exited.wait(15))
        self.assertTrue(ended.wait(10))
        gone, alive = psutil.wait_procs(kids, timeout=10)
        self.assertEqual(alive, [])

    def test_hangup_lets_the_door_save_before_it_exits(self):
        # Like an OpenDoors door: on carrier loss it saves, then exits.
        from anetbbs.games.win_door import WinDoorSession
        saved = os.path.join(self._tmpdir(), 'saved.txt')
        bbs, proc, job, out, ended = self._start(saved)
        time.sleep(1.5)
        bbs.sendall(b'save')
        deadline = time.time() + 20
        while b'saving' not in b''.join(out) and time.time() < deadline:
            time.sleep(0.1)
        sess = WinDoorSession(1, proc, job, bbs)
        sess.close()
        self.assertTrue(sess.exited.wait(15))
        self.assertEqual(proc.wait(5), 0)   # exited by itself, not killed
        with open(saved) as fh:
            self.assertEqual(fh.read(), 'saved after hang-up')

    def test_background_child_finishes_after_hangup(self):
        # A door that starts a background sync on exit (ANetPRISM --sync).
        from anetbbs.games.win_door import WinDoorSession
        synced = os.path.join(self._tmpdir(), 'synced.txt')
        bbs, proc, job, out, ended = self._start(synced)
        time.sleep(1.5)
        bbs.sendall(b'sync')
        deadline = time.time() + 20
        while b'syncing' not in b''.join(out) and time.time() < deadline:
            time.sleep(0.1)
        sess = WinDoorSession(1, proc, job, bbs)
        sess.close()
        self.assertTrue(sess.exited.wait(15))
        deadline = time.time() + 15
        while not os.path.exists(synced) and time.time() < deadline:
            time.sleep(0.1)
        time.sleep(0.5)
        with open(synced) as fh:
            self.assertEqual(fh.read(), 'synced')

    def _tmpdir(self):
        import tempfile
        d = tempfile.TemporaryDirectory()
        self.addCleanup(d.cleanup)
        return d.name


if __name__ == '__main__':
    unittest.main()


class DefenderUploadScanTests(unittest.TestCase):
    """Windows: with no CLAMSCAN_PATH, uploads are scanned by Defender."""

    def _run(self, code, out=''):
        import subprocess
        from unittest import mock
        from anetbbs.features import virus_scan as vs
        with tempfile.NamedTemporaryFile(delete=False) as f:
            f.write(b'data')
        self.addCleanup(os.unlink, f.name)
        done = subprocess.CompletedProcess([], code, stdout=out, stderr='')
        env = {k: v for k, v in os.environ.items() if k != 'CLAMSCAN_PATH'}
        with mock.patch.object(vs.os, 'name', 'nt'), \
                mock.patch.dict(vs.os.environ, env, clear=True), \
                mock.patch.object(vs, '_defender_path', return_value='MpCmdRun.exe'), \
                mock.patch.object(vs.subprocess, 'run', return_value=done) as run:
            result = vs.scan_path(f.name, timeout=5)
        self.assertEqual(run.call_args[0][0][:2], ['MpCmdRun.exe', '-Scan'])
        self.assertIn('-DisableRemediation', run.call_args[0][0])
        return result

    def test_clean(self):
        r = self._run(0, 'Scanning x found no threats.\n')
        self.assertFalse(r.infected)
        self.assertEqual(r.message, 'clean')

    def test_threat_name_is_reported(self):
        r = self._run(2, 'Scanning x found 1 threats.\n'
                         'Threat                  : Virus:DOS/EICAR_Test_File\n'
                         'Resources               : 1 total\n')
        self.assertTrue(r.infected)
        self.assertEqual(r.signature, 'Virus:DOS/EICAR_Test_File')

    def test_error_lets_the_file_through(self):
        r = self._run(1)
        self.assertFalse(r.infected)


class SysopConsoleOnWindowsTests(unittest.TestCase):
    """Admin -> Console host commands have Windows forms."""

    def setUp(self):
        from anetbbs.web.admin import _windows_console_command
        self.run_cmd = lambda c: _windows_console_command(c, c.lower())

    def test_tail_only_reads_program_logs(self):
        for bad in ('../.env', 'C:\\Windows\\win.ini', '/var/log/syslog'):
            self.assertTrue(self.run_cmd('tail ' + bad).startswith('tail: one of'))

    def test_uptime_and_journalctl(self):
        self.assertTrue(self.run_cmd('uptime').startswith('up '))
        self.assertIn('not on Windows', self.run_cmd('journalctl anetbbs-web'))

    def test_other_commands_fall_through(self):
        self.assertIsNone(self.run_cmd('whoison'))


def _console_addon_present():
    import importlib.util
    return importlib.util.find_spec('anetbbs.addons.console') is not None


# The add-on source is excluded from the Docker image (.dockerignore), like
# tests/test_console_addon_data.py; the checkout and Windows CI have it.
@unittest.skipUnless(_console_addon_present(), 'Console add-on not installed')
class ConsoleAddonServicesOnWindowsTests(unittest.TestCase):
    """The Console add-on's Services tab reads the supervisor on Windows."""

    def setUp(self):
        # Import the Windows service modules before os.name is patched:
        # programs.py builds a pathlib path at import time, and a first
        # import under os.name == 'nt' makes a WindowsPath, which Linux
        # can't create (the result then depended on test order).
        import importlib
        for name in ('anetbbs.winsvc.client', 'anetbbs.winsvc.programs'):
            importlib.import_module(name)

    def test_rows_come_from_the_supervisor(self):
        from anetbbs.addons.console import data
        status = {'ok': True, 'programs': [
            {'name': 'web', 'description': 'Web site and admin', 'state': 'RUNNING',
             'pid': None, 'started_at': None},
            {'name': 'mail', 'description': 'Internet mail', 'state': 'STOPPED',
             'pid': None, 'started_at': None}]}
        with mock.patch.object(data.os, 'name', 'nt'), \
                mock.patch('anetbbs.winsvc.client.call', return_value=status):
            rows, msg = data.list_services()
        self.assertIsNone(msg)
        self.assertEqual([(r['unit'], r['active']) for r in rows],
                         [('web', 'active'), ('mail', 'inactive')])

    def test_log_names_are_checked(self):
        from anetbbs.addons.console import data
        with mock.patch.object(data.os, 'name', 'nt'):
            self.assertEqual(data.service_journal('..'), ['Invalid program name.'])


class FirewallAddonSwitchTests(unittest.TestCase):
    """Admin -> Add-ons switches the Enhanced Client on in a data-directory
    file, not .env; the firewall rule must follow that switch too."""

    def test_switch_file_opens_the_enhanced_port(self):
        from anetbbs.winsvc import setup as S
        with tempfile.TemporaryDirectory() as d:
            env = {'DATA_DIR': d}
            labels = lambda: [r[0] for r in S.firewall_rules(
                env, ['terminal'], S._switched_on(d, env))]
            self.assertNotIn('Enhanced', labels())
            with open(os.path.join(d, 'enhanced-client.json'), 'w') as f:
                f.write('{"enabled": true}')
            self.assertIn('Enhanced', labels())
            with open(os.path.join(d, 'enhanced-client.json'), 'w') as f:
                f.write('{"enabled": false}')
            self.assertNotIn('Enhanced', labels())


class BridgeConfigByteOrderMarkTests(unittest.TestCase):
    """mrc/bridge/config.json saved by a Windows editor starts with a UTF-8
    byte-order mark; the bridge must still read it."""

    def test_bom_config_loads(self):
        from mrc.bridge import main as bridge
        with tempfile.NamedTemporaryFile('wb', suffix='.json', delete=False) as f:
            f.write(b'\xef\xbb\xbf{"mrc_host": "127.0.0.1", "mrc_port": 5001}')
        self.addCleanup(os.unlink, f.name)
        self.assertEqual(bridge._load_config(f.name)['mrc_port'], 5001)


class MrcFlagFollowsBridgeTests(unittest.TestCase):
    """Turning the MRC bridge program on after install must also turn on
    MRC_BRIDGE_ENABLED, which the terminal and web programs check."""

    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.dir = self._tmp.name
        os.makedirs(os.path.join(self.dir, 'data'))
        with open(os.path.join(self.dir, '.env'), 'w', encoding='utf-8') as f:
            f.write('﻿# settings\nBBS_NAME=X\nMRC_BRIDGE_ENABLED=false\n')

    def tearDown(self):
        self._tmp.cleanup()

    def test_set_env_value_replaces_and_appends(self):
        from anetbbs.winsvc import setup as S
        S.set_env_value(self.dir, 'MRC_BRIDGE_ENABLED', 'true')
        S.set_env_value(self.dir, 'NEW_KEY', '1')
        env = S.read_env(self.dir)
        self.assertEqual(env['MRC_BRIDGE_ENABLED'], 'true')
        self.assertEqual(env['NEW_KEY'], '1')
        self.assertEqual(env['BBS_NAME'], 'X')

    def test_enabling_the_bridge_sets_the_flag_and_restarts_readers(self):
        from anetbbs.winsvc import setup as S
        from anetbbs.winsvc.supervisor import Supervisor
        sup = Supervisor(install_dir=self.dir, programs={
            'terminal': ['-c', 'pass'], 'web': ['-c', 'pass'], 'mrc-bridge': ['-c', 'pass']},
            enabled=[], write_state_file=False)
        restarted = []
        sup.restart_program = restarted.append
        sup.start_program = sup.stop_program = lambda n: None
        sup.programs['terminal'].want_running = True
        sup.set_enabled('mrc-bridge', True)
        self.assertEqual(S.read_env(self.dir)['MRC_BRIDGE_ENABLED'], 'true')
        self.assertEqual(restarted, ['terminal'])
        restarted.clear()
        sup.set_enabled('mrc-bridge', True)          # already in step: no restart
        self.assertEqual(restarted, [])
