"""The terminal MRC client's side of matching uMRC:

- join_room carries the caller's terminal size and security level, so
  the bridge can send the hub TERMSIZE and BBSMETA as uMRC's client does;
- leave_room says whether the caller typed /quit (the bridge sends the
  hub LOGOFF) or the session just ended (no LOGOFF, as with uMRC).
"""
import asyncio
import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

import anetbbs.core  # noqa: F401,E402  (resolves a circular import)
from anetbbs.features.mrc_chat import MRCChat  # noqa: E402


class _FakeSession:
    def __init__(self, user=None, window_size=(80, 24)):
        self.user = user if user is not None else {'username': 'tester', 'access_level': 50}
        self.window_size = window_size
        self.written = []

    async def write(self, text):
        self.written.append(text)


def _make_chat(**kw):
    chat = MRCChat(_FakeSession(**kw))
    chat._split_screen = False
    chat._handle = 'tester'
    chat._room = 'lobby'
    chat.sent = []

    async def _fake_send_json(obj):
        chat.sent.append(obj)
    chat._send_json = _fake_send_json
    return chat


def _run(coro):
    return asyncio.run(coro)


class JoinMetaTests(unittest.TestCase):
    def test_window_size_and_security_level(self):
        chat = _make_chat(window_size=(132, 50))
        self.assertEqual(chat._window_size(), (132, 50))
        self.assertEqual(chat._security_level(), 50)

    def test_object_user_and_bad_values(self):
        class U:
            access_level = None
        chat = _make_chat(user=U(), window_size=None)
        self.assertEqual(chat._window_size(), (80, 24))
        self.assertEqual(chat._security_level(), 0)


class LeaveLogoffFlagTests(unittest.TestCase):
    def _leave_message(self, chat):
        chat._connected = True
        _run(chat._disconnect())
        leaves = [m for m in chat.sent if m.get('type') == 'leave_room']
        self.assertEqual(len(leaves), 1)
        return leaves[0]

    def test_typed_quit_asks_for_logoff(self):
        chat = _make_chat()
        chat._connected = True
        lines = iter(['/quit'])

        async def _read():
            return next(lines, None)
        chat._read_chat_line = _read
        _run(chat._chat_loop())
        self.assertIs(self._leave_message(chat)['logoff'], True)

    def test_session_ending_without_quit_is_not_a_logoff(self):
        chat = _make_chat()
        chat._connected = True

        async def _gone():
            return None   # what _read_chat_line returns on a hangup
        chat._read_chat_line = _gone
        _run(chat._chat_loop())
        self.assertIs(self._leave_message(chat)['logoff'], False)


if __name__ == '__main__':
    unittest.main()
