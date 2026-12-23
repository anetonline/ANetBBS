"""A token's value is always one command-line argument (door audit A3).

command_line_args used to be token-expanded first and split on
whitespace afterwards, so a username such as "Bob --sysop-level 255"
(spaces and dashes are allowed at signup) became extra options on a
native door's command line, and an ordinary name or a drop file path
with a space in it was cut in two. The sysop's template is now split
first and each piece expanded on its own.
"""
import os
import sys
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from anetbbs.games.door_runner import _build_command, _expand_args
from anetbbs.games.node_paths import build_token_context


def _ctx(username, **extra):
    user = {'id': 5, 'username': username, 'display_name': extra.pop('display_name', username),
            'location': extra.pop('location', 'Here')}
    ctx = build_token_context(user=user, node_number=2, minutes_left=30,
                              bbs_name=extra.pop('bbs_name', 'ANetBBS'))
    ctx.update(extra)
    return ctx


class ExpandArgsTests(unittest.TestCase):
    def test_a_username_cannot_add_options(self):
        ctx = _ctx('Bob --sysop-level 255')
        self.assertEqual(_expand_args('--user %u', ctx, 2),
                         ['--user', 'Bob --sysop-level 255'])

    def test_a_name_with_spaces_is_one_argument(self):
        self.assertEqual(_expand_args('-n %R', _ctx('jo', display_name='Jo Ann Smith'), 2),
                         ['-n', 'Jo Ann Smith'])

    def test_a_drop_file_path_with_spaces_is_one_argument(self):
        ctx = _ctx('a', **{'%f': '/srv/my bbs/data/temp/s1/DOOR32.SYS'})
        self.assertEqual(_expand_args('-D %f', ctx, 1),
                         ['-D', '/srv/my bbs/data/temp/s1/DOOR32.SYS'])

    def test_existing_templates_are_unchanged(self):
        ctx = _ctx('alice', **{'%f': '/x/DOOR32.SYS'})
        self.assertEqual(_expand_args('--sysop-level 200 -D %f -N %n {node}', ctx, 2),
                         ['--sysop-level', '200', '-D', '/x/DOOR32.SYS', '-N', '2', '2'])
        self.assertEqual(_expand_args('', ctx, 2), [])
        self.assertEqual(_expand_args(None, ctx, 2), [])
        self.assertEqual(_expand_args('-p 5', None, 2), ['-p', '5'])

    def test_dos_lines_lose_batch_specials_from_text_values(self):
        ctx = _ctx('bob', display_name='A & B | C > D %PATH% "q"', location='x<y',
                   bbs_name='Rock & Roll BBS')
        args = _expand_args('%R %L %s', ctx, 1, dos=True)
        joined = ' '.join(args)
        for ch in '&|<>%"^':
            self.assertNotIn(ch, joined)
        self.assertIn('A  B  C  D PATH q', joined)
        # The sysop's own template keeps its characters.
        self.assertEqual(_expand_args('/N%n', ctx, 1, dos=True), ['/N2'])  # ctx is node 2
        # Not on a native command line (no shell there).
        self.assertIn('&', ' '.join(_expand_args('%R', ctx, 1)))


class NativeCommandTests(unittest.TestCase):
    def test_native_door_argv(self):
        d = tempfile.mkdtemp()
        exe = os.path.join(d, 'door')
        with open(exe, 'w') as f:
            f.write('#!/bin/sh\n')
        os.chmod(exe, 0o755)
        game = SimpleNamespace(game_type='door_native', executable_path=exe,
                               working_directory='', slug='t',
                               command_line_args='--user %u --sysop-level 200 -D %f')
        ctx = _ctx('Bob --sysop-level 255', **{'%f': '/tmp/my drop/DOOR32.SYS'})
        cmd, _cwd = _build_command(game, 1, token_ctx=ctx)
        self.assertEqual(cmd, [exe, '--user', 'Bob --sysop-level 255',
                               '--sysop-level', '200', '-D', '/tmp/my drop/DOOR32.SYS'])
        self.assertEqual(cmd.count('255'), 0)


if __name__ == '__main__':
    unittest.main()
