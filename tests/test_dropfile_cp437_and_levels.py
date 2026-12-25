"""Classic drop files are CP437; access levels unchanged (door audit B8).

DOS-era doors and door kits read CP437. The classic formats were
written as UTF-8, so an accented BBS name came out as two wrong
characters. ASCII is the same in both, so plain files are byte for
byte unchanged. BBSDEV.DRP stays UTF-8, as its spec says.
"""
import tempfile
import unittest
from types import SimpleNamespace

from anetbbs.games import dropfile

USER = {'id': 7, 'username': 'Bob Smith', 'is_admin': False}
ADMIN = {'id': 1, 'username': 'Sys Op', 'is_admin': True}
CLASSIC = ('door.sys', 'door.sys.gap', 'dorinfo', 'door32.sys',
           'door32.sys.local', 'chain.txt', 'sfdoors.dat')


def _raw(dtype, bbs_name, user=USER):
    d = tempfile.mkdtemp()
    game = SimpleNamespace(drop_file_type=dtype, drop_file_path=d + '/',
                           game_type='door_native')
    path = dropfile.write_drop_file(user, game, 1, 45, bbs_name,
                                    sysop_name='Sys Op')
    with open(path, 'rb') as f:
        return f.read()


class Cp437Tests(unittest.TestCase):
    def test_accented_bbs_name_is_cp437(self):
        for dtype in ('door32.sys', 'dorinfo', 'chain.txt'):
            data = _raw(dtype, 'Café BBS')
            self.assertIn(b'Caf\x82 BBS', data, dtype)
            self.assertNotIn('é'.encode('utf-8'), data, dtype)

    def test_character_cp437_lacks_becomes_a_question_mark(self):
        self.assertIn(b'BBS ?', _raw('door32.sys', 'BBS \u20ac'))

    def test_ascii_files_are_unchanged(self):
        for dtype in CLASSIC:
            data = _raw(dtype, 'Plain BBS')
            data.decode('ascii')   # nothing outside ASCII

    def test_bbsdev_stays_utf8(self):
        self.assertIn('Café BBS'.encode('utf-8'), _raw('bbsdev.drp', 'Café BBS'))


class AccessLevelTests(unittest.TestCase):
    def test_levels_doors_already_read(self):
        self.assertEqual(dropfile.generate_door32(USER, 1).split('\r\n')[7], '50')
        self.assertEqual(dropfile.generate_door32(ADMIN, 1).split('\r\n')[7], '200')
        lines = dropfile.generate_bbsdev_drp(USER, 1).split('\r\n')
        self.assertEqual(lines[16], '50')
        lines = dropfile.generate_bbsdev_drp(ADMIN, 1).split('\r\n')
        self.assertEqual(lines[16], 'sysop')


if __name__ == '__main__':
    unittest.main()
