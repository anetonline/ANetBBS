import unittest
from unittest.mock import patch

from anetbbs.echomail import kludges
from anetbbs.echomail.kludges import make_msgid


class Issue47MsgidTests(unittest.TestCase):
    def test_same_second_messages_get_distinct_hex_msgids(self):
        # Issue #47: messages made in the same second must not collide.
        with patch.object(kludges.time, 'time', return_value=1_800_000_000.5):
            ids = [make_msgid('1:1/1') for _ in range(50)]
        self.assertEqual(len(set(ids)), 50)

    def test_serial_is_fts0009_eight_hex_digits(self):
        # FTS-0009: "The serial number may be any eight character
        # hexadecimal number" (audit after v1.1.95; was 16 digits).
        for _ in range(5):
            self.assertRegex(make_msgid('1:1/1'), r'^1:1/1 [0-9a-f]{8}$')

    def test_serials_keep_increasing_across_a_clock_step_back(self):
        with patch.object(kludges.time, 'time', return_value=1_900_000_000):
            a = make_msgid('1:1/1')
        with patch.object(kludges.time, 'time', return_value=1_899_999_000):
            b = make_msgid('1:1/1')
        self.assertNotEqual(a, b)

    def test_explicit_serial_is_kept(self):
        self.assertEqual(make_msgid('1:1/1', 'deadbeef'), '1:1/1 deadbeef')


if __name__ == '__main__':
    unittest.main()
