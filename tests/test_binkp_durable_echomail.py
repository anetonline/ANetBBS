import asyncio
import sqlite3
from contextlib import closing, nullcontext
from unittest.mock import AsyncMock, patch

import pytest

from anetbbs.echomail import binkp_server
from tests.test_binkp_inbound_dedup import _FakeArea, _FakeMsg


@pytest.mark.parametrize('storage_fails', [False, True])
def test_configured_listener_acknowledges_only_after_persistence(storage_fails):
    events = []

    def persist(filename, payload):
        assert (filename, payload) == ('test.pkt', b'abc')
        events.append('persist')
        if storage_fails:
            raise OSError('fixture: unavailable storage')
        return 1

    async def ack(writer, command, argument, **kwargs):
        assert command == binkp_server.CMD_GOT
        assert argument == 'test.pkt 3 17'
        events.append('ack')

    state = {
        'name': 'test.pkt', 'size': 3, 'mtime': '17',
        'buf': bytearray(), 'persist_echomail': persist,
    }
    legacy_files = []
    with patch.object(binkp_server, '_send_cmd', new=AsyncMock(side_effect=ack)):
        receive = binkp_server._consume_inbound_file_frame(
            False, b'abc', None, None, state, legacy_files,
        )
        if storage_fails:
            with pytest.raises(OSError):
                asyncio.run(receive)
            assert events == ['persist']
        else:
            assert asyncio.run(receive)
            assert events == ['persist', 'ack']
            assert state['imported_echomail'] == 1
        assert not legacy_files


@pytest.mark.parametrize(
    'case', ['new', 'retry', 'collision', 'rollback', 'pragma-error', 'busy-checkpoint'],
)
def test_durable_echomail_with_sqlite_wal(tmp_path, case):
    from flask import Flask
    from sqlalchemy import event

    from anetbbs.models import db, EchoArea, EchomailMessage, EchomailNetwork

    app = Flask(__name__)
    app.config['SQLALCHEMY_DATABASE_URI'] = f'sqlite:///{(tmp_path / "echomail.db").as_posix()}'
    db.init_app(app)
    with app.app_context():
        db.create_all()
        network = EchomailNetwork(name='TestNet', network_type='binkp')
        db.session.add(network)
        db.session.flush()
        network_id = network.id
        db.session.add(EchoArea(network_id=network_id, tag='TEST', name='Test'))
        db.session.commit()
        engine = db.engine

    message = _FakeMsg(area=_FakeArea('TEST'), msg_id='1:114/30 test-id')
    packet = binkp_server._build_ftn_packet([message], '1:114/30', '1:114/0')
    def seed_legacy_message():
        with app.app_context():
            conn = db.session.connection()
            assert conn.exec_driver_sql('PRAGMA main.synchronous').scalar_one() == 1
            assert binkp_server._import_pkt_payload(packet, network_id, 'test.pkt') == 1

    if case in ('retry', 'collision'):
        seed_legacy_message()
    if case == 'collision':
        message.body = 'Different text'
        packet = binkp_server._build_ftn_packet([message], '1:114/30', '1:114/0')

    statements = []
    writer_settings = []

    @event.listens_for(engine, 'checkout')
    def trace(connection, _record, _proxy):
        if case == 'busy-checkpoint':
            connection.execute('PRAGMA busy_timeout=0').close()
        connection.set_trace_callback(statements.append)

    @event.listens_for(engine, 'after_cursor_execute')
    def check_write(connection, cursor, statement, params, context, executemany):
        if case == 'pragma-error' and statement == 'PRAGMA main.synchronous=FULL':
            raise OSError('fixture: failed setting synchronous mode')
        if statement.startswith('INSERT INTO echomail_messages'):
            writer_settings.append(cursor.connection.execute('PRAGMA main.synchronous').fetchone()[0])
            if case == 'rollback':
                raise OSError('fixture: failed after INSERT')

    def persist(filename, payload):
        with app.app_context():
            return binkp_server._import_acked_echomail(filename, payload, network_id, None, None)

    async def ack(writer, command, argument, **kwargs):
        assert command == binkp_server.CMD_GOT
        statements.append('ACK')

    state = {
        'name': 'test.pkt', 'size': len(packet), 'mtime': '17',
        'buf': bytearray(), 'persist_echomail': persist,
    }
    try:
        with patch.object(binkp_server, '_send_cmd', new=AsyncMock(side_effect=ack)):
            receive = binkp_server._consume_inbound_file_frame(
                False, packet, None, None, state, [],
            )
            if case == 'rollback':
                with pytest.raises(OSError, match='failed after INSERT'):
                    asyncio.run(receive)
            elif case == 'pragma-error':
                with pytest.raises(OSError, match='failed setting synchronous mode'):
                    asyncio.run(receive)
            elif case == 'busy-checkpoint':
                with closing(sqlite3.connect(tmp_path / 'echomail.db')) as reader:
                    reader.execute('BEGIN')
                    assert reader.execute('SELECT COUNT(*) FROM echomail_messages').fetchone() == (0,)
                    seed_legacy_message()
                    with pytest.raises(RuntimeError, match='could not complete'):
                        asyncio.run(receive)
            else:
                assert asyncio.run(receive)

        if case == 'new':
            assert writer_settings == [2]
            assert statements.index('COMMIT') < statements.index('ACK')
        elif case in ('retry', 'collision'):
            assert not writer_settings
            assert statements.index('PRAGMA main.wal_checkpoint(FULL)') < statements.index('ACK')
        else:
            assert 'ACK' not in statements
            if case == 'rollback':
                assert writer_settings == [2]
                assert 'ROLLBACK' in statements

        with app.app_context():
            conn = db.session.connection()
            assert conn.exec_driver_sql('PRAGMA main.synchronous').scalar_one() == 1
            rows = EchomailMessage.query.all()
            if case in ('rollback', 'pragma-error'):
                assert not rows
            else:
                assert [(row.from_name, row.body) for row in rows] == [('Tester', 'Hello')]
    finally:
        engine.dispose()


@pytest.mark.parametrize('bad_area', ['unknown', 'unsubscribed'])
@pytest.mark.parametrize('notification_fails', [False, True])
def test_durable_packet_keeps_legacy_netmail_and_bad_area_handling(tmp_path, bad_area, notification_fails):
    from flask import Flask
    from sqlalchemy import event

    from anetbbs.models import (db, EchoArea, EchomailMessage, EchomailNetwork,
                                NetmailMessage, BadAreaLog, Notification, User)
    from tests.test_binkp_finish_before_import_ordering import _FakeWriter

    app = Flask(__name__)
    app.config['SQLALCHEMY_DATABASE_URI'] = f'sqlite:///{(tmp_path / "mixed.db").as_posix()}'
    db.init_app(app)
    with app.app_context():
        db.create_all()
        network = EchomailNetwork(name='TestNet', network_type='binkp')
        db.session.add(network)
        db.session.flush()
        network_id = network.id
        db.session.add(EchoArea(network_id=network_id, tag='TEST', name='Test'))
        if bad_area == 'unsubscribed':
            db.session.add(EchoArea(network_id=network_id, tag='BAD', name='Paused', is_subscribed=False))
        # A real admin notification used to commit in the middle of import.
        db.session.add(User(username='LabAdmin', email='admin@lab.example.invalid',
                            password_hash='unused', is_admin=True))
        db.session.commit()
        engine = db.engine

    messages = [
        _FakeMsg(area=_FakeArea('BAD'), msg_id='1:114/30 bad-area'),
        _FakeMsg(area=_FakeArea('TEST'), msg_id='1:114/30 good-echo'),
        _FakeMsg(msg_id='1:114/30 netmail', subject='Private text'),
    ]
    packet = binkp_server._build_ftn_packet(messages, '1:114/30', '1:114/0')
    statements, writer_settings = [], []

    @event.listens_for(engine, 'checkout')
    def trace(connection, _record, _proxy):
        connection.set_trace_callback(statements.append)

    @event.listens_for(engine, 'after_cursor_execute')
    def writer_mode(connection, cursor, statement, params, context, many):
        if statement.startswith(('INSERT INTO echomail_messages', 'INSERT INTO netmail_messages')):
            writer_settings.append(cursor.connection.execute('PRAGMA main.synchronous').fetchone()[0])

    def persist(filename, payload):
        with app.app_context():
            return binkp_server._import_acked_echomail(filename, payload, network_id, None, None)

    writer = _FakeWriter()
    state = dict(name='mixed.pkt', size=len(packet), mtime='17', buf=bytearray(), persist_echomail=persist)
    try:
        failing_notice = (patch('anetbbs.features.notify.notify_admins', side_effect=RuntimeError('fixture: notification failure'))
                          if notification_fails else nullcontext())
        with failing_notice:
            assert asyncio.run(binkp_server._consume_inbound_file_frame(False, packet, None, writer, state, []))
        assert state['imported_echomail'] == 2
        assert [frame[2] for frame in writer.sent] == [binkp_server.CMD_GOT]
        assert writer_settings == [2, 2]
        first_commit = statements.index('COMMIT')
        assert all(index < first_commit for index, sql in enumerate(statements)
                   if sql.startswith(('INSERT INTO echomail_messages', 'INSERT INTO netmail_messages')))
        with app.app_context():
            assert EchomailMessage.query.count() == NetmailMessage.query.count() == 1
            assert BadAreaLog.query.one().reason == bad_area
            assert Notification.query.filter_by(kind='bad_area').count() == (0 if notification_fails else 1)
    finally:
        engine.dispose()


def test_listener_opt_in_imports_once_before_got_and_counts_receipt(tmp_path, monkeypatch):
    from flask import Flask

    from anetbbs.models import db, EchoArea, EchomailMessage, EchomailNetwork, EchomailPollLog
    from tests.test_binkp_finish_before_import_ordering import (
        _FakeWriter, _ScriptedReader, _cmd_payload,
    )

    database = tmp_path / 'listener.db'
    apps = []

    def new_app():
        app = Flask(__name__)
        app.config.update(
            SQLALCHEMY_DATABASE_URI=f'sqlite:///{database.as_posix()}',
            DATA_DIR=str(tmp_path / 'data'),
        )
        apps.append(app)
        return app

    app = new_app()
    db.init_app(app)
    with app.app_context():
        db.create_all()
        network = EchomailNetwork(
            name='TestNet', network_type='binkp', our_address='1:114/30',
            hub_address='1:114/0', binkp_password='secret',
        )
        db.session.add(network)
        db.session.flush()
        network_id = network.id
        db.session.add(EchoArea(network_id=network_id, tag='TEST', name='Test'))
        db.session.commit()

    message = _FakeMsg(area=_FakeArea('TEST'), msg_id='1:114/0 listener-opt-in')
    packet = binkp_server._build_ftn_packet([message], '1:114/0', '1:114/30')
    frames = [
        (True, _cmd_payload(binkp_server.CMD_ADR, '1:114/0')),
        (True, _cmd_payload(binkp_server.CMD_PWD, 'secret')),
        (True, _cmd_payload(binkp_server.CMD_FILE, f'test.pkt {len(packet)} 17 0')),
        (False, packet),
        (True, _cmd_payload(binkp_server.CMD_EOB)),
    ]
    got_arguments = []

    class Writer(_FakeWriter):
        def write(self, data):
            # Inspect the real encoded reply, without replacing _send_cmd.
            if int.from_bytes(data[:2], 'big') & 0x8000 and data[2] == binkp_server.CMD_GOT:
                # Another connection must already see the committed row when
                # the native listener writes GOT, before session completion.
                with closing(sqlite3.connect(database)) as connection:
                    rows = connection.execute(
                        'SELECT msg_id, from_name, body FROM echomail_messages',
                    ).fetchall()
                assert rows == [('1:114/0 listener-opt-in', 'Tester', 'Hello')]
                got_arguments.append(data[3:].decode('latin-1'))
            super().write(data)

    monkeypatch.setenv('BINKP_DURABLE_ECHOMAIL', 'true')
    monkeypatch.setattr(binkp_server, '_new_app', new_app)
    writer = Writer()
    try:
        with patch.object(binkp_server, '_import_pkt_payload',
                          wraps=binkp_server._import_pkt_payload) as importer:
            asyncio.run(binkp_server._handle_connection(
                _ScriptedReader(frames), writer, '1:114/30', 'Test BBS',
            ))
        assert importer.call_count == 1, 'The acknowledged packet must not be imported again at session end'
        assert got_arguments == [f'test.pkt {len(packet)} 17']
        assert writer.closed
        with app.app_context():
            assert EchomailMessage.query.count() == 1
            logs = EchomailPollLog.query.filter_by(network_id=network_id).all()
            assert len(logs) == 1
            assert logs[0].completed_at is not None
            assert logs[0].messages_received == 1
    finally:
        for created in apps:
            with created.app_context():
                db.session.remove()
                if 'sqlalchemy' in created.extensions:
                    db.engine.dispose()
