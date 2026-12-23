"""Poll transcripts stored before BinkP authentication data was masked at the
source get the same masking once, at startup (transcript_redaction.py)."""
import os
import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

import anetbbs.config as cfg_mod
from anetbbs.echomail.transcript_redaction import redact_transcript

OLD_CLIENT = """\
22:40:01.100 CONNECT hub.example.invalid:24554
22:40:01.200 << CMD NUL: SYS Example Hub
22:40:01.210 << CMD NUL: OPT NR CRAM-MD5-0f1e2d3c4b5a69788796a5b4c3d2e1f0 ND
22:40:01.300 >> CMD ADR: 1:1/3@examplenet
22:40:01.310 >> CMD PWD: CRAM-MD5-5d41402abc4b2a76b9719d911017c592
22:40:01.400 << CMD OK: secure
22:40:01.500 << CMD ERR: PWD mismatch on M_PWD line, not a password
22:40:01.600 >> CMD EOB"""

OLD_LISTENER = """\
22:41:00.000 >> CMD NUL: OPT CRAM-MD5-aabbccddeeff00112233445566778899
22:41:00.100 << CMD ADR: 1:1/9@examplenet
22:41:00.110 << CMD PWD: plain secret with spaces
22:41:00.200 >> CMD OK: secure"""


class RedactTranscriptTests(unittest.TestCase):
    def test_client_transcript(self):
        out = redact_transcript(OLD_CLIENT)
        self.assertNotIn('5d41402abc4b2a76b9719d911017c592', out)
        self.assertNotIn('0f1e2d3c4b5a69788796a5b4c3d2e1f0', out)
        self.assertIn('22:40:01.310 >> CMD PWD: [REDACTED]', out)
        self.assertIn('<< CMD NUL: OPT NR CRAM-MD5-[REDACTED] ND', out)
        # Every other line is kept exactly.
        kept = [l for l in OLD_CLIENT.splitlines()
                if 'CMD PWD' not in l and 'CRAM-MD5-' not in l]
        for line in kept:
            self.assertIn(line, out.splitlines())
        self.assertEqual(len(out.splitlines()), len(OLD_CLIENT.splitlines()))

    def test_listener_transcript(self):
        out = redact_transcript(OLD_LISTENER)
        self.assertNotIn('plain secret', out)
        self.assertNotIn('aabbccddeeff', out)
        self.assertIn('22:41:00.110 << CMD PWD: [REDACTED]', out)
        self.assertIn('>> CMD NUL: OPT CRAM-MD5-[REDACTED]', out)

    def test_idempotent_and_empty(self):
        once = redact_transcript(OLD_CLIENT)
        self.assertEqual(redact_transcript(once), once)
        self.assertIsNone(redact_transcript(None))
        self.assertEqual(redact_transcript(''), '')


class StartupCleanupTests(unittest.TestCase):
    def setUp(self):
        self._orig_uri = cfg_mod.TestingConfig.SQLALCHEMY_DATABASE_URI
        self._tmp = tempfile.TemporaryDirectory()
        cfg_mod.TestingConfig.SQLALCHEMY_DATABASE_URI = (
            'sqlite:///' + os.path.join(self._tmp.name, 'redact.db'))
        os.environ['FLASK_ENV'] = 'testing'

    def tearDown(self):
        cfg_mod.TestingConfig.SQLALCHEMY_DATABASE_URI = self._orig_uri
        self._tmp.cleanup()

    def test_startup_masks_older_rows_once(self):
        from anetbbs.web_app import create_app
        from anetbbs.models import db, EchomailNetwork, EchomailPollLog
        from anetbbs.echomail.transcript_redaction import (
            redact_stored_poll_transcripts)
        app = create_app('testing')
        with app.app_context():
            net = EchomailNetwork(name='RedactNet', network_type='binkp')
            db.session.add(net)
            db.session.commit()
            clean = '22:42:00.000 >> CMD EOB'
            ids = []
            for text in (OLD_CLIENT, OLD_LISTENER, clean, None):
                row = EchomailPollLog(network_id=net.id, status='error',
                                      transcript=text)
                db.session.add(row)
                db.session.commit()
                ids.append(row.id)
            db.session.remove()

        # A restart runs the cleanup.
        app = create_app('testing')
        with app.app_context():
            rows = {r.id: r.transcript for r in EchomailPollLog.query.all()}
            for secret in ('5d41402abc', '0f1e2d3c4b', 'plain secret',
                           'aabbccddeeff'):
                for text in rows.values():
                    self.assertNotIn(secret, text or '')
            self.assertEqual(rows[ids[0]], redact_transcript(OLD_CLIENT))
            self.assertEqual(rows[ids[1]], redact_transcript(OLD_LISTENER))
            self.assertEqual(rows[ids[2]], clean)
            self.assertIsNone(rows[ids[3]])
            # Already masked rows are not picked up again.
            self.assertEqual(redact_stored_poll_transcripts(), 0)
            db.session.remove()


if __name__ == '__main__':
    unittest.main()
