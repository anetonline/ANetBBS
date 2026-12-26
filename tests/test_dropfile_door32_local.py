"""door32.sys.local: DOOR32.SYS comm type 0 / handle -1 (door audit B1).

OpenDoors 6.4+ parses DOOR32.SYS line 2 with ODParseOpenHandle, which
accepts digits only, so the type 2 / handle -1 stdio convention that
door32.sys writes for terminal doors makes such a door exit at start.
Type 0 skips the handle. Checked by hand against upstream OpenDoors
6.4.0's ex_diag on a raw PTY: 2/-1 -> "Unable to read door information
(drop) file."; 0/-1 -> starts, reads the caller's name and time.
door32.sys itself is unchanged: some Free Pascal kits rely on 2/-1.
"""
import os
import tempfile
import unittest
from types import SimpleNamespace

from anetbbs.games import dropfile

USER = {'id': 7, 'username': 'Bob Smith', 'is_admin': False}


def _write(dtype, game_type='door_native', comm_handle=None):
    d = tempfile.mkdtemp()
    game = SimpleNamespace(drop_file_type=dtype, drop_file_path=d + '/',
                           game_type=game_type)
    path = dropfile.write_drop_file(USER, game, 3, minutes_remaining=45,
                                    bbs_name='Test BBS', comm_handle=comm_handle)
    with open(path, newline='') as f:
        return path, f.read().split('\r\n')


class Door32LocalTests(unittest.TestCase):
    def test_local_writes_type_0_handle_minus_1(self):
        path, lines = _write('door32.sys.local')
        self.assertEqual(os.path.basename(path), 'DOOR32.SYS')
        self.assertEqual(lines[:2], ['0', '-1'])
        self.assertEqual(lines[5], 'Bob Smith')
        self.assertEqual(lines[8], '45')
        self.assertEqual(lines[10], '3')

    def test_local_ignores_a_windows_socket_handle(self):
        _, lines = _write('door32.sys.local', comm_handle=1234)
        self.assertEqual(lines[:2], ['0', '-1'])

    def test_plain_door32_is_unchanged(self):
        _, lines = _write('door32.sys')
        self.assertEqual(lines[:2], ['2', '-1'])
        _, lines = _write('door32.sys', game_type='door_dos')
        self.assertEqual(lines[:2], ['1', '0'])

    def test_offered_in_both_admin_tools(self):
        from anetbbs.cfg.sections.games import DROP_FILE_CHOICES
        self.assertIn('door32.sys.local', DROP_FILE_CHOICES)
        import inspect
        import anetbbs.web.games_admin as ga
        self.assertIn("('door32.sys.local',", inspect.getsource(ga))


if __name__ == '__main__':
    unittest.main()
