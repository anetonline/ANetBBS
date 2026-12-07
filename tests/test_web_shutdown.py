"""Response lifetime tests; the process/signal test lives in the offline lab."""
import threading
from types import SimpleNamespace

import pytest

from anetbbs import web_shutdown
from anetbbs.web_shutdown import WebShutdown, install_web_shutdown


def response_status():
    statuses = []
    return statuses, lambda status, headers: statuses.append(status)


def test_shutdown_rejects_new_requests_but_finishes_admitted_stream_and_close():
    events = []

    class Body:
        def __iter__(self):
            yield b'first'
            yield b'last'

        def close(self):
            events.append(('closed', shutdown.active))

    def app(environ, start_response):
        start_response('200 OK', [])
        return Body()

    shutdown = WebShutdown(app)
    statuses, start = response_status()
    response = shutdown({}, start)
    assert next(response) == b'first'
    shutdown.request_shutdown()
    assert shutdown.active == 1
    rejected = shutdown({}, start)
    assert statuses == ['200 OK', '503 Service Unavailable']
    assert b'retry' in b''.join(rejected)
    assert list(response) == [b'last']
    assert events == [('closed', 1)]
    assert shutdown.active == 0
    response.close()
    assert shutdown.active == 0


def test_close_during_stream_does_not_finish_until_generator_returns():
    entered, release = threading.Event(), threading.Event()

    def app(environ, start_response):
        def body():
            entered.set()
            assert release.wait(5)
            yield b'done'
        return body()

    shutdown = WebShutdown(app)
    response = shutdown({}, lambda *args: None)
    thread = threading.Thread(target=lambda: next(response))
    thread.start()
    try:
        assert entered.wait(5)
        shutdown.request_shutdown()
        response.close()
        assert shutdown.active == 1
    finally:
        release.set()
        thread.join(5)
    assert not thread.is_alive()
    assert shutdown.active == 0


@pytest.mark.parametrize('where', ['application', 'iteration', 'close'])
def test_response_failures_release_admission_once(where):
    class Broken:
        def __iter__(self):
            if where == 'iteration':
                raise ValueError('iteration')
            yield b'ok'

        def close(self):
            if where == 'close':
                raise ValueError('close')

    def app(environ, start_response):
        if where == 'application':
            raise ValueError('application')
        return Broken()

    shutdown = WebShutdown(app)
    with pytest.raises(ValueError):
        response = shutdown({}, lambda *args: None)
        list(response)
    assert shutdown.active == 0


def test_opt_in_is_disabled_by_default(monkeypatch):
    # An environment edit after config loading cannot override the app's flag.
    monkeypatch.setenv('ANETBBS_GRACEFUL_SHUTDOWN', '1')
    assert install_web_shutdown(SimpleNamespace(config={}), None) is None
    assert install_web_shutdown(SimpleNamespace(config={
        'ANETBBS_GRACEFUL_SHUTDOWN': False}), None) is None


def test_failing_iter_constructor_still_closes_response_before_release():
    closed = []

    class Broken:
        def __iter__(self):
            raise ValueError('iter constructor')

        def close(self):
            closed.append(shutdown.active)

    shutdown = WebShutdown(lambda environ, start_response: Broken())
    response = shutdown({}, lambda *args: None)
    shutdown.request_shutdown()
    with pytest.raises(ValueError, match='iter constructor'):
        next(response)
    assert closed == [1]
    assert shutdown.active == 0
    response.close()
    assert closed == [1]


@pytest.mark.parametrize('transport', ['websocket', 'polling'])
def test_engineio_transports_are_never_counted_or_wrapped(transport):
    raw_response = object()

    def app(environ, start):
        assert shutdown.active == 0  # Including while a WebSocket call blocks.
        return raw_response

    shutdown = WebShutdown(app)
    environ = {'PATH_INFO': '/socket.io/', 'QUERY_STRING': 'transport=' + transport}
    assert shutdown(environ, lambda *args: None) is raw_response
    assert shutdown.active == 0


@pytest.mark.parametrize('transport', ['websocket', 'polling'])
def test_shutdown_also_rejects_new_engineio_transports(transport):
    called = []
    shutdown = WebShutdown(lambda *args: called.append(True))
    shutdown.request_shutdown()
    statuses, start = response_status()
    response = shutdown({'PATH_INFO': '/socket.io/',
                         'QUERY_STRING': 'transport=' + transport}, start)
    assert statuses == ['503 Service Unavailable']
    assert b'retry' in b''.join(response)
    assert called == []
    assert shutdown.active == 0


def test_transport_path_is_exactly_the_mounted_middleware_prefix():
    raw_response = [b'done']
    shutdown = WebShutdown(lambda *args: raw_response, socketio_path='/events/')
    assert shutdown({'PATH_INFO': '/events/'}, lambda *args: None) is raw_response
    response = shutdown({'PATH_INFO': '/events-other/',
                         'HTTP_UPGRADE': 'websocket'}, lambda *args: None)
    assert shutdown.active == 1
    assert list(response) == [b'done']
    assert shutdown.active == 0


def test_deadline_is_fifteen_seconds_from_first_signal_and_never_extends(monkeypatch):
    clock = [100.0]
    monkeypatch.setattr(web_shutdown.time, 'monotonic', lambda: clock[0])
    shutdown = WebShutdown(lambda *args: [])
    assert shutdown.deadline is None
    shutdown.request_shutdown()
    assert shutdown.deadline == 115.0
    clock[0] = 110.0
    shutdown.request_shutdown()
    assert shutdown.deadline == 115.0


def test_monitor_closes_engineio_before_waiting_for_real_http_close(monkeypatch):
    events, tasks, signals = [], [], []
    app = SimpleNamespace(config={'ANETBBS_GRACEFUL_SHUTDOWN': True},
                          wsgi_app=lambda *args: [b'body'])
    app.wsgi_app.engineio_path = '/events/'
    monkeypatch.setattr(web_shutdown, '_start_deadline_watchdog',
                        lambda shutdown: events.append('watchdog'))
    monkeypatch.setattr(web_shutdown.signal, 'signal',
                        lambda signum, callback: signals.append(callback))

    def disconnect():
        events.append(('transport close', shutdown.active))

    def sleep(delay):
        events.append(('wait HTTP', shutdown.active))
        response.close()

    engineio = SimpleNamespace(handlers={'connect': lambda *args: 'accepted'},
                               disconnect=disconnect)
    engineio.on = lambda event, handler: engineio.handlers.__setitem__(event, handler)
    socketio = SimpleNamespace(server=SimpleNamespace(eio=engineio), sleep=sleep,
        start_background_task=tasks.append, stop=lambda: events.append('stop'))
    shutdown = install_web_shutdown(app, socketio)
    assert shutdown.socketio_path == '/events/'
    assert len(signals) == 2
    assert engineio.handlers['connect']('sid', {}) == 'accepted'
    response = shutdown({'PATH_INFO': '/ordinary'}, lambda *args: None)
    signals[0]()
    assert engineio.handlers['connect']('late-sid', {}) is False
    tasks[0]()
    assert events == ['watchdog', ('transport close', 1), ('wait HTTP', 1), 'stop']
    assert shutdown.active == 0


def test_forced_exit_does_not_wait_for_a_blocked_log_handler(monkeypatch):
    from eventlet.patcher import original
    native_threading = original('threading')
    native_time = original('time')
    entered, release = native_threading.Event(), native_threading.Event()
    reporters = []

    def blocked_warning(*args):
        reporters.append(native_threading.current_thread())
        entered.set()
        release.wait(5)

    class ForcedExit(Exception):
        pass

    def exit_process(status):
        assert status == 1
        raise ForcedExit()

    monkeypatch.setattr(web_shutdown.logger, 'warning', blocked_warning)
    monkeypatch.setattr(web_shutdown.os, '_exit', exit_process)
    started = native_time.monotonic()
    try:
        with pytest.raises(ForcedExit):
            web_shutdown._force_exit(WebShutdown(lambda *args: []), native_threading)
        assert native_time.monotonic() - started < 1
        assert entered.wait(1)
        assert not release.is_set()
    finally:
        release.set()
        for reporter in reporters:
            reporter.join(1)


def test_watchdog_polls_slowly_until_a_shutdown_is_requested(monkeypatch):
    # Audit after v1.1.95: the native watchdog woke every 10 ms for the
    # whole life of the web process.
    import eventlet.patcher
    sleeps = []

    class Stop(Exception):
        pass

    shutdown = WebShutdown(lambda *args: [])

    def fake_sleep(delay):
        sleeps.append(delay)
        if len(sleeps) == 2:
            shutdown.request_shutdown()
        if len(sleeps) == 4:
            raise Stop()

    class FakeThread:
        def __init__(self, target, daemon):
            self.target = target

        def start(self):
            with pytest.raises(Stop):
                self.target()

    fakes = {'threading': SimpleNamespace(Thread=FakeThread),
             'time': SimpleNamespace(sleep=fake_sleep)}
    monkeypatch.setattr(eventlet.patcher, 'original', lambda name: fakes[name])
    web_shutdown._start_deadline_watchdog(shutdown)
    assert sleeps[:2] == [web_shutdown._IDLE_POLL_SECONDS] * 2
    assert sleeps[2:] == [web_shutdown._DRAIN_POLL_SECONDS] * 2
    assert web_shutdown._IDLE_POLL_SECONDS >= .2
