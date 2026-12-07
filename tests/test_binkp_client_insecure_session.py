"""An outbound BinkP session with no shared password (anonymous direct
netmail) must follow the listener's non-secure policy (binkp_server.py,
Audit M-4): mail packets only. Otherwise a peer reached through the
nodelist could push a TIC + file (for example a forged nodelist into a
nodelist-source area) or queue FREQ responses during our call.
"""
import os
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from anetbbs.echomail.binkp import BinkPClient  # noqa: E402


def _client(insecure):
    return BinkPClient(host='peer.example', port=24554, our_address='1:2/3',
                       hub_address='1:2/4', password='' if insecure else 'pw',
                       insecure_session=insecure)


class InsecureSessionImportTests(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.inbound = os.path.join(self._tmp.name, 'inbound')

    def test_insecure_session_does_not_store_tic_or_files(self):
        client = _client(insecure=True)
        tic = b'Area NODELIST\r\nFile NODELIST.Z99\r\nCrc 00000000\r\n'
        self.assertEqual(client._import_completed('ABCD1234.TIC', tic, self.inbound), [])
        self.assertEqual(client._import_completed('NODELIST.Z99', b'PK-ish data', self.inbound), [])
        self.assertFalse(os.path.isdir(self.inbound) and os.listdir(self.inbound))

    def test_insecure_session_ignores_freq(self):
        client = _client(insecure=True)
        with patch('anetbbs.echomail.freq.process_inbound_req') as proc:
            self.assertEqual(client._import_completed('00020004.REQ', b'FILES\r\n', self.inbound), [])
        proc.assert_not_called()

    def test_secure_session_still_stores_files_for_tic_scanner(self):
        client = _client(insecure=False)
        client._import_completed('ABCD1234.TIC', b'Area X\r\n', self.inbound)
        self.assertEqual(os.listdir(self.inbound), ['ABCD1234.TIC'])

    def test_default_is_secure(self):
        client = BinkPClient(host='h', port=1, our_address='1:2/3', hub_address='1:2/4')
        self.assertFalse(client.insecure_session)


if __name__ == '__main__':
    unittest.main()
