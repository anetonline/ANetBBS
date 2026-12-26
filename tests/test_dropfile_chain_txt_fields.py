"""CHAIN.TXT fields (door audit B2).

Checked against Synchronet's CHAIN.TXT writer (xtrn_sec.cpp, XTRN_WWIV)
and OpenDoors' reader. Line 16 is seconds left, which OpenDoors reads
into a 16-bit value: with upstream OpenDoors 6.4.0's sample door, a
1440-minute caller got a 347-minute limit and a 600-minute caller was
told their time had expired (the door exited with code 3). It is now
capped at 32767, as Synchronet does.
"""
import unittest
from datetime import datetime

from anetbbs.games.dropfile import generate_chain_txt


def _lines(minutes=60, user=None, **kw):
    user = user or {'id': 7, 'username': 'Bob Smith', 'is_admin': False,
                    'last_login': datetime(2026, 12, 20, 18, 5)}
    text = generate_chain_txt(user, 3, minutes_remaining=minutes,
                              bbs_name=kw.pop('bbs_name', 'Test BBS'), **kw)
    lines = text.split('\r\n')
    assert lines[-1] == ''
    return lines[:-1]


class ChainTxtTests(unittest.TestCase):
    def test_thirty_lines(self):
        self.assertEqual(len(_lines()), 30)

    def test_time_left_never_wraps_a_16_bit_reader(self):
        self.assertEqual(_lines(60)[15], '3600')
        for minutes in (547, 600, 1440, 10 ** 6):
            self.assertEqual(_lines(minutes)[15], '32767', minutes)
        self.assertEqual(_lines(-5)[15], '0')

    def test_com_port_system_name_and_framing(self):
        lines = _lines()
        self.assertEqual(lines[20], '1')          # COM1, not the node number
        self.assertEqual(lines[21], 'Test BBS')
        self.assertEqual(lines[22], '')           # never a password
        self.assertEqual(lines[29], '8N1')

    def test_system_name_is_one_line(self):
        lines = _lines(bbs_name='Evil\r\nBBS')
        self.assertEqual(len(lines), 30)
        self.assertEqual(lines[21], 'Evil  BBS')

    def test_numeric_fields_are_numbers(self):
        lines = _lines()
        for n in (5, 7, 24, 25, 26, 27, 28, 29):
            self.assertEqual(lines[n - 1], '0', f'line {n}')

    def test_last_call_date(self):
        self.assertEqual(_lines()[7], '12/20/26')
        user = {'id': 1, 'username': 'x', 'last_login': '2026-11-02T08:00:00'}
        self.assertEqual(_lines(user=user)[7], '11/02/26')
        self.assertEqual(_lines(user={'id': 1, 'username': 'x'})[7], '01/01/00')

    def test_sysop_and_cosysop_lines_unchanged(self):
        # OpenDoors reads 12 = sysop, 13 = co-sysop; left as they were.
        self.assertEqual(_lines()[11:13], ['0', '0'])
        admin = {'id': 1, 'username': 'Sys', 'is_admin': True}
        self.assertEqual(_lines(user=admin)[11:13], ['1', '0'])


if __name__ == '__main__':
    unittest.main()
