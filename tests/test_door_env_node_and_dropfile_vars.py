"""Door environment: SBBSNNUM, and no stray drop-file variables (door audit C2).

OpenDoors takes the node number from TASK, then SBBSNNUM; ANetBBS set
only SBBS_NODE_NUM, which it doesn't read, so CHAIN.TXT and DORINFO1.DEF
doors (no node field) showed node 1 on node 3. OpenDoors also reads
BBSDEV_DRP before any drop file and stops on a bad one, so the variable
must only reach a door that uses that format.
"""
import unittest
from types import SimpleNamespace

from anetbbs.games.door_runner import _apply_door_env

USER = {'id': 7, 'username': 'Bob', 'is_admin': False}


def _env(drop_type, start=None, node=3):
    env = dict(start or {})
    game = SimpleNamespace(slug='x', id=1, drop_file_type=drop_type,
                           synchronet_exec_dir=None)
    _apply_door_env(env, game, USER, node, 45, 'Test BBS', '/tmp/s1/DROP')
    return env


class DoorEnvTests(unittest.TestCase):
    def test_sbbsnnum_is_the_node_and_overrides_an_old_value(self):
        self.assertEqual(_env('chain.txt')['SBBSNNUM'], '3')
        self.assertEqual(_env('dorinfo', {'SBBSNNUM': '9'})['SBBSNNUM'], '3')

    def test_bbsdev_drp_only_for_that_format(self):
        self.assertEqual(_env('bbsdev.drp')['BBSDEV_DRP'], '/tmp/s1/DROP')
        stale = {'BBSDEV_DRP': '/old/BBSDEV.DRP', 'DOORDROP_INI': '/old/x.ini'}
        env = _env('door32.sys', stale)
        self.assertNotIn('BBSDEV_DRP', env)
        self.assertNotIn('DOORDROP_INI', env)
        self.assertNotIn('DOORDROP_INI', _env('bbsdev.drp', stale))

    def test_existing_variables_unchanged(self):
        env = _env('door32.sys')
        self.assertEqual(env['BBS_NODE_NUMBER'], '3')
        self.assertEqual(env['SBBS_NODE_NUM'], '3')
        self.assertEqual(env['BBS_USERNAME'], 'Bob')


if __name__ == '__main__':
    unittest.main()
