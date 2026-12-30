"""The bundled native door programs must be stored executable in git.

Release tarballs are made with `git archive`, which takes each file's mode
from git, not from the working copy. The door programs were stored as
plain 644 files, so every install got ANetDRAW and ANetSIMS without the
execute bit and the door runner refused to start them ("Native door not
executable").
"""
import os
import shutil
import subprocess
import unittest

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))


@unittest.skipUnless(os.path.exists(os.path.join(ROOT, '.git')) and shutil.which('git'),
                     'needs the git checkout')
class VendoredDoorExecBitTests(unittest.TestCase):
    def _modes(self):
        out = subprocess.run(['git', '-C', ROOT, 'ls-files', '-s', '--', 'vendor/'],
                             capture_output=True, check=True, text=True).stdout
        for line in out.splitlines():
            meta, path = line.split('\t', 1)
            yield meta.split()[0], path

    def test_every_vendored_elf_program_is_executable(self):
        not_exec = []
        for mode, path in self._modes():
            full = os.path.join(ROOT, path)
            if not os.path.isfile(full):
                continue
            with open(full, 'rb') as f:
                if f.read(4) != b'\x7fELF':
                    continue
            if mode != '100755':
                not_exec.append(f'{path} ({mode})')
        self.assertEqual(not_exec, [], 'vendored programs stored without the execute bit')

    def test_the_bundled_doors_are_covered(self):
        paths = {p for _, p in self._modes()}
        for p in ('vendor/games/anetdraw/anetdraw-x64', 'vendor/games/anetsims/anetsims',
                  'vendor/games/anetsims/anetsims-arm64'):
            self.assertIn(p, paths)


if __name__ == '__main__':
    unittest.main()
