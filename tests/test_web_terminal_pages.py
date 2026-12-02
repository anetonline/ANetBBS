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


if __name__ == '__main__':
    unittest.main()
