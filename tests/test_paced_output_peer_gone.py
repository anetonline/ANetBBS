"""A caller that hangs up while a baud-paced (@BPS:n@) screen or an inline
animation is being sent: the paced loop stops, instead of writing a chunk
every 50 ms into the lost connection, each of which asyncio logs as
"socket.send() raised exception." (thousands of lines from monitoring
probes that connect, read the banner and leave).

Uses a real TCP connection, so the transport really is lost."""
import asyncio
import logging
import socket
import struct
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from anetbbs.core.session import BBSSession, CarrierLost

_real_sleep = asyncio.sleep


class _Count(logging.Handler):
    def __init__(self):
        super().__init__()
        self.n = 0

    def emit(self, record):
        if 'socket.send() raised exception' in record.getMessage():
            self.n += 1


async def _hung_up_session():
    """A BBSSession on the server side of a connection whose client has
    already reset it."""
    accepted = asyncio.get_running_loop().create_future()

    async def on_conn(reader, writer):
        accepted.set_result((reader, writer))

    server = await asyncio.start_server(on_conn, '127.0.0.1', 0)
    port = server.sockets[0].getsockname()[1]
    client = socket.create_connection(('127.0.0.1', port))
    reader, writer = await accepted
    # Close with RST, like a probe that leaves without a goodbye.
    client.setsockopt(socket.SOL_SOCKET, socket.SO_LINGER, struct.pack('ii', 1, 0))
    client.close()
    await _real_sleep(0.05)
    return server, BBSSession(reader, writer, config={}), writer


class PacedOutputPeerGoneTests(unittest.TestCase):
    def setUp(self):
        self.count = _Count()
        logging.getLogger('asyncio').addHandler(self.count)
        self.addCleanup(logging.getLogger('asyncio').removeHandler, self.count)
        # Pace quickly: the test is about how many writes happen, not how long.
        p = patch('anetbbs.core.session.asyncio.sleep', new=lambda d: _real_sleep(0.001))
        p.start()
        self.addCleanup(p.stop)

    def test_baud_paced_screen_stops_when_the_caller_hangs_up(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        (Path(tmp.name) / 'text').mkdir()
        # 9600 bps = 960 bytes/s = 48-byte chunks: 1000 chunks for this screen.
        (Path(tmp.name) / 'text' / 'welcome.ans').write_text('@BPS:9600@' + 'X' * 48000)

        class _App:
            config = {'DATA_DIR': tmp.name}

        async def run():
            server, session, writer = await _hung_up_session()
            writes = []
            real_write = writer.write
            writer.write = lambda data: (writes.append(len(data)), real_write(data))
            try:
                with patch('anetbbs.features.bbs_ui._app', return_value=_App()):
                    await asyncio.wait_for(session._show_ansi_screen('welcome'), 30)
            finally:
                writer.close()
                server.close()
            return writes

        writes = asyncio.run(run())
        self.assertLess(len(writes), 10, f'{len(writes)} chunks written after the hang-up')
        self.assertEqual(self.count.n, 0)

    def test_animation_stops_when_the_caller_hangs_up(self):
        frames = '@FRAME@'.join(['AAA\r\n'] * 500)
        marker = f'@ANIMSTART@{frames}@ANIMEND@'

        async def run():
            server, session, writer = await _hung_up_session()
            writes = []
            real_write = writer.write
            writer.write = lambda data: (writes.append(len(data)), real_write(data))
            try:
                await asyncio.wait_for(session._play_screen_animation(marker), 30)
            finally:
                writer.close()
                server.close()
            return writes

        writes = asyncio.run(run())
        self.assertLess(len(writes), 10, f'{len(writes)} frame writes after the hang-up')
        self.assertEqual(self.count.n, 0)

    def test_check_raises_only_once_closing(self):
        class W:
            closing = False

            def is_closing(self):
                return self.closing
        w = W()
        s = BBSSession(object(), w, config={})
        s._raise_if_peer_gone()
        w.closing = True
        with self.assertRaises(CarrierLost):
            s._raise_if_peer_gone()
        # A writer without is_closing is never treated as gone.
        BBSSession(object(), object(), config={})._raise_if_peer_gone()

    def _write_after_hang_up(self, term_mode='ansi'):
        async def run():
            server, session, writer = await _hung_up_session()
            try:
                for _ in range(50):
                    await session.write('hello\r\n')   # never raises
                    await session.send_telnet_command(b'\xfb\x01')
            finally:
                writer.close()
                server.close()
        with patch.object(BBSSession, 'term_mode', term_mode):
            asyncio.run(run())

    def test_ordinary_writes_after_a_hang_up_are_dropped_quietly(self):
        for mode in ('ansi', 'petscii', 'ascii', 'enhanced'):
            with self.subTest(mode):
                self.count.n = 0
                self._write_after_hang_up(mode)
                self.assertEqual(self.count.n, 0)

    def test_writes_reach_a_connected_caller(self):
        async def run():
            got = asyncio.get_running_loop().create_future()

            async def on_conn(reader, writer):
                await BBSSession(reader, writer, config={}).write('hello')
                writer.close()
                got.set_result(None)
            server = await asyncio.start_server(on_conn, '127.0.0.1', 0)
            r, w = await asyncio.open_connection(*server.sockets[0].getsockname())
            data = await asyncio.wait_for(r.read(), 10)
            await got
            w.close()
            server.close()
            return data
        self.assertIn(b'hello', asyncio.run(run()))


if __name__ == '__main__':
    unittest.main()
