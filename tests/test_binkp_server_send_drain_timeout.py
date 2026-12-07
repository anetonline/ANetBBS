"""A BinkP peer that stops reading must not hold a listener session slot
forever: the listener's sends now bound drain() and abort the transport.
"""
import asyncio
import sys
import unittest
from pathlib import Path
from unittest.mock import MagicMock, patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from anetbbs.echomail import binkp_server  # noqa: E402


class _StuckWriter:
    def __init__(self):
        self.transport = MagicMock()
        self.written = []

    def write(self, data):
        self.written.append(data)

    async def drain(self):
        await asyncio.Event().wait()  # peer never reads


class SendDrainTimeoutTests(unittest.TestCase):
    def test_send_cmd_and_data_give_up_and_abort(self):
        for send in (lambda w: binkp_server._send_cmd(w, binkp_server.CMD_EOB),
                     lambda w: binkp_server._send_data(w, b'x' * 100)):
            writer = _StuckWriter()
            with patch.object(binkp_server, 'SEND_DRAIN_TIMEOUT', 0.05):
                with self.assertRaises(ConnectionError):
                    asyncio.run(asyncio.wait_for(send(writer), 5))
            writer.transport.abort.assert_called_once()


if __name__ == '__main__':
    unittest.main()
