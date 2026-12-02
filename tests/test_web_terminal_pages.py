"""The browser terminal pages (door games, dial-out Web Terminal) load
the shared ANetTerm client, with every third-party file pinned to a
version and checked by Subresource Integrity."""
import re
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1] / 'anetbbs'
ASSETS = ROOT / 'templates' / '_anetterm_assets.html'
PAGES = (ROOT / 'templates' / 'games' / 'play_terminal.html',
         ROOT / 'templates' / 'terminal' / 'index.html')
CLIENT = ROOT / 'static' / 'js' / 'anetterm' / 'anetterm.js'
PROTO = ROOT / 'static' / 'js' / 'anetterm' / 'syncterm.js'
JXL_GLUE = ROOT / 'static' / 'js' / 'vendor' / 'jxl-oxide' / 'jxl_oxide_wasm.js'


class TerminalPageAssetTests(unittest.TestCase):
    def test_both_pages_use_the_shared_client(self):
        for page in PAGES:
            html = page.read_text(encoding='utf-8')
            self.assertIn('{% include "_anetterm_assets.html" %}', html, page.name)
            self.assertIn('ANetTerm.create(', html, page.name)
            # The old per-page xterm setups are gone.
            self.assertNotIn('new Terminal(', html, page.name)
            self.assertNotIn('xterm-addon-image', html, page.name)

    def test_every_cdn_asset_is_version_pinned_and_sri_checked(self):
        html = ASSETS.read_text(encoding='utf-8')
        tags = re.findall(r'<(?:script|link)\b[^>]*>', html)
        cdn = [t for t in tags if 'https://' in t]
        self.assertGreaterEqual(len(cdn), 5)
        for tag in cdn:
            url = re.search(r'(?:src|href)="(https://[^"]+)"', tag).group(1)
            self.assertRegex(url, r'@\d+\.\d+\.\d+/', 'unpinned: ' + url)
            self.assertRegex(tag, r'integrity="sha384-[A-Za-z0-9+/=]{64}"', url)
            self.assertIn('crossorigin="anonymous"', tag, url)

    def test_local_scripts_load_protocol_before_client(self):
        html = ASSETS.read_text(encoding='utf-8')
        self.assertLess(html.index('anetterm/syncterm.js'), html.index('anetterm/anetterm.js'))
        self.assertTrue(PROTO.is_file() and CLIENT.is_file())

    def test_jpeg_xl_decoder_is_sri_pinned(self):
        js = CLIENT.read_text(encoding='utf-8')
        self.assertIn("jxl-oxide-wasm@0.12.6/jxl_oxide_wasm_bg.wasm'", js)
        self.assertRegex(js, r"JXL_WASM_SRI = 'sha384-[A-Za-z0-9+/=]{64}'")
        self.assertIn('integrity: JXL_WASM_SRI', js)
        self.assertTrue(JXL_GLUE.is_file())
        self.assertTrue((JXL_GLUE.parent / 'LICENSE-MIT').is_file())
        self.assertTrue((JXL_GLUE.parent / 'LICENSE-APACHE').is_file())

    def test_cterm_identity_follows_cterm_adoc(self):
        js = CLIENT.read_text(encoding='utf-8')
        # "CTerm" in decimal ASCII, revision 1;318, then our own fork
        # parameter (cterm.adoc: forks add a parameter, never bump one).
        self.assertIn(r"CTERM_DA = '\x1b[=67;84;101;114;109;1;318;1c'", js)
        # Only pixel operations are claimed.
        self.assertIn(r"CTERM_CTDA = '\x1b[<0;4c'", js)


class ClearScreenScrollbackTests(unittest.TestCase):
    """Pi testing of v1.1.88: scrollback stayed empty during normal BBS
    use. BBSes clear the screen between nearly every screen, and
    xterm.js's ED 2 discards the screen (and treats FF as a line feed).
    SyncTERM's cterm_clearscreen(), used for both ED 2 and FF, copies
    the screen into scrollback first. Verified in Chromium: with the
    handler disabled, three cleared menu screens left 5 blank lines of
    scrollback; with it, all 21 lines."""

    def setUp(self):
        self.js = CLIENT.read_text(encoding='utf-8')

    def test_ed2_and_form_feed_both_route_through_clear_screen(self):
        self.assertIn("p.registerCsiHandler({ final: 'J' }", self.js)
        self.assertIn("setExecuteHandler('\\x0c'", self.js)
        self.assertEqual(self.js.count('self._clearScreen()'), 2)

    def test_clear_screen_pushes_used_rows_then_clears_and_homes(self):
        start = self.js.index('ANetTerm.prototype._clearScreen = function')
        body = self.js[start:self.js.index('\n  };', start)]
        self.assertIn('ih.lineFeed()', body)
        self.assertIn('this._usedRows()', body)
        # Never from a scroll region or the alternate screen.
        self.assertIn("active.type === 'normal'", body)
        self.assertIn('buf.scrollTop === 0', body)
        self.assertIn('ih.eraseInDisplay({ params: [2] })', body)
        self.assertLess(body.index('ih.lineFeed()'), body.index('ih.eraseInDisplay({'))
        self.assertIn('buf.x = 0;', body)
        self.assertIn('buf.y = 0;', body)


class AnsiBbsWrapTests(unittest.TestCase):
    """Pi testing of v1.1.89: door title screens over rlogin (Dark Lands,
    Arm of the Golden Griffin) came apart. ANSI-BBS terminals (ANSI.SYS,
    SyncTERM with its Last Column Flag off, the default -- cterm.c
    cterm_init/cterm_advance_char) wrap as soon as a character lands in
    column 80; xterm.js defers the wrap to the next character, so a CR,
    LF or cursor move after a full-width line lands a line or a column
    off. Checked in Chromium: 80 chars + CRLF now leaves a blank row,
    80 chars + CSI 5 C continues on the next line, and the bottom-right
    cell scrolls at once."""

    def setUp(self):
        self.js = CLIENT.read_text(encoding='utf-8')

    def test_print_handler_wraps_immediately_at_the_last_column(self):
        start = self.js.index('ANetTerm.prototype._hookImmediateWrap = function')
        body = self.js[start:self.js.index('\n  };', start)]
        self.assertIn('ih._parser.setPrintHandler(', body)
        self.assertIn('ih.print(data, start, end);', body)
        self.assertIn('if (buf.x < cols || !ih._coreService.decPrivateModes.wraparound) return;', body)
        self.assertIn('ih._bufferService.scroll(', body)
        self.assertIn('this._hookImmediateWrap(ih);', self.js)


class StaticCacheBustingTests(unittest.TestCase):
    """/static is cached for a day (SEND_FILE_MAX_AGE_DEFAULT), so the
    terminal's own files carry the release version: an upgraded BBS
    must not keep running the previous release's script."""

    def test_local_terminal_files_are_versioned(self):
        html = ASSETS.read_text(encoding='utf-8')
        for f in ('css/anetterm.css', 'js/anetterm/syncterm.js', 'js/anetterm/anetterm.js'):
            self.assertIn("filename='%s', v=anetbbs_version)" % f, html)


if __name__ == '__main__':
    unittest.main()
