"""Logging never blocks the caller (anetbbs/log_queue.py): a handler that
is stuck (a frozen disk, a journald that stopped reading) holds up only
the background writer thread. Seen live: a VM snapshot backup froze the
disk for ~45 s, the BBS's log writes blocked its event loop, and the MRC
bridge dropped a WebSocket whose heartbeat went unanswered."""
import logging
import sys
import threading
import time
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from anetbbs import log_queue


class _StuckHandler(logging.Handler):
    def __init__(self):
        super().__init__()
        self.gate = threading.Event()
        self.lines = []

    def emit(self, record):
        self.gate.wait(10)
        self.lines.append(self.format(record))


class LogQueueTests(unittest.TestCase):
    def setUp(self):
        root = logging.getLogger()
        self.saved = (root.handlers[:], root.level)
        root.handlers = []
        self.stuck = _StuckHandler()
        self.listener = None

    def tearDown(self):
        self.stuck.gate.set()
        if self.listener is not None:
            self.listener.stop()
        root = logging.getLogger()
        root.handlers, level = self.saved
        root.setLevel(level)

    def test_a_stuck_handler_does_not_block_logging(self):
        self.listener = log_queue.install([self.stuck], fmt='%(levelname)s %(message)s')
        log = logging.getLogger('anetbbs.test_log_queue')
        t = time.monotonic()
        for i in range(200):
            log.info('line %d', i)
        self.assertLess(time.monotonic() - t, 1.0)      # did not wait on the handler
        self.stuck.gate.set()
        self.listener.stop()
        self.listener = None
        self.assertEqual(len(self.stuck.lines), 200)
        self.assertEqual(self.stuck.lines[0], 'INFO line 0')

    def test_overflow_drops_and_reports_the_count(self):
        self.listener = log_queue.install([self.stuck], fmt='%(message)s', maxsize=5)
        log = logging.getLogger('anetbbs.test_log_queue')
        for i in range(50):
            log.warning('flood %d', i)
        self.stuck.gate.set()
        deadline = time.monotonic() + 5
        while len(self.stuck.lines) < 5 and time.monotonic() < deadline:
            time.sleep(0.01)
        log.warning('after')
        self.listener.stop()
        self.listener = None
        # Other threads left over from earlier tests may log to the root
        # logger meanwhile, so count at least, not exactly.
        dropped = [ln for ln in self.stuck.lines if 'were dropped' in ln]
        self.assertTrue(dropped, self.stuck.lines)
        n = sum(int(ln.split()[0]) for ln in dropped)
        floods = [ln for ln in self.stuck.lines if ln.startswith('flood')]
        self.assertLessEqual(len(floods), 6)               # the queue held at most 5 (+1 being written)
        self.assertGreaterEqual(n + len(floods), 50)
        self.assertEqual(floods, [f'flood {i}' for i in range(len(floods))])
        self.assertIn('after', self.stuck.lines)

    def test_exception_text_survives_the_queue(self):
        self.stuck.gate.set()
        self.listener = log_queue.install([self.stuck], fmt='%(message)s')
        try:
            raise ValueError('boom')
        except ValueError:
            logging.getLogger('anetbbs.test_log_queue').exception('failed')
        self.listener.stop()
        self.listener = None
        self.assertIn('ValueError: boom', self.stuck.lines[0])

    def test_leaves_existing_logging_alone(self):
        logging.getLogger().addHandler(logging.NullHandler())
        self.assertIsNone(log_queue.install([self.stuck]))


if __name__ == '__main__':
    unittest.main()
