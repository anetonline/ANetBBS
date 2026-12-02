"""Regression test for a real live bug reported by Jerry (2026-09-01):
"the delete key is not working in the webUI when connecting to/playing
games. I tried to backspace to make a spelling correction and it does
nothing." Root cause: xterm.js sends DEL (0x7f) for the Backspace key
by default, but classic BBS door software (and remote rlogin/telnet
game servers like A-Net Online's, which is what Jerry was actually
testing) was written for the traditional BS (0x08) convention --
matching what a real terminal client normally sends, and what
ANetBBS's own telnet/SSH terminal client already treats as backspace
(core/session.py's is_backspace checks accept either byte on the way
IN; this is the same normalization applied on the way OUT to whatever
the web player is bridged to). The translation now lives in the shared
browser terminal, anetbbs/static/js/anetterm/anetterm.js (_input), used
by both play_terminal.html and the dial-out Web Terminal.

These read the source directly; the behaviour itself (Backspace key ->
0x08 on the wire) was also checked in a real Chromium session.
"""
import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

_ROOT = Path(__file__).resolve().parents[1] / 'anetbbs'
_CLIENT = _ROOT / 'static' / 'js' / 'anetterm' / 'anetterm.js'
_PAGES = (_ROOT / 'templates' / 'games' / 'play_terminal.html',
          _ROOT / 'templates' / 'terminal' / 'index.html')


class WebGameTerminalBackspaceTests(unittest.TestCase):
    def setUp(self):
        self.src = _CLIENT.read_text(encoding='utf-8')

    def _input_fn(self):
        start = self.src.index('ANetTerm.prototype._input = function')
        end = self.src.index('};', start)
        return self.src[start:end]

    def test_input_translates_del_to_bs_before_sending(self):
        fn = self._input_fn()
        self.assertIn(r'\x7f', fn, 'must reference DEL (0x7f), what xterm.js sends for Backspace')
        self.assertIn(r'\x08', fn, 'must reference BS (0x08), what BBS software expects')
        self.assertIn('.replace(', fn)
        # BS is the default; only an explicit backspace: 'del' opts out.
        self.assertIn("this.opts.backspace !== 'del'", fn)

    def test_keystrokes_reach_the_page_only_through_input(self):
        self.assertIn('term.onData(function (d) { self._input(d); });', self.src)
        self.assertIn('term.onBinary(function (d) { self._input(d); });', self.src)

    def test_pages_use_bs_and_send_what_the_client_hands_them(self):
        for page in _PAGES:
            html = page.read_text(encoding='utf-8')
            self.assertIn("backspace: 'bs'", html, page.name)
            self.assertNotIn("backspace: 'del'", html, page.name)
            self.assertIn('onInput: function (data)', html, page.name)


if __name__ == '__main__':
    unittest.main()
