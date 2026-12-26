# anetbbs/features/dialout.py
"""
Dial-out gateway — telnet/SSH/rlogin OUT from a BBS session.

Lets a logged-in telnet/SSH/rlogin user open an outbound connection to
another BBS without leaving ANET. We proxy bytes in both directions until
either side closes or the user types the escape sequence (Ctrl+] then 'q').

Synchronet has the same idea — they call it 'dial-out' or 'gateway'.
"""
import asyncio
import logging
import os

from .ansi_ui import banner, footer, prompt as _prompt, FG, RESET, BOLD, write_menu_art


logger = logging.getLogger(__name__)

# Idle-read timeout for the REMOTE side of the dial-out bridge -- found
# missing in a follow-up audit. Only applied to remote_reader.read()
# (remote_to_user()), never to the user's own keystroke read
# (user_to_remote()) -- a legitimately idle user just reading the
# remote screen without typing is normal and must not be disconnected;
# same asymmetry door_runner.py's rlogin/telnet door bridges already
# use (idle_timeout on _output_pump() only, never _input_pump()). A
# remote BBS that stalls (network blip, remote busy/hung, or one that
# accepts the connection then simply never reads/writes without
# closing the socket) used to freeze the session permanently, since
# nothing ever unblocked remote_reader.read(). Same env var name
# convention as door_runner.py's DOOR_IDLE_TIMEOUT, kept separate
# since this is a different feature.
DIALOUT_IDLE_TIMEOUT = int(os.environ.get('DIALOUT_IDLE_TIMEOUT', '300'))


# Stock dial-out directory — minimal seed so the menu isn't empty on a fresh
# install. Sysop adds more (or removes A-Net Online) via /admin/dialout.
DEFAULT_DIRECTORY = [
    ('A-Net Online', 'bbs.a-net.online', 1337, 'telnet'),
]


class DialoutMenu:
    """Top-level menu — pick a destination from the directory or enter custom."""

    def __init__(self, session):
        self.session = session

    def _load_directory(self):
        """Pull directory from both PeerBbs (web BBS directory, Local tab)
        and DialoutDestination (legacy terminal-only entries), merged by
        hostname. PeerBbs entries come first; DialoutDestination fills any
        hostnames not already covered. Falls back to DEFAULT_DIRECTORY if
        both tables are empty or unavailable.

        All DB queries are wrapped in an explicit app_context() — the
        terminal runs outside gunicorn so there is no ambient Flask context."""
        try:
            from .. import models
            from ..models import db
            from .bbs_ui import _app
            results = []
            seen = set()

            with _app().app_context():
                # Discard any cached session so we always read the latest data
                # written by the web process — without this, scoped_session may
                # return stale rows from a previous transaction.
                db.session.remove()

                # Primary: approved+active PeerBbs rows (web /bbses/ admin)
                try:
                    peers = (models.PeerBbs.query
                             .filter_by(is_active=True, is_approved=True)
                             .order_by(models.PeerBbs.name).all())
                    for r in peers:
                        h = r.hostname.lower()
                        if h not in seen:
                            seen.add(h)
                            results.append((r.name, r.hostname,
                                            r.telnet_port or 23, 'telnet'))
                except Exception:
                    pass

                # Secondary: DialoutDestination for terminal-only entries
                try:
                    dests = (models.DialoutDestination.query
                             .filter_by(is_active=True)
                             .order_by(models.DialoutDestination.sort_order,
                                       models.DialoutDestination.name).all())
                    for r in dests:
                        h = r.hostname.lower()
                        if h not in seen:
                            seen.add(h)
                            results.append((r.name, r.hostname,
                                            r.port or 23,
                                            r.protocol or 'telnet'))
                except Exception:
                    pass

            if results:
                return results
        except Exception:
            pass
        return DEFAULT_DIRECTORY

    async def show_menu(self):
        while True:
            destinations = self._load_directory()
            if not await write_menu_art(self.session, 'dialout'):

                await self.session.write(banner('Dial Out - Visit Another BBS'))
                for i, (name, host, port, proto) in enumerate(destinations, 1):
                    line = f"  [{i:2d}] {name:<22} {host}:{port}  ({proto})"
                    line = line.replace(
                        f'[{i:2d}]',
                        f"{FG['yel']}{BOLD}[{i:2d}]{RESET}{FG['grn']}", 1)
                    await self.session.write(f"{FG['grn']}{line}{RESET}\r\n")
                await self.session.write(footer() + '\r\n')
                await self.session.write(
                    f"{FG['cyan']}  [C] Custom destination  [Q] Back{RESET}\r\n\r\n")
            choice = (await self.session.read_line(_prompt('Pick a BBS: '))
                      or '').strip().upper()
            if not choice or choice == 'Q':
                return
            if choice == 'C':
                await self._custom_destination()
                continue
            try:
                idx = int(choice) - 1
                if 0 <= idx < len(destinations):
                    name, host, port, proto = destinations[idx]
                    await self._connect(name, host, port, proto)
            except ValueError:
                await self.session.write(
                    f"\r\n{FG['red']}Invalid choice.{RESET}\r\n")

    async def _custom_destination(self):
        host = (await self.session.read_line('Hostname: ')).strip()
        if not host:
            return
        port_s = (await self.session.read_line('Port [23]: ')).strip()
        try:
            port = int(port_s) if port_s else 23
        except ValueError:
            await self.session.write('\r\nInvalid port.\r\n')
            return
        await self._connect(host, host, port, 'telnet')

    def _enhanced_terminal_link(self, host, port):
        """Builds a link to the web UI's real xterm.js browser terminal
        (web/web_terminal.py), pre-filled with this destination via its
        ?host=&port= query params. Same BBS_DOMAIN/WEB_PORT convention
        session.py's own "Ways to reach this BBS" screen already uses
        for its own web-UI links."""
        from urllib.parse import urlencode
        try:
            from .bbs_ui import _app
            cfg = _app().config
        except Exception:
            cfg = {}
        domain = (cfg.get('BBS_DOMAIN', '') or '').strip()
        web_port = cfg.get('WEB_PORT', 5000)
        base = f"https://{domain}/" if domain else f"http://<this-host>:{web_port}/"
        return f"{base}terminal/?{urlencode({'host': host, 'port': port})}"

    async def _connect(self, name, host, port, proto):
        # Dial-out proxies RAW bytes in both directions (see _proxy()'s
        # own docstring) -- CP437/ANSI/telnet-IAC bytes from the remote
        # BBS, written directly to self.session.writer, bypassing
        # session.write()'s normal mode-aware encoding entirely. The
        # ANetBBS Enhanced Client speaks a JSON-only protocol over that
        # same writer (see core/enhanced_server.py); raw bytes handed
        # to it aren't valid JSON, so the browser silently drops every
        # message (JSON.parse() throws, caught, ignored) -- "dial-out
        # does nothing" was the real symptom live. Full raw-terminal
        # passthrough over the JSON protocol is a real feature, not a
        # quick fix for THIS protocol -- but the web UI already has a
        # real xterm.js browser terminal (web/web_terminal.py, a raw
        # TCP bridge to any host:port, the same SSRF-guarded pattern
        # this module uses) that handles arbitrary remote-BBS ANSI
        # correctly with zero new code -- Jerry's own suggestion,
        # confirmed live. Link there instead of just refusing; the
        # link pre-fills host/port (?host=&port=) but the user still
        # clicks Connect themselves, and that page's own
        # @login_required is a SEPARATE Flask-Login web session from
        # this one -- a user not also logged into the web UI in the
        # same browser hits a login prompt first, a known wrinkle, not
        # a bug.
        if getattr(self.session, 'term_mode', None) == 'enhanced':
            web_url = self._enhanced_terminal_link(host, port)
            await self.session.write(
                f"\r\n{FG['red']}Dial-out isn't available directly in "
                f"the Enhanced Client{RESET} -- it proxies raw "
                "terminal bytes the JSON protocol can't carry.\r\n"
                f"{FG['grn']}Use the browser terminal instead:{RESET} "
                f"{web_url}\r\n")
            await self.session.read_line('Press Enter...')
            return
        # Real gap found in a security/performance audit: unlike every
        # other outbound-connect path in this codebase (web_terminal.py,
        # the RSS feed-URL/image fetches, finger.py, msp/client.py,
        # etc.), this one dialed `host` directly with no SSRF guard at
        # all -- and reaches every logged-in user by default (no
        # min_access override on the seeded menu item), not just admins.
        # Applied at this shared chokepoint (not just _custom_destination)
        # so it also covers sysop-configured directory entries, matching
        # net_safety.py's own stance that a reachable-via-compromised-
        # admin-session path still needs the guard. Resolve once, then
        # connect to the pinned literal address -- connecting by hostname
        # again here would reopen the DNS-rebinding TOCTOU gap the guard
        # exists to close.
        from ..core.net_safety import resolve_safe_destination
        # DNS lookup in a worker thread: a slow resolver must not freeze
        # every other session on this process.
        _family, sockaddr, ssrf_err = await asyncio.to_thread(
            resolve_safe_destination, host, port)
        if ssrf_err:
            await self.session.write(
                f"\r\n{FG['red']}Connect failed: {ssrf_err}{RESET}\r\n")
            await self.session.read_line('Press Enter...')
            return
        from ..core.text_safety import strip_untrusted_escapes as _su
        name, host = _su(name), _su(host)   # may come from remote fsxNet data (audit M-5)
        await self.session.write(
            f"\r\n{FG['cyan']}Connecting to {name} ({host}:{port}) - "
            f"Press Ctrl+] then Q to disconnect.{RESET}\r\n\r\n")
        try:
            reader, writer = await asyncio.wait_for(
                asyncio.open_connection(sockaddr[0], sockaddr[1]), timeout=15)
        except (OSError, asyncio.TimeoutError) as exc:
            await self.session.write(
                f"\r\n{FG['red']}Connect failed: {exc}{RESET}\r\n")
            await self.session.read_line('Press Enter...')
            return
        await self._proxy(reader, writer)
        try:
            writer.close()
            await writer.wait_closed()
        except Exception:
            pass

    async def _proxy(self, remote_reader, remote_writer):
        """Bidirectional byte pump between the local user and the remote
        BBS, with proper telnet protocol handling.

        Three problems the previous implementation had:

        1. Line-buffered user reads — `session.read_line()` blocked until
           Enter, so single-key prompts (bot-defense ESC, hotkey menus,
           game inputs) never made it to the remote. Now we read one
           raw byte at a time via `session.read_raw(1)`.
        2. No telnet IAC negotiation — remote BBS asks "do you support
           terminal type?" and gets no reply, so it falls back to a
           dumb-terminal mode with no ANSI. Now we run a minimal IAC
           state machine: announce WILL TTYPE / WILL NAWS / WILL BINARY,
           respond to peer DO/WILL queries, send our terminal type
           ("ANSI") on demand, and pass everything else through.
        3. Ctrl+] escape was declared but never wired. Now genuinely
           works: press Ctrl+], then 'Q' to disconnect, any other key
           to return to the session.

        Both ends speak CP437; we never decode/encode — just shuttle
        bytes and strip telnet protocol bytes from the remote-to-user
        direction so the user terminal doesn't see raw 0xff IACs.
        """
        from ..core.session import WRITE_DRAIN_TIMEOUT_SECONDS

        IAC, DO, DONT, WILL, WONT = 255, 253, 254, 251, 252
        SB, SE = 250, 240
        OPT_BINARY, OPT_ECHO, OPT_SGA, OPT_TTYPE, OPT_NAWS = 0, 1, 3, 24, 31
        ESCAPE_BYTE = 0x1d   # Ctrl+]

        stop = asyncio.Event()
        in_escape = False  # closure-local via nonlocal in user_to_remote

        async def _drain_remote():
            """Timeout-protected drain() for the REMOTE side's writer --
            found missing in a follow-up audit (asyncio's drain() has
            no built-in timeout; a remote that stops reading without
            closing the socket hung this forever). Raises
            ConnectionError on timeout so every existing `except
            (OSError, ConnectionError)` call site already handles it
            correctly with no further changes needed there."""
            try:
                await asyncio.wait_for(remote_writer.drain(),
                                       timeout=WRITE_DRAIN_TIMEOUT_SECONDS)
            except asyncio.TimeoutError as e:
                raise ConnectionError('remote dial-out peer stopped '
                                      'reading (drain timeout)') from e

        def _handle_option(cmd, opt):
            """Reply policy for IAC DO/DONT/WILL/WONT from the remote."""
            if cmd == DO:
                if opt in (OPT_TTYPE, OPT_NAWS, OPT_BINARY, OPT_SGA):
                    return bytes([IAC, WILL, opt])
                return bytes([IAC, WONT, opt])
            if cmd == WILL:
                if opt in (OPT_BINARY, OPT_SGA, OPT_ECHO):
                    return bytes([IAC, DO, opt])
                return bytes([IAC, DONT, opt])
            return b''

        def _handle_subnegotiation(sub):
            """IAC SB <opt> ... IAC SE — return our reply (if any)."""
            if not sub:
                return b''
            opt = sub[0]
            if opt == OPT_TTYPE and len(sub) >= 2 and sub[1] == 1:
                # SEND — respond with our terminal type.
                return (bytes([IAC, SB, OPT_TTYPE, 0])
                        + b'ANSI' + bytes([IAC, SE]))
            return b''

        # Up-front negotiation: announce what we support so the remote
        # BBS knows we're a real terminal and switches into ANSI mode.
        # Sent BEFORE the proxy threads start so it lands first.
        try:
            remote_writer.write(bytes([
                IAC, WILL, OPT_TTYPE,
                IAC, WILL, OPT_NAWS,
                IAC, WILL, OPT_BINARY,
                IAC, DO,   OPT_BINARY,
                IAC, DO,   OPT_SGA,
                IAC, DO,   OPT_ECHO,
            ]))
            # Volunteer our window size proactively — many BBSes use
            # NAWS to decide between 80- and 132-col layouts.
            remote_writer.write(
                bytes([IAC, SB, OPT_NAWS, 0, 80, 0, 24, IAC, SE]))
            await _drain_remote()
        except (OSError, ConnectionError):
            return

        async def remote_to_user():
            """Strip telnet IACs, forward the rest to the user's terminal."""
            state = 'data'      # 'data' / 'iac' / 'cmd' / 'sb'
            cmd_byte = 0
            sub_buf = bytearray()
            out = bytearray()
            try:
                while not stop.is_set():
                    try:
                        chunk = await asyncio.wait_for(
                            remote_reader.read(4096),
                            timeout=DIALOUT_IDLE_TIMEOUT)
                    except asyncio.TimeoutError:
                        break
                    if not chunk:
                        break
                    out.clear()
                    for b in chunk:
                        if state == 'data':
                            if b == IAC:
                                state = 'iac'
                            else:
                                out.append(b)
                        elif state == 'iac':
                            if b == IAC:
                                # Escaped 0xff in data stream
                                out.append(IAC)
                                state = 'data'
                            elif b in (DO, DONT, WILL, WONT):
                                cmd_byte = b
                                state = 'cmd'
                            elif b == SB:
                                sub_buf.clear()
                                state = 'sb'
                            else:
                                # Other 2-byte IAC commands (NOP/AYT/etc) — eat.
                                state = 'data'
                        elif state == 'cmd':
                            reply = _handle_option(cmd_byte, b)
                            if reply:
                                try:
                                    remote_writer.write(reply)
                                    await _drain_remote()
                                except (OSError, ConnectionError):
                                    return
                            state = 'data'
                        elif state == 'sb':
                            if b == IAC:
                                state = 'sb_iac'
                            else:
                                sub_buf.append(b)
                        elif state == 'sb_iac':
                            if b == SE:
                                reply = _handle_subnegotiation(bytes(sub_buf))
                                if reply:
                                    try:
                                        remote_writer.write(reply)
                                        await _drain_remote()
                                    except (OSError, ConnectionError):
                                        return
                                state = 'data'
                            else:
                                # Doubled IAC inside subnegotiation
                                sub_buf.append(IAC)
                                if b != IAC:
                                    sub_buf.append(b)
                                state = 'sb'
                    if out:
                        try:
                            self.session.writer.write(bytes(out))
                            await self.session._drain_protected()
                        except (OSError, ConnectionError):
                            break
            except (OSError, ConnectionError):
                pass
            finally:
                stop.set()

        async def user_to_remote():
            """Read raw bytes from the user, watch for Ctrl+] escape,
            pass everything else to the remote. Doubles any 0xff byte
            (rare from a real user but required by the telnet spec)."""
            nonlocal in_escape
            try:
                while not stop.is_set():
                    try:
                        data = await self.session.read_raw(1)
                    except AttributeError:
                        # Older session shim — fall back to single-char
                        # read off the reader directly.
                        data = await self.session.reader.read(1)
                    if not data:
                        break
                    byte = data[0] if isinstance(data, (bytes, bytearray)) else \
                           ord(data) if isinstance(data, str) and data else 0
                    if not byte:
                        continue

                    if in_escape:
                        in_escape = False
                        if byte in (ord('q'), ord('Q')):
                            break
                        # Anything else: silently return to the session.
                        continue

                    if byte == ESCAPE_BYTE:
                        in_escape = True
                        continue

                    try:
                        if byte == IAC:
                            remote_writer.write(bytes([IAC, IAC]))
                        else:
                            remote_writer.write(bytes([byte]))
                        await _drain_remote()
                    except (OSError, ConnectionError):
                        break
            except (OSError, ConnectionError):
                pass
            finally:
                stop.set()

        await asyncio.gather(remote_to_user(), user_to_remote(),
                             return_exceptions=True)
        await self.session.write(
            f"\r\n{FG['cyan']}[Returned to ANetBBS]{RESET}\r\n")
