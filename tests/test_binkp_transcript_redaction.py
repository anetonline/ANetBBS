"""Authentication data must never reach either side's transcript buffer."""
import asyncio
import logging

import pytest

from anetbbs.echomail import binkp, binkp_server
from tests.test_binkp_poll_in_progress_visibility import _FakeWriter, _ScriptedReader
from tests.test_binkp_session_outcome import ScriptedSocket, client_for, command


@pytest.mark.parametrize('argument', ['lab password\r\nsecond line', 'CRAM-MD5-lab-response'],
                         ids=['plaintext', 'cram'])
def test_pwd_hidden_before_append_without_changing_frames(argument, monkeypatch):
    peer = ScriptedSocket([])
    client = client_for(peer, monkeypatch)
    client._sock = peer
    writer, inbound = _FakeWriter(), []
    frame = command(binkp.CMD_PWD, argument)

    client._send_cmd(binkp.CMD_PWD, argument)
    assert peer.sent == [frame]
    reader = _ScriptedReader([(True, frame[2:])])
    assert asyncio.run(binkp_server._recv_frame(reader, inbound)) == (True, frame[2:])

    # Even an unexpected PWD in the opposite direction must stay private.
    asyncio.run(binkp_server._send_cmd(writer, binkp.CMD_PWD, argument, inbound))
    assert writer.sent == [frame]
    peer.frames.appendleft(writer.sent[0])
    assert client._recv_frame_logged() == (True, frame[2:])
    for lines in (inbound, client._transcript):
        assert sorted(line.split(' ', 1)[1] for line in lines) == [
            '<< CMD PWD: [REDACTED]', '>> CMD PWD: [REDACTED]']


def test_cram_negotiation_keeps_other_options(tmp_path, monkeypatch, caplog):
    peer = ScriptedSocket([command(binkp.CMD_EOB)])
    challenge = '0123456789abcdef'
    peer.frames.appendleft(command(binkp.CMD_NUL, f'OPT NR cram-md5-{challenge} MB'))
    client = client_for(peer, monkeypatch)
    with caplog.at_level(logging.DEBUG, logger=binkp.__name__):
        client.poll([], data_dir=str(tmp_path))
    response, = [f[3:].decode() for f in peer.sent if f[2] == binkp.CMD_PWD]
    assert response.startswith('CRAM-MD5-')
    text = '\n'.join(client._transcript)
    assert 'OPT NR CRAM-MD5-[REDACTED] MB' in text
    assert '>> CMD PWD: [REDACTED]' in text
    for secret in (challenge, response):
        assert secret not in text and secret not in caplog.text


def test_unexpected_pwd_while_waiting_for_got_is_not_debug_logged(caplog):
    reader = _ScriptedReader([
        (True, command(binkp.CMD_PWD, 'lab-only-secret')[2:]),
        (True, command(binkp.CMD_GOT, 'test.pkt 1 0')[2:]),
    ])
    with caplog.at_level(logging.DEBUG, logger=binkp_server.__name__):
        assert asyncio.run(binkp_server._send_pkt_file(
            reader, _FakeWriter(), 'test.pkt', b'x', 'lab', {}, []))
    assert 'lab-only-secret' not in caplog.text
    assert 'body=[REDACTED]' in caplog.text
