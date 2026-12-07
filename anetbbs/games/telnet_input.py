"""Telnet input decoding for door bridges.

Door pumps used to read the caller's socket directly, so on a telnet
connection a door received the client's telnet protocol traffic as if the
caller had typed it: option replies (IAC WILL/DO ...), window-size
updates (IAC SB NAWS ... IAC SE), and every literal 0xFF byte doubled
(IAC IAC).  Doors also received the NUL that most telnet clients append
to Enter (CR NUL).

``TelnetInputFilter`` turns the wire format back into what the caller
typed, so the door sees a clean byte stream:

* ``IAC IAC``                       -> one 0xFF data byte
* ``IAC WILL/WONT/DO/DONT <opt>``   -> consumed
* ``IAC SB <opt> ... IAC SE``       -> consumed (NAWS reported to a callback)
* any other two byte ``IAC <cmd>``  -> consumed
* ``CR NUL``                        -> ``CR`` (RFC 854 bare carriage return)

It is a stateful, chunk-boundary independent decoder: feeding a stream
one byte at a time, or all at once, gives identical output.  It never
swallows input indefinitely: a subnegotiation that does not end within
``MAX_SB_BYTES`` is abandoned and normal decoding resumes.

It is only used for real telnet sessions (``session.telnet_input`` set
by the telnet listener).  SSH, WebSocket and rlogin sessions carry no
telnet commands, so for them a 0xFF byte is real data and the pumps keep
their raw pass-through.  The PETSCII listeners are left raw too: they do
send telnet negotiation, but 0xFF is a printable PETSCII character and
not every C64 client escapes it, so decoding there is a separate call.
"""

IAC = 0xFF
DONT, DO, WONT, WILL = 0xFE, 0xFD, 0xFC, 0xFB
SB, SE = 0xFA, 0xF0
NAWS = 31
CR, NUL = 0x0D, 0x00

MAX_SB_BYTES = 256

_NORMAL, _IAC, _OPT, _SB, _SB_IAC = range(5)


class TelnetInputFilter:
    def __init__(self, on_naws=None):
        self.on_naws = on_naws
        self._state = _NORMAL
        self._sb = bytearray()
        self._after_cr = False

    def feed(self, data):
        out = bytearray()
        for b in data:
            st = self._state
            if st == _NORMAL:
                if b == IAC:
                    self._state = _IAC
                    continue
                if self._after_cr:
                    self._after_cr = False
                    if b == NUL:
                        continue                  # CR NUL -> CR
                if b == CR:
                    self._after_cr = True
                out.append(b)
            elif st == _IAC:
                if b == IAC:                      # escaped data byte
                    self._state = _NORMAL
                    self._after_cr = False
                    out.append(IAC)
                elif b in (WILL, WONT, DO, DONT):
                    self._state = _OPT
                elif b == SB:
                    self._state = _SB
                    self._sb = bytearray()
                else:                             # NOP, AYT, GA, ...
                    self._state = _NORMAL
            elif st == _OPT:
                self._state = _NORMAL
            elif st == _SB:
                if b == IAC:
                    self._state = _SB_IAC
                else:
                    self._sb.append(b)
                    if len(self._sb) > MAX_SB_BYTES:
                        self._abandon_sb()
            else:                                 # _SB_IAC
                if b == SE:
                    self._finish_sb()
                elif b == IAC:                    # escaped 0xFF inside payload
                    self._sb.append(IAC)
                    self._state = _SB
                    if len(self._sb) > MAX_SB_BYTES:
                        self._abandon_sb()
                else:
                    # Malformed (IAC followed by something else inside an
                    # SB): treat as the end of the subnegotiation.
                    self._abandon_sb()
        return bytes(out)

    def _abandon_sb(self):
        self._sb = bytearray()
        self._state = _NORMAL

    def _finish_sb(self):
        payload = bytes(self._sb)
        self._sb = bytearray()
        self._state = _NORMAL
        if len(payload) >= 5 and payload[0] == NAWS and self.on_naws:
            cols = (payload[1] << 8) | payload[2]
            rows = (payload[3] << 8) | payload[4]
            if cols > 0 and rows > 0:
                try:
                    self.on_naws(cols, rows)
                except Exception:
                    pass


def escape_iac(data):
    """Escape literal 0xFF bytes for sending to a telnet peer."""
    return data.replace(b'\xff', b'\xff\xff') if b'\xff' in data else data


def door_input_decoder(session, on_naws=None):
    """Return a ``bytes -> bytes`` decoder for this caller, or None.

    None means "pass the caller's bytes through untouched": that is the
    case for every transport except real telnet.
    """
    if not getattr(session, 'telnet_input', False):
        return None
    # Continue from the stale-input drain's parser state, so an IAC
    # sequence it cut in half isn't passed to the door as typed bytes.
    flt = getattr(session, '_telnet_filter_carry', None)
    if isinstance(flt, TelnetInputFilter):
        try:
            del session._telnet_filter_carry
        except AttributeError:
            pass
        flt.on_naws = on_naws
    else:
        flt = TelnetInputFilter(on_naws=on_naws)
    return flt.feed
