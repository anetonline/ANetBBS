"""The /usr/local/bin command shortcuts are made from four copies of one
list: installer/symlinks.py WRAPPERS (anetbbs-symlinks), the bash
anetbbs_link_console_scripts that install.sh and update.sh call, and the
FreeBSD install/update scripts. anetbbs-admin was once added to all but
the bash copy, so a Linux upgrade left it off the PATH."""
import re
import unittest
from pathlib import Path

from anetbbs.installer.symlinks import WRAPPERS

ROOT = Path(__file__).resolve().parent.parent


def _for_lists(text):
    """Every `for n in anetbbs ...; do` word list in a shell script."""
    out = []
    for m in re.finditer(r'for n in (anetbbs[^;]*);\s*do', text):
        out.append(m.group(1).replace('\\\n', ' ').split())
    return out


class LinkListTests(unittest.TestCase):
    def test_bash_helper_matches_wrappers(self):
        lists = _for_lists((ROOT / 'deploy' / 'privileged_helpers.sh').read_text())
        self.assertEqual(len(lists), 1)
        self.assertEqual(sorted(lists[0]), sorted(WRAPPERS))

    def test_freebsd_scripts_match_wrappers(self):
        for name in ('install-freebsd.sh', 'update-freebsd.sh'):
            lists = _for_lists((ROOT / name).read_text())
            self.assertTrue(lists, name)
            for words in lists:
                self.assertEqual(sorted(words), sorted(WRAPPERS), name)

    def test_every_wrapper_is_a_console_script(self):
        setup = (ROOT / 'setup.py').read_text()
        for name in WRAPPERS:
            self.assertRegex(setup, rf"'{re.escape(name)}\s*=", name)


if __name__ == '__main__':
    unittest.main()
