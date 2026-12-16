"""The bot gate logs one INFO line per caller: passed or failed, how long
it took and why, so a sysop can tell scanners and monitoring probes from
callers in the journal."""
import asyncio
import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
sys.path.insert(0, str(Path(__file__).resolve().parent))

from test_read_line_telnet_iac_handling import _make_session


class BotGateLoggingTests(unittest.TestCase):
    def _gate(self, chunks):
        session, _writer = _make_session(chunks)
        with self.assertLogs('anetbbs.core.session', level='INFO') as logs:
            result = asyncio.run(session._bot_gate())
        lines = [r.getMessage() for r in logs.records if 'bot gate' in r.getMessage()]
        self.assertEqual(len(lines), 1, logs.output)
        return result, lines[0]

    def test_pass_is_logged(self):
        result, line = self._gate([b'\x1b', b'\x1b'])
        self.assertTrue(result)
        self.assertRegex(line, r'^bot gate passed for .+ after \d+\.\ds \(keys pressed\)$')

    def test_failure_is_logged_with_the_reason(self):
        result, line = self._gate([b'x'] * 64)
        self.assertFalse(result)
        self.assertIn('bot gate failed', line)
        self.assertIn('no ESC or * in the first 64 bytes', line)


if __name__ == '__main__':
    unittest.main()
