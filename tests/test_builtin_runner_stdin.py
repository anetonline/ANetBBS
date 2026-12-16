"""The built-in game runner must read keys from its stdin pipe.

On Windows its asyncio pipe reader failed (WinError 6: an os.pipe() can't
be read by the Windows event loop), so a game's first key read failed,
the menu took that as "quit", and the game exited behind its own menu --
pressing C in ANetCRAFT's menu did nothing from the web UI. This runs the
real runner with a tiny game, the way the web relay starts it."""
import os
import subprocess
import sys
import tempfile
import textwrap
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
RUNNER = ROOT / 'anetbbs' / 'games' / 'builtin_runner.py'

GAME = textwrap.dedent('''
    async def launch(session, username):
        await session.write('MENU\\r\\n')
        key = await session.read_raw(16)
        await session.write('GOT ' + key.decode() + '\\r\\n')
        line = await session.read_line('NAME? ')
        await session.write('HELLO ' + line + '\\r\\n')
''')


def _eventlet_patched():
    """True once another test file has imported anetbbs.web_app, which runs
    eventlet.monkey_patch(). os.read and threading are green then, and on
    Windows eventlet's hub can't wait on a pipe: the read below never
    returned and its kill timer never fired (the Windows CI job hit its
    time limit). The real web relay reads the runner from its own process,
    so the test runs in a clean child Python instead, like the supervisor
    tests in test_winsvc_supervisor.py."""
    try:
        import eventlet.patcher
    except ImportError:
        return False
    return eventlet.patcher.is_monkey_patched('thread')


class CleanInterpreterRun(unittest.TestCase):
    def test_runner_test_in_a_clean_python(self):
        if not _eventlet_patched():
            self.skipTest('this session is clean: the test below ran directly')
        r = subprocess.run([sys.executable, '-m', 'pytest', '-q', '-p', 'no:cacheprovider',
                            '-k', 'BuiltinRunnerStdinTests', __file__],
                           capture_output=True, text=True, timeout=300, cwd=str(ROOT))
        self.assertEqual(r.returncode, 0, r.stdout[-6000:] + r.stderr[-2000:])
        self.assertIn('1 passed', r.stdout)


class BuiltinRunnerStdinTests(unittest.TestCase):
    def setUp(self):
        if _eventlet_patched():
            self.skipTest('run in a clean Python by CleanInterpreterRun')

    def test_game_reads_keys_and_a_line(self):
        with tempfile.TemporaryDirectory() as tmp:
            Path(tmp, 'probe_game_mod.py').write_text(GAME, encoding='utf-8')
            env = dict(os.environ, PYTHONPATH=tmp, FLASK_ENV='testing',
                       BBS_USERNAME='probe')
            proc = subprocess.Popen(
                [sys.executable, str(RUNNER), 'probe_game_mod:launch'],
                stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                stderr=subprocess.PIPE, cwd=tmp, env=env)
            out = b''

            def read_until(marker):
                nonlocal out
                while marker not in out:
                    # os.read, not read1(): another test may have eventlet-patched
                    # subprocess, whose pipe objects have no read1().
                    chunk = os.read(proc.stdout.fileno(), 4096)
                    if not chunk:
                        break
                    out += chunk

            try:
                timer = __import__('threading').Timer(60, proc.kill)
                timer.start()
                read_until(b'MENU')
                proc.stdin.write(b'c'); proc.stdin.flush()
                read_until(b'NAME? ')
                proc.stdin.write(b'Ada\r'); proc.stdin.flush()
                read_until(b'HELLO Ada')
                proc.stdin.close()
                proc.wait(timeout=30)
                timer.cancel()
                err = proc.stderr.read()
            finally:
                if proc.poll() is None:
                    proc.kill()
            text = out.decode('cp437')
            self.assertIn('GOT c', text, err.decode('utf-8', 'replace')[-2000:])
            self.assertIn('HELLO Ada', text)
            self.assertEqual(proc.returncode, 0)


if __name__ == '__main__':
    unittest.main()
