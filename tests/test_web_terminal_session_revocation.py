"""A web-session revocation closes its idle ANetTerm TCP transport only.

Use the real login/logout/admin routes, CSRF, Socket.IO handlers and loopback
TCP sockets. The other browser belongs to the same account, so rotating the
account's login generation would incorrectly make the isolation tests fail.
The explicit sweep exercises the idle check without a five-second timer.
"""
from datetime import datetime, timedelta
import re
import socket
import sys
import time

import pytest


PASSWORD = 'synthetic-terminal-session-password'
NAMESPACE = '/term'


def _csrf(response):
    match = re.search(r'name="csrf_token"[^>]*value="([^"]+)"',
                      response.get_data(as_text=True))
    assert match, 'The real form must supply its CSRF token'
    return match.group(1)


@pytest.fixture
def terminal_lab(tmp_path, monkeypatch):
    import anetbbs.config as config
    from anetbbs.models import User, db
    from anetbbs.web import web_terminal
    from anetbbs.web_app import create_app, socketio

    monkeypatch.setenv('FLASK_ENV', 'testing')
    monkeypatch.setenv('ANETBBS_SCHEMA_MIGRATE_ONLY', '1')
    monkeypatch.setattr(config.TestingConfig, 'SQLALCHEMY_DATABASE_URI',
                        f'sqlite:///{tmp_path / "sessions.db"}')
    app = create_app('testing')
    app.config['WTF_CSRF_ENABLED'] = True

    listener = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    listener.bind(('127.0.0.1', 0))
    listener.listen(8)
    # Socket waits below are ceilings only (each returns as soon as data or a
    # connection arrives); generous so a paused CI machine can't trip them.
    listener.settimeout(10)
    port = listener.getsockname()[1]
    app.config.update(WEB_TERMINAL_MODE='external',
                      WEB_TERMINAL_LOCAL_HOST='127.0.0.1',
                      WEB_TERMINAL_LOCAL_PORT=port)
    # Keep the actual SSRF check: only our temporary BBS service port is safe.
    monkeypatch.setenv('TELNET_PORT', str(port))

    with app.app_context():
        member = User(username='terminal-member', email='member@example.invalid',
                      is_active=True, is_verified=True, email_verified=True,
                      is_admin=False, access_level=10)
        admin = User(username='terminal-sysop', email='sysop@example.invalid',
                     is_active=True, is_verified=True, email_verified=True,
                     is_admin=True, access_level=100)
        for user in (member, admin):
            user.set_password(PASSWORD)
            db.session.add(user)
        db.session.commit()
        member_id = member.id

    clients, peers = [], []

    def login(username='terminal-member'):
        browser = app.test_client()
        token = _csrf(browser.get('/auth/login'))
        result = browser.post('/auth/login', data={
            'username': username, 'password': PASSWORD, 'csrf_token': token})
        assert result.status_code == 302
        assert browser.get('/profile/change-password').status_code == 200
        with browser.session_transaction() as state:
            key = state['presence_session_key']
        return browser, key

    def new_terminal(browser):
        terminal = socketio.test_client(app, flask_test_client=browser,
                                        namespace=NAMESPACE)
        clients.append(terminal)
        assert terminal.is_connected(NAMESPACE)
        sid = socketio.server.manager.sid_from_eio_sid(terminal.eio_sid, NAMESPACE)
        return terminal, sid

    def open_terminal(terminal, host='127.0.0.1'):
        terminal.emit('term_open', {'host': host, 'port': port,
                                   'protocol': 'raw'}, namespace=NAMESPACE)

    def accept_peer():
        peer, _ = listener.accept()
        peer.settimeout(10)
        peers.append(peer)
        return peer

    def connect(browser):
        terminal, sid = new_terminal(browser)
        open_terminal(terminal)
        peer = accept_peer()
        # Let the real reader enter recv, then leave both directions idle.
        socketio.sleep(0.01)
        return terminal, peer, sid

    class Lab:
        io = socketio
        user_id = member_id

        def __init__(self):
            self.app = app
            self.login = login
            self.connect = connect
            self.new_terminal = new_terminal
            self.open_terminal = open_terminal
            self.accept_peer = accept_peer

        def sweep(self):
            with app.app_context():
                socketio.revoke_expired_auth_connections()
            socketio.sleep(0.01)

        def session_id(self, key):
            from anetbbs.models import UserSession
            with app.app_context():
                return UserSession.query.filter_by(session_key=key).one().id

        def generation(self):
            with app.app_context():
                return db.session.get(User, member_id).auth_version

        def assert_no_tcp_connection(self):
            listener.settimeout(0.05)
            try:
                with pytest.raises(socket.timeout):
                    listener.accept()
            finally:
                # Put the ceiling back, or every later accept in the same
                # test would have to arrive within 50 ms.
                listener.settimeout(10)

        def logout(self, browser, **extra):
            token = _csrf(browser.get('/auth/logout'))
            return browser.post('/auth/logout', data={'csrf_token': token, **extra})

        def kick(self, admin_browser, row_id):
            token = _csrf(admin_browser.get('/auth/logout'))
            return admin_browser.post(f'/admin/control/who/{row_id}/kick',
                                      data={'csrf_token': token, 'reason': 'synthetic test'},
                                      headers={'X-Requested-With': 'XMLHttpRequest'})

    try:
        yield Lab()
    finally:
        for terminal in clients:
            if terminal.is_connected(NAMESPACE):
                terminal.disconnect(namespace=NAMESPACE)
        for peer in peers:
            peer.close()
        listener.close()
        socketio.sleep(0.01)
        # A failed assertion must not leave a reader behind for another app.
        with web_terminal._lock:
            remaining = list(web_terminal._sessions.values())
            web_terminal._sessions.clear()
        for session in remaining:
            session.close()
        socketio.sleep(0.01)
        with app.app_context():
            db.session.remove()
            db.engine.dispose()


def _pair(lab):
    browser_a, key_a = lab.login()
    browser_b, key_b = lab.login()
    assert key_a != key_b
    return (browser_a, key_a, lab.connect(browser_a)), \
           (browser_b, key_b, lab.connect(browser_b))


def _closed(connection):
    terminal, peer, _ = connection
    assert not terminal.is_connected(NAMESPACE)
    assert peer.recv(1) == b'', 'The underlying idle TCP connection must reach EOF'


def _usable(lab, connection):
    terminal, peer, _ = connection
    assert terminal.is_connected(NAMESPACE)
    terminal.get_received(NAMESPACE)
    terminal.emit('term_input', {'data': 'still-valid'}, namespace=NAMESPACE)
    received = b''
    while len(received) < len(b'still-valid'):
        part = peer.recv(64)
        assert part
        received += part
    assert received == b'still-valid'
    peer.sendall(b'reply-from-lab')
    output = ''
    deadline = time.monotonic() + 10
    while output != 'reply-from-lab' and time.monotonic() < deadline:
        lab.io.sleep(0.01)
        output += ''.join(event['args'][0]['data']
                          for event in terminal.get_received(NAMESPACE)
                          if event['name'] == 'term_output')
    assert output == 'reply-from-lab'


@pytest.mark.parametrize('mode', ['external', 'local'])
def test_logout_closes_only_its_idle_terminal_and_a_fresh_login_works(terminal_lab, mode):
    lab = terminal_lab
    lab.app.config['WEB_TERMINAL_MODE'] = mode
    a, b = _pair(lab)
    before = lab.generation()
    assert lab.logout(a[0]).status_code == 302
    _closed(a[2])
    assert lab.generation() == before
    _usable(lab, b[2])
    fresh, fresh_key = lab.login()
    assert fresh_key not in (a[1], b[1])
    _usable(lab, lab.connect(fresh))


def test_logout_confirmation_and_missing_csrf_do_not_revoke_terminal(terminal_lab):
    lab = terminal_lab
    browser, _ = lab.login()
    connection = lab.connect(browser)
    assert browser.get('/auth/logout').status_code == 200
    assert browser.post('/auth/logout').status_code == 400
    lab.sweep()
    _usable(lab, connection)


@pytest.mark.parametrize('presence_key', [None, '', 123])
def test_terminal_rejects_an_authenticated_cookie_without_a_bound_web_session(
        terminal_lab, presence_key):
    from anetbbs.web import web_terminal
    lab = terminal_lab
    browser, _ = lab.login()
    # Simulate a legacy/malformed authenticated cookie opening Socket.IO
    # directly, without first visiting an HTTP page that establishes presence.
    with browser.session_transaction() as state:
        if presence_key is None:
            state.pop('presence_session_key', None)
        else:
            state['presence_session_key'] = presence_key
    terminal = lab.io.test_client(lab.app, flask_test_client=browser,
                                 namespace=NAMESPACE)
    assert not terminal.is_connected(NAMESPACE)
    assert not web_terminal._sessions
    lab.assert_no_tcp_connection()


def test_sysop_kick_closes_only_the_selected_idle_terminal(terminal_lab):
    lab = terminal_lab
    a, b = _pair(lab)
    admin, _ = lab.login('terminal-sysop')
    before = lab.generation()
    response = lab.kick(admin, lab.session_id(a[1]))
    assert response.status_code == 200 and response.get_json()['ok']
    _closed(a[2])
    assert lab.generation() == before
    _usable(lab, b[2])
    # No victim HTTP request was necessary to close its idle channel.
    fresh, fresh_key = lab.login()
    assert fresh_key != a[1]
    _usable(lab, lab.connect(fresh))


@pytest.mark.parametrize('change', ['generation', 'inactive', 'locked', 'unapproved'])
def test_account_revocation_closes_both_idle_terminals(terminal_lab, change):
    from anetbbs.models import User, db
    lab = terminal_lab
    a, b = _pair(lab)
    with lab.app.app_context():
        user = db.session.get(User, lab.user_id)
        if change == 'generation':
            user.revoke_sessions()
        else:
            setattr(user, {'inactive': 'is_active', 'locked': 'is_locked',
                           'unapproved': 'is_verified'}[change], change == 'locked')
        db.session.commit()
    # Neither Socket.IO client sends any event after the account change.
    lab.sweep()
    _closed(a[2])
    _closed(b[2])


def test_logout_everywhere_revokes_both_idle_terminals(terminal_lab):
    lab = terminal_lab
    a, b = _pair(lab)
    before = lab.generation()
    assert lab.logout(a[0], everywhere='1').status_code == 302
    lab.sweep()
    assert lab.generation() != before
    _closed(a[2])
    _closed(b[2])


def test_presence_cleanup_is_not_session_revocation(terminal_lab):
    from anetbbs.events.handlers import cleanup_stale_sessions
    from anetbbs.models import UserSession, db
    lab = terminal_lab
    a, b = _pair(lab)
    with lab.app.app_context():
        UserSession.query.filter(UserSession.session_key.in_([a[1], b[1]])).update(
            {'last_seen': datetime.utcnow() - timedelta(days=2)},
            synchronize_session=False)
        db.session.commit()
        ok, message = cleanup_stale_sessions(lab.app, {'stale_days': 1})
        assert ok, message
        assert not UserSession.query.filter(
            UserSession.session_key.in_([a[1], b[1]])).count()
    lab.sweep()
    _usable(lab, a[2])
    _usable(lab, b[2])
    # Logout still identifies its socket even after its presence row was reaped.
    assert lab.logout(a[0]).status_code == 302
    _closed(a[2])
    _usable(lab, b[2])


@pytest.mark.parametrize('idle', [False, True])
def test_committed_kick_is_rechecked_before_input_and_while_idle(terminal_lab, idle):
    from anetbbs.models import UserSession, db
    lab = terminal_lab
    a, b = _pair(lab)
    with lab.app.app_context():
        row = UserSession.query.filter_by(session_key=a[1]).one()
        row.kick_requested = True
        db.session.commit()
    if idle:
        lab.sweep()
    else:
        a[2][0].emit('term_input', {'data': 'must-not-reach-peer'}, namespace=NAMESPACE)
    _closed(a[2])
    _usable(lab, b[2])


@pytest.mark.parametrize('action', ['logout', 'kick'])
def test_revocation_during_tcp_open_does_not_leave_an_orphan(terminal_lab, monkeypatch, action):
    from anetbbs.web import web_terminal
    lab = terminal_lab
    browser, key = lab.login()
    admin, _ = lab.login('terminal-sysop')
    row_id = lab.session_id(key)
    # Obtain CSRF before entering the Socket.IO handler's request context.
    token = _csrf(browser.get('/auth/logout') if action == 'logout'
                  else admin.get('/auth/logout'))
    original_open = web_terminal._TermSession.open

    def open_then_revoke(session):
        result = original_open(session)  # Actual loopback TCP connect succeeds.
        assert result
        responses = []

        def revoke_in_an_independent_request_context():
            try:
                if action == 'logout':
                    responses.append(browser.post('/auth/logout', data={'csrf_token': token}))
                else:
                    responses.append(admin.post(f'/admin/control/who/{row_id}/kick',
                                                data={'csrf_token': token},
                                                headers={'X-Requested-With': 'XMLHttpRequest'}))
            except BaseException as exc:
                responses.append(exc)

        # A concurrent request has its own Flask context, as in production.
        # Nesting it on this handler's context would reuse its cached user.
        lab.io.start_background_task(revoke_in_an_independent_request_context)
        deadline = time.monotonic() + 10
        while not responses and time.monotonic() < deadline:
            lab.io.sleep(0.005)
        assert len(responses) == 1
        response = responses[0]
        if isinstance(response, BaseException):
            raise response
        if action == 'logout':
            assert response.status_code == 302
        else:
            assert response.status_code == 200 and response.get_json()['ok']
        return result

    monkeypatch.setattr(web_terminal._TermSession, 'open', open_then_revoke)
    connection = lab.connect(browser)
    _closed(connection)
    assert connection[2] not in web_terminal._sessions


def _wait(event):
    from eventlet import Timeout
    with Timeout(15, AssertionError('The gated operation did not finish')):
        return event.wait()


def _start(lab, operation):
    from eventlet.event import Event
    done = Event()

    def execute():
        try:
            value = operation()
        except BaseException as exc:
            done.send((False, exc))
        else:
            done.send((True, value))

    lab.io.start_background_task(execute)
    return done


def _finish(done):
    ok, value = _wait(done)
    if not ok:
        raise value
    return value


class _GatedOpens:
    """Keep real TCP connections, but order handlers/readers with events.

    A gate after connect models an unfinished open without mocking transport
    closure. The optional first-reader gate blocks after its real idle recv
    wakes, so its finally runs only after a replacement is already usable.
    """

    def __init__(self, lab, monkeypatch, held=(), gate_first_reader=False):
        from eventlet.event import Event
        from anetbbs.web import web_terminal
        self.lab = lab
        self.sessions, self.jobs = [], []
        self.opened = [Event() for _ in range(3)]
        self.release = {index: Event() for index in held}
        self.read_entered, self.read_woke, self.release_read = Event(), Event(), Event()
        self.run_started, self.run_done = {}, {}
        original_open, original_run = web_terminal._TermSession.open, web_terminal._TermSession.run
        owner = self

        class ReaderGate:
            def __init__(self, native):
                self.native = native

            def __getattr__(self, name):
                return getattr(self.native, name)

            def recv(self, size):
                if not owner.read_entered.ready():
                    owner.read_entered.send()
                try:
                    return self.native.recv(size)
                finally:
                    if not owner.read_woke.ready():
                        owner.read_woke.send()
                    owner.release_read.wait()

        def open_gated(session):
            index = len(self.sessions)
            self.sessions.append(session)
            self.run_started[session], self.run_done[session] = Event(), Event()
            result = original_open(session)
            assert result, 'The fixture must establish a real loopback TCP connection'
            if gate_first_reader and index == 0:
                session.sock = ReaderGate(session.sock)
            self.opened[index].send(session)
            if index in self.release:
                self.release[index].wait()
            return result

        def run_observed(session):
            self.run_started[session].send()
            try:
                return original_run(session)
            finally:
                self.run_done[session].send()

        monkeypatch.setattr(web_terminal._TermSession, 'open', open_gated)
        monkeypatch.setattr(web_terminal._TermSession, 'run', run_observed)

    def start_open(self, terminal, index):
        job = _start(self.lab, lambda: self.lab.open_terminal(terminal))
        self.jobs.append(job)
        session = _wait(self.opened[index])
        return session, self.lab.accept_peer(), job

    def unblock(self, index):
        if not self.release[index].ready():
            self.release[index].send()

    def cleanup(self):
        body_failed = sys.exc_info()[0] is not None
        for event in [*self.release.values(), self.release_read]:
            if not event.ready():
                event.send()
        for job in self.jobs:
            try:
                _finish(job)
            except BaseException:
                pass  # Preserve the original test failure, then close every peer.
        for session in self.sessions:
            session.close()
        for session in self.sessions:
            if self.run_started[session].ready():
                try:
                    _wait(self.run_done[session])
                except BaseException:
                    if not body_failed:
                        raise


@pytest.mark.parametrize('finish_order', [(0, 1), (1, 0)])
def test_overlapping_opens_keep_only_latest_owner(terminal_lab, monkeypatch, finish_order):
    from anetbbs.web import web_terminal
    lab = terminal_lab
    browser, _ = lab.login()
    terminal, sid = lab.new_terminal(browser)
    race = _GatedOpens(lab, monkeypatch, held=(0, 1))
    try:
        first, old_peer, first_job = race.start_open(terminal, 0)
        latest, peer, latest_job = race.start_open(terminal, 1)
        assert old_peer.recv(1) == b'', 'Replacing an unfinished open must close its TCP socket'
        jobs = (first_job, latest_job)
        for index in finish_order:
            race.unblock(index)
            _finish(jobs[index])
        _wait(race.run_started[latest])
        assert web_terminal._sessions.get(sid) is latest
        assert not first.connected and first.sock is None
        events = terminal.get_received(NAMESPACE)
        assert [event['name'] for event in events].count('term_connected') == 1
        assert not any(event['name'] in ('term_disconnected', 'term_error') for event in events)
        _usable(lab, (terminal, peer, sid))
    finally:
        race.cleanup()


def test_replaced_idle_reader_cannot_close_replacement(terminal_lab, monkeypatch):
    lab = terminal_lab
    browser, _ = lab.login()
    terminal, sid = lab.new_terminal(browser)
    race = _GatedOpens(lab, monkeypatch, gate_first_reader=True)
    try:
        old, old_peer, old_job = race.start_open(terminal, 0)
        _finish(old_job)
        _wait(race.read_entered)
        terminal.get_received(NAMESPACE)
        latest, peer, latest_job = race.start_open(terminal, 1)
        _finish(latest_job)
        _wait(race.run_started[latest])
        _wait(race.read_woke)
        assert old_peer.recv(1) == b''
        terminal.get_received(NAMESPACE)  # Only events after the old finally matter below.
        race.release_read.send()
        _wait(race.run_done[old])
        events = terminal.get_received(NAMESPACE)
        assert not any(event['name'] in ('term_disconnected', 'term_error') for event in events)
        _usable(lab, (terminal, peer, sid))
    finally:
        race.cleanup()


@pytest.mark.parametrize('action', ['logout', 'kick'])
def test_overlapping_opens_with_idle_reader_and_revocation(terminal_lab, monkeypatch, action):
    from anetbbs.web import web_terminal
    lab = terminal_lab
    browser, key = lab.login()
    other_browser, other_key = lab.login()
    assert key != other_key
    other = lab.connect(other_browser)
    admin, _ = lab.login('terminal-sysop')
    row_id = lab.session_id(key)
    terminal, sid = lab.new_terminal(browser)
    race = _GatedOpens(lab, monkeypatch, held=(1,), gate_first_reader=True)
    try:
        old, old_peer, old_job = race.start_open(terminal, 0)
        _finish(old_job)
        _wait(race.read_entered)
        terminal.get_received(NAMESPACE)
        pending, pending_peer, pending_job = race.start_open(terminal, 1)
        _wait(race.read_woke)
        latest, peer, latest_job = race.start_open(terminal, 2)
        _finish(latest_job)
        _wait(race.run_started[latest])
        assert old_peer.recv(1) == b''
        assert pending_peer.recv(1) == b'', 'A superseded pending open must not remain orphaned'
        race.unblock(1)
        _finish(pending_job)
        race.release_read.send()
        _wait(race.run_done[old])
        assert web_terminal._sessions.get(sid) is latest
        assert not pending.connected and pending.sock is None
        events = terminal.get_received(NAMESPACE)
        assert [event['name'] for event in events].count('term_connected') == 1
        assert not any(event['name'] in ('term_disconnected', 'term_error') for event in events)
        _usable(lab, (terminal, peer, sid))
        response = (lab.logout(browser) if action == 'logout'
                    else lab.kick(admin, row_id))
        assert response.status_code == (302 if action == 'logout' else 200)
        if action == 'kick':
            assert response.get_json()['ok']
        _closed((terminal, peer, sid))
        assert old_peer.recv(1) == pending_peer.recv(1) == b''
        _wait(race.run_done[latest])
        assert sid not in web_terminal._sessions
        _usable(lab, other)
    finally:
        race.cleanup()


def test_term_close_cancels_pending_open(terminal_lab, monkeypatch):
    from anetbbs.web import web_terminal
    lab = terminal_lab
    browser, _ = lab.login()
    terminal, sid = lab.new_terminal(browser)
    race = _GatedOpens(lab, monkeypatch, held=(0,))
    try:
        old, peer, job = race.start_open(terminal, 0)
        terminal.emit('term_close', namespace=NAMESPACE)
        assert peer.recv(1) == b'', 'Closing a pending open must immediately close TCP'
        terminal.get_received(NAMESPACE)
        race.unblock(0)
        _finish(job)
        assert terminal.is_connected(NAMESPACE)
        assert not old.connected and old.sock is None
        assert sid not in web_terminal._sessions
        assert not any(event['name'] == 'term_connected'
                       for event in terminal.get_received(NAMESPACE))
    finally:
        race.cleanup()


@pytest.mark.parametrize('action', ['logout', 'kick'])
def test_pending_open_is_closed_by_session_revocation(terminal_lab, monkeypatch, action):
    from anetbbs.web import web_terminal
    lab = terminal_lab
    browser, key = lab.login()
    other_browser, other_key = lab.login()
    assert key != other_key
    other = lab.connect(other_browser)
    admin, _ = lab.login('terminal-sysop')
    row_id = lab.session_id(key)
    terminal, sid = lab.new_terminal(browser)
    race = _GatedOpens(lab, monkeypatch, held=(0,))
    try:
        pending, peer, job = race.start_open(terminal, 0)
        response = (lab.logout(browser) if action == 'logout'
                    else lab.kick(admin, row_id))
        assert response.status_code == (302 if action == 'logout' else 200)
        if action == 'kick':
            assert response.get_json()['ok']
        # Assert EOF before the open handler may continue, not merely after
        # its eventual post-connect check notices the disconnected browser.
        _closed((terminal, peer, sid))
        _usable(lab, other)
        race.unblock(0)
        _finish(job)
        assert not pending.connected and pending.sock is None
        assert sid not in web_terminal._sessions
    finally:
        race.cleanup()


def test_failed_replacement_reports_disconnect_and_allows_retry(terminal_lab, monkeypatch):
    from anetbbs.web import web_terminal
    lab = terminal_lab
    browser, _ = lab.login()
    terminal, previous_peer, sid = lab.connect(browser)
    terminal.get_received(NAMESPACE)
    resolve = web_terminal._resolve_safe_destination

    def resolve_with_failure(host, port):
        if host == 'unavailable.invalid':
            return None, None, 'Destination unavailable'
        return resolve(host, port)

    monkeypatch.setattr(web_terminal, '_resolve_safe_destination', resolve_with_failure)
    lab.open_terminal(terminal, host='unavailable.invalid')
    assert previous_peer.recv(1) == b''
    events = terminal.get_received(NAMESPACE)
    assert [event['name'] for event in events] == ['term_error', 'term_disconnected']
    assert events[0]['args'][0]['message'] == 'Destination unavailable'
    assert sid not in web_terminal._sessions
    assert terminal.is_connected(NAMESPACE)

    lab.open_terminal(terminal)
    peer = lab.accept_peer()
    assert [event['name'] for event in terminal.get_received(NAMESPACE)] == ['term_connected']
    _usable(lab, (terminal, peer, sid))


def test_late_open_failure_does_not_change_replacement(terminal_lab, monkeypatch):
    from eventlet.event import Event
    from anetbbs.web import web_terminal
    lab = terminal_lab
    browser, _ = lab.login()
    terminal, previous_peer, sid = lab.connect(browser)
    terminal.get_received(NAMESPACE)
    entered, release = Event(), Event()
    resolve = web_terminal._resolve_safe_destination

    def resolve_after_release(host, port):
        if host == 'unavailable.invalid':
            entered.send()
            _wait(release)
            return None, None, 'Late destination error'
        return resolve(host, port)

    monkeypatch.setattr(web_terminal, '_resolve_safe_destination', resolve_after_release)
    failed_open = _start(lab, lambda: lab.open_terminal(terminal, host='unavailable.invalid'))
    try:
        _wait(entered)
        assert previous_peer.recv(1) == b''
        lab.open_terminal(terminal)
        peer = lab.accept_peer()
        assert [event['name'] for event in terminal.get_received(NAMESPACE)] == ['term_connected']
        _usable(lab, (terminal, peer, sid))
    finally:
        release.send()
        _finish(failed_open)

    assert terminal.get_received(NAMESPACE) == []
    _usable(lab, (terminal, peer, sid))
