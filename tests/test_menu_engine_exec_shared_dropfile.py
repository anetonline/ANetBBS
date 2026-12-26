"""Menu 'exec' actions share the door drop file code (door audit C6).

_act_exec had its own copy: three drop file types only, written into
temp/node<slot> (which door games also use, numbered per game, so the
two could overwrite each other's file), none of the door environment
variables, never cleaned up, and the program killed at once on hangup.
It now uses write_drop_file() for every type, a private folder of its
own that goes when the program exits, the door environment, and the
door hangup grace.

Uses a fake create_subprocess_shell, as the sibling exec tests do (a
real child under the test's systemd-run scope is unreliable to reap).
"""
import asyncio
import os
import stat
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))


class _Stdin:
    def __init__(self):
        self.closed = False

    def write(self, data):
        pass

    async def drain(self):
        pass

    def close(self):
        self.closed = True


class _Stdout:
    async def read(self, n=1024):
        return b''


class _Proc:
    def __init__(self, exit_on_eof):
        self.returncode = None if not exit_on_eof else None
        self.exit_on_eof = exit_on_eof
        self.stdin = _Stdin()
        self.stdout = _Stdout()
        self.killed = False

    def kill(self):
        self.killed = True
        self.returncode = -9

    def terminate(self):
        if self.returncode is None:
            self.returncode = -15

    async def wait(self):
        while self.returncode is None:
            if self.exit_on_eof and self.stdin.closed:
                self.returncode = 0
                break
            await asyncio.sleep(0.01)
        return self.returncode


class _Session:
    def __init__(self, hang_up=False):
        self.user = {'is_admin': True, 'id': 1, 'username': 'sysop',
                     'email': 's@example.com'}
        self.writes = []
        self.hang_up = hang_up

    async def write(self, text):
        self.writes.append(text)

    async def read_raw(self, n=64):
        from anetbbs.core.session import CarrierLost
        if self.hang_up:
            raise CarrierLost('gone')
        await asyncio.sleep(3600)


class _UI:
    def __init__(self, session):
        self.session = session


class ExecSharedDropfileTests(unittest.TestCase):
    def setUp(self):
        self.root = tempfile.mkdtemp()
        os.environ['FLASK_ENV'] = 'testing'

    def _run(self, args, proc, hang_up=False, grace=5):
        from anetbbs.features import menu_engine
        seen = {}

        async def _fake_shell(cmd, **kw):
            seen['cmd'] = cmd
            seen['env'] = kw.get('env')
            # What is on disk while the program runs.
            folders = [os.path.join(self.root, d) for d in os.listdir(self.root)
                       if d.startswith('e')]
            seen['folders'] = folders
            seen['files'] = {f: open(os.path.join(d, f), encoding='utf-8',
                                     errors='replace', newline='').read()
                             for d in folders for f in os.listdir(d)}
            seen['modes'] = [stat.S_IMODE(os.stat(d).st_mode) for d in folders]
            if not hang_up:
                proc.returncode = 0
            return proc

        async def _go():
            await asyncio.wait_for(
                menu_engine._act_exec(_UI(_Session(hang_up)), args), timeout=10)

        with patch('anetbbs.games.node_paths.temp_root', return_value=self.root), \
                patch('asyncio.create_subprocess_shell', _fake_shell), \
                patch('anetbbs.core.time_budget.compute_remaining_minutes',
                      return_value=30), \
                patch('anetbbs.games.win_door.DOOR_EXIT_GRACE_SECONDS', grace):
            asyncio.run(_go())
        return seen

    def test_any_drop_type_in_a_private_folder_that_is_removed(self):
        seen = self._run('{"cmd": "prog {dropdir}", "dropfile": "bbsdev.drp"}',
                         _Proc(False))
        self.assertEqual(len(seen['folders']), 1)
        folder = seen['folders'][0]
        self.assertEqual(seen['modes'], [0o700])
        self.assertIn('BBSDEV.DRP', seen['files'])
        self.assertEqual(seen['files']['BBSDEV.DRP'].splitlines()[:2], ['1.0', 'stdio'], repr(seen['files']['BBSDEV.DRP'][:40]))
        self.assertIn(folder, seen['cmd'])
        self.assertEqual(seen['env']['BBSDEV_DRP'],
                         os.path.join(folder, 'BBSDEV.DRP'))
        self.assertEqual(seen['env']['BBS_USERNAME'], 'sysop')
        self.assertEqual(seen['env']['SBBSNNUM'], '1')
        self.assertEqual(seen['env']['BBS_TIME_LEFT'], '30')
        self.assertFalse(os.path.exists(folder), 'drop folder left behind')

    def test_chain_txt_now_supported(self):
        seen = self._run('{"cmd": "prog", "dropfile": "chain.txt"}', _Proc(False))
        self.assertIn('CHAIN.TXT', seen['files'])
        self.assertNotIn('BBSDEV_DRP', seen['env'])

    def test_no_dropfile_no_folder(self):
        seen = self._run('prog', _Proc(False))
        self.assertEqual(seen['folders'], [])
        self.assertEqual(seen['env']['BBS_USERNAME'], 'sysop')

    def test_hangup_gives_the_program_end_of_input_and_time_to_exit(self):
        proc = _Proc(exit_on_eof=True)
        self._run('{"cmd": "prog", "dropfile": "door.sys"}', proc, hang_up=True)
        self.assertTrue(proc.stdin.closed)
        self.assertFalse(proc.killed, 'killed though it exited on end of input')

    def test_hangup_kills_a_program_that_ignores_it_after_the_grace(self):
        proc = _Proc(exit_on_eof=False)
        self._run('prog', proc, hang_up=True, grace=0.2)
        self.assertTrue(proc.killed)


if __name__ == '__main__':
    unittest.main()
