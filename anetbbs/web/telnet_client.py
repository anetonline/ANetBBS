"""Client-side telnet option handling for the web terminal's dial-out.

The web terminal used to be a raw TCP pipe. Against a real telnet BBS
that meant the server's option negotiation (IAC DO TTYPE, IAC WILL
ECHO, ...) went unanswered and its IAC bytes reached the screen as
stray characters. This module is the small piece of a telnet client
that BBS software actually relies on:

  * BINARY, SGA and ECHO are accepted the way SyncTERM and fTelnet
    accept them (the server echoes; 8-bit data passes untouched);
  * TTYPE answers with the list fTelnet uses: ``ansi-bbs``, ``ansi``,
    ``cp437``, then repeats the last entry so a server cycling through
    the list sees it end (RFC 1091);
  * NAWS reports the fixed 80x25 screen;
  * everything else is refused.

Each option's state is tracked, so a request for a state that is
already in effect gets no reply (the loop-avoidance rule of RFC 854 /
RFC 1143). Without that, a server that re-sends DO BINARY would get a
WILL back every time.

Pure byte-level code, no sockets, so it can be tested directly.
"""

IAC = 255
DONT = 254
DO = 253
WONT = 252
WILL = 251
SB = 250
GA = 249
EL = 248
EC = 247
AYT = 246
AO = 245
IP = 244
BRK = 243
DM = 242
NOP = 241
SE = 240

OPT_BINARY = 0
OPT_ECHO = 1
OPT_SGA = 3
OPT_TTYPE = 24
OPT_NAWS = 31

TTYPE_IS = 0
TTYPE_SEND = 1

# Options we agree to perform ourselves (answer DO with WILL).
_LOCAL_OK = {OPT_BINARY, OPT_SGA, OPT_TTYPE, OPT_NAWS}
# Options we agree to let the server perform (answer WILL with DO).
_REMOTE_OK = {OPT_BINARY, OPT_SGA, OPT_ECHO}

TERMINAL_TYPES = ('ansi-bbs', 'ansi', 'cp437')

# A subnegotiation longer than this is not one we understand; drop it
# rather than buffer without bound.
MAX_SB = 1024

# Parser states
_DATA, _IAC, _CMD, _SB, _SB_IAC = range(5)


def escape_iac(data):
    """Double every 0xFF in outgoing user data, as telnet requires."""
    return data.replace(b'\xff', b'\xff\xff')


class TelnetNegotiator:
    """Feed it bytes from the server; it returns the plain data and
    collects replies to send back.

        data, reply = neg.feed(chunk)

    ``server_echo`` tells the caller whether the server has agreed to
    echo (when False, the page may turn on local echo).
    """

    def __init__(self, cols=80, rows=25, terminal_types=TERMINAL_TYPES):
        self.cols = cols
        self.rows = rows
        self._ttypes = list(terminal_types) or ['ansi']
        self._ttype_index = 0
        self.local = set()    # options we have agreed to perform
        self.remote = set()   # options the server has agreed to perform
        self._state = _DATA
        self._cmd = 0
        self._sb = bytearray()
        self._sb_overflow = False

    @property
    def server_echo(self):
        return OPT_ECHO in self.remote

    # -- outgoing helpers -------------------------------------------------
    def _naws(self):
        size = bytes([(self.cols >> 8) & 0xff, self.cols & 0xff,
                      (self.rows >> 8) & 0xff, self.rows & 0xff])
        return bytes([IAC, SB, OPT_NAWS]) + escape_iac(size) + bytes([IAC, SE])

    def _ttype_reply(self):
        name = self._ttypes[min(self._ttype_index, len(self._ttypes) - 1)]
        # RFC 1091: after the last type, repeat it once so the server
        # knows the list has ended, then start over.
        if self._ttype_index < len(self._ttypes):
            self._ttype_index += 1
        else:
            self._ttype_index = 0
        return (bytes([IAC, SB, OPT_TTYPE, TTYPE_IS])
                + escape_iac(name.encode('ascii')) + bytes([IAC, SE]))

    def _negotiate(self, cmd, opt, out):
        if cmd == DO:
            if opt in _LOCAL_OK:
                if opt not in self.local:
                    self.local.add(opt)
                    out += bytes([IAC, WILL, opt])
                if opt == OPT_NAWS:
                    # Send the size on every DO NAWS, as clients do.
                    out += self._naws()
            else:
                # Refuse. DO is a request to enable, so it needs an
                # answer even though our state ("off") doesn't change.
                out += bytes([IAC, WONT, opt])
        elif cmd == DONT:
            if opt in self.local:
                self.local.discard(opt)
                out += bytes([IAC, WONT, opt])
        elif cmd == WILL:
            if opt in _REMOTE_OK:
                if opt not in self.remote:
                    self.remote.add(opt)
                    out += bytes([IAC, DO, opt])
            else:
                out += bytes([IAC, DONT, opt])
        elif cmd == WONT:
            if opt in self.remote:
                self.remote.discard(opt)
                out += bytes([IAC, DONT, opt])

    def _subneg(self, out):
        sb = bytes(self._sb)
        if len(sb) >= 2 and sb[0] == OPT_TTYPE and sb[1] == TTYPE_SEND:
            out += self._ttype_reply()

    def feed(self, chunk):
        data = bytearray()
        out = bytearray()
        for b in chunk:
            st = self._state
            if st == _DATA:
                if b == IAC:
                    self._state = _IAC
                else:
                    data.append(b)
            elif st == _IAC:
                if b == IAC:
                    data.append(IAC)          # escaped 0xFF
                    self._state = _DATA
                elif b in (DO, DONT, WILL, WONT):
                    self._cmd = b
                    self._state = _CMD
                elif b == SB:
                    self._sb.clear()
                    self._sb_overflow = False
                    self._state = _SB
                elif b == AYT:
                    out += b'.'
                    self._state = _DATA
                else:
                    # NOP, GA, DM, BRK, ... carry no data
                    self._state = _DATA
            elif st == _CMD:
                self._negotiate(self._cmd, b, out)
                self._state = _DATA
            elif st == _SB:
                if b == IAC:
                    self._state = _SB_IAC
                elif len(self._sb) < MAX_SB:
                    self._sb.append(b)
                else:
                    self._sb_overflow = True
            elif st == _SB_IAC:
                if b == SE:
                    if not self._sb_overflow:
                        self._subneg(out)
                    self._sb.clear()
                    self._state = _DATA
                elif b == IAC:
                    if len(self._sb) < MAX_SB:
                        self._sb.append(IAC)
                    self._state = _SB
                else:
                    # Malformed: IAC <x> inside SB. Abandon the SB.
                    self._sb.clear()
                    self._state = _DATA
        return bytes(data), bytes(out)
