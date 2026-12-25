"""DORINFO1.DEF fields (door audit B5).

Line 6 is the network type, which Synchronet writes as 0; ANetBBS wrote
the node number there. Lines 2 and 3 were always "Sysop" / "User";
they are now the configured sysop name.
"""
import unittest
from types import SimpleNamespace

from anetbbs.games import dropfile

USER = {'id': 7, 'username': 'Bob Smith', 'is_admin': False}


class DorinfoTests(unittest.TestCase):
    def _lines(self, **kw):
        text = dropfile.generate_dorinfo(USER, 3, 45, 'Test BBS', **kw)
        return text.split('\r\n')[:-1]

    def test_line_6_is_network_type_0_not_the_node(self):
        self.assertEqual(self._lines()[5], '0')

    def test_sysop_name_from_the_setting(self):
        self.assertEqual(self._lines(sysop_name='Jane Q Sysop')[1:3],
                         ['Jane', 'Q Sysop'])
        self.assertEqual(self._lines(sysop_name='StingRay')[1:3], ['StingRay', ''])
        self.assertEqual(self._lines()[1:3], ['Sysop', 'User'])
        self.assertEqual(len(self._lines(sysop_name='A\r\nB')), 13)

    def test_the_rest_is_unchanged(self):
        lines = self._lines()
        self.assertEqual(lines[0], 'Test BBS')
        self.assertEqual(lines[3:5], ['COM1', '38400 BAUD,8,N,1'])
        self.assertEqual(lines[6:8], ['Bob', 'Smith'])
        self.assertEqual(lines[11], '45')

    def test_write_drop_file_passes_the_sysop_name(self):
        import tempfile
        d = tempfile.mkdtemp()
        game = SimpleNamespace(drop_file_type='dorinfo', drop_file_path=d + '/',
                               game_type='door_dos')
        path = dropfile.write_drop_file(USER, game, 3, 45, 'Test BBS',
                                        sysop_name='Jane Doe')
        with open(path, newline='') as f:
            self.assertEqual(f.read().split('\r\n')[1:3], ['Jane', 'Doe'])


if __name__ == '__main__':
    unittest.main()
