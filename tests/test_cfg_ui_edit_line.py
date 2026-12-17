"""anetbbs-cfg's single-line editor and Y/N prompt.

The editor used to clip text to the field's visible width (curses
Textbox), so opening a long value such as a storage path or description
and pressing Enter saved it cut short. It now scrolls sideways and keeps
the whole value. The Y/N prompt showed [Y/n] but treated Enter as No.
"""
import curses
import sys
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from anetbbs.cfg import ui  # noqa: E402


class _FakeWin:
    def __init__(self, keys):
        self.keys = list(keys)
        self.shown = []

    def keypad(self, _flag):
        pass

    def erase(self):
        pass

    def addstr(self, y, x, text, attr=0):
        self.shown.append(text)

    def move(self, y, x):
        pass

    def refresh(self):
        pass

    def box(self):
        pass

    def getmaxyx(self):
        return (24, 80)

    def get_wch(self):
        return self.keys.pop(0)

    def getch(self):
        k = self.keys.pop(0)
        return ord(k) if isinstance(k, str) else k


def _edit(keys, initial="", width=20):
    win = _FakeWin(keys)
    with mock.patch.object(curses, "newwin", return_value=win), \
            mock.patch.object(ui, "safe_curs_set"):
        return ui._edit_line(None, 0, 0, width, initial), win


class EditLineTests(unittest.TestCase):
    def test_long_value_survives_open_and_enter(self):
        long = "/srv/bbs/files/" + "x" * 120
        got, win = _edit(["\n"], long)
        self.assertEqual(got, long)
        self.assertTrue(all(len(s) <= 19 for s in win.shown))   # drawn within the field

    def test_typing_past_the_field_width(self):
        got, _ = _edit(list("a" * 50) + ["\r"])
        self.assertEqual(got, "a" * 50)

    def test_editing_keys(self):
        keys = list("hello") + [curses.KEY_HOME, "X", curses.KEY_END, "\x7f", "!",
                                curses.KEY_LEFT, curses.KEY_DC, "\n"]
        got, _ = _edit(keys)
        self.assertEqual(got, "Xhell")            # "Xhell!" then Left + Delete removes "!"
        self.assertEqual(_edit(list("abc") + ["\x15", "z", "\n"])[0], "z")   # Ctrl-U clears

    def test_escape_cancels(self):
        self.assertIsNone(_edit(list("abc") + ["\x1b"], "keep")[0])

    def test_limit(self):
        got, _ = _edit(list("b" * (ui.LINE_MAX + 5)) + ["\n"])
        self.assertEqual(len(got), ui.LINE_MAX)

    def test_line_view_keeps_cursor_visible(self):
        self.assertEqual(ui._line_view("abcdef", 2, 5), (0, "abcd"))
        offset, shown = ui._line_view("abcdefghij", 10, 5)
        self.assertEqual((offset, shown), (7, "hij"))


class ConfirmTests(unittest.TestCase):
    def _confirm(self, key, default_no):
        win = _FakeWin([key])
        with mock.patch.object(curses, "newwin", return_value=win), \
                mock.patch.object(curses, "LINES", 24, create=True), \
                mock.patch.object(curses, "COLS", 80, create=True):
            return ui.confirm(None, "Go?", default_no=default_no)

    def test_enter_takes_the_default_shown(self):
        self.assertFalse(self._confirm(10, True))     # [y/N]
        self.assertTrue(self._confirm(10, False))     # [Y/n]
        self.assertFalse(self._confirm(27, False))    # Esc is always no
        self.assertTrue(self._confirm("y", True))


if __name__ == "__main__":
    unittest.main()
