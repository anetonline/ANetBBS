"""Service Control listener health only counts protocols that are switched
on: a terminal server with rlogin, PETSCII and FTP off (the defaults) is
'all up', not 'partial', and finger is probed on its configured port."""
import sys
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from anetbbs.web import control


def _unit(name):
    return next(u for u in control.KNOWN_UNITS if u['unit'] == name)


class ListenerFlagTests(unittest.TestCase):
    def _enrich(self, cfg, unit, up_ports):
        state = {'ActiveState': 'active', 'SubState': 'running', 'ActiveEnterTimestamp': '',
                 'MainPID': '1', 'LoadState': 'loaded'}
        with mock.patch.object(control, '_unit_state', return_value=state), \
                mock.patch.object(control, '_probe_tcp', side_effect=lambda port: port in up_ports), \
                mock.patch.object(control, '_probe_udp', side_effect=lambda port: port in up_ports):
            return control._enrich_unit(cfg, _unit(unit))

    def test_switched_off_protocols_are_not_counted(self):
        cfg = {'TELNET_ENABLED': True, 'SSH_ENABLED': True, 'TELNET_PORT': 2233, 'SSH_PORT': 2234}
        r = self._enrich(cfg, 'anetbbs', {2233, 2234})
        self.assertEqual([p['name'] for p in r['ports']], ['Telnet', 'SSH'])
        self.assertEqual(r['listener_summary'], 'all_up')

    def test_a_switched_on_protocol_that_is_down_still_shows(self):
        cfg = {'TELNET_ENABLED': True, 'SSH_ENABLED': True, 'FTP_ENABLED': True,
               'TELNET_PORT': 2233, 'SSH_PORT': 2234, 'FTP_PORT': 21}
        r = self._enrich(cfg, 'anetbbs', {2233, 2234})
        self.assertEqual(r['listener_summary'], 'partial')

    def test_web_without_msp_and_systat(self):
        r = self._enrich({'WEB_PORT': 5000, 'MSP_ENABLED': False, 'SYSTAT_ENABLED': False},
                         'anetbbs-web', {5000})
        self.assertEqual([p['name'] for p in r['ports']], ['HTTP'])
        self.assertEqual(r['listener_summary'], 'all_up')

    def test_finger_uses_its_configured_port(self):
        r = self._enrich({'FINGER_LISTEN_PORT': 7979}, 'anetbbs-finger', {7979})
        self.assertEqual(r['ports'][0]['port'], 7979)
        self.assertEqual(r['listener_summary'], 'all_up')


if __name__ == '__main__':
    unittest.main()
