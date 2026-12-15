"""BBS_LOCATION is asked at install time and editable in Admin -> Settings.

It used to come only from .env.example ("Earth"), which update.sh copies
into an existing .env when the key is missing, so a fresh install showed
"Earth" after its first update.
"""
import sys
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))


class BbsLocationTests(unittest.TestCase):
    def test_env_examples_leave_it_blank(self):
        for name in ('.env.example', '.env.docker.example'):
            text = (ROOT / name).read_text(encoding='utf-8')
            self.assertRegex(text, r'(?m)^BBS_LOCATION=$', name)

    def test_install_sh_asks_and_writes_it(self):
        text = (ROOT / 'install.sh').read_text(encoding='utf-8')
        self.assertRegex(text, r'(?m)^ask BBS_LOCATION\s')
        self.assertRegex(text, r'(?m)^BBS_LOCATION=\$BBS_LOCATION$')
        ask = text.index('ask BBS_LOCATION')
        write = text.index('BBS_LOCATION=$BBS_LOCATION')
        self.assertLess(ask, write)

    def test_windows_installer_asks_and_setup_writes_it(self):
        iss = (ROOT / 'tools/windows/installer.iss').read_text(encoding='utf-8')
        self.assertIn('"bbs_location":"', iss)
        from anetbbs.winsvc.setup import DEFAULTS, env_text
        answers = dict(DEFAULTS, bbs_location='Columbus, Ohio\nUSA')
        env = env_text('C:/ANetBBS', answers)
        self.assertIn('BBS_LOCATION=Columbus, Ohio USA\n', env)
        # An older answers file without the key still works.
        answers.pop('bbs_location')
        self.assertRegex(env_text('C:/ANetBBS', answers), r'(?m)^BBS_LOCATION=$')

    def test_admin_settings_lists_it(self):
        from anetbbs.web.admin import EDITABLE_SETTINGS
        self.assertIn('BBS_LOCATION', [row[0] for row in EDITABLE_SETTINGS])


if __name__ == '__main__':
    unittest.main()
