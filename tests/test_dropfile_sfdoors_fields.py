"""SFDOORS.DAT fields (door audit B6), checked against Synchronet's
SFDOORS.DAT writer (xtrn_sec.cpp, XTRN_SPITFIRE). Line 6 is the COM
port, not the node number; line 17 is "sysop next" (the sysop wants to
chat after this call), which Synchronet always writes as FALSE, not
"this caller is the sysop"."""
import unittest

from anetbbs.games.dropfile import generate_sfdoors_dat


def _lines(user=None, minutes=45):
    user = user or {'id': 7, 'username': 'Bob Smith', 'is_admin': False}
    return generate_sfdoors_dat(user, 3, minutes).split('\r\n')[:-1]


class SfdoorsTests(unittest.TestCase):
    def test_com_port_and_first_name(self):
        lines = _lines()
        self.assertEqual(lines[5], '1')
        self.assertEqual(lines[3], 'Bob')

    def test_sysop_next_is_false_even_for_the_sysop(self):
        admin = {'id': 1, 'username': 'Sys', 'is_admin': True}
        self.assertEqual(_lines(admin)[16], 'F')
        self.assertEqual(_lines(admin)[10], '200')   # security level unchanged

    def test_time_and_clock_are_numbers(self):
        lines = _lines(minutes=10 ** 6)
        self.assertEqual(lines[6], '32767')
        self.assertTrue(0 <= int(lines[7]) < 86400)

    def test_node_number_still_on_line_24(self):
        self.assertEqual(_lines()[23], '3')
        self.assertEqual(len(_lines()), 35)


if __name__ == '__main__':
    unittest.main()
