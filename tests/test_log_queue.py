"""Logging never blocks the caller (anetbbs/log_queue.py): a handler that
is stuck (a frozen disk, a journald that stopped reading) holds up only
the background writer thread. Seen live: a VM snapshot backup froze the
disk for ~45 s, the BBS's log writes blocked its event loop, and the MRC
bridge dropped a WebSocket whose heartbeat went unanswered."""
import logging
import sys
import tempfile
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
        self.assertLess(time.monotonic() - t, 5.0)      # did not wait on the (stuck) handler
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


class ExitNeverHangsTests(unittest.TestCase):
    """Seen live upgrading to v1.2.2: update.sh's import check (anetbbs.main,
    then anetbbs.web_app, whose eventlet.monkey_patch() swaps threading out
    from under the running log writer) printed OK and then never exited,
    so the upgrade stopped there with the BBS's services down."""

    REPO = str(Path(__file__).resolve().parents[1])

    def _script_command(self, script, marker):
        line = next(ln for ln in Path(self.REPO, script).read_text().splitlines() if marker in ln)
        return line.split('-c "', 1)[1].split('"', 1)[0]

    def _run(self, code):
        import os
        import subprocess
        env = dict(os.environ, PYTHONPATH=self.REPO, ANETBBS_LOG_FILE=os.devnull)
        t = time.monotonic()
        r = subprocess.run([sys.executable, '-c', code], cwd=tempfile.gettempdir(), env=env,
                           capture_output=True, text=True, timeout=60)
        return r, time.monotonic() - t

    def test_install_and_update_import_checks_exit(self):
        for script, marker in (('update.sh', 'IMPORT_ERR=$('), ('install.sh', 'from anetbbs.main import main')):
            code = self._script_command(script, marker)
            self.assertIn('anetbbs.web_app', code)
            r, secs = self._run(code)
            self.assertEqual(r.returncode, 0, r.stderr[-2000:])
            self.assertIn('OK', r.stdout.splitlines())
            self.assertLess(secs, 30, f'{script} import check took {secs:.0f}s')

    def test_stuck_writer_cannot_hold_up_exit(self):
        stuck = _StuckHandler()
        root = logging.getLogger()
        saved = (root.handlers[:], root.level)
        root.handlers = []
        try:
            listener = log_queue.install([stuck])
            logging.getLogger('anetbbs.test_log_queue').warning('stuck')
            t = time.monotonic()
            log_queue._stop(listener, wait=0.5)
            self.assertLess(time.monotonic() - t, 10)
            log_queue._stop(listener)                      # a second stop is a no-op
        finally:
            stuck.gate.set()
            root.handlers, level = saved
            root.setLevel(level)


if __name__ == '__main__':
    unittest.main()
