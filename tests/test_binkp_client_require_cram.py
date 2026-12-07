"""Network option "Require CRAM-MD5" (audit after v1.1.95): the old
cram_md5 checkbox was never read, so a hub that offered no CRAM-MD5
challenge always got the password in plain text. With require_cram on,
the client now refuses instead; off keeps the old fallback.
"""
import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from anetbbs.echomail.binkp import BinkPClient, CMD_ADR, CMD_NUL, CMD_OK, CMD_PWD  # noqa: E402


def _run(require_cram, offer_cram):
    client = BinkPClient(host='x', port=1, our_address='1:114/30',
                         hub_address='1:114/0', password='secret',
                         require_cram=require_cram)
    sent = []
    client._send_cmd = lambda cmd, text='': sent.append((cmd, text)) or True
    client._verify_remote_address = lambda text: None
    client._sock = type('S', (), {'settimeout': lambda self, v: None})()
    frames = []
    if offer_cram:
        frames.append((True, bytes([CMD_NUL]) + b'OPT CRAM-MD5-0123456789abcdef'))
    frames += [(True, bytes([CMD_ADR]) + b'1:114/0'), (True, bytes([CMD_OK]) + b'secure')]
    it = iter(frames)
    client._recv_frame_logged = lambda: next(it)
    client._handshake()
    return [t for c, t in sent if c == CMD_PWD]


class RequireCramTests(unittest.TestCase):
    def test_required_and_not_offered_refuses_without_sending_password(self):
        with self.assertRaises(ConnectionError):
            client = BinkPClient(host='x', port=1, our_address='1:114/30',
                                 hub_address='1:114/0', password='secret', require_cram=True)
            sent = []
            client._send_cmd = lambda cmd, text='': sent.append((cmd, text)) or True
            client._verify_remote_address = lambda text: None
            client._sock = type('S', (), {'settimeout': lambda self, v: None})()
            it = iter([(True, bytes([CMD_ADR]) + b'1:114/0'), (True, bytes([CMD_OK]) + b'x')])
            client._recv_frame_logged = lambda: next(it)
            try:
                client._handshake()
            finally:
                self.assertNotIn('secret', [t for c, t in sent if c == CMD_PWD])

    def test_required_and_offered_uses_cram(self):
        pw = _run(True, True)
        self.assertEqual(len(pw), 1)
        self.assertTrue(pw[0].startswith('CRAM-MD5-'))

    def test_not_required_keeps_plaintext_fallback(self):
        self.assertEqual(_run(False, False), ['secret'])


if __name__ == '__main__':
    unittest.main()
