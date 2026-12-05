"""Door abort-key filter: transparency and compatibility tests."""
import asyncio
import itertools

from anetbbs.games.abort_key import (
    AbortKeyFilter, parse_abort_key, DEFAULT_KEY)


def legacy(stream):
    """Verbatim copy of the pre-change _input_pump logic (reference)."""
    out, seen, aborted = b'', False, False
    for i in range(len(stream)):
        ch = stream[i:i + 1]
        if seen:
            seen = False
            if ch in (b'q', b'Q'):
                aborted = True
                break
            out += b'\x1d' + ch
            continue
        if ch == b'\x1d':
            seen = True
            continue
        out += ch
    return out, aborted


def run(stream, key=DEFAULT_KEY, flush_at_end=False):
    f = AbortKeyFilter(key)
    out, aborted = b'', False
    for i in range(len(stream)):
        fwd, ab = f.feed(stream[i:i + 1])
        out += fwd
        if ab:
            aborted = True
            break
    if flush_at_end and not aborted:
        out += f.flush()
    return out, aborted


ALPHABET = [b'\x1d', b'q', b'Q', b'a', b'\xff', b'\r', b'\x00']


def test_default_identical_to_legacy_exhaustive():
    # every stream up to length 6 over a byte alphabet that includes IAC/NUL/CR
    for n in range(0, 7):
        for combo in itertools.product(ALPHABET, repeat=n):
            s = b''.join(combo)
            assert run(s) == legacy(s), s


def test_no_byte_ever_lost_or_collapsed():
    # Without an abort, everything typed reaches the door (after flush).
    for n in range(0, 7):
        for combo in itertools.product([b'\x1d', b'a', b'\xff', b'x'], repeat=n):
            s = b''.join(combo)
            out, ab = run(s, flush_at_end=True)
            assert not ab and out == s, s


def test_doubled_escape_is_not_collapsed():
    assert run(b'\x1d\x1d')[0] == b'\x1d\x1d'
    assert run(b'\x1d\x1dq')[0] == b'\x1d\x1dq'   # 2nd ^] ends the pending state; q is plain


def test_abort_sequence():
    assert run(b'ab\x1dq') == (b'ab', True)
    assert run(b'\x1dQ') == (b'', True)


def test_interception_off_is_pure_passthrough():
    for n in range(0, 7):
        for combo in itertools.product(ALPHABET, repeat=n):
            s = b''.join(combo)
            assert run(s, key=None) == (s, False)


def test_alternate_key():
    assert run(b'\x1eq', key=b'\x1e') == (b'', True)
    # the old key is now ordinary input for the door
    assert run(b'\x1dq', key=b'\x1e') == (b'\x1dq', False)


def test_parse():
    assert parse_abort_key(None) == DEFAULT_KEY
    assert parse_abort_key('') == DEFAULT_KEY            # typo-safe
    assert parse_abort_key('garbage') == DEFAULT_KEY     # typo-safe
    assert parse_abort_key('Ctrl-]') == b'\x1d'
    assert parse_abort_key('^^') == b'\x1e'
    assert parse_abort_key('0x1e') == b'\x1e'
    for off in ('none', 'OFF', ' disabled ', 'false'):
        assert parse_abort_key(off) is None
    # unsafe keys are refused and fall back to the default
    for bad in ('0x08', '0x09', '0x0a', '0x0d', '0x11', '0x13', '0x1b',
                '0x41', '0x00', '0x20', '0xff'):
        assert parse_abort_key(bad) == DEFAULT_KEY, bad


def test_flush_releases_lone_escape():
    f = AbortKeyFilter()
    assert f.feed(b'\x1d') == (b'', False)
    assert f.flush() == b'\x1d'
    assert f.flush() == b''
    assert f.feed(b'q') == (b'q', False)      # q after a flush is a normal key


def test_rejected_collapse_variant_loses_data():
    """Documents why 'doubled key -> one key' was NOT adopted: it alters
    the stream (the exact complaint raised against another BBS)."""
    def collapse(stream):
        out, seen = b'', False
        for i in range(len(stream)):
            ch = stream[i:i + 1]
            if seen:
                seen = False
                out += b'\x1d' if ch == b'\x1d' else b'\x1d' + ch
                continue
            if ch == b'\x1d':
                seen = True
                continue
            out += ch
        return out
    assert collapse(b'\x1d\x1d') == b'\x1d' != b'\x1d\x1d'


def _drive(chunks, key=DEFAULT_KEY, flush_after=0.05, stop_after=None):
    from anetbbs.games.abort_key import pump_caller_input

    async def scenario():
        reader = asyncio.StreamReader()
        sent = []

        async def forward(b):
            sent.append(b)

        async def feeder():
            for delay, chunk in chunks:
                await asyncio.sleep(delay)
                if chunk is None:
                    reader.feed_eof()
                else:
                    reader.feed_data(chunk)
        asyncio.ensure_future(feeder())
        why = await asyncio.wait_for(
            pump_caller_input(reader, AbortKeyFilter(key), forward,
                              flush_after=flush_after), 5)
        return why, b''.join(sent), reader
    return asyncio.run(scenario())


def test_pump_lone_escape_is_flushed_after_timeout():
    why, sent, _ = _drive([(0, b'\x1d'), (0.3, b'a'), (0, None)])
    assert (why, sent) == ('eof', b'\x1da')


def test_pump_abort_and_false_alarm():
    assert _drive([(0, b'xy\x1dq')])[:2] == ('abort', b'xy')
    assert _drive([(0, b'\x1d\x1dz'), (0.05, None)])[:2] == ('eof', b'\x1d\x1dz')


def test_pump_race_around_timeout_loses_nothing():
    # Bytes arrive within a hair of the flush timer, many times over.
    import random
    random.seed(7)
    for _ in range(8):
        stream = bytes(random.choice(b'\x1dabc\xff') for _ in range(16))
        chunks = [(random.choice([0, 0.002, 0.049, 0.05, 0.051]), bytes([c]))
                  for c in stream if True]
        chunks.append((0.2, None))
        why, sent, _ = _drive(chunks)
        # no abort possible (no 'q' in alphabet), so every byte must arrive in order
        assert why == 'eof' and sent == stream, (stream, sent)


def test_pump_cancel_leaves_reader_usable():
    """Teardown must not leave a waiter on the reader (post-door readline)."""
    from anetbbs.games.abort_key import pump_caller_input

    async def scenario():
        reader = asyncio.StreamReader()

        async def forward(b):
            pass
        t = asyncio.ensure_future(
            pump_caller_input(reader, AbortKeyFilter(), forward))
        await asyncio.sleep(0.05)
        t.cancel()
        await asyncio.gather(t, return_exceptions=True)
        reader.feed_data(b'hi\n')
        return await asyncio.wait_for(reader.readline(), 1)
    assert asyncio.run(scenario()) == b'hi\n'


def test_pump_forward_error_and_off_mode():
    from anetbbs.games.abort_key import pump_caller_input

    async def scenario():
        reader = asyncio.StreamReader()
        reader.feed_data(b'a')

        async def bad(b):
            raise OSError('gone')
        return await pump_caller_input(reader, AbortKeyFilter(), bad)
    assert asyncio.run(scenario()) == 'error'
    # interception off: ^]q goes to the door untouched
    assert _drive([(0, b'\x1dq'), (0.05, None)], key=None)[:2] == ('eof', b'\x1dq')


def test_pump_hung_remote_drain_times_out_instead_of_hanging():
    """Mirror of test_external_door_write_side_drain_timeout: a remote that
    stops reading must end the pump (via the caller's wait_for), not hang."""
    from anetbbs.games.abort_key import pump_caller_input

    async def scenario():
        reader = asyncio.StreamReader()
        reader.feed_data(b'a')

        async def forward(b):
            await asyncio.wait_for(asyncio.Event().wait(), timeout=0.1)
        return await asyncio.wait_for(
            pump_caller_input(reader, AbortKeyFilter(), forward), 3)
    assert asyncio.run(scenario()) == 'error'


def test_real_pty_door_is_byte_transparent():
    """End to end through a real pty: bytes typed by the caller (including
    0xFF, NUL, doubled Ctrl-] and a lone Ctrl-]) reach the door unchanged,
    and Ctrl-] q stops the pump without reaching the door."""
    import os
    import pty
    import select
    import sys
    import tty
    from anetbbs.games.abort_key import pump_caller_input

    pid, fd = pty.fork()
    if pid == 0:      # child door: raw mode, hex-echo every byte it receives
        tty.setraw(0)
        os.execv(sys.executable, [sys.executable, '-u', '-c',
                 'import os,sys\n'
                 'while True:\n'
                 ' b=os.read(0,1)\n'
                 ' if not b: break\n'
                 ' os.write(1,("%02x "%b[0]).encode())\n'])
    tty.setraw(fd)

    def read_hex(want, wait=3.0):
        got = b''
        import time
        end = time.time() + wait
        while time.time() < end and got.count(b' ') < want:
            r, _, _ = select.select([fd], [], [], 0.1)
            if r:
                got += os.read(fd, 100)
        return got.decode().split()

    async def scenario():
        reader = asyncio.StreamReader()

        async def to_door(b):
            os.write(fd, b)
        task = asyncio.ensure_future(pump_caller_input(
            reader, AbortKeyFilter(), to_door, flush_after=0.2))
        reader.feed_data(b'\xff\x00A\x1d\x1dB')
        await asyncio.sleep(0.05)
        reader.feed_data(b'\x1d')                 # lone ^], then nothing
        await asyncio.sleep(0.6)                  # flush timer releases it
        reader.feed_data(b'\x1dq')                # real abort
        return await asyncio.wait_for(task, 3)
    try:
        why = asyncio.run(scenario())
        seen = read_hex(7)
    finally:
        os.kill(pid, 9)
        os.waitpid(pid, 0)
    assert why == 'abort'
    assert seen == ['ff', '00', '41', '1d', '1d', '42', '1d'], seen
