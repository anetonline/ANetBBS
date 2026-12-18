import asyncio
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
from unittest.mock import AsyncMock

from eventlet.patcher import original
from flask import Flask
import pytest

from anetbbs import config
from anetbbs.core import registration, user_manager
from anetbbs.core.session import BBSSession
from anetbbs.features import bbs_ui
from anetbbs.models import IpBan, PasswordRecoverySettings, RegistrationAttempt, User, db
from anetbbs.web import auth
from anetbbs.web_app import create_app


SOURCE_IP = '192.0.2.34'
PASSWORD = 'synthetic-registration-password'
native_threading = original('threading')


@pytest.fixture
def registration_lab(tmp_path, monkeypatch, native_asyncio_executor):
    uri = f'sqlite:///{tmp_path / "bbs.sqlite"}'
    monkeypatch.setenv('FLASK_ENV', 'testing')
    monkeypatch.setenv('ANETBBS_SCHEMA_MIGRATE_ONLY', '1')
    monkeypatch.setenv('DATABASE_URL', uri)
    monkeypatch.setattr(config.TestingConfig, 'SQLALCHEMY_DATABASE_URI', uri)
    monkeypatch.setattr(config.TestingConfig, 'LOG_FILE', str(tmp_path / 'bbs.log'))
    for name in ('DATA_DIR', 'UPLOADS_DIR', 'AVATARS_DIR', 'NETWORK_JOIN_DIR',
                 'GAMES_DATA_DIR', 'ECHOMAIL_DATA_DIR', 'DOWNLOADS_DIR',
                 'FILE_BULLETINS_DIR', 'TDF_FONTS_DIR'):
        path = tmp_path / name.lower()
        path.mkdir()
        monkeypatch.setattr(config.TestingConfig, name, str(path))
    for name in ('_cached_engine', '_cached_sessionmaker', '_cached_engine_uri'):
        monkeypatch.setattr(user_manager, name, None)

    @contextmanager
    def start(**settings):
        web = create_app('testing')
        web.config.update(
            WTF_CSRF_ENABLED=False, REGISTRATION_OPEN=True,
            REGISTRATION_REQUIRE_VERIFIED_EMAIL=False, REGISTRATION_INVITE_CODE='',
            NUV_ENABLED=False, BLOCKED_COUNTRIES='',
        )
        web.config.update(settings)
        terminal = Flask('registration-terminal')
        terminal.config.update(web.config)
        db.init_app(terminal)
        monkeypatch.setattr(bbs_ui, '_app', lambda: terminal)
        with web.app_context():
            PasswordRecoverySettings.get().security_questions_enabled = False
            db.session.commit()
        try:
            yield web
        finally:
            for app in (web, terminal):
                with app.app_context():
                    db.session.remove()
                    db.engine.dispose()
            if user_manager._cached_engine is not None:
                user_manager._cached_engine.dispose()
                user_manager._cached_engine = None
                user_manager._cached_sessionmaker = None
                user_manager._cached_engine_uri = None
            for handler in list(web.logger.handlers):
                if getattr(handler, 'baseFilename', None) == str(tmp_path / 'bbs.log'):
                    web.logger.removeHandler(handler)
                    handler.close()

    return start


class TerminalWriter:
    def __init__(self, ip):
        self.ip = ip
        self.output = bytearray()

    def get_extra_info(self, name):
        return (self.ip, 50000) if name == 'peername' else None

    def write(self, data):
        self.output.extend(data)

    async def drain(self):
        pass


def terminal_session(username, *, ip=SOURCE_IP, invite=None):
    writer = TerminalWriter(ip)
    session = BBSSession(object(), writer, config={})
    entries = [username, f'{username}@example.com']
    if invite is not None:
        entries.insert(0, invite)
    session.read_line = AsyncMock(side_effect=entries)
    session.read_password = AsyncMock(side_effect=[PASSWORD, PASSWORD])
    session._show_ansi_screen = AsyncMock()
    session._collect_security_questions = AsyncMock()
    session._run_newuser_questionnaire = AsyncMock()
    return session


def terminal_signup(username, *, ip=SOURCE_IP, invite=None):
    session = terminal_session(username, ip=ip, invite=invite)
    accepted = asyncio.run(session.handle_registration())
    return accepted, session.writer.output.decode('cp437'), session


def web_signup(client, username, *, ip=SOURCE_IP, invite=''):
    return client.post('/auth/register', environ_overrides={'REMOTE_ADDR': ip}, data={
        'username': username, 'email': f'{username}@example.com',
        'password': PASSWORD, 'password2': PASSWORD, 'invite_code': invite,
    })


def test_registration_quota_is_shared_across_app_restart(registration_lab):
    with registration_lab() as app:
        browser = app.test_client()
        for _ in range(2):
            assert browser.get('/auth/register', environ_overrides={
                'REMOTE_ADDR': SOURCE_IP,
            }).status_code == 200
        assert terminal_signup('TerminalFirst')[0]
        assert web_signup(browser, 'WebSecond').status_code == 302
        assert terminal_signup('TerminalThird')[0]
        with app.app_context():
            assert RegistrationAttempt.query.filter_by(success=True).count() == 3
            assert RegistrationAttempt.query.count() == 3

    with registration_lab() as app:
        accepted, output, session = terminal_signup(
            'TerminalOverLimit', ip='::ffff:' + SOURCE_IP)
        assert not accepted
        assert 'Too many registration attempts' in output
        session.read_line.assert_not_called()
        denied = web_signup(app.test_client(), 'WebOverLimit')
        assert b'Too many registration attempts' in denied.data
        assert web_signup(app.test_client(), 'OtherIp', ip='192.0.2.35').status_code == 302
        with app.app_context():
            assert RegistrationAttempt.query.filter_by(
                ip_address=SOURCE_IP, error_reason='rate_limited').count() == 2
            assert User.query.filter(User.username.in_([
                'TerminalOverLimit', 'WebOverLimit',
            ])).count() == 0


@pytest.mark.parametrize(('previous_attempts', 'new_accounts'), [(0, 2), (2, 1)])
def test_simultaneous_web_and_terminal_signups_respect_remaining_quota(
        registration_lab, monkeypatch, previous_attempts, new_accounts):
    with registration_lab() as app:
        for index in range(previous_attempts):
            assert web_signup(app.test_client(), f'EarlierUser{index}').status_code == 302
        rendezvous = native_threading.Barrier(2, timeout=10)
        reserve = registration.reserve_registration_attempt

        def reserve_together(*args, **kwargs):
            rendezvous.wait()
            return reserve(*args, **kwargs)

        monkeypatch.setattr(registration, 'reserve_registration_attempt', reserve_together)
        monkeypatch.setattr(auth, 'reserve_registration_attempt', reserve_together)
        with ThreadPoolExecutor(max_workers=2) as pool:
            web = pool.submit(web_signup, app.test_client(), 'ConcurrentWeb')
            terminal = pool.submit(terminal_signup, 'ConcurrentTerminal')
            response = web.result(timeout=20)
            accepted, output, _ = terminal.result(timeout=20)
        if response.status_code != 302:
            assert b'Too many registration attempts' in response.data
        if not accepted:
            assert 'Too many registration attempts' in output
        assert (response.status_code == 302) + accepted == new_accounts
        with app.app_context():
            attempts = RegistrationAttempt.query.filter_by(ip_address=SOURCE_IP)
            assert attempts.count() == previous_attempts + 2
            assert attempts.filter_by(success=True).count() == previous_attempts + new_accounts
            assert attempts.filter_by(error_reason='rate_limited').count() == 2 - new_accounts
            assert User.query.filter(User.username.in_([
                'ConcurrentWeb', 'ConcurrentTerminal',
            ])).count() == new_accounts


def test_simultaneous_signups_keep_a_single_case_insensitive_identity(
        registration_lab, monkeypatch):
    rendezvous = native_threading.Barrier(2, timeout=10)
    check = registration.registration_identity_conflict

    def check_together(*args):
        rendezvous.wait()
        return check(*args)

    with registration_lab() as app:
        monkeypatch.setattr(registration, 'registration_identity_conflict', check_together)
        monkeypatch.setattr(auth, 'registration_identity_conflict', check_together)
        with ThreadPoolExecutor(max_workers=2) as pool:
            web = pool.submit(web_signup, app.test_client(), 'ConcurrentAlias')
            terminal = pool.submit(terminal_signup, 'concurrentalias')
            response = web.result(timeout=20)
            accepted, output, _ = terminal.result(timeout=20)
        assert (response.status_code == 302) + accepted == 1
        if not accepted:
            assert 'Username already exists' in output
        else:
            assert b'already taken' in response.data
        with app.app_context():
            assert User.query.filter(db.func.lower(User.username) == 'concurrentalias').count() == 1
            assert RegistrationAttempt.query.filter_by(success=True).count() == 1


def test_invitation_and_sysop_approval_apply_in_both_channels(registration_lab):
    with registration_lab(REGISTRATION_INVITE_CODE='synthetic-invite', NUV_ENABLED=True) as app:
        browser = app.test_client()
        denied = web_signup(browser, 'WebWrongInvite', invite='wrong-invite')
        assert b'Incorrect invite code' in denied.data
        accepted, output, _ = terminal_signup('TerminalWrongInvite', invite='wrong-invite')
        assert not accepted and 'Incorrect invite code' in output

        response = web_signup(browser, 'WebPending', invite='synthetic-invite')
        assert b'require sysop approval' in response.data
        accepted, output, session = terminal_signup(
            'TerminalPending', ip='192.0.2.35', invite='synthetic-invite')
        assert not accepted and 'awaiting sysop approval' in output
        assert session.user is None
        with browser.session_transaction() as browser_session:
            assert '_user_id' not in browser_session
        with app.app_context():
            assert RegistrationAttempt.query.filter_by(success=False).count() == 2
            assert RegistrationAttempt.query.filter_by(success=True).count() == 2
            users = User.query.filter_by(is_admin=False).order_by(User.username).all()
            assert [(user.username, user.is_verified) for user in users] == [
                ('TerminalPending', False), ('WebPending', False),
            ]


@pytest.mark.parametrize(('gate', 'message'), [
    ('closed', 'currently closed'),
    ('ip', 'Registrations from your IP are not permitted'),
    ('mapped-ip', 'Registrations from your IP are not permitted'),
    ('mapped-cidr', 'Registrations from your IP are not permitted'),
    ('country', 'Registrations from your region are not permitted'),
])
def test_registration_denial_precedes_attempt_reservation(
        registration_lab, monkeypatch, gate, message):
    remote_ip = '::ffff:' + SOURCE_IP if gate.startswith('mapped-') else SOURCE_IP
    bans = {'ip': '192.0.2.0/24', 'mapped-ip': remote_ip,
            'mapped-cidr': '::ffff:192.0.2.0/120'}
    settings = {'REGISTRATION_OPEN': False} if gate == 'closed' else {}
    with registration_lab(**settings) as app:
        if gate in bans:
            with app.app_context():
                db.session.add(IpBan(cidr=bans[gate], reason='synthetic ban'))
                db.session.commit()
        elif gate == 'country':
            monkeypatch.setattr(auth, '_ip_country_blocked', lambda ip: ip == SOURCE_IP)

        browser = app.test_client()
        response = web_signup(browser, 'BlockedWeb', ip=remote_ip)
        assert response.status_code == 302
        assert message.encode() in browser.get(response.location).data
        accepted, output, session = terminal_signup('BlockedTerminal', ip=remote_ip)
        assert not accepted and message in output
        session.read_line.assert_not_called()
        with app.app_context():
            assert RegistrationAttempt.query.count() == 0
            assert User.query.filter_by(is_admin=False).count() == 0


@pytest.mark.parametrize('operation', ['country', 'quota'])
def test_slow_admission_does_not_block_another_terminal(
        registration_lab, monkeypatch, operation):
    operation_started = native_threading.Event()
    release_operation = native_threading.Event()
    loop_thread = None

    def wait_for_release(ip):
        if ip == SOURCE_IP:
            assert native_threading.get_ident() != loop_thread
            operation_started.set()
            assert release_operation.wait(timeout=10), 'terminal loop did not release admission'

    if operation == 'country':
        def country_blocked(ip):
            wait_for_release(ip)
            return ip == SOURCE_IP

        monkeypatch.setattr(auth, '_ip_country_blocked', country_blocked)
    else:
        reserve = registration.reserve_registration_attempt

        def reserve_after_wait(ip, **kwargs):
            wait_for_release(ip)
            return reserve(ip, **kwargs)

        monkeypatch.setattr(registration, 'reserve_registration_attempt', reserve_after_wait)

    async def check_terminals():
        nonlocal loop_thread
        loop_thread = native_threading.get_ident()
        delayed = terminal_session('DelayedTerminal')
        delayed.read_line = AsyncMock(return_value=None)
        ready = terminal_session('ReadyTerminal', ip='192.0.2.35')
        ready.read_line = AsyncMock(return_value=None)
        delayed_signup = asyncio.create_task(delayed.handle_registration())
        try:
            assert await asyncio.to_thread(operation_started.wait, 5)
            assert not await asyncio.wait_for(ready.handle_registration(), timeout=5)
            ready.read_line.assert_awaited_once()
            assert not delayed_signup.done()
        finally:
            release_operation.set()
            delayed_accepted = await delayed_signup
        assert not delayed_accepted
        if operation == 'country':
            delayed.read_line.assert_not_called()
            assert b'Registrations from your region are not permitted' in delayed.writer.output
        else:
            delayed.read_line.assert_awaited_once()

    with registration_lab() as app:
        asyncio.run(check_terminals())
        with app.app_context():
            expected_delayed_attempts = 1 if operation == 'quota' else 0
            assert RegistrationAttempt.query.filter_by(
                ip_address=SOURCE_IP).count() == expected_delayed_attempts
            assert RegistrationAttempt.query.filter_by(ip_address='192.0.2.35').count() == 1
