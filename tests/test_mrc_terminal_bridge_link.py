"""The terminal MRC client's link to the bridge (anetbbs/features/mrc_chat.py):

* It answers the bridge's heartbeat pings even while a slow caller's
  screen is still drawing earlier events (a separate reader task), so the
  bridge doesn't drop it. Seen live as "*** Bridge closed the connection."
  on an idle SyncTERM session.
* After an unexpected close it reconnects and rejoins within the
  bridge's grace period; a policy close (1008) is final.
* The close code is logged and shown.

Uses a real aiohttp WebSocket server as the bridge."""
import asyncio
import json
import sys
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

import anetbbs.core  # noqa: F401  (resolves a circular import if mrc_chat is imported first)
import aiohttp
from aiohttp import web

from anetbbs.features import mrc_chat as M


class _Session:
    def __init__(self):
        self.user = {'username': 'tester'}
        self.written = []

    async def write(self, text):
        self.written.append(text)


class _Bridge:
    """Records each connection's joins; the test decides what to send."""

    def __init__(self, heartbeat=None):
        self.heartbeat = heartbeat
        self.conns = []          # (ws, [received messages], closed-event)
        self.connected = asyncio.Event()

    async def handler(self, request):
        ws = web.WebSocketResponse(heartbeat=self.heartbeat)
        await ws.prepare(request)
        got, done = [], asyncio.Event()
        self.conns.append((ws, got, done))
        self.connected.set()
        async for msg in ws:
            if msg.type == aiohttp.WSMsgType.TEXT:
                got.append(json.loads(msg.data))
        done.set()
        return ws

    async def start(self):
        app = web.Application()
        app.router.add_get('/ws', self.handler)
        self.runner = web.AppRunner(app)
        await self.runner.setup()
        site = web.TCPSite(self.runner, '127.0.0.1', 0)
        await site.start()
        port = site._server.sockets[0].getsockname()[1]
        return f'http://127.0.0.1:{port}/ws'

    async def wait_conns(self, n, timeout=10):
        async def _w():
            while len(self.conns) < n:
                await asyncio.sleep(0.01)
        await asyncio.wait_for(_w(), timeout)


async def _client(url):
    chat = M.MRCChat(_Session())
    chat._handle, chat._room, chat._bridge_url = 'Tester', 'lobby', url
    chat._aiohttp_session = aiohttp.ClientSession()
    chat._ws = await chat._open_ws(url, timeout=5)
    chat._connected = True
    chat.emitted, chat.events = [], []

    async def emit(text):
        chat.emitted.append(text)
    chat._emit = emit
    return chat


async def _stop(chat, bridge, task):
    chat._connected = False
    task.cancel()
    try:
        await task
    except asyncio.CancelledError:
        pass
    if chat._ws is not None:
        await chat._ws.close()
    await chat._aiohttp_session.close()
    await bridge.runner.cleanup()


class BridgeLinkTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        for p in (mock.patch.object(M, '_bridge_headers', return_value={}),
                  mock.patch.object(M, 'RECONNECT_DELAYS', (0.05, 0.1, 0.2)),
                  mock.patch.object(M.MRCChat, '_window_size', return_value=(80, 24)),
                  mock.patch.object(M.MRCChat, '_security_level', return_value=10),
                  mock.patch.object(M.MRCChat, '_caller_ip', return_value='127.0.0.1')):
            p.start()
            self.addCleanup(p.stop)

    async def test_slow_screen_does_not_starve_the_heartbeat(self):
        bridge = _Bridge(heartbeat=0.4)          # pong expected within 0.2 s
        url = await bridge.start()
        chat = await _client(url)

        async def slow_draw(data):               # a caller whose screen lags
            chat.events.append(data)
            await asyncio.sleep(1.0)
        chat._handle_event = slow_draw
        task = asyncio.create_task(chat._recv_loop())
        await bridge.wait_conns(1)
        ws, _got, done = bridge.conns[0]
        for i in range(3):
            await ws.send_str(json.dumps({'type': 'message', 'n': i}))
        await asyncio.sleep(3.3)
        self.assertFalse(done.is_set(), 'the bridge dropped the client: heartbeat unanswered')
        self.assertEqual(len(bridge.conns), 1)
        self.assertEqual([e['n'] for e in chat.events], [0, 1, 2])
        await _stop(chat, bridge, task)

    async def test_reconnects_and_rejoins_after_an_unexpected_close(self):
        bridge = _Bridge()
        url = await bridge.start()
        chat = await _client(url)

        async def draw(data):
            chat.events.append(data)
        chat._handle_event = draw
        task = asyncio.create_task(chat._recv_loop())
        await bridge.wait_conns(1)
        with self.assertLogs('anetbbs.features.mrc_chat', level='INFO') as logs:
            await bridge.conns[0][0].close(code=1011, message=b'server error')
            await bridge.wait_conns(2)
            ws2, got2, _ = bridge.conns[1]
            for _ in range(200):
                if got2:
                    break
                await asyncio.sleep(0.01)
        self.assertEqual(got2[0]['type'], 'join_room')
        self.assertEqual((got2[0]['handle'], got2[0]['room']), ('Tester', 'lobby'))
        self.assertTrue(any('close code 1011' in m for m in logs.output), logs.output)
        self.assertTrue(chat._connected)
        await ws2.send_str(json.dumps({'type': 'message', 'n': 'after'}))
        for _ in range(200):
            if chat.events:
                break
            await asyncio.sleep(0.01)
        self.assertEqual(chat.events[-1]['n'], 'after')
        self.assertTrue(any('Reconnected' in e for e in chat.emitted))
        await _stop(chat, bridge, task)

    async def test_policy_close_is_final_and_shows_the_code(self):
        bridge = _Bridge()
        url = await bridge.start()
        chat = await _client(url)
        chat._handle_event = mock.AsyncMock()
        task = asyncio.create_task(chat._recv_loop())
        await bridge.wait_conns(1)
        await bridge.conns[0][0].close(code=1008, message=b'BBS login revoked')
        await asyncio.wait_for(task, 5)
        self.assertFalse(chat._connected)
        self.assertEqual(len(bridge.conns), 1)
        self.assertTrue(any('Bridge closed the connection (close code 1008' in e
                            for e in chat.emitted), chat.emitted)
        await _stop(chat, bridge, task)

    async def test_gives_up_when_the_bridge_stays_down(self):
        bridge = _Bridge()
        url = await bridge.start()
        chat = await _client(url)
        chat._handle_event = mock.AsyncMock()
        task = asyncio.create_task(chat._recv_loop())
        await bridge.wait_conns(1)
        chat._bridge_url = url.replace('/ws', '/nothing-here')   # every retry fails
        await bridge.conns[0][0].close(code=1001)
        await asyncio.wait_for(task, 5)
        self.assertFalse(chat._connected)
        self.assertTrue(any('reconnecting' in e for e in chat.emitted))
        self.assertTrue(any('Bridge closed the connection' in e for e in chat.emitted))
        await _stop(chat, bridge, task)


if __name__ == '__main__':
    unittest.main()
