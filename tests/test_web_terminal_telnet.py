"""Telnet handling in the web terminal's dial-out (web/telnet_client.py
and web/web_terminal.py).

The web terminal used to be a raw pipe, so a telnet BBS's option
negotiation went unanswered and its IAC bytes reached the screen.
"""
import unittest
from unittest.mock import patch

from anetbbs.web.telnet_client import (
    DO, DONT, IAC, SB, SE, TTYPE_SEND, WILL, WONT,
    OPT_BINARY, OPT_ECHO, OPT_NAWS, OPT_SGA, OPT_TTYPE,
    TelnetNegotiator, escape_iac,
)


def cmd(*b):
    return bytes(b)


class NegotiatorTests(unittest.TestCase):
    def test_plain_data_passes_and_escaped_iac_collapses(self):
        n = TelnetNegotiator()
        data, reply = n.feed(b'hi\xff\xffthere\xc4')
        self.assertEqual(data, b'hi\xffthere\xc4')
        self.assertEqual(reply, b'')

    def test_typical_bbs_handshake(self):
        n = TelnetNegotiator()
        data, reply = n.feed(cmd(IAC, WILL, OPT_ECHO, IAC, WILL, OPT_SGA,
                                 IAC, DO, OPT_TTYPE, IAC, DO, OPT_NAWS,
                                 IAC, DO, OPT_BINARY) + b'Welcome')
        self.assertEqual(data, b'Welcome')
        self.assertEqual(reply,
                         cmd(IAC, DO, OPT_ECHO, IAC, DO, OPT_SGA,
                             IAC, WILL, OPT_TTYPE,
                             IAC, WILL, OPT_NAWS, IAC, SB, OPT_NAWS, 0, 80, 0, 25, IAC, SE,
                             IAC, WILL, OPT_BINARY))
        self.assertTrue(n.server_echo)

    def test_repeated_request_for_current_state_gets_no_reply(self):
        n = TelnetNegotiator()
        n.feed(cmd(IAC, DO, OPT_BINARY, IAC, WILL, OPT_SGA))
        _, reply = n.feed(cmd(IAC, DO, OPT_BINARY, IAC, WILL, OPT_SGA))
        self.assertEqual(reply, b'', 'answering again would start a negotiation loop')

    def test_unknown_options_are_refused(self):
        n = TelnetNegotiator()
        _, reply = n.feed(cmd(IAC, DO, 39, IAC, WILL, 34))
        self.assertEqual(reply, cmd(IAC, WONT, 39, IAC, DONT, 34))
        _, reply = n.feed(cmd(IAC, DONT, 39, IAC, WONT, 34))
        self.assertEqual(reply, b'')

    def test_server_turning_echo_off(self):
        n = TelnetNegotiator()
        n.feed(cmd(IAC, WILL, OPT_ECHO))
        _, reply = n.feed(cmd(IAC, WONT, OPT_ECHO))
        self.assertEqual(reply, cmd(IAC, DONT, OPT_ECHO))
        self.assertFalse(n.server_echo)

    def test_terminal_type_cycle_ends_by_repeating_last(self):
        n = TelnetNegotiator()
        n.feed(cmd(IAC, DO, OPT_TTYPE))
        send = cmd(IAC, SB, OPT_TTYPE, TTYPE_SEND, IAC, SE)
        names = []
        for _ in range(5):
            _, reply = n.feed(send)
            self.assertTrue(reply.startswith(cmd(IAC, SB, OPT_TTYPE, 0)))
            self.assertTrue(reply.endswith(cmd(IAC, SE)))
            names.append(reply[4:-2].decode())
        self.assertEqual(names, ['ansi-bbs', 'ansi', 'cp437', 'cp437', 'ansi-bbs'])

    def test_sequences_split_across_reads(self):
        n = TelnetNegotiator()
        stream = cmd(IAC, DO, OPT_TTYPE) + b'A' + cmd(IAC, SB, OPT_TTYPE, TTYPE_SEND, IAC, SE) + b'B'
        data, reply = b'', b''
        for i in range(len(stream)):
            d, r = n.feed(stream[i:i + 1])
            data += d
            reply += r
        self.assertEqual(data, b'AB')
        self.assertIn(b'ansi-bbs', reply)

    def test_oversized_subnegotiation_is_dropped(self):
        n = TelnetNegotiator()
        n.feed(cmd(IAC, DO, OPT_TTYPE))
        data, reply = n.feed(cmd(IAC, SB, OPT_TTYPE, TTYPE_SEND) + b'x' * 5000 + cmd(IAC, SE) + b'ok')
        self.assertEqual(reply, b'')
        self.assertEqual(data, b'ok')

    def test_naws_escapes_a_255_dimension(self):
        n = TelnetNegotiator(cols=255, rows=25)
        _, reply = n.feed(cmd(IAC, DO, OPT_NAWS))
        self.assertIn(cmd(IAC, SB, OPT_NAWS, 0, IAC, IAC, 0, 25, IAC, SE), reply)

    def test_escape_iac(self):
        self.assertEqual(escape_iac(b'a\xffb'), b'a\xff\xffb')


class _FakeSock:
    def __init__(self):
        self.sent = b''
        self.closed = False

    def shutdown(self, how):
        pass

    def close(self):
        self.closed = True

    def sendall(self, b):
        self.sent += b


class TermSessionTests(unittest.TestCase):
    def _session(self, telnet=True):
        from anetbbs.web import web_terminal
        s = web_terminal._TermSession('sid-x', 'example.com', 23, telnet=telnet)
        s.sock = _FakeSock()
        s.connected = True
        return s

    def test_keystrokes_go_out_as_cp437_with_iac_escaped(self):
        s = self._session()
        s.write('a─ÿ')     # '─' is CP437 0xC4, 'ÿ' is CP437 0x98
        self.assertEqual(s.sock.sent, b'a\xc4\x98')
        s.sock.sent = b''
        s.write(' ')            # CP437 0xFF must be doubled under telnet
        self.assertEqual(s.sock.sent, b'\xff\xff')

    def test_raw_mode_does_not_escape(self):
        s = self._session(telnet=False)
        s.write(' ')
        self.assertEqual(s.sock.sent, b'\xff')

    def test_unmappable_characters_become_question_marks(self):
        s = self._session()
        s.write('中')
        self.assertEqual(s.sock.sent, b'?')

    def test_input_is_capped(self):
        s = self._session(telnet=False)
        s.write('x' * (s.MAX_INPUT + 50))
        self.assertEqual(len(s.sock.sent), s.MAX_INPUT)

    def test_run_answers_negotiation_and_strips_it_from_screen(self):
        from anetbbs.web import web_terminal
        s = self._session()
        chunks = [cmd(IAC, DO, OPT_TTYPE, IAC, WILL, OPT_ECHO) + b'Hi\xc4', b'']

        class Sock(_FakeSock):
            def settimeout(self, t):
                pass

            def recv(self, n):
                return chunks.pop(0)
        transport = s.sock = Sock()
        web_terminal._sessions[s.sid] = s
        self.addCleanup(web_terminal._sessions.pop, s.sid, None)
        emitted = []
        with patch.object(web_terminal._TermSession, '_emit',
                          lambda self, ev, payload: emitted.append((ev, payload))):
            s.run()
        self.assertEqual(transport.sent, cmd(IAC, WILL, OPT_TTYPE, IAC, DO, OPT_ECHO))
        self.assertTrue(transport.closed)
        self.assertIsNone(s.sock)
        self.assertIn(('term_output', {'data': 'Hi─'}), emitted)
        self.assertIn(('term_echo', {'server_echo': True}), emitted)
        self.assertEqual(emitted[-1][0], 'term_disconnected')

    def test_eventlet_eoferror_is_a_session_disconnect_not_a_server_exit(self):
        from anetbbs.web import web_terminal
        s = self._session()

        class ClosedSocket(_FakeSock):
            def settimeout(self, timeout):
                pass

            def recv(self, size):
                # Eventlet greenio can raise this when another greenlet closes
                # a socket while this reader is waiting, rather than OSError.
                raise EOFError('peer closed')

        s.sock = ClosedSocket()
        web_terminal._sessions[s.sid] = s
        self.addCleanup(web_terminal._sessions.pop, s.sid, None)
        emitted = []
        with patch.object(web_terminal._TermSession, '_emit',
                          lambda self, event, payload: emitted.append((event, payload))):
            s.run()  # Must return normally so Eventlet's server hub keeps running.

        self.assertFalse(s.connected)
        self.assertNotIn(s.sid, web_terminal._sessions)
        self.assertEqual(emitted, [('term_disconnected', {})])


if __name__ == '__main__':
    unittest.main()
