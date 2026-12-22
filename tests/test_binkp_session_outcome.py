"""Session completion is independent of outbound acknowledgements.

Scripted sockets carry actual encoded frames through the native handshake,
send, receive and disconnect methods. No ACK or receive method is replaced.
"""
from collections import deque
import socket

import pytest

from anetbbs.echomail import binkp
from tests.test_binkp_send_ack_gating import _FakeMessage


def command(code, text=''):
    return binkp._build_cmd(code, text)


def got_for_offer(peer):
    return command(binkp.CMD_GOT, peer.offer)


class ScriptedSocket:
    def __init__(self, frames, fail_eob_at=None):
        self.frames = deque([
            command(binkp.CMD_ADR, '1:114/0'), command(binkp.CMD_OK, 'secure'),
            *frames,
        ])
        self.buffer = b''
        self.sent = []
        self.offer = None
        self.eob_attempts = 0
        self.fail_eob_at = fail_eob_at
        self.fail_next_non_eob = False
        self.closed = False

    def recv(self, size):
        if not self.buffer:
            if not self.frames:
                return b''
            value = self.frames.popleft()
            if isinstance(value, Exception):
                raise value
            self.buffer = value(self) if callable(value) else value
        value, self.buffer = self.buffer[:size], self.buffer[size:]
        return value

    def sendall(self, frame):
        is_command = bool(int.from_bytes(frame[:2], 'big') & 0x8000)
        if self.fail_next_non_eob and (not is_command or frame[2] != binkp.CMD_EOB):
            self.fail_next_non_eob = False
            raise BrokenPipeError('scripted uncertain new-batch send')
        if int.from_bytes(frame[:2], 'big') & 0x8000:
            if frame[2] == binkp.CMD_FILE:
                self.offer = ' '.join(frame[3:].decode('ascii').split()[:3])
            if frame[2] == binkp.CMD_EOB:
                self.eob_attempts += 1
                if self.fail_eob_at and self.eob_attempts >= self.fail_eob_at:
                    raise BrokenPipeError('scripted failed EOB')
        self.sent.append(frame)

    def settimeout(self, value):
        self.timeout = value

    def close(self):
        self.closed = True


def client_for(peer, monkeypatch):
    monkeypatch.setattr(binkp.socket, 'create_connection', lambda *args, **kwargs: peer)
    return binkp.BinkPClient(host='127.0.0.1', port=24554,
                           our_address='1:114/30', hub_address='1:114/0',
                           password='secret')


@pytest.mark.parametrize('reply,queued,sent', [
    (None, False, 0), (got_for_offer, True, 1),
    (command(binkp.CMD_SKIP, 'retry later'), True, 0),
], ids=['empty', 'acknowledged', 'unacknowledged'])
def test_complete_session_does_not_imply_a_message_ack(reply, queued, sent,
                                                     tmp_path, monkeypatch):
    frames = ([reply] if reply is not None else []) + [
        command(binkp.CMD_EOB), command(binkp.CMD_EOB),
    ]
    peer = ScriptedSocket(frames)
    client = client_for(peer, monkeypatch)
    result = client.poll([_FakeMessage()] if queued else [], data_dir=str(tmp_path))
    assert result['session_completed'] is True
    assert client.session_completed is True
    assert result['sent'] == sent
    assert client.acknowledged_messages == sent
    assert result['received'] == []
    assert peer.eob_attempts == 2 and peer.closed


@pytest.mark.parametrize('frames', [
    [], [command(binkp.CMD_EOB)],
    [socket.timeout('scripted timeout')],
    [command(binkp.CMD_EOB), socket.timeout('scripted timeout')],
    [command(binkp.CMD_ERR, 'peer failed')],
    [command(binkp.CMD_EOB), command(binkp.CMD_ERR, 'peer failed')],
], ids=['eof', 'one-eob-eof', 'timeout', 'one-eob-timeout', 'error', 'one-eob-error'])
def test_legacy_clean_returns_do_not_fabricate_protocol_completion(frames,
                                                                  tmp_path, monkeypatch):
    peer = ScriptedSocket(frames)
    client = client_for(peer, monkeypatch)
    result = client.poll(data_dir=str(tmp_path))
    assert result['session_completed'] is False
    assert client.session_completed is False
    assert result['connection_lost'] is False
    assert result['sent'] == 0 and result['received'] == []
    assert peer.closed


@pytest.mark.parametrize('early_eobs,completed', [(0, True), (1, True), (2, False)])
def test_ack_between_interleaved_eobs(early_eobs, completed, tmp_path, monkeypatch):
    peer = ScriptedSocket([
        *[command(binkp.CMD_EOB) for _ in range(early_eobs)], got_for_offer,
        *[command(binkp.CMD_EOB) for _ in range(2 - early_eobs)],
    ])
    client = client_for(peer, monkeypatch)
    result = client.poll([_FakeMessage()], data_dir=str(tmp_path))
    # EOB, GOT, EOB is binkd's normal two-batch end: the GOT closes batch
    # one and the second EOB ends the empty batch two (audit after
    # v1.1.95; FTS-1026 sec. 6). Two EOBs before the ack cannot both
    # follow the transfer, so that order still reads as incomplete.
    assert result['session_completed'] is completed
    assert result['sent'] == 1
    assert peer.eob_attempts == 2


@pytest.mark.parametrize('interleaved', [False, True])
def test_two_eobs_do_not_hide_an_incomplete_inbound_file(interleaved, tmp_path, monkeypatch):
    frames = [command(binkp.CMD_FILE, 'incomplete.bin 9 17 0'), binkp._build_data(b'abc')]
    if interleaved:
        frames += [got_for_offer]
    frames += [command(binkp.CMD_EOB), command(binkp.CMD_EOB)]
    peer = ScriptedSocket(frames)
    client = client_for(peer, monkeypatch)
    result = client.poll([_FakeMessage()] if interleaved else [], data_dir=str(tmp_path))
    assert result['session_completed'] is False
    assert result['sent'] == int(interleaved)
    assert result['received'] == []
    assert not any(frame[2] == binkp.CMD_GOT for frame in peer.sent
                   if int.from_bytes(frame[:2], 'big') & 0x8000)


@pytest.mark.parametrize('interleaved', [False, True])
def test_complete_inbound_file_allows_session_completion(interleaved, tmp_path, monkeypatch):
    message = _FakeMessage()
    message.msg_id = '1:114/0 session-outcome-inbound'
    packet = binkp._build_ftn_packet([message], '1:114/0', '1:114/30')
    frames = [command(binkp.CMD_FILE, f'complete.pkt {len(packet)} 17 0'),
              binkp._build_data(packet)]
    if interleaved:
        frames += [got_for_offer]
    frames += [command(binkp.CMD_EOB), command(binkp.CMD_EOB)]
    peer = ScriptedSocket(frames)
    client = client_for(peer, monkeypatch)
    result = client.poll([_FakeMessage()] if interleaved else [], data_dir=str(tmp_path))
    assert result['session_completed'] is True
    assert result['sent'] == int(interleaved)
    assert [row['msg_id'] for row in result['received']] == [message.msg_id]
    replies = [frame[3:].decode('ascii') for frame in peer.sent
               if int.from_bytes(frame[:2], 'big') & 0x8000 and frame[2] == binkp.CMD_GOT]
    assert replies == [f'complete.pkt {len(packet)} 17']


@pytest.mark.parametrize('interleaved', [False, True])
def test_zero_length_offer_reports_actual_state_without_a_new_ack(interleaved, tmp_path, monkeypatch):
    frames = [command(binkp.CMD_FILE, 'empty.bin 0 17 0')]
    if interleaved:
        frames += [got_for_offer]
    frames += [command(binkp.CMD_EOB), command(binkp.CMD_EOB)]
    peer = ScriptedSocket(frames)
    client = client_for(peer, monkeypatch)
    result = client.poll([_FakeMessage()] if interleaved else [], data_dir=str(tmp_path))
    assert result['session_completed'] is False
    assert result['received'] == []
    assert client._inbound_state['pending_file'] == 'empty.bin'
    assert client._inbound_state['pending_size'] == 0
    assert command(binkp.CMD_GOT, 'empty.bin 0 17') not in peer.sent


@pytest.mark.parametrize('interleaved', [False, True])
@pytest.mark.parametrize('replacement_complete', [False, True])
def test_replacement_offer_reports_current_receive_state(interleaved, replacement_complete,
                                                         tmp_path, monkeypatch):
    size = 3 if replacement_complete else 9
    frames = [command(binkp.CMD_FILE, 'abandoned.bin 9 17 0'), binkp._build_data(b'old'),
              command(binkp.CMD_FILE, f'current.bin {size} 18 0'), binkp._build_data(b'new')]
    if interleaved:
        frames += [got_for_offer]
    frames += [command(binkp.CMD_EOB), command(binkp.CMD_EOB)]
    peer = ScriptedSocket(frames)
    client = client_for(peer, monkeypatch)
    result = client.poll([_FakeMessage()] if interleaved else [], data_dir=str(tmp_path))
    assert result['session_completed'] is replacement_complete
    assert client._inbound_state['pending_file'] == (None if replacement_complete else 'current.bin')
    replies = [frame[3:].decode('ascii') for frame in peer.sent
               if int.from_bytes(frame[:2], 'big') & 0x8000 and frame[2] == binkp.CMD_GOT]
    assert replies == (['current.bin 3 18'] if replacement_complete else [])
    assert '_pending_inbound_files' not in vars(client)


def test_intentionally_skipped_offer_is_not_an_unfinished_receive(tmp_path, monkeypatch):
    peer = ScriptedSocket([
        command(binkp.CMD_FILE, 'empty.bin 0 17 0'),
        command(binkp.CMD_FILE, f'too-big.bin {binkp.MAX_INBOUND_FILE_SIZE + 1} 18 0'),
        command(binkp.CMD_EOB), command(binkp.CMD_EOB),
    ])
    client = client_for(peer, monkeypatch)
    result = client.poll(data_dir=str(tmp_path))
    assert result['session_completed'] is True
    assert client._inbound_state['pending_skip'] is True
    assert any(frame[2] == binkp.CMD_SKIP for frame in peer.sent
               if int.from_bytes(frame[:2], 'big') & 0x8000)


@pytest.mark.parametrize('traffic', ['file-data', 'data', 'nul', 'got'])
def test_frames_between_eobs_do_not_prove_a_completed_batch(traffic, tmp_path, monkeypatch):
    message = _FakeMessage()
    message.msg_id = '1:114/0 session-outcome-between-eobs'
    packet = binkp._build_ftn_packet([message], '1:114/0', '1:114/30')
    between = {
        'file-data': [command(binkp.CMD_FILE, f'between.pkt {len(packet)} 17 0'),
                      binkp._build_data(packet)],
        'data': [binkp._build_data(b'unsolicited bytes')],
        'nul': [command(binkp.CMD_NUL, 'synthetic info')],
        'got': [command(binkp.CMD_GOT, 'other.pkt 1 17')],
    }[traffic]
    peer = ScriptedSocket([command(binkp.CMD_EOB), *between, command(binkp.CMD_EOB)])
    client = client_for(peer, monkeypatch)
    result = client.poll(data_dir=str(tmp_path))
    assert result['session_completed'] is False
    assert client.session_completed is False
    assert result['sent'] == 0
    assert [row['msg_id'] for row in result['received']] == (
        [message.msg_id] if traffic == 'file-data' else [])
    assert peer.eob_attempts == 2 and peer.closed


@pytest.mark.parametrize('outgoing', ['command', 'data'])
@pytest.mark.parametrize('failed_send', [False, True])
def test_our_traffic_invalidates_previously_observed_eobs(outgoing, failed_send,
                                                        tmp_path, monkeypatch):
    peer = ScriptedSocket([command(binkp.CMD_EOB), command(binkp.CMD_EOB)])
    client = client_for(peer, monkeypatch)
    client._connect()
    try:
        client._handshake()
        for _ in range(2):
            is_command, frame = client._recv_frame_logged()
            assert is_command and frame == bytes([binkp.CMD_EOB])
        peer.fail_next_non_eob = failed_send

        def send_new_batch():
            if outgoing == 'command':
                client._send_cmd(binkp.CMD_NUL, 'synthetic new batch')
            else:
                client._send_data(b'synthetic new batch')

        if failed_send:
            with pytest.raises(BrokenPipeError, match='uncertain new-batch send'):
                send_new_batch()
        else:
            send_new_batch()
        assert client._receive_messages(str(tmp_path)) == []
        assert client.session_completed is False
    finally:
        client._disconnect()


def test_peer_error_during_send_remains_incomplete_after_eobs(tmp_path, monkeypatch):
    peer = ScriptedSocket([
        command(binkp.CMD_ERR, 'packet refused'),
        command(binkp.CMD_EOB), command(binkp.CMD_EOB),
    ])
    client = client_for(peer, monkeypatch)
    result = client.poll([_FakeMessage()], data_dir=str(tmp_path))
    assert result['session_completed'] is False
    assert result['session_error'] is True
    assert result['sent'] == 0


@pytest.mark.parametrize('reply,sent,peer_error', [
    (ConnectionResetError('reset while awaiting GOT'), 0, False),
    (got_for_offer, 1, False),
    (command(binkp.CMD_ERR, 'peer failed'), 0, True),
], ids=['reset-before-got', 'got-before-reset', 'peer-error'])
def test_failed_first_eob_preserves_message_outcome(reply, sent, peer_error, tmp_path, monkeypatch):
    peer = ScriptedSocket([reply], fail_eob_at=1)
    client = client_for(peer, monkeypatch)
    result = client.poll([_FakeMessage()], data_dir=str(tmp_path))
    assert result['sent'] == client.acknowledged_messages == sent
    assert result['session_error'] is peer_error
    assert result['connection_lost'] is True
    assert result['session_completed'] is False
    assert peer.eob_attempts == 1 and peer.closed


def test_failed_first_eob_without_a_message_batch_still_raises(tmp_path, monkeypatch):
    peer = ScriptedSocket([], fail_eob_at=1)
    with pytest.raises(BrokenPipeError):
        client_for(peer, monkeypatch).poll(data_dir=str(tmp_path))
    assert peer.closed


def test_failed_second_eob_send_is_not_protocol_completion(tmp_path, monkeypatch):
    peer = ScriptedSocket([
        command(binkp.CMD_EOB), command(binkp.CMD_EOB), got_for_offer,
    ], fail_eob_at=2)
    client = client_for(peer, monkeypatch)
    result = client.poll([_FakeMessage()], data_dir=str(tmp_path))
    assert result['sent'] == 1
    assert result['session_completed'] is False


def test_completion_and_error_observations_reset_between_polls(tmp_path, monkeypatch):
    client = binkp.BinkPClient(host='127.0.0.1', port=24554,
                             our_address='1:114/30', hub_address='1:114/0', password='secret')
    for frames, expected in [
        ([command(binkp.CMD_EOB), command(binkp.CMD_EOB)], True),
        ([command(binkp.CMD_ERR, 'peer failed')], False),
        ([command(binkp.CMD_FILE, 'incomplete.bin 9 17 0'), binkp._build_data(b'abc'),
          command(binkp.CMD_EOB), command(binkp.CMD_EOB)], False),
        ([command(binkp.CMD_EOB), command(binkp.CMD_EOB)], True),
    ]:
        peer = ScriptedSocket(frames)
        monkeypatch.setattr(binkp.socket, 'create_connection', lambda *args, **kwargs: peer)
        result = client.poll(data_dir=str(tmp_path))
        assert result['session_completed'] is expected
        assert client.session_completed is expected
        assert result['sent'] == 0


def test_completion_resets_before_a_failed_connection(tmp_path, monkeypatch):
    client = client_for(ScriptedSocket([command(binkp.CMD_EOB), command(binkp.CMD_EOB)]),
                        monkeypatch)
    assert client.poll(data_dir=str(tmp_path))['session_completed'] is True

    def failed_connection(*args, **kwargs):
        raise ConnectionError('scripted failed connection')

    monkeypatch.setattr(binkp.socket, 'create_connection', failed_connection)
    with pytest.raises(ConnectionError, match='scripted failed connection'):
        client.poll(data_dir=str(tmp_path))
    assert client.session_completed is False
    assert client._inbound_state is None
