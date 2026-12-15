"""Windows setup writes the MRC bridge's config.json.

It never did: the bridge then fell back to config.example.json and joined
MRC as "My BBS MRC Bridge" with a Linux platform string, whatever the
sysop typed. Setup now fills config.json from .env, so it also works on
an upgrade (the installer sends no answers then), and keeps a file that
already exists."""
import json
import os
import platform
import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from anetbbs.winsvc import setup as S  # noqa: E402


class MrcConfigTests(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory(ignore_cleanup_errors=True)
        self.addCleanup(self._tmp.cleanup)
        self.root = Path(self._tmp.name)
        (self.root / 'mrc' / 'bridge').mkdir(parents=True)
        self.cfg = self.root / 'mrc' / 'bridge' / 'config.json'

    def _write_env(self, **answers):
        a = dict(S.DEFAULTS)
        a.update(answers)
        S.write_env_if_missing(str(self.root), a)

    def _read(self):
        with open(self.cfg, encoding='utf-8') as f:
            return json.load(f)

    def test_new_install_uses_the_board_name_and_this_platform(self):
        self._write_env(bbs_name='ANetBBS Windows Edition',
                        bbs_description='Testing "quotes" \\ too',
                        sysop_name='The Sysop', domain='bbs.example.org')
        self.assertTrue(S.write_mrc_config_if_missing(str(self.root)))
        c = self._read()
        self.assertEqual(c['bridge_bbs'], 'ANetBBS Windows Edition')
        self.assertEqual(c['bbs_description'], 'Testing "quotes" \\ too')
        self.assertEqual(c['bbs_sysop'], 'The Sysop')
        self.assertEqual(c['platform_info'],
                         f'ANETBBS/{platform.system()}.{platform.machine()}/1.3.9')
        self.assertNotIn('Linux', c['platform_info'] if os.name == 'nt' else '')
        self.assertEqual(c['bbs_website'], 'http://bbs.example.org:5000')
        self.assertEqual(c['bbs_telnet'], 'bbs.example.org:2233')
        self.assertEqual(c['bbs_ssh'], 'bbs.example.org:2234')
        self.assertEqual(c['web_listen_port'], 8080)
        self.assertEqual(Path(c['data_dir']), self.root / 'data' / 'mrc')
        example = json.loads((Path(__file__).resolve().parents[1] / 'mrc' / 'bridge'
                              / 'config.example.json').read_text())
        missing = set(example) - set(c) - {'ctcp_echo_channel', 'mrc_send_logoff_on_leave',
                                           'mrc_reconnect_initial_delay', 'mrc_reconnect_max_delay',
                                           'mrc_reconnect_stable_seconds', 'identify_required_mode',
                                           'post_identify_auto_join'}
        self.assertEqual(missing, set())

    def test_localhost_board_advertises_no_contact_details(self):
        self._write_env(bbs_name='Local Board')
        S.write_mrc_config_if_missing(str(self.root))
        c = self._read()
        self.assertEqual((c['bbs_website'], c['bbs_telnet'], c['bbs_ssh']), ('', '', ''))

    def test_disabled_ssh_is_not_advertised(self):
        self._write_env(domain='bbs.example.org', ssh=False)
        S.write_mrc_config_if_missing(str(self.root))
        self.assertEqual(self._read()['bbs_ssh'], '')

    def test_upgrade_with_empty_answers_takes_the_name_from_env(self):
        self._write_env(bbs_name='Existing Board')
        # The installer sends {} on an upgrade; setup must not use defaults.
        S.write_mrc_config_if_missing(str(self.root))
        self.assertEqual(self._read()['bridge_bbs'], 'Existing Board')

    def test_existing_config_is_kept(self):
        self._write_env(bbs_name='New Name')
        self.cfg.write_text('{"bridge_bbs": "Sysop Edited"}\n', encoding='utf-8')
        self.assertFalse(S.write_mrc_config_if_missing(str(self.root)))
        self.assertEqual(self._read(), {'bridge_bbs': 'Sysop Edited'})

    def test_setup_writes_it(self):
        answers = self.root / 'answers.json'
        answers.write_text(json.dumps({'bbs_name': 'ANetBBS Windows Edition'}), encoding='utf-8')
        from unittest import mock
        with mock.patch.object(S, 'create_sysop', return_value='SKIPPED'), \
                mock.patch.object(S, 'os') as fake_os:
            fake_os.name = 'posix'
            fake_os.replace = os.replace
            S.setup(str(self.root), str(answers), service=False, log=lambda *_: None)
        self.assertEqual(self._read()['bridge_bbs'], 'ANetBBS Windows Edition')


if __name__ == '__main__':
    unittest.main()
