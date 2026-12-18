# anetbbs/web/web_terminal.py
"""
Browser-based terminal — xterm.js front-end, socketio back-end.

The SysOp selects disabled, this BBS only, or this BBS plus external
servers. Only external mode lets a web user choose a TCP destination
(optionally TLS-wrapped); local mode pins a server-selected Telnet
destination. No native client is required. Telnet option negotiation
(BINARY, SGA, ECHO, TTYPE, NAWS) is handled here, server-side, by
web/telnet_client.py; a "raw" mode skips it for plain TCP services.
There is no SSH implementation. Everything screen-related (CP437,
sixel, SyncTERM/CTerm graphics, scrollback) lives in the browser
client, static/js/anetterm/.

Architecture:
    Browser <—socketio—> Flask process <—TCP—> Remote BBS

Each browser tab gets its own outbound TCP socket; bytes flow both ways
through the socketio namespace `/term`.
"""
import logging
import os
import socket
import ssl as ssl_module
import threading

from flask import Blueprint, render_template, request, current_app, abort, session
from flask_login import login_required, current_user
from flask_socketio import emit

from ..core.net_safety import resolve_safe_destination as _resolve_safe_destination_impl
from ..web_terminal_policy import web_terminal_mode, local_destination
from .telnet_client import TelnetNegotiator, escape_iac


logger = logging.getLogger(__name__)

term_bp = Blueprint('web_terminal', __name__, url_prefix='/terminal')


@term_bp.before_request
def _terminal_feature_gate():
    if web_terminal_mode(current_app.config) == 'off':
        abort(404)


# Per-socketio-sid outbound terminal state
_sessions = {}
_lock = threading.RLock()


def _own_service_ports():
    """This BBS's own telnet/SSH/rlogin ports -- the only ports this
    feature is allowed to reach on loopback, matching its documented
    intended use (dialing into our own terminal service from the
    browser). Any OTHER loopback/private-network port is refused."""
    ports = set()
    for env_name, default in (('TELNET_PORT', '2233'),
                               ('SSH_PORT', '2234'),
                               ('RLOGIN_PORT', '513')):
        try:
            ports.add(int(os.environ.get(env_name, default)))
        except (TypeError, ValueError):
            pass
    return ports


_DEFAULT_BLOCKED_PORTS = {25, 465, 587, 110, 143, 993, 995, 53, 111, 135, 137, 138,
                          139, 445, 1433, 1521, 2049, 3306, 5432, 6379, 11211, 27017}


def _blocked_ports():
    raw = os.environ.get('WEB_TERMINAL_BLOCKED_PORTS')
    if raw is None:
        return _DEFAULT_BLOCKED_PORTS
    out = set()
    for part in raw.split(','):
        part = part.strip()
        if part.isdigit():
            out.add(int(part))
    return out


def _resolve_safe_destination(host, port):
    """SSRF guard: this feature (see module docstring) deliberately lets
    a logged-in user connect to ANY *external* host:port -- that's the
    whole point, it's a browser telnet client for dialing other BBSes.
    Without a check here, though, the exact same code path lets any
    logged-in user (not just admins) point the server at internal
    infrastructure instead: other hosts on a private LAN, other
    containers on the same Docker network, or a cloud metadata endpoint
    (169.254.169.254) -- turning this into an authenticated SSRF/port-
    scanning primitive. Rejects private/link-local/reserved/multicast
    destinations, with a narrow exception for loopback on one of this
    BBS's own service ports.

    Thin wrapper around the shared core.net_safety implementation
    (extracted this audit round so RSS's feed-URL and sixel-image
    fetches can share the exact same validation instead of each
    maintaining their own copy) -- this module keeps its own loopback-
    exception behavior via own_ports=_own_service_ports.

    Returns (family, sockaddr, None) on success, or
    (None, None, error_message) on rejection.
    """
    return _resolve_safe_destination_impl(host, port, own_ports=_own_service_ports)


class _TermSession:
    """One browser tab's terminal — spawned greenthread reads from the
    outbound socket and forwards bytes to the user via socketio."""

    # Largest single term_input payload accepted. Keystrokes and the
    # terminal's own query replies are tiny; this only stops one event
    # from pushing an unbounded blob at the remote host.
    MAX_INPUT = 65536

    def __init__(self, sid, host, port, use_ssl=False, telnet=True, local_only=False):
        self.sid = sid
        self.host = host
        self.port = port
        self.use_ssl = use_ssl
        self.local_only = local_only
        self.sock = None
        self.connected = False
        self.telnet = TelnetNegotiator() if telnet else None
        self._send_lock = threading.Lock()
        self._state_lock = threading.Lock()
        self._closed = False

    def _send(self, raw):
        sock = self.sock
        if sock is None or not raw:
            return
        with self._send_lock:
            sock.sendall(raw)

    def open(self):
        # _resolve_safe_destination() (see its own docstring) is the
        # SSRF guard -- resolves once and hands back the exact address
        # to connect to, so this doesn't re-resolve self.host itself
        # (which would reopen a DNS-rebinding gap between the check
        # and the connect).
        sock = None
        published = opened = False
        try:
            with self._state_lock:
                if self._closed:
                    return False
            if self.local_only:
                # The SysOp chose this port, never the browser. Preserve the shared
                # address checks, permitting only this configured port on loopback.
                family, sockaddr, error = _resolve_safe_destination_impl(
                    self.host, self.port, own_ports=lambda: {self.port})
            else:
                family, sockaddr, error = _resolve_safe_destination(self.host, self.port)
            if error:
                self._emit('term_error', {'message': error})
                return False
            sock = socket.socket(family, socket.SOCK_STREAM)
            sock.settimeout(15)
            if self.use_ssl:
                ctx = ssl_module.create_default_context()
                # Many BBSes use self-signed certs; relax verification.
                ctx.check_hostname = False
                ctx.verify_mode = ssl_module.CERT_NONE
                sock = ctx.wrap_socket(sock, server_hostname=self.host,
                                       do_handshake_on_connect=False)
            # Publish the final transport before either blocking operation.
            # close() must also cancel a connect/handshake still in progress.
            with self._state_lock:
                if self._closed:
                    return False
                self.sock = sock
                published = True
            sock.connect(sockaddr)
            if self.use_ssl:
                sock.do_handshake()
            with self._state_lock:
                if self._closed:
                    return False
                self.connected = opened = True
            return True
        except (OSError, EOFError) as exc:
            self._emit('term_error', {'message': f'Connect failed: {exc}'})
            return False
        except (AttributeError, ValueError):
            # SSL shutdown can clear its internal wrapper before a racing
            # handshake resumes. Only suppress this for our own cancellation.
            with self._state_lock:
                if not self._closed:
                    raise
            return False
        finally:
            if not opened:
                self.close()
                if sock is not None and not published:
                    self._close_socket(sock)

    def write(self, data):
        if self.sock is None or not self.connected:
            return
        if isinstance(data, str):
            # The screen side decodes CP437, so keystrokes and pastes go
            # out as CP437 too (a pasted box-drawing character becomes
            # its single CP437 byte, not three UTF-8 bytes).
            data = data[:self.MAX_INPUT].encode('cp437', errors='replace')
        else:
            data = bytes(data[:self.MAX_INPUT])
        if self.telnet is not None:
            data = escape_iac(data)
        try:
            self._send(data)
        except (OSError, EOFError) as exc:
            self._emit('term_error', {'message': f'Write failed: {exc}'})
            self.close()

    def close(self):
        with self._state_lock:
            # Irreversible: a replaced/cancelled open must never resurrect.
            self._closed = True
            sock = self.sock
            self.connected = False
            self.sock = None
        if sock is not None:
            self._close_socket(sock)

    @staticmethod
    def _close_socket(sock):
        # epoll can discard readiness when an FD is closed immediately after
        # shutdown. Retire Eventlet's waiters while this FD still belongs to
        # us, before it can be reused. notify_close() is a no-op in its hub;
        # mark_as_reopened() invalidates registrations and queues IOClosed.
        # GreenSocket and GreenSSLSocket use different trampoline methods.
        try:
            if (hasattr(sock, '_trampoline')
                    or hasattr(sock, '_call_trampolining')):
                from eventlet.hubs import get_hub
                fd = sock.fileno()
                if fd >= 0:
                    get_hub().mark_as_reopened(fd)
        finally:
            # Always close physically, even if hub invalidation fails. No
            # state/registry lock is held while waking pending I/O.
            try:
                sock.shutdown(socket.SHUT_RDWR)
            except OSError:
                pass
            try:
                sock.close()
            except OSError:
                pass

    def run(self):
        """Read loop — push everything we receive back to the browser as
        UTF-8 (browser side decodes / xterm.js writes it raw).

        Uses a recv timeout so we can interleave server→browser keepalive
        events when the remote BBS is idle. `socket.timeout` distinguishes
        idle-timeout from remote-close: timeout = continue, b'' = remote
        sent FIN, exception = error."""
        sock = self.sock
        try:
            if sock is not None:
                sock.settimeout(20)
        except OSError:
            pass

        import time as _time
        last_keepalive = _time.monotonic()

        try:
            while self.connected:
                sock = self.sock  # snapshot so close()-racing can't None it mid-call
                if sock is None:
                    break
                try:
                    chunk = sock.recv(4096)
                except socket.timeout:
                    chunk = None  # idle — fall through to keepalive
                except (OSError, EOFError):
                    break
                if chunk is not None:
                    if not chunk:
                        break  # remote closed cleanly
                    if self.telnet is not None:
                        echo_before = self.telnet.server_echo
                        chunk, reply = self.telnet.feed(chunk)
                        if reply:
                            try:
                                self._send(reply)
                            except (OSError, EOFError):
                                break
                        if self.telnet.server_echo != echo_before:
                            self._emit('term_echo',
                                       {'server_echo': self.telnet.server_echo})
                        if not chunk:
                            continue
                    try:
                        text = chunk.decode('cp437', errors='replace')
                    except Exception:
                        text = chunk.decode('utf-8', errors='replace')
                    self._emit('term_output', {'data': text})
                now = _time.monotonic()
                if now - last_keepalive >= 20:
                    self._emit('term_keepalive', {'t': now})
                    last_keepalive = now
        finally:
            self.close()
            with _lock:
                # Real gap found in a security/performance audit: a
                # blind pop(self.sid) here can clobber a NEWER session
                # that has since replaced this one at the same sid --
                # e.g. two term_open events racing for the same sid
                # (a rapid reconnect racing a slow-connecting prior
                # open) each create their own _TermSession and each
                # eventually run() to completion; whichever's finally
                # block runs LAST would otherwise evict the dict entry
                # regardless of which session is actually current.
                # Only remove the entry if it still points at THIS
                # session.
                if _sessions.get(self.sid) is self:
                    self._emit('term_disconnected', {})
                    _sessions.pop(self.sid, None)

    def _emit(self, event, payload):
        from ..web_app import socketio
        # Enqueue only while still the owner. A late reader/error must not
        # send output or a disconnected notice for its replacement.
        with _lock:
            if _sessions.get(self.sid) is self:
                socketio.emit(event, payload, to=self.sid, namespace='/term')


@term_bp.route('/')
@login_required
def index():
    """xterm.js terminal page. Defaults to localhost:2233 (our telnet).

    Accepts optional ?host=&port= query params to pre-fill the form
    with a specific destination -- added so the ANetBBS Enhanced
    Client (a JSON-only protocol with no raw-byte terminal passthrough,
    see anetbbs/features/dialout.py) can link here for dial-out instead
    of trying to proxy arbitrary remote-BBS ANSI through its own
    protocol. Still just pre-fills the form; the user clicks Connect
    themselves -- no auto-connect, and this page's own @login_required
    (a separate Flask-Login web session from the terminal-protocols
    process's BBSSession) still applies, so a user who isn't also
    logged into the web UI in that browser hits a login prompt first.
    """
    mode = web_terminal_mode(current_app.config)
    if mode == 'local':
        return render_template('terminal/index.html', terminal_mode=mode)
    # `or`, not a get() default: update.sh adds .env.example's empty
    # BBS_PUBLIC_HOST= to existing installs, and an empty value must
    # still fall back to localhost.
    default_host = (os.environ.get('BBS_PUBLIC_HOST') or '').strip() or 'localhost'
    default_port = int(os.environ.get('TELNET_PORT', '2233'))
    req_host = (request.args.get('host') or '').strip()
    if req_host:
        default_host = req_host
    req_port = request.args.get('port', '').strip()
    if req_port:
        try:
            default_port = int(req_port)
        except ValueError:
            pass
    return render_template('terminal/index.html',
                           terminal_mode=mode,
                           default_host=default_host,
                           default_port=default_port)


def register_socketio_handlers(socketio):
    @socketio.on('connect', namespace='/term')
    def on_connect():
        if web_terminal_mode(current_app.config) == 'off':
            return False
        if not getattr(current_user, 'is_authenticated', False):
            return False
        # /terminal/ establishes this signed browser-session key before the
        # handshake. Never allow a terminal that logout/kick cannot identify.
        key = session.get('presence_session_key')
        if not isinstance(key, str) or not key:
            return False

    @socketio.on('disconnect', namespace='/term')
    def on_disconnect():
        sid = request.sid
        with _lock:
            sess = _sessions.pop(sid, None)
        if sess:
            sess.close()

    @socketio.on('term_open', namespace='/term')
    def on_open(data):
        mode = web_terminal_mode(current_app.config)
        if mode == 'off':
            return False
        if not getattr(current_user, 'is_authenticated', False):
            return False
        sid = request.sid
        if mode == 'local':
            # No client-supplied host, port, TLS or raw-TCP flag is consulted.
            try:
                host, port = local_destination(current_app.config)
            except (TypeError, ValueError):
                return False
            use_ssl, telnet = False, True
        else:
            if not isinstance(data, dict):
                return False
            host = data.get('host') or 'localhost'
            if not isinstance(host, str):
                return False
            host = host.strip()
            try:
                port = int(data.get('port') or 23)
            except (TypeError, ValueError):
                return False
            use_ssl = bool(data.get('use_ssl'))
            telnet = (data.get('protocol') or 'telnet') != 'raw'
        # A BBS terminal, not a general TCP relay (audit L-7): refuse mail,
        # database, and other well-known service ports. Sysops can widen or
        # narrow this with WEB_TERMINAL_BLOCKED_PORTS.
        if not (1 <= port <= 65535) or port in _blocked_ports():
            emit('term_error', {'message': f'Port {port} is not allowed for the web terminal.'})
            return False
        sess = _TermSession(sid, host, port, use_ssl, telnet=telnet,
                            local_only=mode == 'local')
        with _lock:
            if not socketio.server.manager.is_connected(sid, '/term'):
                return
            existing = _sessions.get(sid)
            # Reserve before any connect can yield: every pending transport
            # must be reachable by replacement, term_close and revocation.
            _sessions[sid] = sess
        started = False
        try:
            if existing:
                existing.close()
            if not sess.open():
                return
            with _lock:
                if (_sessions.get(sid) is not sess or not sess.connected
                        or not socketio.server.manager.is_connected(sid, '/term')):
                    return
                sess._emit('term_connected', {
                    'host': host, 'port': port, 'use_ssl': use_ssl,
                    'protocol': 'telnet' if telnet else 'raw'})
            socketio.start_background_task(sess.run)
            started = True
        finally:
            if not started:
                sess.close()
                with _lock:
                    if _sessions.get(sid) is sess:
                        # The previous reader's disconnect was suppressed
                        # when we replaced it. Finish this attempt's UI state.
                        sess._emit('term_disconnected', {})
                        _sessions.pop(sid, None)

    @socketio.on('term_input', namespace='/term')
    def on_input(data):
        sid = request.sid
        with _lock:
            sess = _sessions.get(sid)
        if not sess:
            return
        payload = data.get('data') if isinstance(data, dict) else None
        if isinstance(payload, str) and payload:
            sess.write(payload)

    @socketio.on('term_close', namespace='/term')
    def on_close():
        sid = request.sid
        with _lock:
            sess = _sessions.pop(sid, None)
            if sess:
                # Enqueue before a new open can take ownership of this SID.
                emit('term_disconnected', {})
        if sess:
            sess.close()
