"""Viewing login must not spend the quota for validated authentication attempts."""
from datetime import datetime, timedelta
import time
from urllib.parse import quote
from unittest import mock

from bs4 import BeautifulSoup
import pytest


IP = '198.51.100.38'
USERNAME = 'quota-member'
PASSWORD = 'synthetic-login-password'
BUCKET = 'login:' + IP


@pytest.fixture
def app(tmp_path, monkeypatch):
    import anetbbs.config as config
    from anetbbs.models import AutoBanConfig, User, db
    from anetbbs.web_app import create_app

    # No production data, listeners, pollers, outbound requests or real mail.
    monkeypatch.setenv('FLASK_ENV', 'testing')
    monkeypatch.setenv('ANETBBS_SCHEMA_MIGRATE_ONLY', '1')
    monkeypatch.setattr(config.TestingConfig, 'SQLALCHEMY_DATABASE_URI',
                        'sqlite:///' + str(tmp_path / 'login-quota.db'))

    def deny_network(*args, **kwargs):
        raise AssertionError('The login laboratory must not open a network connection')

    monkeypatch.setattr('socket.socket.connect', deny_network)
    application = create_app('testing')
    application.config.update(WTF_CSRF_ENABLED=True, BLOCKED_COUNTRIES='',
                              SECRET_KEY='synthetic-login-test-secret')
    try:
        with application.app_context():
            user = User(username=USERNAME, email='quota@example.invalid',
                        is_active=True, is_verified=True, is_admin=False)
            user.set_password(PASSWORD)
            db.session.add(user)
            cfg = AutoBanConfig.get()
            cfg.enabled = True
            cfg.attempt_limit = 2
            cfg.window_seconds = 60
            cfg.ban_duration_hours = 1
            db.session.commit()
        yield application
    finally:
        with application.app_context():
            db.session.remove()
            db.engine.dispose()


def _client(app):
    client = app.test_client()
    client.environ_base['REMOTE_ADDR'] = IP
    return client


def _form(client, next_page=None):
    path = '/auth/login'
    if next_page is not None:
        path += '?next=' + quote(next_page, safe='')
    response = client.get(path)
    assert response.status_code == 200
    form = BeautifulSoup(response.data, 'html.parser').select_one(
        'form[action="/auth/login"]')
    assert form is not None
    hidden = {field['name']: field.get('value', '')
              for field in form.select('input[type="hidden"][name]')}
    assert hidden.get('csrf_token')
    return form['action'], hidden


def _post(client, username=USERNAME, password=PASSWORD, next_page=None):
    action, data = _form(client, next_page)
    data.update(username=username, password=password)
    return client.post(action, data=data, follow_redirects=False)


def _buckets():
    from anetbbs.features.rate_limit import _buckets, _lock
    with _lock:
        return {key: tuple(value) for key, value in _buckets.items()}


def _bans(app):
    from anetbbs.models import IpBan
    with app.app_context():
        return [tuple(getattr(row, column.name) for column in IpBan.__table__.columns)
                for row in IpBan.query.order_by(IpBan.id).all()]


def _assert_logged_out(client):
    with client.session_transaction() as session:
        assert '_user_id' not in session


@pytest.mark.parametrize('full_bucket', [False, True])
def test_get_reload_and_head_preserve_empty_or_full_authentication_quota(app, full_bucket):
    from anetbbs.features.rate_limit import _buckets as bucket_store, deque
    if full_bucket:
        bucket_store[BUCKET] = deque([time.time() - 1, time.time()])
    before = _buckets()
    client = _client(app)
    for _ in range(5):
        assert client.get('/auth/login').status_code == 200
        assert client.get('/auth/login?next=/boards/post/2').status_code == 200
        assert client.head('/auth/login').status_code == 200
    assert _buckets() == before
    assert _bans(app) == []
    _assert_logged_out(client)


@pytest.mark.parametrize('token', [None, 'invalid-csrf-token'])
def test_rejected_csrf_does_not_consume_authentication_quota(app, token):
    client = _client(app)
    action, data = _form(client)
    data.update(username=USERNAME, password='wrong-password')
    if token is None:
        data.pop('csrf_token')
    else:
        data['csrf_token'] = token
    before = _buckets()
    with mock.patch('anetbbs.models.User.check_password') as verify:
        assert client.post(action, data=data).status_code == 400
    verify.assert_not_called()
    assert _buckets() == before
    assert _bans(app) == []
    _assert_logged_out(client)


@pytest.mark.parametrize('username,password', [
    ('', 'wrong-password'), ('ab', 'wrong-password'), (USERNAME, ''),
])
def test_invalid_form_fields_do_not_consume_authentication_quota(app, username, password):
    client = _client(app)
    before = _buckets()
    with mock.patch('anetbbs.models.User.check_password') as verify:
        assert _post(client, username=username, password=password).status_code == 200
    verify.assert_not_called()
    assert _buckets() == before
    assert _bans(app) == []
    _assert_logged_out(client)


@pytest.mark.parametrize('third_password', ['wrong-password', PASSWORD])
def test_wrong_credentials_still_reach_the_configured_limit_and_auto_ban(app, third_password):
    from anetbbs.models import IpBan
    client = _client(app)
    for number, username in enumerate((USERNAME, 'nonexistent-quota-user'), 1):
        # Following the error redirect is an ordinary browser page view.
        response = _post(client, username=username, password='wrong-password')
        assert response.status_code == 302
        assert response.location == '/auth/login'
        assert len(_buckets()[BUCKET]) == number
        before = _buckets()
        assert client.get(response.location).status_code == 200
        assert _buckets() == before
        assert _bans(app) == []
    with mock.patch('anetbbs.models.User.check_password') as verify:
        response = _post(client, password=third_password)
    assert response.status_code == 429
    verify.assert_not_called()
    assert len(_buckets()[BUCKET]) == 2
    with app.app_context():
        ban = IpBan.query.filter_by(cidr=IP).one()
        assert ban.expires_at is not None
        remaining = ban.expires_at - datetime.utcnow()
        assert timedelta(minutes=59) < remaining <= timedelta(hours=1)
    _assert_logged_out(client)


@pytest.mark.parametrize('block_kind', ['ip', 'cidr', 'country'])
@pytest.mark.parametrize('full_bucket', [False, True])
def test_blocked_login_finishes_with_localized_denial_without_spending_quota(
        app, block_kind, full_bucket):
    from anetbbs.features.rate_limit import _buckets as bucket_store, deque
    from anetbbs.models import IpBan, db

    client = _client(app)
    with client.session_transaction() as session:
        session['language'] = 'es'
    # Obtain a real CSRF token before enabling the block. The subsequent
    # credential submissions must reach the ban gate, not CSRF rejection.
    action, data = _form(client)
    if block_kind != 'country':
        with app.app_context():
            db.session.add(IpBan(
                cidr=IP if block_kind == 'ip' else '198.51.100.0/24',
                reason='Synthetic existing ban',
                expires_at=(datetime.utcnow() + timedelta(hours=1)
                            if block_kind == 'cidr' else None)))
            db.session.commit()
    if full_bucket:
        bucket_store[BUCKET] = deque([time.time() - 1, time.time()])
    before_bans = _bans(app)
    before_quota = _buckets()
    message = ('No se permite el acceso desde tu región.'
               if block_kind == 'country' else
               'Tu dirección IP ha sido bloqueada. Contacta con el administrador '
               'si crees que es un error.')

    # Simulate the country decision locally; no GeoIP HTTP request is made.
    with mock.patch('anetbbs.web.auth._ip_country_blocked',
                    return_value=block_kind == 'country') as country_check, \
            mock.patch('anetbbs.models.User.check_password') as verify, \
            mock.patch('anetbbs.web.auth.check_password_hash') as verify_dummy:
        for method in ('GET', 'HEAD'):
            response = client.open(action, method=method, follow_redirects=True)
            assert response.status_code == 403
            assert response.history == ()
            assert 'Location' not in response.headers
            if method == 'GET':
                assert message in BeautifulSoup(response.data, 'html.parser').get_text()
            else:
                assert response.data == b''
        for password in (PASSWORD, 'wrong-password'):
            response = client.post(
                action, data={**data, 'username': USERNAME, 'password': password},
                follow_redirects=True)
            assert response.status_code == 403
            assert response.history == ()
            assert 'Location' not in response.headers
            assert message in BeautifulSoup(response.data, 'html.parser').get_text()
        if block_kind == 'country':
            assert country_check.call_args_list == [mock.call(IP)] * 4
        else:
            country_check.assert_not_called()
    verify.assert_not_called()
    verify_dummy.assert_not_called()
    assert _bans(app) == before_bans
    assert _buckets() == before_quota
    _assert_logged_out(client)


def test_expired_ban_does_not_prevent_valid_login_or_erase_its_destination(app):
    from anetbbs.models import IpBan, db
    with app.app_context():
        db.session.add(IpBan(cidr=IP, reason='Synthetic expired ban',
                             expires_at=datetime.utcnow() - timedelta(seconds=1)))
        db.session.commit()
    before = _bans(app)
    client = _client(app)
    response = _post(client, next_page='/boards/post/2')
    assert response.status_code == 302
    assert response.location == '/boards/post/2'
    with client.session_transaction() as session:
        assert session.get('_user_id')
    assert _bans(app) == before


@pytest.mark.parametrize('destination,expected', [
    ('/boards/post/2?from=login', '/boards/post/2?from=login'),
    ('https://outside.invalid/path', '/'),
    ('//outside.invalid/path', '/'),
    ('/\\outside.invalid/path', '/'),
])
def test_real_csrf_form_preserves_local_next_and_still_rejects_unsafe_next(app, destination, expected):
    client = _client(app)
    action, data = _form(client, destination)
    assert data['next'] == destination
    assert _buckets() == {}
    data.update(username=USERNAME, password=PASSWORD)
    response = client.post(action, data=data)
    assert response.status_code == 302
    assert response.location == expected
    with client.session_transaction() as session:
        assert session.get('_user_id')


def test_expired_quota_window_is_released_only_when_a_real_attempt_is_checked(app):
    from anetbbs.features.rate_limit import _buckets as bucket_store, deque
    old = time.time() - 61
    bucket_store[BUCKET] = deque([old - 1, old])
    client = _client(app)
    before = _buckets()
    assert client.get('/auth/login').status_code == 200
    assert _buckets() == before
    assert _post(client, password='wrong-password').status_code == 302
    assert len(_buckets()[BUCKET]) == 1
    assert _buckets()[BUCKET][0] > old
    assert _bans(app) == []


def test_each_validated_submission_uses_the_current_sysop_limit(app):
    from anetbbs.models import AutoBanConfig, db
    client = _client(app)
    for _ in range(2):
        assert _post(client, password='wrong-password').status_code == 302
    with app.app_context():
        AutoBanConfig.get().attempt_limit = 3
        db.session.commit()
    assert _post(client, password='wrong-password').status_code == 302
    assert len(_buckets()[BUCKET]) == 3
    assert _bans(app) == []
    assert _post(client, password='wrong-password').status_code == 429
    assert len(_bans(app)) == 1


def test_successful_web_logins_do_not_count_toward_the_ban(app):
    """Only failed logins count: a good login refunds its own charge."""
    for _ in range(4):
        client = _client(app)
        response = _post(client)
        assert response.status_code == 302
        assert response.location != '/auth/login'
        assert len(_buckets().get(BUCKET, ())) == 0
    assert _bans(app) == []


def test_web_success_keeps_earlier_failures_counted(app):
    client = _client(app)
    _post(client, password='wrong-password')
    assert len(_buckets()[BUCKET]) == 1
    response = _post(_client(app))
    assert response.status_code == 302 and response.location != '/auth/login'
    assert len(_buckets()[BUCKET]) == 1
