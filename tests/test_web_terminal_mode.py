"""ANetTerm admission, fixed local destination and restart-bound settings."""
import json
import os
from pathlib import Path
import subprocess
import sys
from types import SimpleNamespace
from unittest.mock import Mock

from flask import Flask, request
from flask_login import LoginManager, UserMixin
from jinja2 import ChoiceLoader, DictLoader
import pytest

from anetbbs.web_terminal_policy import web_terminal_mode


@pytest.mark.parametrize(('legacy', 'mode', 'expected'), [
    (None, '', 'external'), (True, '', 'external'), (False, '', 'off'),
    ('false', '', 'off'), ('true', '', 'external'),
    (False, 'local', 'local'), (False, 'external', 'external'),
    (True, 'off', 'off'), (True, 'unknown', 'off'),
])
def test_legacy_defaults_and_explicit_modes(legacy, mode, expected):
    config = {'WEB_TERMINAL_MODE': mode}
    if legacy is not None:
        config['WEB_TERMINAL_ENABLED'] = legacy
    assert web_terminal_mode(config) == expected


@pytest.mark.parametrize(('legacy', 'mode', 'expected', 'enabled'), [
    ('false', '', 'off', False), ('true', '', 'external', True),
    ('false', 'local', 'local', True), ('false', 'external', 'external', True),
    ('true', 'off', 'off', False), ('true', 'invalid', 'off', False),
])
def test_real_startup_preserves_legacy_and_custom_telnet_port(tmp_path, legacy, mode, expected, enabled):
    repository = Path(__file__).resolve().parents[1]
    if (repository / '.env').exists():
        pytest.skip('a local .env would override the synthetic startup settings')
    environment = dict(os.environ, WEB_TERMINAL_ENABLED=legacy,
                       WEB_TERMINAL_MODE=mode, WEB_TERMINAL_LOCAL_PORT='',
                       TELNET_PORT='2323', PYTHONDONTWRITEBYTECODE='1')
    code = ('import json,sys;sys.path.insert(0,sys.argv[1]);'
            'from anetbbs.config import Config;'
            'from anetbbs.web_terminal_policy import web_terminal_mode;'
            'print(json.dumps([web_terminal_mode(vars(Config)),Config.WEB_TERMINAL_ENABLED,'
            'Config.WEB_TERMINAL_LOCAL_PORT]))')
    result = subprocess.check_output([sys.executable, '-B', '-c', code, str(repository)],
                                     cwd=tmp_path, env=environment, text=True)
    assert json.loads(result) == [expected, enabled, 2323]


@pytest.fixture
def terminal_app(monkeypatch):
    from anetbbs.web import web_terminal as terminal
    app = Flask('terminal-mode-unit', template_folder=str(Path(terminal.__file__).parents[1] / 'templates'))
    app.config.update(SECRET_KEY='synthetic-terminal-mode', WEB_TERMINAL_MODE='local',
                      WEB_TERMINAL_LOCAL_HOST='127.0.0.1', WEB_TERMINAL_LOCAL_PORT=2233)
    login = LoginManager(app)
    class Member(UserMixin):
        id = 7
    login.user_loader(lambda identity: Member() if identity == '7' else None)
    app.register_blueprint(terminal.term_bp)
    app.jinja_loader = ChoiceLoader([DictLoader({
        'base.html': '{% block content %}{% endblock %}{% block extra_js %}{% endblock %}'}),
        app.jinja_loader])
    app.jinja_env.globals.update(t=lambda key, source, **values: source.format(**values),
                                anetbbs_version='synthetic')
    client = app.test_client()
    with client.session_transaction() as session:
        session['_user_id'], session['_fresh'] = '7', True
    return app, client, terminal


def test_local_page_has_one_fixed_connect_and_ignores_url_target(terminal_app):
    _, client, _ = terminal_app
    response = client.get('/terminal/?host=external.example&port=9999')
    assert response.status_code == 200
    html = response.get_data(as_text=True)
    assert html.count('id="btnConnect"') == 1
    for field in ('cfg_host', 'cfg_port', 'cfg_proto', 'cfg_ssl'):
        assert f'id="{field}"' not in html
    assert 'data-quick=' not in html
    assert 'value="external.example"' not in html
    assert "sock.emit('term_open', {});" in html


def test_external_page_preserves_destination_form_and_login_gate(terminal_app):
    app, client, _ = terminal_app
    app.config['WEB_TERMINAL_MODE'] = 'external'
    html = client.get('/terminal/?host=external.example&port=2323').get_data(as_text=True)
    assert 'id="cfg_host"' in html and 'value="external.example"' in html
    assert 'id="cfg_port"' in html and 'value="2323"' in html
    assert app.test_client().get('/terminal/').status_code == 401


def test_off_and_invalid_modes_hide_page(terminal_app):
    app, client, _ = terminal_app
    for mode in ('off', 'invalid'):
        app.config['WEB_TERMINAL_MODE'] = mode
        assert client.get('/terminal/').status_code == 404


def handlers_for(terminal, monkeypatch):
    handlers = {}
    class Socket:
        start_background_task = Mock()
        server = SimpleNamespace(manager=SimpleNamespace(
            is_connected=lambda sid, namespace: True))
        def on(self, name, namespace):
            def register(function):
                handlers[name] = function
                return function
            return register
    terminal.register_socketio_handlers(Socket())
    monkeypatch.setattr(terminal, 'current_user', SimpleNamespace(is_authenticated=True))
    monkeypatch.setattr(terminal, 'emit', Mock())
    monkeypatch.setattr(terminal, '_sessions', {})
    return handlers


@pytest.mark.parametrize('payload', [
    {'host': 'external.example', 'port': 2323, 'protocol': 'raw', 'use_ssl': True},
    {'host': '169.254.169.254', 'port': 80}, None, [], {},
])
def test_local_socket_ignores_every_client_destination_field(terminal_app, monkeypatch, payload):
    app, _, terminal = terminal_app
    handlers = handlers_for(terminal, monkeypatch)
    session = Mock()
    session.open.return_value = True
    constructor = Mock(return_value=session)
    monkeypatch.setattr(terminal, '_TermSession', constructor)
    with app.test_request_context('/'):
        request.sid = 'normal-sid'
        handlers['term_open'](payload)
    constructor.assert_called_once_with('normal-sid', '127.0.0.1', 2233, False,
                                        telnet=True, local_only=True)
    assert terminal._sessions['normal-sid'] is session


def test_disabled_and_unauthenticated_socket_admission_does_not_open_network(terminal_app, monkeypatch):
    app, _, terminal = terminal_app
    handlers = handlers_for(terminal, monkeypatch)
    constructor = Mock(side_effect=AssertionError('Network admission must stop first'))
    monkeypatch.setattr(terminal, '_TermSession', constructor)
    with app.test_request_context('/'):
        app.config['WEB_TERMINAL_MODE'] = 'off'
        assert handlers['connect']() is False
        assert handlers['term_open']({}) is False
        app.config['WEB_TERMINAL_MODE'] = 'local'
        monkeypatch.setattr(terminal, 'current_user', SimpleNamespace(is_authenticated=False))
        assert handlers['connect']() is False
        assert handlers['term_open']({}) is False
    constructor.assert_not_called()


def test_local_destination_still_rejects_private_infrastructure(monkeypatch):
    from anetbbs.web import web_terminal as terminal
    monkeypatch.setattr(terminal._TermSession, '_emit', Mock())
    socket = Mock(side_effect=AssertionError('Unsafe destination must not connect'))
    monkeypatch.setattr(terminal.socket, 'socket', socket)
    assert terminal._TermSession('sid', '169.254.169.254', 2233, local_only=True).open() is False
    socket.assert_not_called()


def test_explicit_close_notifies_once_and_late_reader_cannot_notify_again(terminal_app, monkeypatch):
    app, _, terminal = terminal_app
    handlers = handlers_for(terminal, monkeypatch)
    session = terminal._TermSession('close-sid', '127.0.0.1', 2233, telnet=False)
    socket = Mock(spec=['shutdown', 'close'])
    session.sock, session.connected = socket, True
    notification = Mock()
    monkeypatch.setattr(session, '_emit', notification)
    terminal._sessions[session.sid] = session
    with app.test_request_context('/'):
        request.sid = session.sid
        handlers['term_close']()
        handlers['term_close']()  # Repeating Close has no additional effect.
    session.run()  # Reader wakes after its explicit-close handler has completed.
    terminal.emit.assert_called_once_with('term_disconnected', {})
    notification.assert_not_called()
    socket.close.assert_called_once()
    assert session.sid not in terminal._sessions


def test_namespace_disconnect_does_not_send_late_session_notifications(terminal_app, monkeypatch):
    app, _, terminal = terminal_app
    handlers = handlers_for(terminal, monkeypatch)
    session = terminal._TermSession('gone-sid', '127.0.0.1', 2233, telnet=False)
    notification = Mock()
    monkeypatch.setattr(session, '_emit', notification)
    terminal._sessions[session.sid] = session
    with app.test_request_context('/'):
        request.sid = session.sid
        handlers['disconnect']()
    session.run()
    terminal.emit.assert_not_called()
    notification.assert_not_called()
    assert session.sid not in terminal._sessions


@pytest.fixture
def admin_app(monkeypatch, tmp_path):
    from anetbbs.config import TestingConfig
    from anetbbs.models import db, User
    from anetbbs.web import admin
    from anetbbs.web_app import create_app
    monkeypatch.setenv('FLASK_ENV', 'testing')
    monkeypatch.setenv('ANETBBS_SCHEMA_MIGRATE_ONLY', '1')
    monkeypatch.setattr(TestingConfig, 'SQLALCHEMY_DATABASE_URI', f'sqlite:///{tmp_path / "mode.sqlite3"}')
    app = create_app('testing')
    app.config.update(WTF_CSRF_ENABLED=False, WEB_TERMINAL_MODE='external',
                      WEB_TERMINAL_ENABLED=False)
    path = tmp_path / '.env'
    path.write_text('WEB_TERMINAL_ENABLED=false\nUNRELATED=keep\n')
    monkeypatch.setattr(admin, '_env_path', lambda: str(path))
    with app.app_context():
        sysop = User(username='ModeSysOp', email='sysop@example.test', password_hash='unused',
                     is_admin=True, access_level=100, language='es')
        member = User(username='ModeMember', email='member@example.test', password_hash='unused',
                      is_admin=False, access_level=10)
        db.session.add_all([sysop, member]); db.session.commit()
        ids = sysop.id, member.id
    def client(identity):
        result = app.test_client()
        with result.session_transaction() as session:
            session['_user_id'], session['_fresh'] = str(identity), True
        return result
    yield app, client(ids[0]), client(ids[1]), path
    with app.app_context():
        db.session.remove()
        db.engine.dispose()


def test_admin_select_is_translated_and_explains_the_effective_boundary(admin_app):
    _, sysop, _, _ = admin_app
    html = sysop.get('/admin/settings').get_data(as_text=True)
    assert '<select id="WEB_TERMINAL_MODE"' in html
    for label in ('Desactivado', 'Solo esta BBS', 'Esta BBS y servidores externos'):
        assert label in html
    assert 'id="anetterm-effective-mode" data-mode="external"' in html
    assert 'reiniciar web' in html


def test_save_is_persistent_but_does_not_change_live_policy_or_existing_session(admin_app, monkeypatch):
    app, sysop, _, path = admin_app
    from anetbbs.web import web_terminal as terminal
    held = Mock()
    monkeypatch.setattr(terminal, '_sessions', {'held-external': held})
    response = sysop.post('/admin/settings', data={'WEB_TERMINAL_MODE': 'local'}, follow_redirects=True)
    assert response.status_code == 200
    assert path.read_text() == 'WEB_TERMINAL_ENABLED=false\nUNRELATED=keep\nWEB_TERMINAL_MODE=local\n'
    assert app.config['WEB_TERMINAL_MODE'] == 'external'
    assert web_terminal_mode(app.config) == 'external'
    assert 'data-mode="local"' in response.get_data(as_text=True)
    held.close.assert_not_called()  # Mode takes effect only at a complete web restart.


def test_invalid_mode_rejects_whole_settings_write(admin_app):
    _, sysop, _, path = admin_app
    before = path.read_bytes()
    response = sysop.post('/admin/settings', data={'WEB_TERMINAL_MODE': 'anything', 'BBS_NAME': 'changed'})
    assert response.status_code == 302 and path.read_bytes() == before


def test_saved_policy_uses_startups_dotenv_quoting_rules(admin_app):
    app, sysop, _, path = admin_app
    app.config.update(WEB_TERMINAL_MODE='', WEB_TERMINAL_ENABLED=True)
    path.write_text('WEB_TERMINAL_ENABLED="true"\nWEB_TERMINAL_MODE=\n')
    html = sysop.get('/admin/settings').get_data(as_text=True)
    assert 'id="anetterm-saved-mode" data-mode="external"' in html
    path.write_text('WEB_TERMINAL_MODE="local"\n')
    html = sysop.get('/admin/settings').get_data(as_text=True)
    assert 'id="anetterm-saved-mode" data-mode="local"' in html


def test_normal_account_cannot_save_or_view_policy(admin_app):
    _, _, member, path = admin_app
    before = path.read_bytes()
    assert member.get('/admin/settings').status_code == 403
    assert member.post('/admin/settings', data={'WEB_TERMINAL_MODE': 'external'}).status_code == 403
    assert path.read_bytes() == before


@pytest.mark.parametrize('value', ['lots', '0', '17', '-2', '2.5'])
def test_invalid_terminal_workers_rejects_whole_settings_write(admin_app, value):
    """TERMINAL_WORKERS (docs/46-terminal-workers.md) takes 1-16 or auto;
    anything else is refused, so a typo is never saved to .env."""
    _, sysop, _, path = admin_app
    before = path.read_bytes()
    response = sysop.post('/admin/settings', data={'TERMINAL_WORKERS': value, 'BBS_NAME': 'changed'})
    assert response.status_code == 302 and path.read_bytes() == before


@pytest.mark.parametrize('value', ['1', '2', '16', 'auto'])
def test_valid_terminal_workers_is_saved(admin_app, value):
    _, sysop, _, path = admin_app
    response = sysop.post('/admin/settings', data={'TERMINAL_WORKERS': value})
    assert response.status_code in (200, 302)
    assert f'TERMINAL_WORKERS={value}\n' in path.read_text()
