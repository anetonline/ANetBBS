"""DOS doors under a headless dosbox-staging must turn mouse capture off.

Without a desktop (no xvfb-run, as on FreeBSD, where SDL falls back to
its offscreen video driver) dosbox-staging aborts at startup with
"SDL: Error putting the mouse into relative mode", before the door runs.
A real FreeBSD run aborted that way every time; with mouse_capture=nomouse
the door's FOSSIL output and the caller's keys both got through.

The setting only exists in dosbox-staging, so DOSBox-X and vanilla
DOSBox configs must not get it.
"""
import os
import stat
import sys
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))


class HeadlessDosboxMouseTests(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.bindir = os.path.join(self._tmp.name, 'bin')
        os.mkdir(self.bindir)
        self.game_dir = os.path.join(self._tmp.name, 'game')
        os.mkdir(self.game_dir)
        with open(os.path.join(self.game_dir, 'DOOR.EXE'), 'w') as f:
            f.write('placeholder')

    def _fake_binary(self, name):
        path = os.path.join(self.bindir, name)
        with open(path, 'w') as f:
            f.write('#!/bin/sh\n')
        os.chmod(path, os.stat(path).st_mode | stat.S_IXUSR)
        return path

    def _conf(self, installed, display=None):
        from anetbbs.games import door_runner
        paths = {name: self._fake_binary(name) for name in installed}
        game = SimpleNamespace(
            slug='mouse-test', executable_path=os.path.join(self.game_dir, 'DOOR.EXE'),
            working_directory=self.game_dir, command_line_args='')
        env = {k: v for k, v in os.environ.items() if k not in ('DISPLAY', 'DOSBOX_PATH')}
        if display:
            env['DISPLAY'] = display
        collected = []
        with mock.patch.dict(os.environ, env, clear=True), \
                mock.patch('shutil.which', side_effect=lambda n: paths.get(n)), \
                mock.patch.object(door_runner, 'IS_WINDOWS', False):
            cmd, _ = door_runner._build_dos_command(
                game, node_number=1, cwd=self.game_dir,
                bridge_port=12345, temp_files_out=collected)
        self.assertEqual(len(collected), 1)
        with open(collected[0]) as f:
            conf = f.read()
        os.unlink(collected[0])
        return cmd, conf

    def test_headless_staging_turns_mouse_capture_off(self):
        cmd, conf = self._conf(['dosbox-staging'])
        self.assertTrue(cmd[0].endswith('dosbox-staging'), cmd)
        self.assertIn('[mouse]\nmouse_capture=nomouse\n', conf)
        # It must sit in its own section, before [serial].
        self.assertLess(conf.index('[mouse]'), conf.index('[serial]'))

    def test_staging_with_a_display_is_unchanged(self):
        _, conf = self._conf(['dosbox-staging'], display=':0')
        self.assertNotIn('mouse_capture', conf)

    def test_dosbox_x_does_not_get_the_staging_setting(self):
        _, conf = self._conf(['dosbox-x'])
        self.assertNotIn('mouse_capture', conf)

    def test_vanilla_dosbox_does_not_get_the_staging_setting(self):
        _, conf = self._conf(['dosbox'])
        self.assertNotIn('mouse_capture', conf)


if __name__ == '__main__':
    unittest.main()
