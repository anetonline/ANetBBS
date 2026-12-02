"""The browser terminal's SyncTERM protocol module
(anetbbs/static/js/anetterm/syncterm.js), run under Node.

Expected values come from SyncTERM's own source: src/syncterm/term.c
(apc_handler and the Draw/Load/Paste/Copy handlers) and
src/conio/bitmap_con.c (bitmap_blitpixels), plus the RFC 1321 MD5
vectors. Skipped where Node isn't installed (the Docker CI image).
"""
import json
import shutil
import subprocess
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
SPEC = ROOT / 'tests' / 'js' / 'syncterm_spec.js'
NODE = shutil.which('node') or shutil.which('nodejs')


@unittest.skipUnless(NODE and SPEC.is_file(), 'node not installed')
class SyncTermProtocolTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        proc = subprocess.run([NODE, str(SPEC)], capture_output=True, text=True,
                              timeout=60, cwd=str(ROOT))
        assert proc.returncode == 0, proc.stderr
        cls.r = json.loads(proc.stdout)
        assert 'error' not in cls.r, cls.r.get('error')

    def test_md5_matches_rfc1321_vectors(self):
        self.assertEqual(self.r['md5'], [
            'd41d8cd98f00b204e9800998ecf8427e',
            '900150983cd24fb0d6963f7d28e17f72',
            '57edf4a22be3c955ac49da2e2107b67a',
        ])

    def test_base64_is_lenient_like_syncterm(self):
        self.assertEqual(self.r['b64'], 'Hello, world!')

    def test_apc_is_extracted_whole_or_split_across_chunks(self):
        expected = [{'type': 'text', 'data': 'A\x1b[1mB'},
                    {'type': 'apc', 'data': 'SyncTERM:C;L'},
                    {'type': 'text', 'data': 'C'}]
        self.assertEqual(self.r['split_whole'], expected)
        self.assertEqual(self.r['split_bytewise'], expected)

    def test_escape_split_at_chunk_end_is_not_lost(self):
        self.assertEqual(self.r['split_esc_at_end'], [{'type': 'text', 'data': 'X\x1b[0mY'}])

    def test_unterminated_apc_is_dropped_and_next_sequence_kept(self):
        self.assertEqual(self.r['split_aborted'], [{'type': 'text', 'data': '\x1b[31mZ'}])
        self.assertEqual([p['data'] for p in self.r['split_two']], ['one', 'two'])

    def test_glob_does_not_cross_directories(self):
        self.assertEqual(self.r['glob'], [True, False, False, False, True])

    def test_ppm_and_pbm_decoding(self):
        self.assertEqual(self.r['ppm'], [2, 1, [255, 0, 0, 255, 0, 0, 255, 255]])
        self.assertEqual(self.r['ppm_p3'], [255, 0, 255, 255])
        # SyncTERM: "does not support more than 255 values per colour channel"
        self.assertIsNone(self.r['ppm_16bit'])
        self.assertIsNone(self.r['ppm_truncated'])
        self.assertIsNone(self.r['ppm_huge'])
        self.assertEqual(self.r['pbm'][:2], [10, 2])
        self.assertEqual(self.r['pbm'][2][:10], [1, 0, 1, 0, 0, 0, 0, 0, 0, 1])
        self.assertEqual(self.r['pbm_p1'], [1, 0, 1])
        self.assertEqual(self.r['mask_packed'], [1, 0, 1, 1])

    def test_option_parsing_follows_term_c(self):
        o = self.r['opts']
        self.assertEqual((o['sx'], o['sy'], o['dx'], o['zx'], o['fx'], o['mbuf']),
                         (1, 2, -5, 2, True, True))
        self.assertEqual(o['rest'], 'dir/file.ppm')
        # The first field that isn't an option starts the filename.
        self.assertEqual(self.r['opts_unknown_starts_name'], 'LOGO;more')

    def test_blit_flip_zoom_clip_and_mask(self):
        self.assertEqual(self.r['blit_plain'], 'RGBW')
        self.assertEqual(self.r['blit_flipx'], 'GRWB')
        self.assertEqual(self.r['blit_flipy'], 'BWRG')
        self.assertEqual(self.r['blit_zoom'], 'RRGGBBWW')
        # Negative DX clips the left column off.
        self.assertEqual(self.r['blit_neg']['clip'], {'x': 0, 'y': 0, 'w': 1, 'h': 2})
        self.assertEqual(self.r['blit_neg']['px'], 'G.W.')
        self.assertIsNone(self.r['blit_offscreen'])
        self.assertEqual(self.r['blit_mask'], 'R..W')
        # bitmap_blit_scaled samples the mask at the flipped source x.
        self.assertEqual(self.r['blit_mask_flip'], '.R.RW.W.')
        self.assertIsNone(self.r['blit_bad_source'])

    def test_cache_list_reports_base_names_and_md5(self):
        e = self.r['engine']
        # term.c sends getfname(): "a.ppm", not "game/a.ppm". Doors match
        # that exactly (minesweeper.js looks for "\ngraphics.ppm\t").
        self.assertEqual(e['replies'][0],
                         '\x1b_SyncTERM:C;L\na.ppm\t69d50bbec73635fab33049deed043eff\n\x1b\\')
        # Plain "*" is a glob(3) in the cache root; files in a folder
        # don't match it.
        self.assertEqual(e['replies'][1], '\x1b_SyncTERM:C;L\n\x1b\\')
        self.assertEqual(e['cacheNames'], ['game/a.ppm', 'game/b.ppm'])

    def test_jxl_query_reply_format(self):
        e = self.r['engine']
        self.assertEqual(e['replies'][2], '\x1b[=1;1-n')
        self.assertEqual(e['noJxlReply'], ['\x1b[=1;0-n'])
        self.assertEqual(len(e['replies']), 3, 'SyncTERM:VER must not be answered')

    def test_draw_paste_copy_sequence(self):
        blits = self.r['engine']['blits']
        # DrawPPM from cache, DrawPPMBlob zoomed 3x, Paste of buffer 1
        # through the loaded PBM mask, Paste of the Copy, DrawJXLBlob.
        # The missing-file draw, the empty-buffer paste and the B=7 load
        # draw nothing.
        self.assertEqual(len(blits), 5)
        self.assertEqual(blits[0]['clip'], {'x': 8, 'y': 16, 'w': 2, 'h': 1})
        self.assertEqual(blits[1]['clip'], {'x': 0, 'y': 0, 'w': 6, 'h': 1})
        self.assertTrue(blits[2]['mask'])
        self.assertEqual(blits[2]['clip'], {'x': 100, 'y': 200, 'w': 2, 'h': 1})
        self.assertEqual((blits[3]['w'], blits[3]['h']), (30, 40))
        self.assertEqual(self.r['engine']['snapshots'], [[10, 20, 30, 40], [0, 0, 640, 400]])
        self.assertEqual(blits[4]['clip'], {'x': 4, 'y': 0, 'w': 2, 'h': 2})


if __name__ == '__main__':
    unittest.main()
