import asyncio
from unittest.mock import AsyncMock, Mock

import pytest
from flask import Flask

from anetbbs.echomail import binkp_server as server
from anetbbs.models import db, EchomailNetwork, EchomailPollLog
from tests.test_binkp_finish_before_import_ordering import _FakeWriter


@pytest.mark.parametrize('stored_password', ['configured-test-secret', ''])
def test_inactive_upstream_closes_before_authentication(tmp_path, monkeypatch, stored_password):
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
        db.session.commit()
        db.session.remove()
        db.engine.dispose()

    writer = _FakeWriter()
    receive = AsyncMock(side_effect=[
        (True, bytes([server.CMD_ADR]) + address.encode('ascii')),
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
