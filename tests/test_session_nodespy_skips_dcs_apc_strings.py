"""The NodeSpy mirror skips the contents of DCS, SOS, PM, APC and OSC
strings before _run_vt(): BBSSession._spy_visible() and its _spy_state,
which carries an unfinished string or ESC from one write to the next.
"""
import sys
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from anetbbs.core.session import BBSSession


def _spy():
    spy = BBSSession.__new__(BBSSession)
    spy._spy_state = BBSSession._SPY_TEXT
    spy._spy_vt_state = None
    spy._spy_last_persist = None
    spy._spy_watched = True
    spy._spy_pending = []
    spy._spy_pending_len = 0
    return spy


def _feed(spy, *writes):
    return ''.join(spy._spy_visible(w) for w in writes)


class NodeSpySkipsStringsTests(unittest.TestCase):
    def test_text_around_a_sixel_is_kept(self):
        spy = _spy()
        self.assertEqual(_feed(spy, 'before\x1bPq#0;2;0;0;0~~~~\x1b\\after'), 'beforeafter')
        self.assertEqual(spy._spy_state, BBSSession._SPY_TEXT)

    def test_a_string_split_across_writes(self):
        spy = _spy()
        self.assertEqual(spy._spy_visible('a\x1bPq' + '~' * 4096), 'a')
        self.assertEqual(spy._spy_visible('~' * 4096), '')
        self.assertEqual(spy._spy_visible('~~\x1b\\b'), 'b')

    def test_st_split_between_esc_and_backslash(self):
        spy = _spy()
        self.assertEqual(spy._spy_visible('\x1b_SyncTERM:C;S;data\x1b'), '')
        self.assertEqual(spy._spy_visible('\\after'), 'after')
        self.assertEqual(spy._spy_state, BBSSession._SPY_TEXT)

    def test_opener_split_between_esc_and_its_letter(self):
        for letter in 'P_^X]':
            spy = _spy()
            self.assertEqual(spy._spy_visible('a\x1b'), 'a')
            self.assertEqual(spy._spy_visible(letter + 'q~~~~'), '', letter)
            self.assertEqual(spy._spy_visible('\x1b\\b'), 'b', letter)

    def test_a_split_esc_that_opens_no_string_is_kept(self):
        spy = _spy()
        self.assertEqual(_feed(spy, 'x\x1b', '[31mred'), 'x\x1b[31mred')
        spy = _spy()
        self.assertEqual(_feed(spy, '\x1b', '\x1b', '[0m'), '\x1b\x1b[0m')

    def test_csi_and_plain_esc_sequences_pass(self):
        spy = _spy()
        text = '\x1b[2J\x1b[1;31mred\x1b[0m\x1b7\x1b8'
        self.assertEqual(spy._spy_visible(text), text)

    def test_apc_pm_sos_are_skipped_too(self):
        spy = _spy()
        for opener in ('\x1b_', '\x1b^', '\x1bX'):
            self.assertEqual(spy._spy_visible('x' + opener + 'payload\x1b\\y'), 'xy')

    def test_can_and_sub_abort_a_string(self):
        for abort in '\x18\x1a':
            for opener in ('\x1bPq', '\x1b_', '\x1b]0;'):
                spy = _spy()
                self.assertEqual(_feed(spy, 'a' + opener + '~~' + abort + 'shown'), 'ashown')
                self.assertEqual(spy._spy_state, BBSSession._SPY_TEXT)

    def test_c1_bytes_are_text_not_string_openers(self):
        # 0x90/0x98/0x9D-0x9F are PETSCII colour/cursor codes and CP437
        # letters here, never 8-bit string openers; they must not blank
        # the mirror (audit after v1.1.95).
        for opener in '\x90\x98\x9e\x9f\x9d':
            spy = _spy()
            self.assertEqual(spy._spy_visible('a' + opener + 'payload'), 'a' + opener + 'payload')
            self.assertEqual(spy._spy_state, BBSSession._SPY_TEXT)

    def test_petscii_menu_lines_stay_visible(self):
        spy = _spy()
        lines = ['  \x9eM\x05. Message Boards\r\n', '  \x9fF\x05. Files\r\n', 'Command: ']
        self.assertEqual(_feed(spy, *lines), ''.join(lines))

    def test_osc_ends_at_bel(self):
        spy = _spy()
        self.assertEqual(spy._spy_visible('a\x1b]0;title\x07b'), 'ab')
        self.assertEqual(spy._spy_visible('\x1b]2;title\x07c'), 'c')

    def test_bel_does_not_end_dcs(self):
        spy = _spy()
        self.assertEqual(spy._spy_visible('a\x1bPq\x07~~~'), 'a')
        self.assertEqual(spy._spy_visible('~\x1b\\b'), 'b')

    def test_osc_ends_at_a_split_st(self):
        spy = _spy()
        self.assertEqual(spy._spy_visible('a\x1b]8;;http://x/\x1b'), 'a')
        self.assertEqual(spy._spy_visible('\\link'), 'link')

    def test_esc_inside_a_string_without_backslash_stays_inside(self):
        spy = _spy()
        self.assertEqual(spy._spy_visible('a\x1bPq~\x1bA~'), 'a')
        self.assertEqual(spy._spy_visible('\x1b\x1b\\b'), 'b')
        spy = _spy()
        # Back inside an OSC, BEL still ends it.
        self.assertEqual(spy._spy_visible('a\x1b]0;t\x1bA\x07b'), 'ab')

    def test_several_strings_and_text_in_one_write(self):
        spy = _spy()
        text = ('\x1b[Hone\x1bPq~~\x1b\\two\x1b_apc\x1b\\three'
                '\x1b]0;t\x07four\x1b^pm\x1b\\five')
        self.assertEqual(spy._spy_visible(text), '\x1b[Honetwothreefourfive')

    def test_state_stays_constant_on_a_large_string(self):
        spy = _spy()
        spy._spy_visible('\x1bPq')
        before = dict(spy.__dict__)
        for _ in range(64):
            self.assertEqual(spy._spy_visible('#0;2;0;0;0~@A' * 400), '')
        self.assertEqual(spy.__dict__, before)
        self.assertEqual(spy._spy_visible('\x1b\\end'), 'end')

    def test_spy_tee_hands_run_vt_only_the_visible_text(self):
        spy = _spy()
        with mock.patch('anetbbs.features.ansi_html._run_vt',
                        return_value=([], -1, None)) as run_vt:
            spy._spy_tee('a\x1bPq' + '~' * 5000)
            spy._spy_tee('~' * 5000)
            spy._spy_tee('~\x1b')
            spy._spy_tee('\\b\x1b')
            spy._spy_tee('[1mc')
        self.assertEqual([c.args[0] for c in run_vt.call_args_list],
                         ['a', 'b', '\x1b[1mc'])


if __name__ == '__main__':
    unittest.main()
