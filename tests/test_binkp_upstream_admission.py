import asyncio
from unittest.mock import AsyncMock, Mock

import pytest
from flask import Flask

from anetbbs.echomail import binkp_server as server
from anetbbs.models import db, EchomailNetwork, EchomailPollLog
from tests.test_binkp_finish_before_import_ordering import _FakeWriter


@pytest.mark.parametrize('stored_password', ['configured-test-secret', ''])
@pytest.mark.parametrize('additional_address', [None, '21:5/13'])
def test_inactive_upstream_closes_before_authentication(
        tmp_path, monkeypatch, stored_password, additional_address):
    database = tmp_path / 'admission.sqlite'

    def new_app():
        app = Flask(__name__)
        app.config['SQLALCHEMY_DATABASE_URI'] = f'sqlite:///{database.as_posix()}'
        return app

    address = '21:5/12'
    app = new_app()
    db.init_app(app)
    with app.app_context():
        db.create_all()
        db.session.add_all([
            EchomailNetwork(name='Unrelated QWK', network_type='qwk', hub_address=address),
            EchomailNetwork(name='Disabled upstream', network_type='binkp', hub_address=address,
                            is_active=False, binkp_password=stored_password),
        ])
        if additional_address:
            db.session.add(EchomailNetwork(
                name='Another disabled upstream', network_type='binkp', hub_address=additional_address,
                is_active=False, binkp_password=stored_password,
            ))
        db.session.commit()
        db.session.remove()
        db.engine.dispose()

    writer = _FakeWriter()
    advertised = ' '.join(filter(None, (address, additional_address)))
    receive = AsyncMock(side_effect=[
        (True, bytes([server.CMD_ADR]) + advertised.encode('ascii')),
        (True, bytes([server.CMD_PWD]) + b'placeholder'),
    ])
    send = AsyncMock()
    verify = Mock(side_effect=AssertionError('Inactive links must not check credentials'))
    monkeypatch.setattr(server, '_new_app', new_app)
    monkeypatch.setattr(server, '_recv_frame', receive)
    monkeypatch.setattr(server, '_send_cmd', send)
    monkeypatch.setattr(server, '_verify_binkp_password', verify)

    asyncio.run(server._handle_connection(None, writer, '21:5/30', 'Synthetic listener'))

    verify.assert_not_called()
    assert writer.closed
    assert receive.await_count == 2
    commands = [call.args[1] for call in send.await_args_list]
    assert commands[-1] == server.CMD_ERR
    assert server.CMD_OK not in commands
    with app.app_context():
        assert EchomailPollLog.query.count() == 0
        db.engine.dispose()


@pytest.mark.parametrize('reverse_order', [False, True])
@pytest.mark.parametrize('shared_credential', [False, True])
def test_duplicate_active_upstreams_require_one_authenticated_row(reverse_order, shared_credential):
    first = EchomailNetwork(hub_address='21:5/12', is_active=True, binkp_password='synthetic-key')
    second = EchomailNetwork(hub_address=first.hub_address, is_active=True,
                             binkp_password=first.binkp_password if shared_credential else 'other-key')
    rows = [second, first] if reverse_order else [first, second]

    selected, denial = server._select_upstream_network(rows, first.binkp_password, b'challenge')

    if shared_credential:
        assert selected is None
        assert denial == 'link unavailable'
    else:
        assert selected is first
        assert denial is None


def test_shared_address_skips_unscoped_file_without_acknowledging(monkeypatch):
    send = AsyncMock()
    monkeypatch.setattr(server, '_send_cmd', send)
    writer = _FakeWriter()
    state = {'mail_only': True, 'name': 'notes.txt', 'size': 5, 'mtime': '17', 'buf': bytearray()}
    files = []

    assert asyncio.run(server._consume_inbound_file_frame(
        False, b'notes', ('127.0.0.1', 12345), writer, state, files,
    ))

    send.assert_awaited_once_with(writer, server.CMD_SKIP, 'notes.txt 5 17', transcript=None)
    assert not files
    assert state['name'] is None


def test_shared_address_still_accepts_a_mail_bundle(monkeypatch):
    from tests.test_binkp_inbound_dedup import _FakeArea, _FakeMsg

    message = _FakeMsg(area=_FakeArea('ANN.TEST'), msg_id='21:5/12 synthetic-bundle')
    filename, bundle = server._build_outbound_bundle(
        server._build_ftn_packet([message], '21:5/12', '21:5/30'), compress=True,
    )
    send = AsyncMock()
    monkeypatch.setattr(server, '_send_cmd', send)
    writer = _FakeWriter()
    state = {'mail_only': True, 'name': filename, 'size': len(bundle), 'mtime': '17', 'buf': bytearray()}
    files = []

    assert asyncio.run(server._consume_inbound_file_frame(
        False, bundle, ('127.0.0.1', 12345), writer, state, files,
    ))

    assert files == [(filename, bundle)]
    send.assert_awaited_once_with(writer, server.CMD_GOT, f'{filename} {len(bundle)} 17', transcript=None)
