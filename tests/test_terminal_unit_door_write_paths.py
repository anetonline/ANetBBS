"""The telnet/SSH/rlogin unit may write the door folders.

On a Linux install under /home, install.sh and update.sh run every
service with ProtectHome=read-only plus a ReadWritePaths= list. The web
unit got the whole install tree, but anetbbs.service (telnet/SSH/rlogin)
got only data/ and logs/. A door that saves players or scores in its
own folder under doors/ therefore worked from the web terminal and
failed over telnet/SSH with "Read-only file system" (seen with
ANetSlots, then BBS Golf). Now that unit also gets -$INSTALL_DIR/doors
and the folders in DOOR_WRITE_PATHS from .env, while the program
and .env stay read-only to it.
"""
import logging
import os
import shutil
import subprocess
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

REPO_ROOT = Path(__file__).resolve().parent.parent
SCRIPTS = ('install.sh', 'update.sh')
_BLOCK_START = '# Door folders the telnet/SSH/rlogin service'
_BLOCK_END = 'unset _door_rw_raw _door_rw_list _p _p_real\n'


def _script(name):
    path = REPO_ROOT / name
    if not path.exists():
        raise unittest.SkipTest(f'{name} not in this tree')
    return path.read_text()


def _door_block(text):
    start = text.index(_BLOCK_START)
    end = text.index(_BLOCK_END, start) + len(_BLOCK_END)
    return text[start:end]


def _terminal_heredoc(text):
    start = text.index('anetbbs.service << SVCEOF\n')
    return text[start:text.index('\nSVCEOF', start)]


def _run_block(block, install_dir, env_text):
    """Run the script's real block in bash; return (DOOR_RWPATHS, warnings)."""
    if env_text is not None:
        Path(install_dir, '.env').write_text(env_text)
    probe = ('set -euo pipefail\n'
             'warn(){ echo "WARN: $*"; }\n'
             'as_service(){ "$@"; }\n'
             f'INSTALL_DIR={str(install_dir)!r}\n'
             f'_INSTALL_DIR_REAL={os.path.realpath(install_dir)!r}\n'
             f'{block}\n'
             'printf "RESULT=%s\\n" "$DOOR_RWPATHS"\n')
    out = subprocess.run(['bash', '-c', probe], capture_output=True,
                         text=True, timeout=10)
    assert out.returncode == 0, out.stderr
    lines = out.stdout.splitlines()
    result = [l[7:] for l in lines if l.startswith('RESULT=')][0]
    return result, [l for l in lines if l.startswith('WARN:')]


class TerminalUnitTemplateTests(unittest.TestCase):
    def test_terminal_unit_lists_the_door_folders(self):
        for name in SCRIPTS:
            body = _terminal_heredoc(_script(name))
            self.assertIn('ReadWritePaths=$INSTALL_DIR/data $INSTALL_DIR/logs '
                          '$DOOR_RWPATHS', body, name)
            self.assertNotIn('ReadWritePaths=$RWPATHS', body, name)

    def test_both_scripts_carry_the_same_block(self):
        self.assertEqual(_door_block(_script('install.sh')),
                         _door_block(_script('update.sh')))


@unittest.skipIf(shutil.which('bash') is None, 'needs bash')
class DoorWritePathsResolutionTests(unittest.TestCase):
    def setUp(self):
        self.block = _door_block(_script('update.sh'))
        self.tmp = tempfile.mkdtemp()
        self.inst = os.path.join(self.tmp, 'anetbbs')
        os.makedirs(self.inst)
        # doors/ plus the bundled doors' save folders in the code tree.
        self.base = (f'-{self.inst}/doors -{self.inst}/vendor/games '
                     f'-{self.inst}/anetbbs/games/sbbs_doors')

    def tearDown(self):
        shutil.rmtree(self.tmp, ignore_errors=True)

    def test_doors_folder_always_allowed(self):
        rw, warns = _run_block(self.block, self.inst, None)
        self.assertEqual(rw, self.base)
        self.assertEqual(warns, [])

    def test_extra_folders_from_env(self):
        rw, warns = _run_block(
            self.block, self.inst,
            'FOO=1\nDOOR_WRITE_PATHS="/srv/doors, /opt/games/golf"\n')
        self.assertEqual(rw, self.base + ' -/srv/doors -/opt/games/golf')
        self.assertEqual(warns, [])

    def test_unsafe_entries_are_refused(self):
        bad = ['relative/x', '/etc', '/usr/local/bin', '/a;b', '/',
               self.tmp, f'{os.path.realpath(self.inst)}/venv/lib']
        rw, warns = _run_block(self.block, self.inst,
                               'DOOR_WRITE_PATHS=' + ' '.join(bad) + '\n')
        self.assertEqual(rw, self.base)
        self.assertEqual(len(warns), len(bad), warns)


def _user_systemd_ok():
    if os.name != 'posix' or os.geteuid() == 0 or shutil.which('systemd-run') is None:
        return False
    home = os.path.realpath(os.path.expanduser('~'))
    if not home.startswith('/home/'):
        return False
    try:
        r = subprocess.run(['systemd-run', '--user', '--wait', '--pipe', '-q',
                            '-p', 'PrivateUsers=yes', '--', 'true'],
                           capture_output=True, timeout=30)
    except (OSError, subprocess.TimeoutExpired):
        return False
    return r.returncode == 0


@unittest.skipUnless(_user_systemd_ok(),
                     'needs a user systemd manager and a home under /home')
class RealSystemdTests(unittest.TestCase):
    """Runs the rendered terminal-unit ReadWritePaths in a real
    transient unit under ProtectHome=read-only, the same shape as a
    /home install, and writes from inside it."""

    def setUp(self):
        base = os.path.join(os.path.expanduser('~'), '.cache')
        os.makedirs(base, exist_ok=True)
        self.inst = tempfile.mkdtemp(prefix='anetbbs-rw-', dir=base)
        for d in ('data', 'logs', 'doors/golf', 'anetbbs/games/sbbs_doors/data',
                  'vendor/games/anetsims/data'):
            os.makedirs(os.path.join(self.inst, d))

    def tearDown(self):
        shutil.rmtree(self.inst, ignore_errors=True)

    def _rendered_rw(self, script):
        text = _script(script)
        door_rw, _ = _run_block(_door_block(text), self.inst, None)
        line = [l for l in _terminal_heredoc(text).splitlines()
                if l.startswith('ReadWritePaths=')][0]
        return (line[len('ReadWritePaths='):]
                .replace('$DOOR_RWPATHS', door_rw)
                .replace('$INSTALL_DIR', self.inst))

    def _touch_in_unit(self, rw, rel):
        target = os.path.join(self.inst, rel)
        r = subprocess.run(
            ['systemd-run', '--user', '--wait', '--pipe', '-q',
             '-p', 'PrivateUsers=yes', '-p', 'ProtectHome=read-only',
             '-p', f'ReadWritePaths={rw}', '--', 'touch', target],
            capture_output=True, text=True, timeout=60)
        return r.returncode == 0, r.stderr

    def test_door_folder_writable_and_program_read_only(self):
        for script in SCRIPTS:
            rw = self._rendered_rw(script)
            ok, err = self._touch_in_unit(rw, 'doors/golf/scores.dat')
            self.assertTrue(ok, f'{script}: door save failed: {err}')
            ok, err = self._touch_in_unit(rw, 'anetbbs/injected.py')
            self.assertFalse(ok, f'{script}: program folder was writable')
            self.assertIn('Read-only file system', err)
            ok, _ = self._touch_in_unit(rw, 'data/x')
            self.assertTrue(ok, script)
            # Bundled doors that save in the code tree (ANetSIMS, the
            # Synchronet doors) can save too; the Python code stays read-only.
            for rel in ('vendor/games/anetsims/data/sysop_x.dat',
                        'anetbbs/games/sbbs_doors/data/x.json'):
                ok, err = self._touch_in_unit(rw, rel)
                self.assertTrue(ok, f'{script}: {rel}: {err}')
            ok, err = self._touch_in_unit(rw, 'anetbbs/games/injected.py')
            self.assertFalse(ok, f'{script}: code folder was writable')


class ReadOnlyFolderWarningTests(unittest.TestCase):
    def setUp(self):
        from anetbbs.games import door_runner
        self.dr = door_runner
        door_runner._READONLY_WARNED.clear()
        self.tmp = tempfile.mkdtemp()

    def tearDown(self):
        shutil.rmtree(self.tmp, ignore_errors=True)
        self.dr._READONLY_WARNED.clear()

    def _game(self, gtype='door_native'):
        return SimpleNamespace(slug='golf', game_type=gtype)

    def test_writable_folder_is_quiet(self):
        with self.assertNoLogs('anetbbs.games.door_runner', level='WARNING'):
            self.dr._warn_if_door_folder_readonly(self._game(), self.tmp)

    def test_read_only_folder_warns_once_naming_the_folder(self):
        with mock.patch.object(self.dr.os, 'access', return_value=False), \
                mock.patch.object(self.dr, 'IS_WINDOWS', False):
            with self.assertLogs('anetbbs.games.door_runner',
                                 level='WARNING') as cm:
                self.dr._warn_if_door_folder_readonly(self._game(), self.tmp)
                self.dr._warn_if_door_folder_readonly(self._game(), self.tmp)
        self.assertEqual(len(cm.records), 1)
        self.assertIn(self.tmp, cm.output[0])
        self.assertIn('golf', cm.output[0])

    def test_rlogin_doors_are_not_checked(self):
        with mock.patch.object(self.dr.os, 'access', return_value=False):
            with self.assertNoLogs('anetbbs.games.door_runner',
                                   level=logging.WARNING):
                self.dr._warn_if_door_folder_readonly(
                    self._game('door_rlogin'), self.tmp)


if __name__ == '__main__':
    unittest.main()
