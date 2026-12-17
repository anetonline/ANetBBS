"""An SSH caller resizing their terminal must not be logged off.

asyncssh reports an SSH window-change request by raising
TerminalSizeChanged from the server's stdin read. _SshStreamReader used
to let that escape, so the menu loop treated it as an error ("Menu
error: Terminal size change: ...") and the session ended. Found while
testing the FreeBSD port; the code path is shared by every platform.

Both tests use a real local asyncssh server and client with a PTY, and
the client really resizes mid-stream.
"""
import asyncio
import sys
import unittest
from pathlib import Path
from unittest import mock

import asyncssh

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))


class _OpenServer(asyncssh.SSHServer):
    def begin_auth(self, username):
        return False


async def _loopback(process_factory):
    host_key = asyncssh.generate_private_key('ssh-ed25519')
    server = await asyncssh.create_server(
        _OpenServer, host='127.0.0.1', port=0,
        server_host_keys=[host_key], process_factory=process_factory,
        encoding=None)
    port = server.sockets[0].getsockname()[1]
    conn = await asyncssh.connect('127.0.0.1', port, username='resize',
                                  known_hosts=None, encoding=None)
    client = await conn.create_process(term_type='ansi', term_size=(80, 24),
                                       encoding=None)
    return server, conn, client


async def _close(server, conn, client):
    for c in (client, conn):
        try:
            c.close()
        except Exception:
            pass
    server.close()
    await server.wait_closed()


class SshWindowResizeTests(unittest.TestCase):
    def test_reader_keeps_reading_across_a_resize(self):
        from anetbbs.core.ssh_server import _SshStreamReader

        async def scenario():
            sizes = []
            got = bytearray()
            done = asyncio.Event()

            async def handle(process):
                reader = _SshStreamReader(
                    process.stdin, on_resize=lambda c, r: sizes.append((c, r)))
                try:
                    while len(got) < 2:
                        data = await reader.read(1)
                        if not data:
                            break
                        got.extend(data)
                finally:
                    done.set()
                    process.exit(0)

            server, conn, client = await _loopback(handle)
            try:
                client.stdin.write(b'a')
                await asyncio.sleep(0.2)
                client.change_terminal_size(132, 40)
                await asyncio.sleep(0.2)
                client.stdin.write(b'b')
                await asyncio.wait_for(done.wait(), 10)
            finally:
                await _close(server, conn, client)
            return bytes(got), sizes

        got, sizes = asyncio.run(asyncio.wait_for(scenario(), 20))
        self.assertEqual(got, b'ab', 'the resize must not end the stream')
        self.assertEqual(sizes, [(132, 40)])

    def test_session_window_size_follows_the_resize(self):
        # Runs the production process handler, with BBSSession swapped
        # for a stand-in that reads the caller's keys and records the
        # window size the handler keeps up to date.
        from anetbbs.core import ssh_server

        seen = {}
        done = asyncio.Event()

        class _FakeSession:
            def __init__(self, reader, writer, config, **kw):
                self.reader = reader
                self.window_size = (80, 24)

            async def start(self):
                seen['initial'] = self.window_size
                got = b''
                while len(got) < 2:
                    data = await self.reader.read(1)
                    if not data:
                        break
                    got += data
                seen['keys'] = got
                seen['after'] = self.window_size
                done.set()

        async def scenario():
            with mock.patch.object(ssh_server, 'BBSSession', _FakeSession):
                server, conn, client = await _loopback(
                    ssh_server._make_process_handler({}))
                try:
                    client.stdin.write(b'a')
                    await asyncio.sleep(0.2)
                    client.change_terminal_size(132, 40)
                    await asyncio.sleep(0.2)
                    client.stdin.write(b'b')
                    await asyncio.wait_for(done.wait(), 10)
                finally:
                    await _close(server, conn, client)

        asyncio.run(asyncio.wait_for(scenario(), 20))
        self.assertEqual(seen['initial'], (80, 24))
        self.assertEqual(seen['keys'], b'ab')
        self.assertEqual(seen['after'], (132, 40))


if __name__ == '__main__':
    unittest.main()
