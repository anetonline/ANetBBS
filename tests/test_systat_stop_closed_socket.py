"""Stopping SYSTAT closes its socket while the serve loop waits on it.
Under eventlet that wait raises EOFError rather than OSError; the loop
must end quietly either way, not die with a traceback."""
import threading
import unittest
from unittest import mock

from anetbbs.msp import systat


class _ClosedWhileWaiting:
    def __init__(self, exc):
        self.exc = exc
        self.closed = False

    def setsockopt(self, *a):
        pass

    def bind(self, addr):
        pass

    def settimeout(self, t):
        pass

    def recvfrom(self, n):
        raise self.exc

    def close(self):
        self.closed = True


class _App:
    config = {'SYSTAT_BIND_HOST': '127.0.0.1', 'SYSTAT_PORT': 0}


class SystatStopTests(unittest.TestCase):
    def setUp(self):
        systat._stop_event.clear()
        self.addCleanup(systat._stop_event.clear)
        self.addCleanup(setattr, systat, '_listen_sock', None)

    def _serve(self, exc):
        fake = _ClosedWhileWaiting(exc)
        with mock.patch.object(systat.socket, 'socket', return_value=fake), \
                mock.patch.object(systat, 'set_server_reuse'):
            # Runs in this thread: an exception escaping would fail the test.
            systat._serve_loop(_App())
        self.assertTrue(fake.closed)

    def test_eventlet_closed_socket_ends_quietly(self):
        self._serve(EOFError())

    def test_plain_closed_socket_ends_quietly(self):
        self._serve(OSError(9, 'Bad file descriptor'))

    def test_real_stop_under_a_thread_leaves_no_traceback(self):
        errors = []
        old_hook = threading.excepthook
        threading.excepthook = lambda args: errors.append(args.exc_type)
        self.addCleanup(setattr, threading, 'excepthook', old_hook)
        fake = _ClosedWhileWaiting(EOFError())
        with mock.patch.object(systat.socket, 'socket', return_value=fake), \
                mock.patch.object(systat, 'set_server_reuse'):
            t = threading.Thread(target=systat._serve_loop, args=(_App(),))
            t.start()
            t.join(10)
        self.assertFalse(t.is_alive())
        self.assertEqual(errors, [])


if __name__ == '__main__':
    unittest.main()
