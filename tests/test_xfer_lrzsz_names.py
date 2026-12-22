"""lrzsz programs are found under either of their names.

Debian and Ubuntu install lrzsz as sz, sb, sx, rz, rb and rx. lrzsz's own
install, which Homebrew uses on macOS, keeps the l prefix (lsz, lsb, lsx,
lrz, lrb, lrx) and adds only sz and rz. Looking up the short names alone
offered only ZMODEM on a Mac, and the YMODEM and XMODEM paths came back
as None. Each lrzsz program drops a leading l before picking its protocol
from its name, so the l-prefixed programs are the same programs.
"""
import os
import stat
import tempfile
import unittest
from unittest import mock

from anetbbs.features import xfer


def _fake_programs(folder, names):
    for name in names:
        path = os.path.join(folder, name)
        with open(path, 'w') as f:
            f.write('#!/bin/sh\nexit 0\n')
        os.chmod(path, os.stat(path).st_mode | stat.S_IXUSR | stat.S_IXGRP | stat.S_IXOTH)


@unittest.skipIf(xfer.IS_WINDOWS, 'Windows uses SEXYZ, not lrzsz')
class LrzszNamesTests(unittest.TestCase):
    def _with_path(self, names):
        folder = tempfile.mkdtemp()
        self.addCleanup(lambda: __import__('shutil').rmtree(folder, ignore_errors=True))
        _fake_programs(folder, names)
        patcher = mock.patch.dict(os.environ, {'PATH': folder})
        patcher.start()
        self.addCleanup(patcher.stop)
        return folder

    def test_homebrew_layout_offers_all_three_protocols(self):
        # What Homebrew's formula installs: the l names plus sz and rz links.
        folder = self._with_path(['lsz', 'lsb', 'lsx', 'lrz', 'lrb', 'lrx', 'sz', 'rz'])
        self.assertEqual(xfer.available_protocols(), ['zmodem', 'ymodem', 'xmodem'])
        self.assertEqual(xfer._tool_path('ymodem', sending=True), os.path.join(folder, 'lsb'))
        self.assertEqual(xfer._tool_path('ymodem', sending=False), os.path.join(folder, 'lrb'))
        self.assertEqual(xfer._tool_path('xmodem', sending=True), os.path.join(folder, 'lsx'))
        self.assertEqual(xfer._tool_path('xmodem', sending=False), os.path.join(folder, 'lrx'))
        self.assertEqual(xfer._tool_path('zmodem', sending=True), os.path.join(folder, 'sz'))

    def test_only_l_names_still_work(self):
        folder = self._with_path(['lsz', 'lsb', 'lsx', 'lrz', 'lrb', 'lrx'])
        self.assertEqual(xfer.available_protocols(), ['zmodem', 'ymodem', 'xmodem'])
        self.assertEqual(xfer._tool_path('zmodem', sending=False), os.path.join(folder, 'lrz'))

    def test_debian_names_are_preferred(self):
        folder = self._with_path(['sz', 'sb', 'sx', 'rz', 'rb', 'rx', 'lsb'])
        self.assertEqual(xfer._tool_path('ymodem', sending=True), os.path.join(folder, 'sb'))

    def test_a_protocol_is_offered_only_with_both_halves(self):
        self._with_path(['lsz', 'lrz', 'lsb'])
        self.assertEqual(xfer.available_protocols(), ['zmodem'])

    def test_install_hint_names_the_systems_package_manager(self):
        with mock.patch.object(xfer, 'IS_WINDOWS', False):
            self.assertIn('brew install lrzsz', xfer._missing_hint('darwin'))
            self.assertIn('pkg install lrzsz', xfer._missing_hint('freebsd14'))
            self.assertIn('apt install lrzsz', xfer._missing_hint('linux'))


if __name__ == '__main__':
    unittest.main()
