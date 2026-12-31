"""The MRC bridge stops promptly, whoever is connected.

Before: one open web or terminal chat held a stop up for 45 s, one raw
TCP client (umrc-client) for good on Python 3.12+, and in that last case
the hub never got the bridge's SHUTDOWN notice. These run the real
`python -m mrc.bridge.main` and send it SIGTERM, with a local stand-in
for the MRC hub.
"""
import asyncio
import json
import os
import signal
import socket
import subprocess
import sys
import tempfile
import time
import unittest
from pathlib import Path
from unittest import mock

import aiohttp

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from mrc.bridge.main import BridgeApp, MRCConnection  # noqa: E402

WS_UPGRADE = (b'GET /ws HTTP/1.1\r\nHost: x\r\nUpgrade: websocket\r\n'
              b'Connection: Upgrade\r\nSec-WebSocket-Version: 13\r\n'
              b'Sec-WebSocket-Key: dGhlIHNhbXBsZSBub25jZQ==\r\n\r\n')


def _free_port():
    with socket.socket() as s:
        s.bind(('127.0.0.1', 0))
        return s.getsockname()[1]


@unittest.skipIf(os.name == 'nt', 'SIGTERM is not how Windows stops the bridge')
class BridgeStopTests(unittest.IsolatedAsyncioTestCase):
    LIMIT = 15          # far below 45 s, with room for a slow CI machine

    async def asyncSetUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.hub_lines = []
        self.hub = await asyncio.start_server(self._hub, '127.0.0.1', 0)
        self.web_port, self.tcp_port = _free_port(), _free_port()
        conf = Path(self.tmp.name, 'config.json')
        conf.write_text(json.dumps({
            'mrc_host': '127.0.0.1',
            'mrc_port': self.hub.sockets[0].getsockname()[1],
            'use_ssl': False, 'bridge_bbs': 'StopTest',
            'platform_info': 'TEST/1.0', 'data_dir': self.tmp.name,
            'web_listen_host': '127.0.0.1', 'web_listen_port': self.web_port,
            'mrc_tcp_enabled': True, 'mrc_tcp_listen_host': '127.0.0.1',
            'mrc_tcp_listen_port': self.tcp_port,
        }))
        self.log = open(Path(self.tmp.name, 'log'), 'w+')
        self.addCleanup(self.log.close)
        self.proc = subprocess.Popen(
            [sys.executable, '-m', 'mrc.bridge.main'], cwd=ROOT,
            env=dict(os.environ, MRC_BRIDGE_CONFIG=str(conf), FLASK_ENV='testing'),
            stdout=self.log, stderr=self.log)
        self.addCleanup(self._reap)
        for port in (self.web_port, self.tcp_port):
            await self._until(lambda p=port: self._listening(p))
        await self._until(lambda: self.hub_lines)

    async def asyncTearDown(self):
        self.hub.close()

    def _reap(self):
        if self.proc.poll() is None:
            self.proc.kill()
        self.proc.wait()

    async def _hub(self, reader, writer):
        try:
            writer.write(b'SERVER~~~CLIENT~~~HELLO~\n')
            while line := await reader.readline():
                self.hub_lines.append(line.decode(errors='replace'))
        except (ConnectionError, asyncio.CancelledError):
            pass
        finally:
            writer.close()

    @staticmethod
    def _listening(port):
        with socket.socket() as s:
            return s.connect_ex(('127.0.0.1', port)) == 0

    async def _until(self, ready, timeout=30):
        deadline = time.monotonic() + timeout
        while not ready():
            self.assertLess(time.monotonic(), deadline, 'bridge did not get ready')
            self.assertIsNone(self.proc.poll(), 'bridge exited early')
            await asyncio.sleep(0.05)

    async def _stop(self):
        self.proc.send_signal(signal.SIGTERM)
        deadline = time.monotonic() + self.LIMIT
        while self.proc.poll() is None and time.monotonic() < deadline:
            await asyncio.sleep(0.05)
        self.log.flush()
        self.log.seek(0)
        out = self.log.read()
        self.assertEqual(self.proc.poll(), 0, f'did not stop cleanly:\n{out[-2000:]}')
        self.assertNotIn('Traceback', out)
        self.assertNotIn('never retrieved', out)
        await asyncio.sleep(0.1)
        self.assertTrue(any('SHUTDOWN' in line for line in self.hub_lines),
                        'the hub was not told')

    async def test_with_a_chat_open_which_is_told_the_server_is_going(self):
        async with aiohttp.ClientSession() as http:
            ws = await http.ws_connect(f'http://127.0.0.1:{self.web_port}/ws')
            await ws.send_json({'type': 'join_room', 'handle': 'Tester',
                                'room': 'lobby'})

            async def read_to_end():
                async for _ in ws:
                    pass
            reader = asyncio.ensure_future(read_to_end())
            await asyncio.sleep(0.5)
            await self._stop()
            await asyncio.wait_for(reader, 5)
            self.assertEqual(ws.close_code, aiohttp.WSCloseCode.GOING_AWAY)

    async def test_with_a_chat_client_that_no_longer_answers(self):
        reader, writer = await asyncio.open_connection('127.0.0.1', self.web_port)
        writer.write(WS_UPGRADE)
        await reader.readuntil(b'\r\n\r\n')
        await self._stop()
        writer.close()

    async def test_with_a_raw_tcp_client_connected(self):
        reader, writer = await asyncio.open_connection('127.0.0.1', self.tcp_port)
        await asyncio.sleep(0.3)
        await self._stop()
        self.assertEqual(await asyncio.wait_for(reader.read(), 5), b'')
        writer.close()


class LateConnectionTests(unittest.IsolatedAsyncioTestCase):
    async def test_a_raw_client_arriving_during_the_stop_is_turned_away(self):
        app = object.__new__(BridgeApp)
        app._stopping = True
        app.mrc_tcp_clients = {}
        writer = mock.Mock()
        await app.handle_mrc_tcp_connection(mock.Mock(), writer)
        writer.close.assert_called_once_with()
        self.assertEqual(app.mrc_tcp_clients, {})

    async def test_a_web_client_arriving_during_the_stop_is_turned_away(self):
        app = object.__new__(BridgeApp)
        app._stopping = True
        response = await app.handle_websocket(mock.Mock(cookies={}))
        self.assertEqual(response.status, 503)


class HubDisconnectTests(unittest.IsolatedAsyncioTestCase):
    async def test_a_hub_that_never_finishes_closing_is_cut_off(self):
        conn = MRCConnection({})

        async def never():
            await asyncio.Event().wait()
        writer = mock.Mock()
        writer.wait_closed = never
        conn.writer = writer
        with mock.patch('mrc.bridge.main.CLOSE_WAIT_SECONDS', 0.05):
            await asyncio.wait_for(conn.disconnect(), 5)
        writer.transport.abort.assert_called_once_with()
        self.assertIsNone(conn.writer)


if __name__ == '__main__':
    unittest.main()
