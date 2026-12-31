# core/rlogin_server.py
"""
RFC 1282 rlogin server for ANetBBS.

rlogin is inherently insecure (no encryption). This server is disabled by
default (RLOGIN_ENABLED=false). Enable only on trusted networks.

Protocol summary (RFC 1282):
  1. Client connects and sends a NUL-terminated string: "<client-user>\0<server-user>\0<terminal/speed>\0"
  2. Server acknowledges with a single NUL byte.
  3. Normal bidirectional data flow follows.

Game-server-style connections (Synchronet-compatible; see
anetbbs/games/rlogin_bridge.py's own outbound client, which already
speaks this exact convention to Jerry's A-Net Game Server): the same
three handshake fields carry a different meaning than plain RFC 1282
rlogin. client-user-name = PASSWORD, server-user-name = BBS USERNAME
(same field RFC 1282 already uses for this), and terminal/speed may be
'xtrn=<slug>/<speed>' instead of a bare terminal type, requesting a
direct launch straight into that door -- the connection hangs up when
the door exits, exactly like a real Synchronet rlogin game-server
target. A plain interactive rlogin client (no xtrn=, client-user-name
holding the caller's own local OS username rather than a BBS password)
still works normally: the one silent auto-login attempt just fails and
falls through to an interactive password prompt, the same fallback
ssh_server.py already relies on for SSH.
"""
import asyncio
import os
import logging

from .session import BBSSession
from .stopping import end_sessions

logger = logging.getLogger(__name__)

# Wall-clock cap on completing the rlogin handshake (the 3 NUL-terminated
# strings) -- see handle_connection()'s own comment on the slowloris-style
# gap this closes. A real client sends its whole header in one flight
# immediately on connect; 15s is generous slack for a slow/lossy link,
# not a realistic legitimate wait.
_HANDSHAKE_TIMEOUT_SEC = 15

# Warning printed to stderr at startup when rlogin is enabled
_RLOGIN_WARNING = (
    'WARNING: rlogin server is enabled. '
    'rlogin provides NO encryption and is inherently insecure. '
    'Only enable on trusted, firewalled networks.'
)


_MAX_CONNECTIONS = int(os.environ.get('RLOGIN_MAX_CONNECTIONS', '64'))
_MAX_PER_IP = int(os.environ.get('RLOGIN_MAX_CONNECTIONS_PER_IP', '8'))

class RloginServer:
    """Asyncio-based rlogin BBS server."""

    def __init__(self, config):
        self.config = config
        self.server = None
        self._shutdown_event = asyncio.Event()
        self.active_connections = set()

    async def handle_connection(self, reader, writer):
        addr = writer.get_extra_info('peername')
        # DEBUG, not INFO, at raw accept -- the SCC's own health-check
        # prober (anetbbs/web/control.py's _probe_tcp_uncached) hits this
        # port every ~5s from 127.0.0.1 with a bare connect-then-close and
        # no handshake data at all, which used to look IDENTICAL to a real
        # client at INFO level: "rlogin connection from ... / rlogin
        # connection closed for ..." with nothing in between. A sysop
        # reported this live as what looked like a sustained, unbannable
        # attack (no real external IP, because there genuinely isn't
        # one -- it's the BBS's own loopback health check). Real client
        # activity still gets its own INFO line once the handshake
        # actually completes below.
        logger.debug('rlogin connection from %s', addr)
        # Connection caps (audit N-10): every accepted connection holds a
        # session and gets a password attempt.
        ip = addr[0] if isinstance(addr, tuple) and addr else ''
        per_ip = sum(1 for w in self.active_connections
                     if (w.get_extra_info('peername') or ('',))[0] == ip)
        if (len(self.active_connections) >= _MAX_CONNECTIONS
                or (ip and per_ip >= _MAX_PER_IP)):
            logger.warning('rlogin connection from %s refused: connection cap', ip)
            try:
                writer.close()
            except Exception:
                pass
            return
        self.active_connections.add(writer)
        handshake_ok = False

        try:
            # rlogin handshake: read until three NUL-terminated strings.
            # Real gap found in a security/performance audit, sibling to
            # the size cap right above in _read_rlogin_header(): that cap
            # bounds total BYTES but not WALL-CLOCK TIME -- a client that
            # opens the connection, sends the leading NUL, and then just
            # never sends anything else (or trickles one byte every few
            # minutes) parks this coroutine on `await reader.read(256)`
            # forever. Each such connection holds a live socket fd + an
            # entry in self.active_connections indefinitely, with no cap
            # anywhere on how many an attacker can open at once -- a
            # classic slowloris-style resource-exhaustion DoS against an
            # unauthenticated, internet-facing listener. finger_server.py
            # already wraps its own pre-auth read the same way; mirrored
            # here.
            header = await asyncio.wait_for(
                _read_rlogin_header(reader), timeout=_HANDSHAKE_TIMEOUT_SEC)
            logger.debug('rlogin header from %s: %s', addr, header)
            handshake_ok = True
            logger.info('rlogin session started for %s (login as %r)',
                       addr, header.get('server_user'))

            # Send the acknowledgement NUL byte. Timeout-wrapped for
            # consistency with the rest of this handshake, even though
            # a single byte essentially never blocks on a fresh
            # connection's socket buffer -- found/flagged in a
            # follow-up audit sweep of every raw drain() call site in
            # the codebase. Caught by the same except asyncio.
            # TimeoutError below as the handshake read already is.
            writer.write(b'\x00')
            await asyncio.wait_for(writer.drain(), timeout=_HANDSHAKE_TIMEOUT_SEC)

            # The handshake's server_user is who the client wants to log in as;
            # client_user doubles as a password guess for a game-server-style
            # connection (see module docstring) -- BBSSession.login_screen()
            # already handles a wrong/absent guess by falling through to an
            # interactive prompt, so this is safe for plain rlogin clients too.
            xtrn_slug = _parse_xtrn_slug(header.get('terminal_speed', ''))
            session = BBSSession(reader, writer, self.config,
                                 prefill_username=header.get('server_user'),
                                 prefill_password=header.get('client_user'),
                                 direct_door_slug=xtrn_slug)
            await session.start()
        except asyncio.IncompleteReadError:
            logger.debug('rlogin connection from %s closed during handshake', addr)
        except asyncio.TimeoutError:
            logger.debug('rlogin connection from %s timed out during handshake', addr)
        except Exception as exc:
            logger.error('rlogin session error from %s: %s', addr, exc)
        finally:
            if not writer.is_closing():
                writer.close()
                try:
                    await writer.wait_closed()
                except Exception:
                    pass
            self.active_connections.discard(writer)
            if handshake_ok:
                logger.info('rlogin connection closed for %s', addr)
            else:
                logger.debug('rlogin connection closed for %s (no handshake)', addr)

    async def start(self):
        """Start the rlogin server and wait until shutdown."""
        import sys
        print(_RLOGIN_WARNING, file=sys.stderr, flush=True)
        logger.warning(_RLOGIN_WARNING)

        self.server = await asyncio.start_server(
            self.handle_connection,
            self.config.get('rlogin', {}).get('host', '0.0.0.0'),
            self.config.get('rlogin', {}).get('port', 513),
        )
        addr = self.server.sockets[0].getsockname()
        logger.info('rlogin server started on %s', addr)

        try:
            await self._shutdown_event.wait()
        finally:
            self.server.close()
            await self.close_all_connections()

    async def close_all_connections(self):
        await end_sessions(self.active_connections)

    def stop(self):
        if not self._shutdown_event.is_set():
            self._shutdown_event.set()
            if self.server:
                self.server.close()


def _parse_xtrn_slug(terminal_speed):
    """Extract a direct-door slug from an rlogin terminal/speed field
    formatted as 'xtrn=<slug>/<speed>' (or bare 'xtrn=<slug>') -- the
    same convention ANetBBS's own outbound rlogin_bridge.py already
    sends to Jerry's A-Net Game Server. Returns None for an ordinary
    terminal type like 'xterm/57600' or an empty/missing field."""
    if not terminal_speed:
        return None
    prefix = 'xtrn='
    if not terminal_speed.lower().startswith(prefix):
        return None
    slug = terminal_speed[len(prefix):].split('/', 1)[0].strip()
    return slug or None


async def _read_rlogin_header(reader):
    """
    Read the rlogin client header.

    Returns a dict with keys: client_user, server_user, terminal_speed.
    """
    # The very first byte from the client must be NUL (RFC 1282 §3)
    first = await reader.readexactly(1)
    if first != b'\x00':
        raise ValueError(f'Expected NUL, got {first!r}')

    # Real gap found in a full auth-security audit: this loop had no cap
    # on total accumulated size or iteration count -- a client that never
    # sends the 3 required NUL bytes could force unbounded buffer growth
    # (a DoS against this connection's memory) before IncompleteReadError/
    # EOF ever fires. A real rlogin header (two usernames + a terminal
    # speed string) is well under a few hundred bytes; 4096 is generous
    # headroom, not a realistic legitimate size.
    _MAX_HEADER_BYTES = 4096
    raw = b''
    while True:
        chunk = await reader.read(256)
        if not chunk:
            raise asyncio.IncompleteReadError(raw, None)
        raw += chunk
        if len(raw) > _MAX_HEADER_BYTES:
            raise ValueError(
                f'rlogin header exceeded {_MAX_HEADER_BYTES} bytes without '
                f'completing (missing NUL terminators?)')
        # We need three NUL-terminated strings
        parts = raw.split(b'\x00')
        if len(parts) >= 4:
            break

    client_user = parts[0].decode('ascii', errors='replace')
    server_user = parts[1].decode('ascii', errors='replace')
    terminal_speed = parts[2].decode('ascii', errors='replace')

    return {
        'client_user': client_user,
        'server_user': server_user,
        'terminal_speed': terminal_speed,
    }
