"""SEXYZ 3.5 (the Windows transfer program) can end a receive without its
last reply reaching the caller, who then waits for it although the file
is saved. The relay sends that reply itself: the ZMODEM ZFIN answering the
caller's ZFIN (lost in about one upload in five in a loop on Windows), and
the YMODEM ACK for the end-of-batch block (never sent).

The same YMODEM bug in the caller's program (SEXYZ, and likely SyncTERM,
which shares its code) left our SEXYZ sender waiting 60 s after a
download; the relay ACKs the end block for a caller that stays quiet."""
import asyncio
import unittest
from unittest import mock

from anetbbs.features import xfer

CALLER_ZFIN = b'**\x18B0800000000022d\r\n'
ZRINIT = b'**\x18B0100000023be50\r\n\x11'


class _SshWriter:
    def __init__(self):
        self.data = bytearray()

    def write(self, data):
        self.data.extend(data)


class _Reader:
    def __init__(self, chunks):
        self._chunks = list(chunks)

    async def read(self, n):
        if self._chunks:
            return self._chunks.pop(0)
        await asyncio.sleep(3600)


class _Session:
    def __init__(self, caller_sends):
        self.writer = _SshWriter()
        self.reader = _Reader(caller_sends)
        self.user = {'id': 1}

    async def _drain_protected(self):
        pass

    async def write(self, text):
        pass


class _Stdin:
    def __init__(self, got, expect):
        self._got, self._expect = got, expect
        self.data = bytearray()

    def write(self, data):
        self.data.extend(data)
        if len(self.data) >= self._expect:
            self._got.set()

    async def drain(self):
        pass

    def close(self):
        pass


class _FakeSexyz:
    """Writes *output*, reads all the caller sends, then exits 0."""

    def __init__(self, output, expect):
        self.stdout = asyncio.StreamReader()
        self.stdout.feed_data(output)
        self._got = asyncio.Event()
        self.stdin = _Stdin(self._got, expect)
        self.returncode = None

    async def wait(self):
        await asyncio.wait_for(self._got.wait(), 5)
        # Its output ends when it exits, as on the real socket.
        self.stdout.feed_eof()
        self.returncode = 0
        return 0

    def kill(self):
        pass


def _run(protocol, sexyz_output, caller_sends, windows=True):
    async def go():
        session = _Session(caller_sends)
        fake = _FakeSexyz(sexyz_output, sum(len(c) for c in caller_sends))
        with mock.patch.object(xfer, 'IS_WINDOWS', windows), \
                mock.patch.object(xfer, '_launch', mock.AsyncMock(return_value=fake)), \
                mock.patch.object(xfer, 'available_protocols',
                                  return_value=['zmodem', 'ymodem', 'xmodem']), \
                mock.patch.object(xfer, '_tool_path', return_value='sexyz'):
            await xfer.recv_file(session, protocol)
        return bytes(session.writer.data)
    return asyncio.run(go())


class SexyzFinalReplyTests(unittest.TestCase):
    def test_lost_zfin_reply_is_sent(self):
        sent = _run('zmodem', ZRINIT, [CALLER_ZFIN])
        self.assertTrue(sent.endswith(CALLER_ZFIN), sent)

    def test_zfin_split_across_reads_is_still_noticed(self):
        sent = _run('zmodem', ZRINIT, [CALLER_ZFIN[:3], CALLER_ZFIN[3:]])
        self.assertTrue(sent.endswith(CALLER_ZFIN), sent)

    def test_no_second_zfin_when_sexyz_sent_its_own(self):
        sent = _run('zmodem', ZRINIT + CALLER_ZFIN, [CALLER_ZFIN])
        self.assertEqual(sent.count(b'\x18B08'), 1, sent)

    def test_no_zfin_unless_the_caller_finished(self):
        sent = _run('zmodem', ZRINIT, [b'**\x18B0b00000000ffff\r\n'])
        self.assertNotIn(b'\x18B08', sent)

    def test_ymodem_end_of_batch_ack_is_sent(self):
        sent = _run('ymodem', b'\x06C', [b'\x01\x00\xff' + bytes(130)])
        self.assertTrue(sent.endswith(b'\x06'), sent)

    def test_not_on_linux(self):
        sent = _run('zmodem', ZRINIT, [CALLER_ZFIN], windows=False)
        self.assertNotIn(b'\x18B08', sent)


YMODEM_END = b'\x01\x00\xff' + bytes(128) + b'\x00\x00'


class _FakeSender:
    """A SEXYZ sender that has sent its YMODEM end block and waits for
    the ACK, exiting when one arrives (or after 5 s, as if timed out)."""

    def __init__(self):
        self.stdout = asyncio.StreamReader()
        self.stdout.feed_data(b'\x04' + YMODEM_END)
        self._acked = asyncio.Event()
        self.acks = 0
        self.returncode = None
        sender = self

        class _In:
            def write(self, data):
                sender.acks += data.count(b'\x06')
                if sender.acks:
                    sender._acked.set()

            async def drain(self):
                pass

            def close(self):
                pass
        self.stdin = _In()

    async def wait(self):
        try:
            await asyncio.wait_for(self._acked.wait(), 5)
            self.returncode = 0
        except asyncio.TimeoutError:
            self.returncode = 1
        self.stdout.feed_eof()
        return self.returncode

    def kill(self):
        pass


def _download(caller_sends, windows=True):
    async def go():
        session = _Session(caller_sends)
        fake = _FakeSender()
        loop = asyncio.get_running_loop()
        start = loop.time()
        with mock.patch.object(xfer, 'IS_WINDOWS', windows), \
                mock.patch.object(xfer, '_END_ACK_GRACE', 0.3), \
                mock.patch.object(xfer, '_launch', mock.AsyncMock(return_value=fake)), \
                mock.patch.object(xfer, '_tool_path', return_value='sexyz'):
            ok = await xfer.send_file(session, 'x.bin', 'ymodem')
        return ok, fake.acks, loop.time() - start
    return asyncio.run(go())


class YmodemDownloadEndAckTests(unittest.TestCase):
    def test_silent_caller_is_acked_for(self):
        ok, acks, took = _download([])
        self.assertTrue(ok)
        self.assertEqual(acks, 1)
        self.assertLess(took, 3)

    def test_caller_that_acks_gets_no_second_ack(self):
        ok, acks, _ = _download([b'\x06'])
        self.assertTrue(ok)
        self.assertEqual(acks, 1)

    def test_not_on_linux(self):
        ok, acks, _ = _download([], windows=False)
        self.assertEqual(acks, 0)


if __name__ == '__main__':
    unittest.main()
