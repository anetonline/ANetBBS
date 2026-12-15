"""Regression test for MRC wire-format fields.

Commands follow uMRC's sendCmdPacket (umrc-client/main.c), which every
uMRC command goes through:

    createPacket(user, site, room, "SERVER", "", "", cmd)

so toRoom is empty for every command, LOGOFF included. The protocol
document (bbswiki.bottomlessabyss.net, MRCDoc:MRC_Protocol) shows toRoom
set to the room for most commands ("user~bbs~room~SERVER~msgext~room~
MOTD~"); the hub accepts both. An earlier revision of this file pinned
the document's form. It was changed back to uMRC's form for 1.2, since
uMRC is the reference client the bridge is meant to match.

USERIP is sent with fromRoom empty, per the document:
    "user~bbs~~SERVER~msgext~~USERIP:ipaddress~"
"""
import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from mrc.bridge.mrc_protocol import MRCProtocol


class ServerCommandToRoomTests(unittest.TestCase):
    def test_generic_command_toroom_is_empty(self):
        for command in ('MOTD', 'WHOON', 'BANNERS', 'CHATTERS', 'ROOMS',
                         'TOPICS', 'CHANNEL', 'USERS', 'LASTSEEN',
                         'AFK', 'BACK', 'TOPIC', 'TRUST INFO'):
            pkt = MRCProtocol.create_server_command('StingRay', 'TestBBS', 'lobby', command)
            parsed = MRCProtocol.parse_packet(pkt)
            self.assertEqual(parsed['to_room'], '',
                             f'{command}: toRoom must be empty, as uMRC sends it')

    def test_identify_register_update_toroom_is_empty(self):
        for command in ('IDENTIFY secret', 'REGISTER secret em@ex.com', 'UPDATE password x'):
            pkt = MRCProtocol.create_server_command('StingRay', 'TestBBS', 'lobby', command)
            parsed = MRCProtocol.parse_packet(pkt)
            self.assertEqual(parsed['to_room'], '',
                             f'{command}: toRoom must be empty '
                             '("user~bbs~room~SERVER~msgext~~IDENTIFY password~")')

    def test_explicit_to_room_override_still_honored(self):
        pkt = MRCProtocol.create_server_command(
            'StingRay', 'TestBBS', 'lobby', 'SOMECMD', to_room='ctcp_echo_channel')
        parsed = MRCProtocol.parse_packet(pkt)
        self.assertEqual(parsed['to_room'], 'ctcp_echo_channel')

    def test_from_room_always_populated(self):
        pkt = MRCProtocol.create_server_command('StingRay', 'TestBBS', 'lobby', 'MOTD')
        parsed = MRCProtocol.parse_packet(pkt)
        self.assertEqual(parsed['from_room'], 'lobby')


class LogoffFieldsTests(unittest.TestCase):
    # LOGOFF follows uMRC's /quit packet, "user~bbs~room~SERVER~~~LOGOFF~":
    # toRoom empty, unlike the spec's template (see create_logoff()).
    def test_logoff_matches_umrc(self):
        pkt = MRCProtocol.create_logoff('StingRay', 'TestBBS', 'lobby')
        self.assertEqual(pkt, 'StingRay~TestBBS~lobby~SERVER~~~LOGOFF~\n')

    def test_logoff_toroom_is_empty(self):
        pkt = MRCProtocol.create_logoff('StingRay', 'TestBBS', 'lobby')
        parsed = MRCProtocol.parse_packet(pkt)
        self.assertEqual(parsed['to_room'], '')

    def test_logoff_from_room_is_populated(self):
        pkt = MRCProtocol.create_logoff('StingRay', 'TestBBS', 'lobby')
        parsed = MRCProtocol.parse_packet(pkt)
        self.assertEqual(parsed['from_room'], 'lobby')

    def test_logoff_command_word_and_target(self):
        pkt = MRCProtocol.create_logoff('StingRay', 'TestBBS', 'lobby')
        parsed = MRCProtocol.parse_packet(pkt)
        self.assertEqual(parsed['to_user'], 'SERVER')
        self.assertEqual(parsed['message'], 'LOGOFF')


class UserIpFromRoomTests(unittest.TestCase):
    def test_userip_from_room_is_empty(self):
        pkt = MRCProtocol.create_packet(
            'StingRay', 'TestBBS', '', 'SERVER', '', '', 'USERIP:203.0.113.7')
        parsed = MRCProtocol.parse_packet(pkt)
        self.assertEqual(parsed['from_room'], '',
                         'USERIP must send fromRoom empty per the documented '
                         'spec template ("user~bbs~~SERVER~msgext~~USERIP:'
                         'ipaddress~"), unlike the generic command path')
        self.assertEqual(parsed['to_room'], '')


if __name__ == '__main__':
    unittest.main()
