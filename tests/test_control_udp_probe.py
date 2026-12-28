"""The control page's UDP listener check (SYSTAT) off Linux: with no
/proc/net/udp it asks lsof, and with neither it says "unknown" (None),
not "down"."""
import subprocess
import unittest
from unittest import mock

from anetbbs.web import control


def _no_proc(name, *a, **k):
    raise FileNotFoundError(name)


class UdpProbeTests(unittest.TestCase):
    def _run(self, lsof_out=None, rc=0, have_lsof=True):
        def fake_run(cmd, **kw):
            return subprocess.CompletedProcess(cmd, rc, stdout=lsof_out or '', stderr='')
        with mock.patch('builtins.open', side_effect=_no_proc), \
                mock.patch.object(control.os.path, 'isfile', side_effect=lambda p: have_lsof and p == '/usr/sbin/lsof'), \
                mock.patch.object(control.subprocess, 'run', side_effect=fake_run) as run:
            return control._probe_udp_uncached(11), run

    def test_lsof_finds_the_listener(self):
        up, run = self._run('p123\nf5\nn*:11\n')
        self.assertIs(up, True)
        self.assertEqual(run.call_args[0][0], ['/usr/sbin/lsof', '-nP', '-iUDP:11', '-Fn'])

    def test_lsof_finds_nothing(self):
        self.assertIs(self._run('', rc=1)[0], False)
        # Another port that merely ends in 11 doesn't count.
        self.assertIs(self._run('p1\nf3\nn*:111\n')[0], False)

    def test_no_proc_and_no_lsof_is_unknown(self):
        self.assertIsNone(self._run(have_lsof=False)[0])

    def test_lsof_error_is_unknown(self):
        self.assertIsNone(self._run('', rc=2)[0])

    def test_linux_proc_still_used(self):
        data = ('  sl  local_address rem_address\n'
                '   0: 00000000:000B 00000000:0000 07\n')
        with mock.patch('builtins.open', mock.mock_open(read_data=data)), \
                mock.patch.object(control.subprocess, 'run') as run:
            self.assertIs(control._probe_udp_uncached(11), True)
            self.assertIs(control._probe_udp_uncached(12), False)
        run.assert_not_called()


if __name__ == '__main__':
    unittest.main()
