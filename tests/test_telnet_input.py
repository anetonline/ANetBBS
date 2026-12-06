"""Telnet input decoding for door bridges + post-door pause removal."""
import asyncio
import os
import random
import re
import select
import sys
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from anetbbs.games.abort_key import AbortKeyFilter, pump_caller_input
from anetbbs.games.telnet_input import (
    TelnetInputFilter, door_input_decoder, escape_iac, MAX_SB_BYTES)

IAC, SB, SE, WILL, DO, NAWS = 255, 250, 240, 251, 253, 31


def dec(data):
    f = TelnetInputFilter()
    return f.feed(data)


def test_plain_bytes_unchanged():
    assert dec(b'hello \x1b[A\x7f') == b'hello \x1b[A\x7f'


def test_escaped_iac_is_one_ff():
    assert dec(bytes([IAC, IAC])) == b'\xff'
    assert dec(b'a' + bytes([IAC, IAC]) + b'b') == b'a\xffb'


def test_negotiation_is_consumed():
    assert dec(bytes([IAC, WILL, 1, IAC, DO, 3]) + b'x') == b'x'
    assert dec(bytes([IAC, 241]) + b'x') == b'x'          # IAC NOP


def test_naws_reported_and_consumed():
    seen = []
    f = TelnetInputFilter(on_naws=lambda c, r: seen.append((c, r)))
    out = f.feed(bytes([IAC, SB, NAWS, 0, 132, 0, 50, IAC, SE]) + b'k')
    assert out == b'k' and seen == [(132, 50)]


def test_naws_with_escaped_255_in_payload():
    seen = []
    f = TelnetInputFilter(on_naws=lambda c, r: seen.append((c, r)))
    # cols = 255 -> 00 FF sent as 00 FF FF ; rows = 24
    f.feed(bytes([IAC, SB, NAWS, 0, IAC, IAC, 0, 24, IAC, SE]))
    assert seen == [(255, 24)]


def test_cr_nul_becomes_cr_but_cr_lf_kept():
    assert dec(b'\r\x00') == b'\r'
    assert dec(b'\r\n') == b'\r\n'
    assert dec(b'\r\x00\r\x00x') == b'\r\rx'
    assert dec(b'a\x00b') == b'a\x00b'          # NUL elsewhere is data


def test_chunking_never_changes_the_result():
    rng = random.Random(11)
    atoms = [b'a', b'Z', b'\r', b'\x00', b'\n', b'\x1d', bytes([IAC, IAC]),
             bytes([IAC, WILL, 1]), bytes([IAC, 241]),
             bytes([IAC, SB, NAWS, 0, 80, 0, 24, IAC, SE]),
             bytes([IAC, SB, 24, 0, 65, 78, 83, 73, IAC, SE])]
    for _ in range(300):
        stream = b''.join(rng.choice(atoms) for _ in range(rng.randint(0, 14)))
        whole = TelnetInputFilter().feed(stream)
        f = TelnetInputFilter()
        pieces = b''
        i = 0
        while i < len(stream):
            n = rng.randint(1, 4)
            pieces += f.feed(stream[i:i + n])
            i += n
        byte_at_a_time = TelnetInputFilter()
        slow = b''.join(byte_at_a_time.feed(stream[k:k + 1])
                        for k in range(len(stream)))
        assert whole == pieces == slow, stream


def test_unterminated_subnegotiation_cannot_swallow_input_forever():
    f = TelnetInputFilter()
    f.feed(bytes([IAC, SB, 24]) + b'x' * (MAX_SB_BYTES + 10))
    assert f.feed(b'typed') == b'typed'


def test_malformed_sb_recovers():
    f = TelnetInputFilter()
    # IAC inside SB followed by something that is not SE/IAC
    assert f.feed(bytes([IAC, SB, 24, 1, IAC, 241])) == b''
    assert f.feed(b'ok') == b'ok'


def test_escape_iac():
    assert escape_iac(b'a\xffb') == b'a\xff\xffb'
    assert escape_iac(b'abc') == b'abc'


def test_decoder_is_opt_in_per_transport():
    class S:
        pass
    s = S()
    assert door_input_decoder(s) is None                # unknown -> raw
    s.telnet_input = False
    assert door_input_decoder(s) is None                # ssh/ws/rlogin/petscii
    s.telnet_input = True
    assert door_input_decoder(s)(bytes([IAC, IAC])) == b'\xff'


def test_non_telnet_transport_keeps_raw_ff():
    """SSH-style session: no decoder -> 0xFF is data and reaches the door."""
    async def scenario():
        reader = asyncio.StreamReader()
        sent = []

        async def fwd(b):
            sent.append(b)
        reader.feed_data(b'\xff\xffa')
        reader.feed_eof()
        await pump_caller_input(reader, AbortKeyFilter(), fwd, decode=None)
        return b''.join(sent)
    assert asyncio.run(scenario()) == b'\xff\xffa'


def test_pump_with_decoder_end_to_end_on_a_real_pty():
    import pty
    import tty

    pid, fd = pty.fork()
    if pid == 0:
        tty.setraw(0)
        os.execv(sys.executable, [sys.executable, '-u', '-c',
                 'import os\nwhile True:\n b=os.read(0,1)\n'
                 ' if not b: break\n os.write(1,("%02x "%b[0]).encode())\n'])
    tty.setraw(fd)
    resized = []

    def read_hex(want, wait=3.0):
        got = b''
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
        dec_fn = TelnetInputFilter(
            on_naws=lambda c, r: resized.append((c, r))).feed
        task = asyncio.ensure_future(pump_caller_input(
            reader, AbortKeyFilter(), to_door, decode=dec_fn))
        # window-size report, option reply, typed A, Enter as CR NUL,
        # a literal 0xFF (IAC IAC), then the abort sequence
        reader.feed_data(bytes([IAC, SB, NAWS, 0, 100, 0, 40, IAC, SE]))
        reader.feed_data(bytes([IAC, WILL, 1]))
        reader.feed_data(b'A\r\x00')
        reader.feed_data(bytes([IAC, IAC]))
        reader.feed_data(b'\x1dq')
        return await asyncio.wait_for(task, 3)
    try:
        why = asyncio.run(scenario())
        seen = read_hex(3)
    finally:
        os.kill(pid, 9)
        os.waitpid(pid, 0)
    assert why == 'abort'
    assert seen == ['41', '0d', 'ff'], seen          # nothing else leaked
    assert resized == [(100, 40)]


def _src():
    return (Path(__file__).resolve().parents[1]
            / 'anetbbs' / 'games' / 'door_runner.py').read_text()


def test_post_door_pause_prompts_removed_from_normal_exit():
    src = _src()
    assert 'Game ended. Press Enter' not in src
    assert 'Remote disconnected. Press Enter' not in src
    # idle/launch-error prompts are deliberately unchanged
    assert 'Press Enter...' in src


def test_normal_exit_drains_type_ahead():
    src = _src()
    assert len(re.findall(r'await _drain_stale_session_input\(session\)', src)) >= 6


def test_telnet_keepalive_does_not_count_as_activity():
    """IAC NOP keepalives (and other consumed protocol traffic) must not
    reset the door idle timer; only bytes the caller typed do."""
    async def scenario():
        reader = asyncio.StreamReader()
        touched = []
        sent = []

        async def fwd(b):
            sent.append(b)
        reader.feed_data(bytes([IAC, 241]) * 5)              # IAC NOP x5
        reader.feed_data(bytes([IAC, SB, NAWS, 0, 80, 0, 24, IAC, SE]))
        reader.feed_data(b'k')
        reader.feed_eof()
        await pump_caller_input(reader, AbortKeyFilter(), fwd,
                                on_key=lambda: touched.append(1),
                                decode=TelnetInputFilter().feed)
        return len(touched), b''.join(sent)
    assert asyncio.run(scenario()) == (1, b'k')


def test_abort_message_follows_configured_key(monkeypatch):
    from anetbbs.games import door_runner
    monkeypatch.delenv('DOOR_ABORT_KEY', raising=False)
    assert door_runner._abort_label() == 'Ctrl+]'
    monkeypatch.setenv('DOOR_ABORT_KEY', 'Ctrl-^')
    assert door_runner._abort_label() == 'Ctrl+^'
    assert 'Ctrl+]q]' not in _src()       # no hardcoded label left
