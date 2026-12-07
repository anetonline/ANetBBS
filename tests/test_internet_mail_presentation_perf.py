"""Mail display formatting must stay linear on hostile bodies.

Anyone can send Internet Mail to an opted-in user. display_lines() runs
in the web hub and on the terminal's asyncio loop when the message is
opened, so a body that makes it slow freezes every session in that
process. Three shapes used to be quadratic: many "x wrote:" lines with
no later quote, one long line of leading whitespace ending in "wrote:",
and many unterminated OSC escapes.
"""
import re
import sys
import time
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from anetbbs.mail.presentation import _is_quote_intro, display_lines  # noqa: E402

_OLD_RE = re.compile(r'^\s*.+\bwrote:\s*$', re.IGNORECASE)


class QuoteIntroEquivalenceTests(unittest.TestCase):
    def test_matches_old_regex_on_varied_lines(self):
        samples = [
            'Bob wrote:', 'bob WROTE:  ', '  wrote:', ' wrote:', 'wrote:',
            'Bobwrote:', 'On Mon, Bob <b@x> wrote:', 'Bob_wrote:',
            'Bob-wrote:', 'x wrote: more', 'Ünïcode wrote:', 'éwrote:',
            '>Bob wrote:', 'Bob wrote:\t', '', '   ', 'a wrote:',
        ]
        for line in samples:
            with self.subTest(line=line):
                self.assertEqual(_is_quote_intro(line),
                                 bool(_OLD_RE.match(line)))

    def test_quote_follows_semantics_unchanged(self):
        lines = display_lines('Hi\nBob wrote:\n\n> quoted\nreply\nAl wrote:\nend')
        self.assertEqual(lines, [
            ('Hi', False), ('Bob wrote:', True), ('', False),
            ('> quoted', True), ('reply', False), ('Al wrote:', False),
            ('end', False)])


class HostileBodyTimingTests(unittest.TestCase):
    def _assert_fast(self, body, limit=2.0):
        start = time.perf_counter()
        display_lines(body)
        self.assertLess(time.perf_counter() - start, limit)

    def test_many_attribution_lines_without_quotes(self):
        # Took ~30 s before the fix.
        self._assert_fast('a wrote:\n' * 20000)

    def test_long_leading_whitespace_line(self):
        self._assert_fast(' ' * 200000 + 'x\n> q')

    def test_many_unterminated_osc_sequences(self):
        self._assert_fast('\x1b]' * 50000)
