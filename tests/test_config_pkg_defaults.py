"""node and DOSBox defaults follow the system's package prefix when .env
doesn't set them: Homebrew on macOS, pkg on FreeBSD, /usr/bin on Linux.
Each case imports the config in a fresh interpreter, so this process's
already-imported config is untouched."""
import os
import subprocess
import sys
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent


def _defaults(platform):
    code = ("import sys; sys.platform = %r\n"
            "from anetbbs.config import Config\n"
            "print(Config.NODEJS_PATH); print(Config.DOSBOX_PATH)" % platform)
    env = {k: v for k, v in os.environ.items() if k not in ('NODEJS_PATH', 'DOSBOX_PATH')}
    r = subprocess.run([sys.executable, '-c', code], cwd=ROOT, env=env,
                       capture_output=True, text=True, timeout=120)
    assert r.returncode == 0, r.stderr[-2000:]
    return r.stdout.split()[-2:]


def _env_file_sets_them():
    try:
        text = (ROOT / '.env').read_text()
    except OSError:
        return False
    return any(l.strip().startswith(('NODEJS_PATH=', 'DOSBOX_PATH=')) for l in text.splitlines())


@unittest.skipIf(_env_file_sets_them(), 'this checkout\'s .env sets NODEJS_PATH/DOSBOX_PATH')
class PkgDefaultTests(unittest.TestCase):
    def test_macos_uses_homebrew(self):
        self.assertEqual(_defaults('darwin'), ['/opt/homebrew/bin/node', '/opt/homebrew/bin/dosbox'])

    def test_freebsd_uses_pkg(self):
        self.assertEqual(_defaults('freebsd15'), ['/usr/local/bin/node', '/usr/local/bin/dosbox'])

    def test_linux_unchanged(self):
        self.assertEqual(_defaults('linux'), ['/usr/bin/node', '/usr/bin/dosbox'])


if __name__ == '__main__':
    unittest.main()
