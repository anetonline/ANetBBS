"""Opt-in admission and completion barrier for the Eventlet HTTP server.

This accounts for WSGI responses, including iterable.close(), not detached jobs
or Socket.IO application events. No global thread instrumentation is installed.
"""
import os
import signal
import threading


def enabled():
    return os.environ.get('ANETBBS_GRACEFUL_SHUTDOWN', '').lower() in ('1', 'true', 'yes')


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
    """Keep admission closed until every admitted response has really closed."""
    def __init__(self, application):
        self.application = application
        self._lock = threading.Lock()
        self._active = 0
        self.stopping = False

    def request_shutdown(self, *_signal_args):
        # A Python signal handler only changes a flag, never enters a lock.
        self.stopping = True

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
            if admitted:
                self._active += 1
        if not admitted:
            body = b'Service shutting down; retry later.\n'
            start_response('503 Service Unavailable', [
                ('Content-Type', 'text/plain; charset=utf-8'),
                ('Content-Length', str(len(body))), ('Retry-After', '60'),
                ('Cache-Control', 'no-store')])
            return [body]
        try:
            return _Response(self.application(environ, start_response), self._finished)
        except BaseException:
            self._finished()
            raise


def install_web_shutdown(app, socketio):
    """Used by deploy/serve.py; leave other WSGI hosts and defaults unchanged."""
    if not enabled():
        return None
    shutdown = WebShutdown(app.wsgi_app)
    app.wsgi_app = shutdown
    for signum in (signal.SIGTERM, signal.SIGINT):
        signal.signal(signum, shutdown.request_shutdown)

    def monitor():
        while not shutdown.stopping or shutdown.active:
            socketio.sleep(.01)
        # In Eventlet mode this raises SystemExit in the server's hub. It is
        # deliberately after the final response close, with no forced timeout.
        socketio.stop()

    socketio.start_background_task(monitor)
    return shutdown
