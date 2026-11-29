import unittest
from unittest.mock import patch

from anetbbs.echomail.kludges import make_msgid


class Issue47MsgidTests(unittest.TestCase):
    def test_same_second_messages_get_distinct_hex_msgids(self):
        serials = ['0000000000000001', '0000000000000002']
        with patch(
            'anetbbs.echomail.kludges.secrets.token_hex',
            side_effect=serials,
        ) as token_hex:
            first = make_msgid('1:1/1')
            second = make_msgid('1:1/1')

        self.assertEqual(token_hex.call_count, 2)
        self.assertNotEqual(first, second)
        self.assertEqual(first, '1:1/1 0000000000000001')
        self.assertEqual(second, '1:1/1 0000000000000002')


if __name__ == '__main__':
    unittest.main()
