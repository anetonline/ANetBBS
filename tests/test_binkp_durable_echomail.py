import asyncio
import sqlite3
import struct
from contextlib import closing, nullcontext
from unittest.mock import AsyncMock, patch

import pytest

from anetbbs.echomail import binkp_server
from tests.test_binkp_inbound_dedup import _FakeArea, _FakeMsg

# Minimal bytes that pass binkp_server._is_fts_packet (type 2 header).
FTS = bytes(18) + b'\x02\x00' + bytes(40)


@pytest.mark.parametrize('storage_fails', [False, True])
def test_configured_listener_acknowledges_only_after_persistence(storage_fails):
    events = []

    def persist(filename, payload):
        assert (filename, payload) == ('test.pkt', FTS)
        events.append('persist')
        if storage_fails:
            raise OSError('fixture: unavailable storage')
        return 1

    async def ack(writer, command, argument, **kwargs):
        assert command == (binkp_server.CMD_SKIP if storage_fails else binkp_server.CMD_GOT)
        assert argument == f'test.pkt {len(FTS)} 17'
        events.append('skip' if storage_fails else 'ack')

    state = {
        'name': 'test.pkt', 'size': len(FTS), 'mtime': '17',
        'buf': bytearray(), 'persist_echomail': persist,
    }
    legacy_files = []
    with patch.object(binkp_server, '_send_cmd', new=AsyncMock(side_effect=ack)):
        receive = binkp_server._consume_inbound_file_frame(
            False, FTS, None, None, state, legacy_files,
        )
        if storage_fails:
            assert asyncio.run(receive)
            assert events == ['persist', 'skip']
            assert state['durable_failures'] == ['test.pkt']
            assert state['name'] is None and not state['buf']
        else:
            assert asyncio.run(receive)
            assert events == ['persist', 'ack']
            assert state['imported_echomail'] == 1
        assert not legacy_files


def test_zip_bundle_named_pkt_takes_the_normal_unpacking_path():
    # Audit after v1.1.95: durable mode used to GOT-ack a ZIP named .pkt
    # after "importing" nothing, and the bundle was lost.
    zipped = b'PK\x03\x04' + bytes(80)
    persist = AsyncMock()
    state = {'name': 'bundle.pkt', 'size': len(zipped), 'mtime': '1',
             'buf': bytearray(), 'persist_echomail': persist}
    files = []
    with patch.object(binkp_server, '_send_cmd', new=AsyncMock()) as send:
        assert asyncio.run(binkp_server._consume_inbound_file_frame(
            False, zipped, None, None, state, files))
    persist.assert_not_called()
    assert files == [('bundle.pkt', zipped)]
    assert send.call_args.args[1] == binkp_server.CMD_GOT


@pytest.mark.parametrize(
    'case', ['new', 'retry', 'collision', 'rollback', 'pragma-error', 'busy-checkpoint', 'busy-clears'],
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
    checkpoint_calls = []
    reader_to_release = None

    @event.listens_for(engine, 'checkout')
    def trace(connection, _record, _proxy):
        if case in ('busy-checkpoint', 'busy-clears'):
            connection.execute('PRAGMA busy_timeout=0').close()
        connection.set_trace_callback(statements.append)

    @event.listens_for(engine, 'after_cursor_execute')
    def check_write(connection, cursor, statement, params, context, executemany):
        if statement == 'PRAGMA main.wal_checkpoint(FULL)':
            checkpoint_calls.append(statement)
            if case == 'busy-clears' and len(checkpoint_calls) == 1:
                # The first real checkpoint saw this reader's old snapshot.
                # Release it before the retry, without mocking its result.
                reader_to_release.rollback()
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
        assert command in (binkp_server.CMD_GOT, binkp_server.CMD_SKIP)
        statements.append('ACK' if command == binkp_server.CMD_GOT else 'SKIP')

    state = {
        'name': 'test.pkt', 'size': len(packet), 'mtime': '17',
        'buf': bytearray(), 'persist_echomail': persist,
    }
    try:
        with patch.object(binkp_server, '_send_cmd', new=AsyncMock(side_effect=ack)):
            receive = binkp_server._consume_inbound_file_frame(
                False, packet, None, None, state, [],
            )
            if case in ('busy-checkpoint', 'busy-clears'):
                with closing(sqlite3.connect(tmp_path / 'echomail.db', check_same_thread=False)) as reader:
                    reader_to_release = reader
                    reader.execute('BEGIN')
                    assert reader.execute('SELECT COUNT(*) FROM echomail_messages').fetchone() == (0,)
                    seed_legacy_message()
                    assert asyncio.run(receive)
            else:
                assert asyncio.run(receive)

        if case == 'new':
            assert writer_settings == [2]
            assert statements.index('COMMIT') < statements.index('ACK')
        elif case in ('retry', 'collision'):
            assert not writer_settings
            assert statements.index('PRAGMA main.wal_checkpoint(FULL)') < statements.index('ACK')
        elif case == 'busy-clears':
            assert len(checkpoint_calls) == 2
            assert 'ACK' in statements and 'SKIP' not in statements
        else:
            assert 'ACK' not in statements
            assert 'SKIP' in statements and state['durable_failures'] == ['test.pkt']
            if case == 'rollback':
                assert writer_settings == [2]
                assert 'ROLLBACK' in statements
            if case == 'busy-checkpoint':
                assert len(checkpoint_calls) == binkp_server._DURABLE_CHECKPOINT_ATTEMPTS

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


@pytest.mark.parametrize(
    'durable_enabled,storage_fails,other_hub,active_row_first,active_aka_first',
    [
        pytest.param(True, False, None, True, True, id='durable'),
        pytest.param(True, True, None, True, True, id='storage-failure'),
        pytest.param(False, False, None, True, True, id='legacy'),
        pytest.param(True, False, '1:114/9', True, True, id='mixed-active-row-and-aka-first'),
        pytest.param(True, False, '1:114/9', True, False, id='mixed-active-row-first'),
        pytest.param(True, False, '1:114/9', False, True, id='mixed-active-aka-first'),
        pytest.param(True, False, '1:114/9', False, False, id='mixed-inactive-row-and-aka-first'),
        pytest.param(True, False, '1:114/0', True, True, id='duplicate-active-row-first'),
        pytest.param(True, False, '1:114/0', False, True, id='duplicate-inactive-row-first'),
    ],
)
def test_listener_opt_in_imports_once_before_got_and_counts_receipt(
        tmp_path, monkeypatch, durable_enabled, storage_fails, other_hub, active_row_first,
        active_aka_first):
    from flask import Flask

    from anetbbs.echomail import poller
    from anetbbs.models import (
        db, EchoArea, EchomailMessage, EchomailNetwork, EchomailPollLog, FreqRequest, NetmailMessage,
    )
    from tests.test_binkp_finish_before_import_ordering import (
        _FakeWriter, _ScriptedReader, _cmd_payload, _frame,
    )

    database = tmp_path / 'listener.db'
    apps = []

    def new_app():
        app = Flask(__name__)
        app.config.update(
            SQLALCHEMY_DATABASE_URI=f'sqlite:///{database.as_posix()}',
            DATA_DIR=str(tmp_path / 'data'),
            BINKP_DURABLE_ECHOMAIL=durable_enabled,
            ECHOMAIL_POLL_ENABLED=False,
        )
        apps.append(app)
        return app

    area_tags = ('ANN.INTRO', 'ANN.TEST') if durable_enabled and not storage_fails else ('TEST',)
    active_hub = '1:114/0'
    our_address = '1:114/30'
    app = new_app()
    with patch.object(poller, 'threading') as scheduler:
        poller.start_poller(app)
    scheduler.Thread.assert_not_called()
    db.init_app(app)
    with app.app_context():
        db.create_all()
        network = EchomailNetwork(
            name='TestNet', network_type='binkp', our_address=our_address,
            hub_address=active_hub, binkp_password='secret', is_active=True,
            default_hold=True,
        )
        networks = [network]
        inactive = None
        if other_hub is not None:
            inactive = EchomailNetwork(
                name='Inactive link', network_type='binkp', our_address='1:114/31',
                hub_address=other_hub, binkp_password='other-link-test-secret', is_active=False,
            )
            networks.append(inactive)
        db.session.add_all(networks if active_row_first else networks[::-1])
        db.session.flush()
        network_id = network.id
        inactive_id = inactive.id if inactive is not None else None
        for link in networks:
            for tag in area_tags:
                db.session.add(EchoArea(network_id=link.id, tag=tag, name=tag,
                                        is_active=True, is_subscribed=True))
            if other_hub is not None:
                db.session.add(NetmailMessage(
                    network_id=link.id, from_address=link.our_address, to_address=link.hub_address,
                    from_name='Local Sysop', to_name='Peer', subject=f'Hold for {link.name}',
                    body='Synthetic held message', is_hold=True, direction='outbound', status='queued',
                ))
        if other_hub == active_hub:
            db.session.add(FreqRequest(target_address=active_hub, filename_pattern='synthetic.txt'))
        db.session.commit()

    advertised_akas = [active_hub]
    if other_hub is not None and other_hub != active_hub:
        advertised_akas.append(other_hub)
    if not active_aka_first:
        advertised_akas.reverse()

    messages = [
        _FakeMsg(area=_FakeArea(tag), msg_id=f'{active_hub} {tag}-listener', body=f'Hello {tag}')
        for tag in area_tags
    ]
    packet = binkp_server._build_ftn_packet(messages, active_hub, our_address)
    frames = [
        (True, _cmd_payload(binkp_server.CMD_ADR, ' '.join(advertised_akas))),
        (True, _cmd_payload(binkp_server.CMD_PWD, 'secret')),
        (True, _cmd_payload(binkp_server.CMD_FILE, f'test.pkt {len(packet)} 17 0')),
        (False, packet),
        (True, _cmd_payload(binkp_server.CMD_EOB)),
    ]
    bundle_name = None
    if storage_fails:
        bundle_message = _FakeMsg(area=_FakeArea('TEST'), msg_id='1:114/0 listener-bundle')
        bundle_packet = binkp_server._build_ftn_packet([bundle_message], '1:114/0', '1:114/30')
        bundle_name, bundle = binkp_server._build_outbound_bundle(bundle_packet, compress=True)
        good_message = _FakeMsg(area=_FakeArea('TEST'), msg_id='1:114/0 listener-good')
        good_packet = binkp_server._build_ftn_packet([good_message], '1:114/0', '1:114/30')
        frames[2:2] = [
            (True, _cmd_payload(binkp_server.CMD_FILE, f'{bundle_name} {len(bundle)} 17 0')),
            (False, bundle),
        ]
        frames[-1:-1] = [
            (True, _cmd_payload(binkp_server.CMD_FILE, f'good.pkt {len(good_packet)} 17 0')),
            (False, good_packet),
        ]
    got_arguments = []
    skipped_arguments = []
    reader = _ScriptedReader(frames)

    class Writer(_FakeWriter):
        def write(self, data):
            # Inspect the real encoded reply, without replacing _send_cmd.
            if int.from_bytes(data[:2], 'big') & 0x8000 and data[2] == binkp_server.CMD_GOT:
                # Another connection must already see the committed row when
                # the native listener writes GOT, before session completion.
                with closing(sqlite3.connect(database)) as connection:
                    rows = connection.execute(
                        'SELECT msg_id, from_name, body, echo_areas.tag, echomail_messages.network_id '
                        'FROM echomail_messages '
                        'JOIN echo_areas ON echomail_messages.area_id = echo_areas.id '
                        'ORDER BY echo_areas.tag',
                    ).fetchall()
                argument = data[3:].decode('latin-1')
                if not durable_enabled:
                    assert rows == [], 'Disabled mode retains the legacy ACK-before-import order'
                elif storage_fails and argument.startswith(bundle_name + ' '):
                    assert rows == [], 'Bundle import remains deferred until the session ends'
                elif storage_fails:
                    assert rows == [('1:114/0 listener-good', 'Tester', 'Hello', 'TEST', network_id)]
                else:
                    assert rows == [
                        (message.msg_id, message.from_name, message.body, message.area.tag, network_id)
                        for message in messages
                    ]
                got_arguments.append(argument)
            elif int.from_bytes(data[:2], 'big') & 0x8000 and data[2] == binkp_server.CMD_FILE:
                filename, size, mtime, _ = data[3:].decode('latin-1').split()
                reader._buf += _frame(True, _cmd_payload(binkp_server.CMD_GOT, f'{filename} {size} {mtime}'))
            elif int.from_bytes(data[:2], 'big') & 0x8000 and data[2] == binkp_server.CMD_SKIP:
                skipped_arguments.append(data[3:].decode('latin-1'))
            super().write(data)

    # App configuration is authoritative, even if raw environment differs.
    monkeypatch.setenv('BINKP_DURABLE_ECHOMAIL', 'true')
    monkeypatch.setattr(binkp_server, '_new_app', new_app)
    original_durable = binkp_server._import_acked_echomail
    durable_calls = []

    def durable_import(filename, *args, **kwargs):
        durable_calls.append(filename)
        if storage_fails and filename == 'test.pkt':
            assert got_arguments and got_arguments[0].startswith(bundle_name + ' ')
            raise OSError('fixture: durable storage failed for this file')
        return original_durable(filename, *args, **kwargs)

    monkeypatch.setattr(binkp_server, '_import_acked_echomail', durable_import)
    writer = Writer()
    try:
        with patch.object(binkp_server, '_import_pkt_payload',
                          wraps=binkp_server._import_pkt_payload) as importer:
            asyncio.run(binkp_server._handle_connection(
                reader, writer, our_address, 'Test BBS',
            ))
        assert importer.call_count == (2 if storage_fails else 1), 'Each accepted packet is imported once'
        assert any(frame[2:] == _cmd_payload(binkp_server.CMD_OK, 'secure') for frame in writer.sent)
        assert durable_calls == (['test.pkt', 'good.pkt'] if storage_fails else
                                 ['test.pkt'] if durable_enabled else [])
        if storage_fails:
            assert len(got_arguments) == 2
            assert got_arguments[0].startswith(bundle_name + ' ') and got_arguments[1].startswith('good.pkt ')
            assert skipped_arguments == [f'test.pkt {len(packet)} 17']
        else:
            assert got_arguments == [f'test.pkt {len(packet)} 17'] and skipped_arguments == []
        assert writer.closed
        with app.app_context():
            rows = EchomailMessage.query.all()
            assert len(rows) == (2 if storage_fails else len(messages))
            if storage_fails:
                assert {row.msg_id for row in rows} == {'1:114/0 listener-good', '1:114/0 listener-bundle'}
            logs = EchomailPollLog.query.all()
            assert len(logs) == 1
            assert logs[0].network_id == network_id
            assert logs[0].completed_at is not None
            assert logs[0].messages_received == (2 if storage_fails else len(messages))
            assert logs[0].status == ('partial' if storage_fails else 'success')
            if other_hub is not None:
                held = NetmailMessage.query.all()
                assert {message.network_id: message.status for message in held} == {
                    network_id: 'sent', inactive_id: 'queued',
                }
                assert logs[0].messages_sent == 1
            if other_hub == active_hub:
                queued_request = FreqRequest.query.one()
                assert queued_request.status == 'pending'
                assert queued_request.sent_at is None
        if other_hub is not None:
            outbound = b''.join(frame[2:] for frame in writer.sent if not int.from_bytes(frame[:2], 'big') & 0x8000)
            assert struct.unpack_from('<HH', outbound) == (30, 0), 'Packet addresses use the selected link'
            assert [message['subject'] for message in binkp_server._parse_ftn_packet(outbound)] == ['Hold for TestNet']
    finally:
        for created in apps:
            with created.app_context():
                db.session.remove()
                if 'sqlalchemy' in created.extensions:
                    db.engine.dispose()


@pytest.mark.parametrize('setting,expected', [(None, False), ('false', False), ('true', True)])
def test_durable_receipt_config_is_opt_in(monkeypatch, setting, expected):
    import runpy
    from pathlib import Path

    if setting is None:
        monkeypatch.delenv('BINKP_DURABLE_ECHOMAIL', raising=False)
    else:
        monkeypatch.setenv('BINKP_DURABLE_ECHOMAIL', setting)
    # Evaluate a fresh Config without changing the imported global classes or
    # letting an optional local .env influence the isolated configuration case.
    with patch('dotenv.load_dotenv'):
        config = runpy.run_path(str(Path(binkp_server.__file__).parents[1] / 'config.py'))
    assert config['Config'].BINKP_DURABLE_ECHOMAIL is expected
    assert config['ProductionConfig'].BINKP_DURABLE_ECHOMAIL is expected
