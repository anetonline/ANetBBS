"""MRC packets checked against uMRC (github.com/codefenix-dev/uMRC),
the client and bridge ANetBBS's bridge is expected to behave like.

- Commands go out as uMRC's sendCmdPacket builds them:
  createPacket(user, site, room, "SERVER", "", "", cmd), so toRoom is
  empty. IAMHERE and NEWROOM included.
- A join starts with IAMHERE, as uMRC's client does on connect.
- The once-a-minute IAMHERE carries a uMRC client's own ACTIVE/AWAY.
- NICKCHANGED is between a uMRC client and its bridge only; uMRC's
  bridge updates its routing name and never sends it to the hub.
- A room change asks for USERLIST once.
- CTCP to "*" or "#room" goes out with an empty toUser.
- CAPABILITIES carries a SHA256 in fromRoom, as the spec and uMRC's
  bridge do.
"""
import asyncio
import re
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from mrc.bridge.main import MRCConnection  # noqa: E402
from mrc.bridge.mrc_protocol import MRCProtocol  # noqa: E402
from tests.test_mrc_bridge_userip_before_join import (  # noqa: E402
    _FakeWs, _make_bridge, _run)


def _sent(app):
    out = []
    for call in app.mrc.send_packet.call_args_list:
        pkt = call.args[0] if call.args else call.kwargs.get("packet", "")
        out.append(MRCProtocol.parse_packet(pkt))
    return out


class CommandPacketFormTests(unittest.TestCase):
    def test_generic_command_matches_umrc(self):
        pkt = MRCProtocol.create_server_command('StingRay', 'TestBBS', 'lobby', 'MOTD')
        self.assertEqual(pkt, 'StingRay~TestBBS~lobby~SERVER~~~MOTD~\n')

    def test_iamhere_toroom_is_empty(self):
        pkt = MRCProtocol.create_iamhere('StingRay', 'TestBBS', 'lobby', 'AWAY')
        self.assertEqual(pkt, 'StingRay~TestBBS~lobby~SERVER~~~IAMHERE:AWAY~\n')

    def test_newroom_matches_umrc(self):
        self.assertEqual(
            MRCProtocol.create_newroom('StingRay', 'TestBBS', '', 'lobby'),
            'StingRay~TestBBS~~SERVER~~~NEWROOM::lobby~\n')
        self.assertEqual(
            MRCProtocol.create_newroom('StingRay', 'TestBBS', 'lobby', 'gopher'),
            'StingRay~TestBBS~lobby~SERVER~~~NEWROOM:lobby:gopher~\n')


class JoinSendsIamhereFirstTests(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.app = _make_bridge(self._tmp.name)
        self.app.websockets[1] = _FakeWs()

    def test_first_packet_of_a_join_is_iamhere(self):
        _run(self.app._handle_join_room(
            1, {"handle": "StingRay2", "room": "lobby", "ip": "192.168.1.145"}))
        sent = _sent(self.app)
        self.assertTrue(sent, "join sent nothing")
        self.assertEqual(sent[0]["message"], "IAMHERE")
        self.assertEqual(sent[0]["from_user"], "StingRay2")
        newroom = next(i for i, p in enumerate(sent) if p["message"].startswith("NEWROOM:"))
        self.assertLess(0, newroom)


class UmrcClientPacketTests(unittest.TestCase):
    """Packets a uMRC client sends to the bridge's TCP listener."""

    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.app = _make_bridge(self._tmp.name)
        self.sid = "900"
        self.sess = {"handle": "StingRay2", "nick": "StingRay2", "room": "lobby",
                     "in_room": True, "waiting_for_identify": False}
        _run(self.app.db.save_session_async(self.sid, self.sess))

    def _client_cmd(self, message):
        _run(self.app._handle_mrc_tcp_packet(int(self.sid), {
            "from_user": self.sess["nick"], "from_site": "TestBBS",
            "from_room": "lobby", "to_user": "SERVER", "msg_ext": "",
            "to_room": "", "message": message}))

    def test_nickchanged_is_not_sent_to_the_hub(self):
        self._client_cmd("NICKCHANGED:StingRay2_1")
        self.assertEqual(_sent(self.app), [])
        self.assertEqual(self.app.db.get_session(self.sid)["nick"], "StingRay2_1")

    def test_iamhere_away_is_passed_on_by_the_keepalive(self):
        self._client_cmd("IAMHERE:AWAY")
        self.assertEqual(_sent(self.app), [], "the client's IAMHERE itself is not forwarded")
        self.assertEqual(self.app.db.get_session(self.sid)["iamhere_status"], "AWAY")

        self.app._session_id_is_live = lambda sid: True
        calls = {"n": 0}

        async def _one_tick(_secs):
            calls["n"] += 1
            if calls["n"] > 1:
                raise asyncio.CancelledError

        with mock.patch("mrc.bridge.main.asyncio.sleep", _one_tick):
            with self.assertRaises(asyncio.CancelledError):
                _run(self.app.keepalive_loop())
        self.assertEqual([p["message"] for p in _sent(self.app)], ["IAMHERE:AWAY"])

    def test_room_change_asks_for_userlist_once(self):
        _run(self.app._apply_room_change(self.sid, self.sess, "gopher"))
        userlists = [p for p in _sent(self.app) if p["message"] == "USERLIST"]
        self.assertEqual(len(userlists), 1)


class CtcpRoomTargetTests(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.app = _make_bridge(self._tmp.name)

    def _to_user(self, target):
        _run(self.app._send_ctcp_request("StingRay2", target, "VERSION"))
        return _sent(self.app)[-1]["to_user"]

    def test_room_target_goes_to_everyone(self):
        self.assertEqual(self._to_user("#lobby"), "")

    def test_star_goes_to_everyone(self):
        self.assertEqual(self._to_user("*"), "")

    def test_user_target_is_kept(self):
        self.assertEqual(self._to_user("Ada"), "Ada")


class CapabilitiesHashTests(unittest.TestCase):
    def test_capabilities_carries_a_sha256_in_from_room(self):
        conn = MRCConnection({"bridge_bbs": "TestBBS", "capabilities": ["MCI", "CTCP"]})
        conn.send_packet = mock.AsyncMock()
        _run(conn.send_capabilities())
        parsed = MRCProtocol.parse_packet(conn.send_packet.call_args.args[0])
        self.assertEqual(parsed["from_user"], "CLIENT")
        self.assertRegex(parsed["from_room"], re.compile(r"^[0-9a-f]{64}$"))
        self.assertEqual(parsed["to_user"], "SERVER")
        self.assertEqual(parsed["message"], "CAPABILITIES:MCI CTCP")


if __name__ == '__main__':
    unittest.main()
