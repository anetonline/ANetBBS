"""update.sh: `--install-dir` without a path must stop, not spin.

`shift 2` fails when only one argument is left, so `$#` stays at 1 and
the `while [[ $# -gt 0 ]]` loop never ends: 100% CPU, as root, before
Step 1. A terminal-wrapped command hit this on a live server. The test
runs update.sh's own argument block (cut from the file, so it can't
drift) under bash with a time limit.
"""
import shutil
import subprocess
import unittest
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parent.parent
_BASH = shutil.which('bash') or '/bin/bash'


def _parse_block():
    text = (REPO_ROOT / 'update.sh').read_text()
    start = text.index('# ─── Parse arguments')
    end = text.index('# ─── Step 1:')
    return text[start:end]


def _run(*args):
    script = ('fail() { echo "FAIL: $*"; }\n' + _parse_block()
              + 'echo "INSTALL_DIR=[$INSTALL_DIR]"\n')
    return subprocess.run([_BASH, '-c', script, 'update.sh', *args],
                          capture_output=True, text=True, timeout=10)


class InstallDirArgTests(unittest.TestCase):
    def test_missing_path_stops_with_a_message(self):
        try:
            r = _run('--install-dir')
        except subprocess.TimeoutExpired:
            self.fail('update.sh spins forever on --install-dir without a path')
        self.assertEqual(r.returncode, 1)
        self.assertIn('--install-dir needs a path', r.stdout)

    def test_empty_path_is_refused(self):
        r = _run('--install-dir', '')
        self.assertEqual(r.returncode, 1)
        self.assertIn('needs a path', r.stdout)

    def test_option_in_place_of_path_is_refused(self):
        r = _run('--install-dir', '--other')
        self.assertEqual(r.returncode, 1)
        self.assertIn('needs a path', r.stdout)

    def test_path_is_taken(self):
        r = _run('--install-dir', '/home/sysop/anetbbs')
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertIn('INSTALL_DIR=[/home/sysop/anetbbs]', r.stdout)

    def test_no_arguments(self):
        r = _run()
        self.assertEqual(r.returncode, 0)
        self.assertIn('INSTALL_DIR=[]', r.stdout)


if __name__ == '__main__':
    unittest.main()
