"""The stale-input drain before a door launch could stop in the middle
of a telnet IAC sequence; the door's fresh filter then passed the rest
(e.g. FB 1F) to the door as typed bytes (audit after v1.1.95)."""
import asyncio
import unittest
from types import SimpleNamespace

from anetbbs.games.door_runner import _drain_stale_session_input
from anetbbs.games.telnet_input import door_input_decoder


class _Reader:
    def __init__(self, chunks):
        self.chunks = list(chunks)

    async def read(self, n):
        if self.chunks:
            return self.chunks.pop(0)
        await asyncio.sleep(10)


class DrainCarryTests(unittest.TestCase):
    def test_split_iac_sequence_is_not_passed_to_the_door(self):
        session = SimpleNamespace(telnet_input=True, reader=_Reader([b'\r\xff']))
        asyncio.run(_drain_stale_session_input(session, timeout=0.05))
        decode = door_input_decoder(session)
        self.assertEqual(decode(b'\xfb\x1fq'), b'q')
        self.assertFalse(hasattr(session, '_telnet_filter_carry'))

    def test_naws_split_across_the_drain_still_reaches_the_door_callback(self):
        sizes = []
        session = SimpleNamespace(telnet_input=True,
                                  reader=_Reader([b'\xff\xfa\x1f\x00\x50']))
        asyncio.run(_drain_stale_session_input(session, timeout=0.05))
        decode = door_input_decoder(session, on_naws=lambda c, r: sizes.append((c, r)))
        self.assertEqual(decode(b'\x00\x19\xff\xf0x'), b'x')
        self.assertEqual(sizes, [(80, 25)])

    def test_non_telnet_sessions_unchanged(self):
        session = SimpleNamespace(telnet_input=False, reader=_Reader([b'\xff']))
        asyncio.run(_drain_stale_session_input(session, timeout=0.05))
        self.assertIsNone(door_input_decoder(session))


if __name__ == '__main__':
    unittest.main()
