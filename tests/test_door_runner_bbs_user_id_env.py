"""Source-inspection regression test for the door_runner.py half of the
BBS_USER_ID fix -- see test_builtin_runner_stdio_session_user_id.py's
own docstring for the full root-cause writeup.

launch_door_game() isn't directly unit-tested anywhere in this codebase
with a real fork (too heavy/fragile -- see
tests/test_door_launch_post_fork_commit_resilience.py's own docstring
for the established precedent this test follows): the env-var-setting
code lives inside the `if pid == 0:` post-fork child branch. This
confirms BBS_USER_ID is set from the same _ufield() helper every other
BBS_* env var already uses (so it works for both a dict-shaped user
(telnet/SSH/rlogin) and a real User model (web's current_user)), right
alongside BBS_USERNAME.
"""
import inspect
import sys
import unittest
from pathlib import Path
from types import SimpleNamespace

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

# The env-var block now lives in _apply_door_env(), which the forked
# child calls with os.environ (and the Windows launcher with a copy), so
# it can be checked by running it instead of reading its source.


class DoorRunnerBbsUserIdEnvTests(unittest.TestCase):
    def _env(self, user):
        from anetbbs.games.door_runner import _apply_door_env
        env = {}
        game = SimpleNamespace(slug='g', id=1, drop_file_type='door32.sys',
                               synchronet_exec_dir=None)
        _apply_door_env(env, game, user, 1, 30, 'BBS', None)
        return env

    def test_bbs_user_id_env_var_is_set_from_ufield(self):
        self.assertEqual(self._env({'id': 42, 'username': 'a'})['BBS_USER_ID'], '42')
        model = SimpleNamespace(id=43, username='b', display_name='', email='',
                                is_admin=False, login_count=0)
        self.assertEqual(self._env(model)['BBS_USER_ID'], '43')

    def test_bbs_user_id_is_set_alongside_bbs_username(self):
        """Set by the same helper as the other BBS_* vars, and the forked
        child really calls that helper."""
        env = self._env({'id': 42, 'username': 'Cyberwolf'})
        self.assertEqual(env['BBS_USERNAME'], 'Cyberwolf')
        from anetbbs.games.door_runner import launch_door_game
        self.assertIn('_apply_door_env(os.environ,', inspect.getsource(launch_door_game))


if __name__ == '__main__':
    unittest.main()
