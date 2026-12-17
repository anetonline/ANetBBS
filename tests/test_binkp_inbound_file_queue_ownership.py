import asyncio
from pathlib import Path

import pytest
from flask import Flask

from anetbbs.echomail import binkp_server as server
from anetbbs.echomail.freq import req_filename_for_address
from anetbbs.models import (
    BinkPNode, EchomailNetwork, FileArea, FreqRequest, HatchQueue, NetmailMessage, db,
)
from tests.test_binkp_finish_before_import_ordering import (
    _FakeWriter, _ScriptedReader, _cmd_payload,
)


@pytest.mark.parametrize('upstream,competing_address,send_spool,send_address_queues', [
    pytest.param(True, None, True, True, id='unique-upstream'),
    pytest.param(False, None, True, True, id='unique-downstream'),
    pytest.param(True, '21:5/12', False, False, id='upstream-shares-address-with-node'),
    pytest.param(True, '21:5/12 ', False, True, id='upstream-shares-only-spool'),
    pytest.param(False, '21:5/12 ', False, True, id='downstream-shares-only-spool'),
])
def test_inbound_file_queues_require_a_unique_owner(
        tmp_path, monkeypatch, upstream, competing_address, send_spool, send_address_queues):
    address = '21:5/12'
    local_address = '21:5/30'
    password = 'synthetic-key'
    database = tmp_path / 'ownership.db'
    apps = []

    def new_app():
        app = Flask(__name__)
        app.config.update(SQLALCHEMY_DATABASE_URI=f'sqlite:///{database.as_posix()}',
                          DATA_DIR=str(tmp_path), ECHOMAIL_POLL_ENABLED=False)
        apps.append(app)
        return app

    monkeypatch.setenv('BINKP_OUTBOUND_DIR', str(tmp_path / 'outbound'))
    spool = Path(server.resolve_outbound_dir(str(tmp_path), address))
    spool.mkdir(parents=True)
    loose_file = spool / 'spool.txt'
    loose_file.write_bytes(b'Synthetic spool item')
    hatch_file = tmp_path / 'hatch.txt'
    hatch_file.write_bytes(b'Synthetic hatch item')
    if competing_address is not None:
        # A legacy stored value with trailing space uses the same spool key.
        assert Path(server.resolve_outbound_dir(str(tmp_path), competing_address)) == spool

    app = new_app()
    db.init_app(app)
    with app.app_context():
        db.create_all()
        owner = EchomailNetwork(name='Authenticated link', network_type='binkp',
                                our_address=local_address, is_active=True,
                                hub_address=address if upstream else local_address,
                                binkp_password=password)
        other = EchomailNetwork(name='Other link', network_type='binkp', is_active=False,
                                hub_address=competing_address if not upstream else '21:5/99')
        qwk = EchomailNetwork(name='Unrelated QWK', network_type='qwk', hub_address=address)
        area = FileArea(tag='SYNTH.TEST')
        db.session.add_all([owner, other, qwk, area])
        db.session.flush()
        if not upstream:
            db.session.add(BinkPNode(name='Authenticated node', ftn_address=address,
                                     password=password, network_id=owner.id, is_active=True))
        elif competing_address is not None:
            db.session.add(BinkPNode(id=owner.id, name='Other node', ftn_address=competing_address,
                                     password='other-key', network_id=other.id, is_active=False))
        for network, subject in ((owner, 'Authorized Hold'), (other, 'Other Hold')):
            db.session.add(NetmailMessage(
                network_id=network.id, from_address=local_address, to_address=address,
                from_name='Local Sysop', to_name='Peer', subject=subject, body='Synthetic mail',
                is_hold=True, status='queued', direction='outbound',
            ))
        db.session.add_all([
            HatchQueue(file_area_id=area.id, peer_address=address,
                       binary_path=str(hatch_file), filename=hatch_file.name),
            FreqRequest(target_address=address, filename_pattern='request.txt'),
        ])
        db.session.commit()

    sent = {}

    async def accept_transfer(reader, writer, filename, data, *args, **kwargs):
        assert filename not in sent
        sent[filename] = data
        return True

    writer = _FakeWriter()
    reader = _ScriptedReader([
        (True, _cmd_payload(server.CMD_ADR, address)),
        (True, _cmd_payload(server.CMD_PWD, password)),
        (True, _cmd_payload(server.CMD_EOB)),
    ])
    monkeypatch.setattr(server, '_new_app', new_app)
    monkeypatch.setattr(server, '_send_pkt_file', accept_transfer)
    try:
        asyncio.run(server._handle_connection(reader, writer, local_address, 'Synthetic listener'))

        assert writer.closed
        assert any(frame[2:] == _cmd_payload(server.CMD_OK, 'secure') for frame in writer.sent)
        packets = [data for name, data in sent.items() if name.endswith('.pkt')]
        assert len(packets) == 1
        assert [msg['subject'] for msg in server._parse_ftn_packet(packets[0])] == ['Authorized Hold']
        assert ('spool.txt' in sent) is send_spool
        assert loose_file.is_file() is not send_spool
        archived_file = spool / 'sent' / loose_file.name
        assert archived_file.is_file() is send_spool
        assert (archived_file if send_spool else loose_file).read_bytes() == b'Synthetic spool item'
        assert ('hatch.txt' in sent) is send_address_queues
        assert ('hatch.tic' in sent) is send_address_queues
        assert (req_filename_for_address(address) in sent) is send_address_queues
        with app.app_context():
            expected_status = 'sent' if send_address_queues else 'pending'
            for entry in (HatchQueue.query.one(), FreqRequest.query.one()):
                assert entry.status == expected_status
                assert (entry.sent_at is not None) is send_address_queues
            assert {mail.subject: mail.status for mail in NetmailMessage.query.all()} == {
                'Authorized Hold': 'sent', 'Other Hold': 'queued',
            }
    finally:
        for created in apps:
            with created.app_context():
                db.session.remove()
                if 'sqlalchemy' in created.extensions:
                    db.engine.dispose()
