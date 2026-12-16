"""A client whose link to the bridge dropped and that rejoins the same room
within the grace period (the terminal client now reconnects by itself)
is not announced as joining again: the room never saw it leave. A join
to another room, or after the grace ran out, is announced as before."""
import asyncio
import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
sys.path.insert(0, str(Path(__file__).resolve().parent))

from test_mrc_bridge_no_logoff_on_leave import _make_bridge, _sent_bodies, _FakeWs


class QuietRejoinTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.app = _make_bridge(self._tmp.name)
        self.app.ws_disconnect_grace_seconds = 30

    async def _dropped_in(self, room):
        """StingRay's link dropped while in `room`: its delayed logoff is pending."""
        self.app.db.save_session("111", {"handle": "StingRay", "nick": "StingRay",
                                         "room": room, "in_room": True})
        task = asyncio.create_task(self.app._delayed_session_logoff(111, "StingRay", room))
        task.mrc_room = room
        self.app.pending_disconnects["stingray"] = task
        await asyncio.sleep(0)
        return task

    async def _join(self, room):
        self.app.websockets[222] = _FakeWs()
        self.app.mrc.send_packet.reset_mock()
        await self.app._register_session_and_join("222", "StingRay", room)
        return _sent_bodies(self.app.mrc.send_packet)

    async def test_rejoin_same_room_within_grace_is_not_announced(self):
        task = await self._dropped_in("lobby")
        bodies = await self._join("lobby")
        self.assertTrue(task.cancelled() or task.done())
        self.assertFalse(any("has arrived" in b for b in bodies), bodies)
        self.assertFalse(any("has left" in b for b in bodies), bodies)

    async def test_join_to_another_room_is_announced(self):
        await self._dropped_in("lobby")
        bodies = await self._join("ansi")
        self.assertTrue(any("has arrived" in b for b in bodies), bodies)

    async def test_fresh_join_is_announced(self):
        bodies = await self._join("lobby")
        self.assertTrue(any("has arrived" in b for b in bodies), bodies)

    async def test_only_the_rejoin_itself_is_quiet(self):
        await self._dropped_in("lobby")
        await self._join("lobby")
        bodies = await self._join("lobby")      # a later, ordinary join
        self.assertTrue(any("has arrived" in b for b in bodies), bodies)


if __name__ == '__main__':
    unittest.main()
