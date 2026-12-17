"""anetbbs-cfg sends log records to the BBS log file, not to stderr where
they would land on top of the curses screen."""
import logging
import os
import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))


class CfgLoggingTests(unittest.TestCase):
    def setUp(self):
        root = logging.getLogger()
        self._saved = (list(root.handlers), root.level)

    def tearDown(self):
        root = logging.getLogger()
        for h in root.handlers:
            if h not in self._saved[0]:
                h.close()
        root.handlers[:] = self._saved[0]
        root.setLevel(self._saved[1])

    def test_records_go_to_the_log_file(self):
        from flask import Flask
        from anetbbs.cfg.app import log_to_file
        with tempfile.TemporaryDirectory() as d:
            app = Flask(__name__)
            app.config["LOG_FILE"] = os.path.join(d, "bbs.log")
            log_to_file(app)
            root = logging.getLogger()
            self.assertFalse(any(type(h) is logging.StreamHandler for h in root.handlers))
            logging.getLogger("anetbbs.echomail.poller").error("Poller: poll failed for zz")
            for h in root.handlers:
                h.flush()
            with open(app.config["LOG_FILE"]) as f:
                self.assertIn("poll failed for zz", f.read())
            for h in root.handlers:
                h.close()

    def test_unwritable_log_file_drops_records(self):
        from flask import Flask
        from anetbbs.cfg.app import log_to_file
        app = Flask(__name__)
        app.config["LOG_FILE"] = os.path.join(tempfile.gettempdir(), "no-such-dir-zz", "bbs.log")
        self.assertIsInstance(log_to_file(app), logging.NullHandler)
        self.assertEqual([type(h) for h in logging.getLogger().handlers], [logging.NullHandler])


if __name__ == "__main__":
    unittest.main()
