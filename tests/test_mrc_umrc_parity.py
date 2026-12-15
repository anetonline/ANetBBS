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
  bridge do, and the capabilities uMRC's bridge always reports.
- The bridge waits for the hub's HELLO, then sends INFO*, IMALIVE and
  CAPABILITIES in that order, as uMRC's bridge does.
- Each caller's join sends TERMSIZE and BBSMETA after IAMHERE.
- LOGOFF goes out when a caller quits, not when a connection drops.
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
        # uMRC's bridge always adds SSL (on a TLS hub link), GOODBYE and USERROOM.
        self.assertEqual(parsed["message"], "CAPABILITIES:MCI CTCP SSL GOODBYE USERROOM")

    def test_no_ssl_without_tls_and_no_duplicates(self):
        conn = MRCConnection({"bridge_bbs": "TestBBS", "use_ssl": False,
                              "capabilities": ["MCI", "USERROOM"]})
        conn.send_packet = mock.AsyncMock()
        _run(conn.send_capabilities())
        parsed = MRCProtocol.parse_packet(conn.send_packet.call_args.args[0])
        self.assertEqual(parsed["message"], "CAPABILITIES:MCI USERROOM GOODBYE")


class _HelloHub:
    """Local stand-in for the hub: reads the handshake, waits
    hello_delay seconds, sends HELLO (unless hello_delay is None), and
    records every line the bridge sends with the time it arrived."""

    def __init__(self, hello_delay):
        self.hello_delay = hello_delay
        self.lines = []
        self.hello_at = None

    async def start(self):
        self.server = await asyncio.start_server(self._handle, "127.0.0.1", 0)
        self.port = self.server.sockets[0].getsockname()[1]

    async def _handle(self, reader, writer):
        loop = asyncio.get_running_loop()
        try:
            await reader.readline()
            if self.hello_delay is not None:
                await asyncio.sleep(self.hello_delay)
                self.hello_at = loop.time()
                writer.write(b"SERVER~~~CLIENT~~~HELLO~\n")
                await writer.drain()
            while True:
                line = await reader.readline()
                if not line:
                    break
                self.lines.append((loop.time(), line.decode().strip()))
        except (asyncio.CancelledError, ConnectionResetError):
            pass

    async def stop(self):
        self.server.close()


class HelloBeforeAnnouncementTests(unittest.IsolatedAsyncioTestCase):
    async def _connect(self, hello_delay, timeout=5):
        hub = _HelloHub(hello_delay)
        await hub.start()
        self.addAsyncCleanup(hub.stop)
        conn = MRCConnection({
            "mrc_host": "127.0.0.1", "mrc_port": hub.port, "use_ssl": False,
            "bridge_bbs": "TestBBS", "bbs_website": "https://bbs.example",
            "capabilities": ["MCI"], "mrc_hello_timeout_seconds": timeout})
        seen = []
        conn.add_message_callback(lambda p: _record(seen, p))
        self.assertTrue(await conn.connect())
        await asyncio.sleep(0.2)
        await conn.disconnect()
        return hub, seen

    async def test_announcements_wait_for_hello_in_umrc_order(self):
        hub, seen = await self._connect(hello_delay=0.3)
        bodies = [line.split("~")[6] for _, line in hub.lines]
        self.assertEqual([b.split(":")[0] for b in bodies],
                         ["INFOWEB", "IMALIVE", "CAPABILITIES"])
        self.assertTrue(all(t >= hub.hello_at for t, _ in hub.lines),
                        "nothing may be announced before the hub's HELLO")
        self.assertEqual(seen, [], "HELLO is not passed on to chat")

    async def test_no_hello_still_announces_after_the_timeout(self):
        hub, _ = await self._connect(hello_delay=None, timeout=0.3)
        bodies = [line.split("~")[6].split(":")[0] for _, line in hub.lines]
        self.assertEqual(bodies, ["INFOWEB", "IMALIVE", "CAPABILITIES"])


async def _record(seen, parsed):
    seen.append(parsed)


class PingAndGoodbyeTests(unittest.TestCase):
    def _conn(self):
        conn = MRCConnection({"bridge_bbs": "TestBBS"})
        conn.send_packet = mock.AsyncMock()
        conn.seen = []
        conn.add_message_callback(lambda p: _record(conn.seen, p))
        return conn

    def test_ping_answer_carries_milliseconds(self):
        conn = self._conn()
        _run(conn._handle_packet("SERVER~~~CLIENT~~~PING~"))
        parsed = MRCProtocol.parse_packet(conn.send_packet.call_args.args[0])
        self.assertEqual(parsed["message"], "IMALIVE:TestBBS")
        self.assertRegex(parsed["msg_ext"], r"^\d{13}$")

    def test_goodbye_is_not_shown_in_chat(self):
        conn = self._conn()
        _run(conn._handle_packet("SERVER~~~CLIENT~~~GOODBYE~"))
        self.assertEqual(conn.seen, [])


class PerUserMetaTests(unittest.TestCase):
    """uMRC's client sends TERMSIZE and BBSMETA right after IAMHERE."""

    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.app = _make_bridge(self._tmp.name)
        self.app.config["bbs_sysop"] = "|04Sting|07 Ray!"
        self.app.websockets[1] = _FakeWs()

    def _join(self, **extra):
        data = {"handle": "StingRay2", "room": "lobby", "ip": "192.168.1.145"}
        data.update(extra)
        _run(self.app._handle_join_room(1, data))
        return [p["message"] for p in _sent(self.app)]

    def test_terminal_caller_sends_termsize_then_bbsmeta_after_iamhere(self):
        msgs = self._join(cols=132, rows=50, seclevel=255)
        self.assertEqual(msgs[0], "IAMHERE")
        self.assertEqual(msgs[1], "TERMSIZE:132x50")
        self.assertEqual(msgs[2], "BBSMETA: SecLevel(255) SysOp(StingRay)")
        self.assertTrue(msgs[3].startswith("USERIP:"))

    def test_no_bbsmeta_without_a_security_level(self):
        msgs = self._join(cols=80, rows=24)
        self.assertIn("TERMSIZE:80x24", msgs)
        self.assertFalse(any(m.startswith("BBSMETA") for m in msgs))

    def test_browser_level_comes_from_its_login_not_the_page(self):
        self.app._ws_allowed_handle = {1: "StingRay2"}
        self.app._ws_seclevel = {1: 20}
        self.app._ws_remote_ip[1] = "203.0.113.9"
        msgs = self._join(cols=80, rows=24, seclevel=255)
        self.assertIn("BBSMETA: SecLevel(20) SysOp(StingRay)", msgs)
        self.assertFalse(any(m.startswith("TERMSIZE") for m in msgs),
                         "a browser has no terminal size")


class LogoffOnQuitTests(unittest.TestCase):
    """uMRC's client sends LOGOFF on /quit; its bridge sends none when
    a connection just drops."""

    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.app = _make_bridge(self._tmp.name)
        self.app.send_logoff_on_leave = True
        self.app.websockets[1] = _FakeWs()
        _run(self.app._handle_join_room(1, {"handle": "StingRay2", "room": "lobby"}))
        self.app.mrc.send_packet.reset_mock()

    def _logoffs(self):
        return [p for p in _sent(self.app) if p["message"] == "LOGOFF"]

    def test_quit_sends_logoff_after_the_exit_message(self):
        _run(self.app._handle_leave_room(1, {}))
        msgs = [p["message"] for p in _sent(self.app)]
        self.assertEqual(len(self._logoffs()), 1)
        self.assertEqual(msgs[-1], "LOGOFF")
        self.assertIn("has left chat", msgs[0])

    def test_hangup_sends_no_logoff(self):
        _run(self.app._handle_leave_room(1, {"logoff": False}))
        self.assertEqual(self._logoffs(), [])


if __name__ == '__main__':
    unittest.main()
