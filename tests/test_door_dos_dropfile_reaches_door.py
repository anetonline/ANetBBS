"""A DOS door must be able to find its drop file and its COM port.

Found testing BBS Wordle's DOS build under DOSBox-X on Windows: the caller
saw a black screen. Three things stood between the door and the caller:

1. The GAP-style DOOR.SYS left line 1 blank. OpenDoors only treats a
   DOOR.SYS as GAP style when line 1 reads "COMn:" and takes the port from
   it; Synchronet writes "COM1:" there (src/sbbs3/xtrn_sec.cpp). With it
   blank, Wordle ran as a local session and never wrote to COM1 (verified
   in DOSBox-X: nothing reached the serial line; with COM1: it did).
2. Line 18 (time left in seconds) was blank, so Wordle reported the
   caller's time had expired.
3. `%f` in command_line_args expanded to the host's path of the drop file,
   which DOS can't see; inside DOSBox the per-node folder is E:.
"""
import os
import tempfile
import unittest
from types import SimpleNamespace
from unittest import mock

from anetbbs.games import dropfile
from anetbbs.games.door_runner import _build_dos_command, _to_dos_drive


def _user():
    return SimpleNamespace(username='StingRay', is_admin=True, login_count=3,
                           last_login=None, id=7)


def _lines(minutes=60):
    return dropfile.generate_door_sys_gap(_user(), 1, minutes_remaining=minutes).split('\r\n')


class GapDoorSysTests(unittest.TestCase):
    def test_line_1_names_com1_as_opendoors_requires(self):
        line1 = _lines()[0]
        self.assertEqual(line1, 'COM1:')
        # ODInEx1.c: szIFTemp[0..2] == "COM" and szIFTemp[4] == ':'
        self.assertEqual(line1[:3], 'COM')
        self.assertEqual(line1[4], ':')
        self.assertEqual(ord(line1[3]) - ord('1'), 0)   # od_control.port 0 = COM1

    def test_time_left_in_seconds_and_minutes(self):
        lines = _lines(45)
        self.assertEqual(lines[17], str(45 * 60))   # line 18
        self.assertEqual(lines[18], '45')           # line 19

    def test_flags_and_fields_synchronet_fills(self):
        lines = _lines()
        self.assertEqual(lines[2], '8')                       # 3: data bits
        self.assertEqual(lines[5:9], ['Y', 'Y', 'Y', 'N'])    # 6-9
        self.assertEqual(lines[21], 'N')                      # 22: expert
        self.assertEqual(lines[23], '0')                      # 24: conference
        self.assertRegex(lines[16], r'^\d\d/\d\d/\d\d$')      # 17: MM/DD/YY
        self.assertEqual(lines[9], 'StingRay')                # 10: user name


class DosDrivePathTests(unittest.TestCase):
    def test_drop_file_path_maps_to_e(self):
        self.assertEqual(_to_dos_drive('-D/x/temp/node1/DOOR.SYS', '/x/temp/node1/', 'E:'),
                         '-DE:\\DOOR.SYS')
        self.assertEqual(_to_dos_drive('-D /x/temp/node1/door.sys -N1', '/x/temp/node1', 'E:'),
                         '-D E:\\door.sys -N1')

    def test_other_node_folders_are_left_alone(self):
        self.assertEqual(_to_dos_drive('-D/x/temp/node10/DOOR.SYS', '/x/temp/node1', 'E:'),
                         '-D/x/temp/node10/DOOR.SYS')

    @unittest.skipIf(os.name == 'nt', 'uses a shell script as a stand-in DOSBox')
    def test_builder_passes_the_dos_path_to_the_door(self):
        with tempfile.TemporaryDirectory() as d:
            game_dir = os.path.join(d, 'wordle')
            node = os.path.join(d, 'temp', 'node1') + os.sep
            os.makedirs(game_dir)
            os.makedirs(node)
            exe = os.path.join(game_dir, 'WORDLE.EXE')
            open(exe, 'w').close()
            fake_dosbox = os.path.join(d, 'dosbox')
            with open(fake_dosbox, 'w') as f:
                f.write('#!/bin/sh\nexit 0\n')
            os.chmod(fake_dosbox, 0o755)
            game = SimpleNamespace(slug='wordle', executable_path=exe, working_directory=game_dir,
                                   command_line_args='-D%f')
            temp = []
            with mock.patch.dict(os.environ, {'DOSBOX_PATH': fake_dosbox}), \
                 mock.patch('anetbbs.games.node_paths.node_dir', return_value=node):
                cmd, _cwd = _build_dos_command(game, 1, game_dir,
                                               token_ctx={'%f': node + 'DOOR.SYS'},
                                               bridge_port=5000, temp_files_out=temp)
            try:
                conf = open(temp[0], encoding='utf-8').read()
            finally:
                for t in temp:
                    os.unlink(t)
            self.assertIn('WORDLE.EXE -DE:\\DOOR.SYS\n', conf)
            # Default BNU buffer dropped bytes of fast screen writes.
            self.assertIn('BNU /P1 /T=8192\n', conf)
            self.assertNotIn(node, conf.split('[autoexec]')[1].split('mount e')[0])


if __name__ == '__main__':
    unittest.main()
