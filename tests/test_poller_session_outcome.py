"""Poll completion, GOT receipts and the remaining peer queue are separate."""
from contextlib import contextmanager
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
def test_incomplete_session_is_partial_even_with_no_outbound(app, node_poll):
    network, _, node = peer(node_poll)
    with client_result(node, dict(sent=0, received=[], session_completed=False)):
        log = run(app, network, node)
    assert log.status == 'partial'
    assert log.completed_at is not None  # Attempt ended, protocol did not.
    assert log.session_completed is False
    assert (log.messages_sent, log.messages_pending) == (0, 0)
    assert 'did not complete its EOB exchange' in log.error_message


@pytest.mark.parametrize('node_poll', [False, True])
def test_pending_is_fresh_queue_snapshot_not_batch_minus_receipts(app, node_poll):
    network, area, node = peer(node_poll)
    first = queued(network, area, node, 'first')

    def exchange(*args, **kwargs):
        queued(network, area, node, 'arrived during poll')
        return dict(sent=1, received=[], session_completed=True)

    with client_result(node, side_effect=exchange):
        log = run(app, network, node)
    assert (log.messages_sent, log.messages_pending, log.status) == (1, 1, 'partial')
    assert log.session_completed is True
    if not node:
        assert first.sent_at is not None


@pytest.mark.parametrize('direct_default', [False, True])
def test_pending_excludes_netmail_reserved_for_other_routes(app, direct_default):
    network, _, node = peer()
    network.default_direct = direct_default
    flags = ({'is_hold': True}, {'is_crash': True})
    if direct_default:
        flags += ({},)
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
