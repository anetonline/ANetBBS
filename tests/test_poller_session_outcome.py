"""Poll completion, GOT receipts and the remaining peer queue are separate."""
from contextlib import closing, contextmanager
import sqlite3
from unittest.mock import patch

import pytest
from flask import Flask

from anetbbs.echomail import poller
from anetbbs.models import (db, BinkPHoldQueue, BinkPNode, EchoArea,
                            EchomailMessage, EchomailNetwork, EchomailPollLog,
                            NetmailMessage)


@pytest.fixture
def app(tmp_path):
    app = Flask(__name__)
    app.config.update(SQLALCHEMY_DATABASE_URI=f'sqlite:///{(tmp_path / "poll.db").as_posix()}',
                      DATA_DIR=str(tmp_path), ECHOMAIL_DATA_DIR=str(tmp_path / 'echo'))
    db.init_app(app)
    with app.app_context():
        db.create_all()
        # Direct delivery uses a different route and is not this poll's batch.
        with patch('anetbbs.echomail.direct_netmail.retry_queued_netmail', return_value=0):
            yield app
        db.session.remove()
        db.engine.dispose()


def peer(with_node=False):
    network = EchomailNetwork(name='Outcome Lab', network_type='binkp',
        our_address='65000:72/1', hub_address='65000:72/2',
        binkp_host='unused.example.invalid')
    db.session.add(network)
    db.session.flush()
    area = EchoArea(network_id=network.id, tag='LAB.OUTCOME', name='Lab')
    db.session.add(area)
    node = None
    if with_node:
        node = BinkPNode(network_id=network.id, name='Lab Node',
            ftn_address='65000:72/2', binkp_host='unused.example.invalid', password='synthetic')
        db.session.add(node)
    db.session.commit()
    return network, area, node


def queued(network, area, node=None, subject='Synthetic pending message'):
    message = EchomailMessage(network_id=network.id, area_id=area.id,
        from_name='Lab Author', to_name='All', subject=subject, body='Synthetic text',
        msg_id=f'65000:72/1 {subject}', direction='outbound')
    db.session.add(message)
    db.session.flush()
    if node:
        db.session.add(BinkPHoldQueue(node_id=node.id, message_id=message.id, status='pending'))
    db.session.commit()
    return message


@contextmanager
def client_result(node, result=None, side_effect=None):
    method = '_run_node_client' if node else '_run_client'
    with patch.object(poller, method, return_value=result, side_effect=side_effect) as client:
        yield client


def run(app, network, node):
    (poller._do_poll_node(app, node) if node else poller._do_poll(app, network))
    return EchomailPollLog.query.order_by(EchomailPollLog.id.desc()).first()


@pytest.mark.parametrize('node_poll', [False, True])
@pytest.mark.parametrize('case,ack,pending,status', [
    ('empty', 0, 0, 'success'), ('got', 1, 0, 'success'), ('skip', 0, 1, 'partial'),
])
def test_completed_session_records_receipts_and_pending(app, node_poll, case, ack, pending, status):
    network, area, node = peer(node_poll)
    message = queued(network, area, node) if case != 'empty' else None
    result = dict(sent=ack, received=[], session_completed=True)
    with client_result(node, result):
        log = run(app, network, node)
    assert log.completed_at is not None
    assert log.session_completed is True
    assert (log.messages_sent, log.messages_pending, log.status) == (ack, pending, status)
    if message:
        if node:
            hold = BinkPHoldQueue.query.filter_by(node_id=node.id, message_id=message.id).one()
            assert hold.status == ('sent' if ack else 'pending')
            assert (hold.sent_at is not None) == bool(ack)
        else:
            assert (message.sent_at is not None) == bool(ack)
    if pending:
        assert '1 outbound message(s) still pending for this peer' in log.error_message


@pytest.mark.parametrize('node_poll', [False, True])
def test_incomplete_session_alone_does_not_make_poll_partial(app, node_poll):
    network, _, node = peer(node_poll)
    with client_result(node, dict(sent=0, received=[], session_completed=False)):
        log = run(app, network, node)
    assert log.status == 'success'
    assert log.completed_at is not None  # Attempt ended, protocol did not.
    assert log.session_completed is False
    assert (log.messages_sent, log.messages_pending) == (0, 0)
    assert log.error_message is None


@pytest.mark.parametrize('node_poll', [False, True])
def test_peer_error_makes_poll_partial_without_pending_mail(app, node_poll):
    network, _, node = peer(node_poll)
    with client_result(node, dict(sent=0, received=[], session_completed=False,
                                 session_error=True)):
        log = run(app, network, node)
    assert log.status == 'partial'
    assert log.session_completed is False
    assert (log.messages_sent, log.messages_pending) == (0, 0)
    assert log.error_message == 'BinkP peer reported M_ERR'


@pytest.mark.parametrize('node_poll', [False, True])
@pytest.mark.parametrize('has_message', [False, True], ids=['empty', 'acknowledged'])
def test_single_round_clean_exchange_records_success(app, node_poll, has_message,
                                                     tmp_path, monkeypatch):
    from anetbbs.echomail import binkp
    from tests.test_binkp_session_outcome import ScriptedSocket, command, got_for_offer

    network, area, node = peer(node_poll)
    if has_message:
        queued(network, area, node)
    frames = ([got_for_offer] if has_message else []) + [command(binkp.CMD_EOB)]
    sock = ScriptedSocket(frames)
    sock.frames[0] = command(binkp.CMD_ADR, network.hub_address)
    monkeypatch.setattr(binkp.socket, 'create_connection', lambda *args, **kwargs: sock)

    def exchange(*args, **kwargs):
        outbound = args[2 if node_poll else 1]
        client = binkp.BinkPClient(host='127.0.0.1', port=24554,
            our_address=network.our_address, hub_address=network.hub_address,
            password='synthetic')
        return client.poll(outbound_messages=outbound, data_dir=str(tmp_path))

    with client_result(node, side_effect=exchange):
        log = run(app, network, node)
    assert (log.status, log.session_completed) == ('success', False)
    assert (log.messages_sent, log.messages_pending) == (int(has_message), 0)
    assert log.error_message is None
    assert sock.closed


@pytest.mark.parametrize('node_poll', [False, True], ids=['hub', 'node'])
@pytest.mark.parametrize('reply,fail_eob,lost', [
    ('got', 1, True),
    ('reset', 1, True),
    ('reset', None, True),  # A local EOB write may still succeed after a read failure.
    ('got-reset', None, True),
    ('got', None, False),   # BinkP/1.0: one peer EOB, then EOF.
    ('got', 2, False),      # The peer may already be gone by our second EOB.
    ('err', None, False),
    ('err', 1, True),
], ids=['after-got', 'before-got', 'read-reset', 'reset-after-eob-write', 'single-round',
        'single-round-closed', 'peer-error', 'peer-error-and-reset'])
def test_connection_loss_in_poll_history(app, node_poll, reply, fail_eob, lost, monkeypatch):
    from anetbbs.echomail import binkp
    from tests.test_binkp_session_outcome import ScriptedSocket, command, got_for_offer

    network, area, node = peer(node_poll)
    network.binkp_password = 'outbound-lab-password'
    password = node.password if node else network.binkp_password
    message_id = queued(network, area, node).id
    frames = {
        'got': [got_for_offer, command(binkp.CMD_EOB)],
        'got-reset': [got_for_offer, ConnectionResetError('reset reading peer EOB')],
        'reset': [ConnectionResetError('reset waiting for GOT')],
        'err': [command(binkp.CMD_ERR, 'packet refused'), command(binkp.CMD_EOB)],
    }
    sock = ScriptedSocket(frames[reply], fail_eob_at=fail_eob)
    sock.frames[0] = command(binkp.CMD_ADR, network.hub_address)
    monkeypatch.setattr(binkp.socket, 'create_connection', lambda *args, **kwargs: sock)

    log_id = run(app, network, node).id
    db.session.remove()
    log = db.session.get(EchomailPollLog, log_id)
    assert '>> CMD PWD: [REDACTED]' in log.transcript
    assert password not in log.transcript
    ack = reply in ('got', 'got-reset')
    assert log.session_completed is False
    assert log.status == ('success' if ack else 'partial')
    assert (log.messages_sent, log.messages_pending) == (int(ack), int(not ack))
    delivery = (BinkPHoldQueue.query.filter_by(message_id=message_id).one() if node_poll
                else db.session.get(EchomailMessage, message_id))
    assert (delivery.sent_at is not None) == ack
    details = log.error_message or ''
    assert details.count('Connection lost before end of session') == int(lost)
    assert ('BinkP peer reported M_ERR' in details) == (reply == 'err')
    if reply == 'err':
        assert 'packet refused' in log.transcript
    if not ack:
        assert '1 outbound message(s) still pending for this peer' in details
    if ack and not lost:
        assert log.error_message is None


@pytest.mark.parametrize('node_poll', [False, True])
def test_unconfirmed_message_is_confirmed_on_next_attempt(app, node_poll):
    network, area, node = peer(node_poll)
    message = queued(network, area, node)
    network_id, node_id = network.id, node.id if node else None
    message_id, msgid = message.id, message.msg_id
    receipts = iter([0, 1])

    def exchange(*args, **kwargs):
        outbound = args[2 if node_poll else 1]
        assert [(m.id, m.msg_id) for m in outbound] == [(message_id, msgid)]
        return dict(sent=next(receipts), received=[], session_completed=True)

    with client_result(node, side_effect=exchange):
        first = run(app, network, node)
        first_id = first.id
        assert (first.status, first.messages_sent, first.messages_pending) == ('partial', 0, 1)
        db.session.remove()
        message = db.session.get(EchomailMessage, message_id)
        if node_poll:
            hold = BinkPHoldQueue.query.filter_by(node_id=node_id, message_id=message_id).one()
            assert hold.status == 'pending' and hold.sent_at is None
        else:
            assert message.sent_at is None
        network = db.session.get(EchomailNetwork, network_id)
        node = db.session.get(BinkPNode, node_id) if node_poll else None
        second = run(app, network, node)
        second_id = second.id
        assert second_id != first_id

    db.session.remove()
    logs = EchomailPollLog.query.order_by(EchomailPollLog.id).all()
    assert [(row.id, row.status, row.session_completed, row.messages_sent, row.messages_pending)
            for row in logs] == [
        (first_id, 'partial', True, 0, 1), (second_id, 'success', True, 1, 0),
    ]
    assert logs[0].error_message and logs[1].error_message is None
    assert all(row.completed_at is not None for row in logs)
    assert EchomailMessage.query.count() == 1
    message = db.session.get(EchomailMessage, message_id)
    assert message.msg_id == msgid
    if node_poll:
        hold = BinkPHoldQueue.query.filter_by(node_id=node_id, message_id=message_id).one()
        assert hold.status == 'sent' and hold.sent_at is not None
    else:
        assert message.sent_at is not None


@pytest.mark.parametrize('node_poll', [False, True])
@pytest.mark.parametrize('ack', [0, 1])
def test_new_mail_before_hub_reply_is_not_pending_for_this_attempt(app, node_poll,
                                                                 ack, tmp_path, monkeypatch):
    from anetbbs.echomail import binkp
    from tests.test_binkp_session_outcome import ScriptedSocket, command, got_for_offer

    network, area, node = peer(node_poll)
    first = queued(network, area, node, 'first')

    def hub_reply(sock):
        queued(network, area, node, 'arrived during poll')
        return got_for_offer(sock) if ack else command(binkp.CMD_SKIP, sock.offer)

    sock = ScriptedSocket([hub_reply, command(binkp.CMD_EOB), command(binkp.CMD_EOB)])
    sock.frames[0] = command(binkp.CMD_ADR, network.hub_address)
    monkeypatch.setattr(binkp.socket, 'create_connection', lambda *args, **kwargs: sock)

    def exchange(*args, **kwargs):
        client = binkp.BinkPClient(host='127.0.0.1', port=24554,
            our_address=network.our_address, hub_address=network.hub_address,
            password='synthetic')
        return client.poll(outbound_messages=args[2 if node_poll else 1], data_dir=str(tmp_path))

    with client_result(node, side_effect=exchange):
        log = run(app, network, node)
    assert (log.messages_sent, log.messages_pending, log.status) == (
        ack, 1 - ack, 'success' if ack else 'partial')
    assert log.session_completed is True
    if node:
        assert BinkPHoldQueue.query.filter_by(node_id=node.id, status='pending').count() == 2 - ack
    else:
        assert (first.sent_at is not None) == bool(ack)
        assert EchomailMessage.query.filter_by(sent_at=None).count() == 2 - ack


@pytest.mark.parametrize('node_poll', [False, True])
@pytest.mark.parametrize('ack', [0, 1])
def test_new_netmail_is_not_counted_against_the_offered_batch(app, node_poll, ack):
    network, _, node = peer(node_poll)

    def enqueue(subject):
        message = NetmailMessage(network_id=network.id, direction='outbound',
            status='queued', from_name='Lab', to_name='Peer', subject=subject,
            msgid=f'65000:72/1 {subject}',
            body='synthetic', from_address=network.our_address,
            to_address=node.ftn_address if node else network.hub_address)
        db.session.add(message)
        db.session.commit()
        return message.id

    offered_id = enqueue('offered')
    later_ids = []

    def exchange(*args, **kwargs):
        outbound = args[2 if node_poll else 1]
        assert [message.msg_id for message in outbound] == ['65000:72/1 offered']
        later_ids.append(enqueue('queued during poll'))
        return dict(sent=ack, received=[], session_completed=True)

    with client_result(node, side_effect=exchange):
        log = run(app, network, node)
    assert (log.messages_sent, log.messages_pending, log.status) == (
        ack, 1 - ack, 'success' if ack else 'partial')
    db.session.remove()
    assert db.session.get(NetmailMessage, offered_id).status == ('sent' if ack else 'queued')
    assert db.session.get(NetmailMessage, later_ids[0]).status == 'queued'


@pytest.mark.parametrize('node_poll', [False, True])
@pytest.mark.parametrize('netmail', [False, True])
def test_pending_reads_fresh_delivery_state_not_cached_objects(app, node_poll, netmail):
    network, area, node = peer(node_poll)
    if netmail:
        message = NetmailMessage(network_id=network.id, direction='outbound',
            status='queued', from_name='Lab', to_name='Peer', subject='offered',
            body='synthetic', from_address=network.our_address,
            to_address=node.ftn_address if node else network.hub_address)
        db.session.add(message)
        db.session.commit()
    else:
        message = queued(network, area, node)
    offered_id = message.id

    def exchange(*args, **kwargs):
        # A separate delivery can stamp an offered row while the ORM still
        # holds its old object. Reporting must read current persisted state.
        with closing(sqlite3.connect(db.engine.url.database)) as connection:
            if netmail:
                connection.execute("UPDATE netmail_messages SET status='sent' WHERE id=?", (offered_id,))
            elif node:
                connection.execute("UPDATE binkp_hold_queue SET status='sent' WHERE node_id=? AND message_id=?",
                                   (node.id, offered_id))
            else:
                connection.execute("UPDATE echomail_messages SET sent_at='2026-12-03 00:00:00' WHERE id=?",
                                   (offered_id,))
            connection.commit()
        return dict(sent=0, received=[], session_completed=True)

    with client_result(node, side_effect=exchange):
        log = run(app, network, node)
    assert (log.messages_sent, log.messages_pending, log.status) == (0, 0, 'success')


@pytest.mark.parametrize('direct_default', [False, True])
def test_pending_excludes_netmail_reserved_for_other_routes(app, direct_default):
    network, _, node = peer()
    # Default Direct no longer reserves unmarked netmail for a direct
    # route (owner decision after v1.1.95); only hold/crash messages are.
    network.default_direct = direct_default
    flags = ({'is_hold': True}, {'is_crash': True})
    for flavor in flags:
        db.session.add(NetmailMessage(network_id=network.id, direction='outbound',
            status='queued', from_name='Lab', to_name='Lab Peer', subject='Other route',
            body='synthetic', from_address='65000:72/1', to_address='65000:72/2', **flavor))
    db.session.commit()
    with client_result(node, dict(sent=0, received=[], session_completed=True)) as client:
        log = run(app, network, node)
    assert client.call_args.args[1] == []
    assert log.messages_pending == 0
    assert NetmailMessage.query.filter_by(status='queued').count() == len(flags)


def test_default_direct_offers_unmarked_netmail_to_hub(app):
    network, _, node = peer()
    network.default_direct = True
    db.session.add(NetmailMessage(network_id=network.id, direction='outbound',
        status='queued', from_name='Lab', to_name='Lab Peer', subject='Via hub',
        body='synthetic', from_address='65000:72/1', to_address='65000:72/2'))
    db.session.commit()
    with client_result(node, dict(sent=1, received=[], session_completed=True)) as client:
        run(app, network, node)
    assert len(client.call_args.args[1]) == 1


def test_qwk_and_old_logs_do_not_invent_protocol_or_queue_history(app):
    network, _, node = peer()
    network.network_type = 'qwk'
    db.session.commit()
    with client_result(node, dict(sent=0, received=[])):
        log = run(app, network, node)
    assert (log.status, log.session_completed, log.messages_pending) == ('success', None, None)
    old_log = EchomailPollLog(network_id=network.id, status='success')
    db.session.add(old_log)
    db.session.commit()
    assert old_log.session_completed is None and old_log.messages_pending is None
