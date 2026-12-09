"""Opt-in, bounded HTTP drain for the Eventlet web entry point.

This accounts for WSGI responses, including iterable.close(), not detached jobs
or Socket.IO application events. No global thread instrumentation is installed.
"""
import logging
import os
import signal
import threading
import time


logger = logging.getLogger(__name__)
WEB_DRAIN_SECONDS = 15
_EXIT_RESERVE_SECONDS = .1
# Before a shutdown signal nothing is time-critical, so the green monitor
# wakes rarely. After the signal it polls every 10 ms as before.
_IDLE_POLL_SECONDS = .25
_DRAIN_POLL_SECONDS = .01


def _force_exit(shutdown, native_threading):
    # Logging can itself be stuck behind a handler lock or blocked output.
    # Give a reporter a bounded chance; exit does not depend on its completion.
    try:
        reporter = native_threading.Thread(target=logger.warning, args=(
            'Web drain deadline reached (%ss total budget); forcing exit (%s active HTTP responses)',
            WEB_DRAIN_SECONDS, shutdown._active), daemon=True)
        reporter.start()
        reporter.join(timeout=.01)
    finally:
        os._exit(1)


def _start_deadline_watchdog(shutdown):
    # Eventlet patches threading/time. A native daemon must still enforce the
    # deadline if a response or a disconnect callback blocks the green hub.
    from eventlet.patcher import original
    native_threading, native_time = original('threading'), original('time')

    def watch():
        shutdown._shutdown_requested.wait()
        while True:
            # Reserve the final 100 ms of the total budget for the bounded
            # warning and actual process exit, rather than adding it afterwards.
            remaining = shutdown.deadline - _EXIT_RESERVE_SECONDS - native_time.monotonic()
            if remaining <= 0:
                return _force_exit(shutdown, native_threading)
            native_time.sleep(remaining)

    native_threading.Thread(target=watch, daemon=True).start()


class _Response:
    def __init__(self, response, finished):
        self.response = response
        self.iterator = None
        self.finished = finished
        self.lock = threading.Lock()
        self.advancing = False
        self.close_requested = False
        self.closed = False

    def __iter__(self):
        return self

    def __next__(self):
        with self.lock:
            if self.close_requested:
                raise StopIteration
            self.advancing = True
        try:
            if self.iterator is None:
                self.iterator = iter(self.response)
            return next(self.iterator)
        except BaseException:
            self.close()
            raise
        finally:
            with self.lock:
                self.advancing = False
                close = self.close_requested
            if close:
                self.close()

    def close(self):
        with self.lock:
            self.close_requested = True
            if self.advancing or self.closed:
                return
            self.closed = True
        try:
            close = getattr(self.response, 'close', None)
            if close is not None:
                close()
        finally:
            self.finished()


class WebShutdown:
    """Drain finite HTTP responses, separately from Engine.IO transports."""
    def __init__(self, application, socketio_path='/socket.io/'):
        from eventlet.patcher import original

        self.application = application
        self.socketio_path = '/' + socketio_path.strip('/') + '/'
        self._lock = threading.Lock()
        self._active = 0
        self.stopping = False
        self.deadline = None
        self._shutdown_requested = original('threading').Event()

    def request_shutdown(self, *_signal_args):
        # Native Event.set briefly enters its condition lock. A repeated
        # signal must not re-enter it while the first handler is setting it.
        if self.stopping:
            return
        self.stopping = True
        self.deadline = time.monotonic() + WEB_DRAIN_SECONDS
        # Publish the deadline before the native waiter can wake.
        self._shutdown_requested.set()

    @property
    def active(self):
        with self._lock:
            return self._active

    def _finished(self):
        with self._lock:
            self._active -= 1

    def __call__(self, environ, start_response):
        with self._lock:
            admitted = not self.stopping
            transport = environ.get('PATH_INFO', '').startswith(self.socketio_path)
            if admitted and not transport:
                self._active += 1
        if not admitted:
            body = b'Service shutting down; retry later.\n'
            start_response('503 Service Unavailable', [
                ('Content-Type', 'text/plain; charset=utf-8'),
                ('Content-Length', str(len(body))), ('Retry-After', '60'),
                ('Cache-Control', 'no-store')])
            return [body]
        if transport:
            # A WebSocket upgrade blocks inside the Engine.IO middleware;
            # polling is the same transport's fallback. Neither is finite
            # HTTP work. Preserve Eventlet's raw already-handled response.
            return self.application(environ, start_response)
        try:
            return _Response(self.application(environ, start_response), self._finished)
        except BaseException:
            self._finished()
            raise


def install_web_shutdown(app, socketio):
    """Used by deploy/serve.py; leave other WSGI hosts and defaults unchanged."""
    if not app.config.get('ANETBBS_GRACEFUL_SHUTDOWN', False):
        return None
    shutdown = WebShutdown(app.wsgi_app,
                           getattr(app.wsgi_app, 'engineio_path', '/socket.io/'))
    app.wsgi_app = shutdown
    engineio = socketio.server.eio
    original_connect = engineio.handlers['connect']

    def connect(*args, **kwargs):
        # Also gate a handshake admitted before the signal that has not yet
        # reached Engine.IO. Reject its transport, not its Socket.IO namespace.
        if shutdown.stopping:
            return False
        return original_connect(*args, **kwargs)

    engineio.on('connect', connect)
    _start_deadline_watchdog(shutdown)
    for signum in (signal.SIGTERM, signal.SIGINT):
        signal.signal(signum, shutdown.request_shutdown)

    def monitor():
        while not shutdown.stopping:
            socketio.sleep(_IDLE_POLL_SECONDS)
        logger.info('Web drain started; total budget %ss from signal', WEB_DRAIN_SECONDS)
        try:
            # Close Engine.IO, NOT Socket.IO namespaces: a namespace-level
            # server disconnect disables the browser's automatic reconnect.
            engineio.disconnect()
        except Exception:
            logger.exception('Error closing Socket.IO transports during web drain')
        while shutdown.active:
            socketio.sleep(_DRAIN_POLL_SECONDS)
        # In Eventlet mode this raises SystemExit in the server's hub. It is
        # after response close. The native deadline stays armed until actual
        # process exit, including if stop or a transport teardown gets stuck.
        socketio.stop()

    socketio.start_background_task(monitor)
    return shutdown
