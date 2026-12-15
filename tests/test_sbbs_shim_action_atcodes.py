"""Synchronet action @-codes in console.printfile().

Real bug found testing BotWars: its intro art (botwarintro.ans) starts
with @CLS@@NOPAUSE@. The shim only knew text codes (@BBS@, @USER@...),
left the rest in place, and the caller saw a literal "@CLS@ @NOPAUSE@"
over an uncleared screen. Synchronet (atcodes.cpp) clears the screen for
CLS/CLEAR and prints nothing for the pause-state codes.
"""
import json
import os
import shutil
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))


class ActionAtCodeTests(unittest.TestCase):
    def _run(self, art: bytes) -> bytes:
        node = shutil.which('node')
        if not node:
            self.skipTest('Node.js not installed')
        from anetbbs.games.synchronet_compat import write_compat_script
        with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as d:
            art_path = os.path.join(d, 'intro.ans')
            with open(art_path, 'wb') as f:
                f.write(art)
            door = os.path.join(d, 'door.js')
            with open(door, 'w', encoding='utf-8') as f:
                f.write('console.printfile(%s);\n' % json.dumps(art_path))
            game = SimpleNamespace(slug='t', name='T', synchronet_script_path=door,
                                   synchronet_exec_dir=d, msgbase_area_id=None,
                                   working_directory=None, id=1)
            compat_path = write_compat_script(game, {'username': 'u', 'id': 1}, 1, 'BBS')
            try:
                with open(compat_path, encoding='utf-8') as f:
                    compat = f.read().split('// === Execute the actual game ===')[0]
            finally:
                os.unlink(compat_path)
            run = os.path.join(d, 'run.js')
            with open(run, 'w', encoding='utf-8') as f:
                f.write(compat + '\nload(' + json.dumps(door) + ');\nprocess.exit(0);\n')
            out_path = os.path.join(d, 'out.bin')
            # The pipe layer needs no terminal (the Unix path runs stty).
            env = dict(os.environ, ANETBBS_PIPE_STDIO='1', BBS_NAME='Test BBS')
            with open(out_path, 'wb') as fo:
                subprocess.call([node, run], cwd=d, env=env, stdin=subprocess.DEVNULL,
                                stdout=fo, stderr=subprocess.STDOUT, timeout=60)
            with open(out_path, 'rb') as f:
                return f.read()

    def test_botwars_intro_codes_act_instead_of_printing(self):
        out = self._run(b'@CLS@@NOPAUSE@\xdb\xdb Welcome to @BBS@ @BEEP@')
        self.assertNotIn(b'@CLS@', out)
        self.assertNotIn(b'@NOPAUSE@', out)
        self.assertNotIn(b'@BEEP@', out)
        self.assertIn(b'\x1b[2J\x1b[H\xdb\xdb Welcome to Test BBS \x07', out)

    def test_unknown_codes_and_email_addresses_stay(self):
        out = self._run(b'mail sysop@BBS.ORG or @UNKNOWN@')
        self.assertIn(b'@UNKNOWN@', out)


if __name__ == '__main__':
    unittest.main()
