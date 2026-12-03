"""Response lifetime tests; the process/signal test lives in the offline lab."""
import threading

import pytest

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
    monkeypatch.delenv('ANETBBS_GRACEFUL_SHUTDOWN', raising=False)
    assert install_web_shutdown(None, None) is None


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
