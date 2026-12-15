"""Real file transfers through send_file()/recv_file().

The BBS side runs the server's transfer program exactly as a caller's
session would (lrzsz on Linux, Synchronet's SEXYZ on a socket on
Windows); the "caller" is the same program the other way round, wired to
a fake session. Skips where the program is not installed (set
SEXYZ_PATH on Windows, or put lrzsz on PATH).

Also covers XMODEM uploads, which never worked: rx needs a file name to
write to (XMODEM carries none) and recv_file() gave it none.
"""
import asyncio
import os
import shutil
import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from anetbbs.features import xfer  # noqa: E402

PAYLOAD = bytes(range(256)) * 300 + b'\xff\xff\x18\x18 end'   # IAC, CAN, every byte


class _SshWriter:
    """Not telnet ('ssh' in the class name): bytes pass through as-is."""

    def __init__(self, client):
        self._client = client

    def write(self, data):
        self._client.stdin.write(data)


class _Reader:
    def __init__(self, client):
        self._client = client

    async def read(self, n):
        return await self._client.stdout.read(n)


class _Session:
    def __init__(self, client):
        self.writer = _SshWriter(client)
        self.reader = _Reader(client)
        self.messages = []
        self._client = client

    async def _drain_protected(self):
        await self._client.stdin.drain()

    async def write(self, text):
        self.messages.append(text)


def _stop(client):
    """End the caller's program whatever happened, so a failed transfer
    fails the test: left running, its exit wait kept asyncio.run() from
    returning and the whole test run hung."""
    if client.returncode is None:
        try:
            client.kill()
        except ProcessLookupError:
            pass
    if hasattr(client, 'release'):
        client.release()


def _eventlet_patched():
    """True once anetbbs.web_app (imported by many other test files) has
    run eventlet.monkey_patch() in this session. The real terminal service
    never imports it, but here its patched sockets and threads stall the
    transfer (every one timed out in the full Windows CI list), so these
    tests then run in a clean child Python, as test_winsvc_supervisor's do."""
    try:
        import eventlet.patcher
    except ImportError:
        return False
    return eventlet.patcher.is_monkey_patched('thread')


def _installed():
    return bool(xfer.available_protocols())


@unittest.skipUnless(_installed(), 'no transfer program installed (lrzsz / sexyz)')
class TransferRoundTripTests(unittest.TestCase):
    def setUp(self):
        if _eventlet_patched():
            self.skipTest('run in a clean Python by CleanInterpreterRun')
        self.dir = tempfile.mkdtemp(prefix='xfer_rt_')
        self.addCleanup(shutil.rmtree, self.dir, True)

    def _client_args(self, protocol, sending, path):
        # The caller's program: the file it sends, or where it receives.
        if sending:
            return [path]
        if protocol == 'xmodem':
            return [os.path.join(path, 'got.bin') if xfer.IS_WINDOWS else 'got.bin']
        return [os.path.join(path, '')] if xfer.IS_WINDOWS else []

    def _download(self, protocol):
        src = os.path.join(self.dir, 'payload.dat')
        with open(src, 'wb') as f:
            f.write(PAYLOAD)
        inbox = os.path.join(self.dir, 'caller')
        os.mkdir(inbox)

        async def run():
            client = await xfer._launch(protocol, False,
                                        self._client_args(protocol, False, inbox), cwd=inbox)
            try:
                session = _Session(client)
                ok = await xfer.send_file(session, src, protocol)
                await asyncio.wait_for(client.wait(), 60)
                return ok, client.returncode, session.messages
            finally:
                _stop(client)
        ok, rc, messages = asyncio.run(asyncio.wait_for(run(), 120))
        self.assertTrue(ok, messages)
        self.assertEqual(rc, 0)
        name = 'got.bin' if protocol == 'xmodem' else 'payload.dat'
        with open(os.path.join(inbox, name), 'rb') as f:
            got = f.read()
        # XMODEM pads the last block with ^Z.
        self.assertEqual(got.rstrip(b'\x1a') if protocol == 'xmodem' else got, PAYLOAD)

    def _upload(self, protocol):
        src = os.path.join(self.dir, 'upload.dat')
        with open(src, 'wb') as f:
            f.write(PAYLOAD)

        async def run():
            client = await xfer._launch(protocol, True, [src], cwd=self.dir)
            try:
                session = _Session(client)
                kwargs = {'filename': 'named.dat'} if protocol == 'xmodem' else {}
                received = await xfer.recv_file(session, protocol, **kwargs)
                await asyncio.wait_for(client.wait(), 60)
                return received, session.messages
            finally:
                _stop(client)
        received, messages = asyncio.run(asyncio.wait_for(run(), 120))
        self.assertEqual(len(received), 1, messages)
        name, path = received[0]
        self.addCleanup(shutil.rmtree, os.path.dirname(path), True)
        self.assertEqual(name, 'named.dat' if protocol == 'xmodem' else 'upload.dat')
        with open(path, 'rb') as f:
            got = f.read()
        self.assertEqual(got.rstrip(b'\x1a') if protocol == 'xmodem' else got, PAYLOAD)

    def test_zmodem_download(self):
        self._download('zmodem')

    def test_zmodem_upload(self):
        self._upload('zmodem')

    def test_ymodem_download(self):
        self._download('ymodem')

    def test_ymodem_upload(self):
        self._upload('ymodem')

    def test_xmodem_upload_saves_under_the_given_name(self):
        self._upload('xmodem')


@unittest.skipUnless(_installed(), 'no transfer program installed (lrzsz / sexyz)')
class CleanInterpreterRun(unittest.TestCase):
    def test_round_trips_in_a_clean_python(self):
        if not _eventlet_patched():
            self.skipTest('this session is clean: the tests above ran directly')
        import subprocess
        root = str(Path(__file__).resolve().parents[1])
        r = subprocess.run([sys.executable, '-m', 'pytest', '-q', '-p', 'no:cacheprovider',
                            '-k', 'TransferRoundTripTests', __file__],
                           capture_output=True, text=True, timeout=600, cwd=root)
        self.assertEqual(r.returncode, 0, r.stdout[-6000:] + r.stderr[-2000:])
        self.assertIn('5 passed', r.stdout)


class WindowsProtocolListTests(unittest.TestCase):
    def test_sexyz_provides_all_three_on_windows(self):
        from unittest import mock
        with mock.patch.object(xfer, 'IS_WINDOWS', True), \
             mock.patch.object(xfer, '_sexyz_path', return_value='C:\\x\\sexyz.exe'):
            self.assertEqual(xfer.available_protocols(), ['zmodem', 'ymodem', 'xmodem'])
        with mock.patch.object(xfer, 'IS_WINDOWS', True), \
             mock.patch.object(xfer, '_sexyz_path', return_value=None):
            self.assertEqual(xfer.available_protocols(), [])


if __name__ == '__main__':
    unittest.main()
