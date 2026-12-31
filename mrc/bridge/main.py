"""
MRC Bridge WebSocket Server (aiohttp)

- Per-handle style (prefix/suffix/color) stored in BridgeDB profile
- Typing color persisted (local UI only)
- /me action: browser sends "* action"
  Bridge converts to: "|15* |13<nick> action|07"

PRIVACY + ROUTING (MRC-aware):
- True DMs delivered only to recipient + sender sessions
- CLIENT control packets delivered to sessions in that room
- NOTME join/part delivered to sessions in that room
- Room/public traffic delivered only to sessions in that room

- WebSocket keepalive: browser sends {"type":"ping"}; bridge replies {"type":"pong"}
- CTCP support via ctcp_echo_channel room
- room_changed emitted ONLY to the session that changed rooms
- handle_overhead and dm_overhead sent to client on join/style_updated
- Field7 never exceeds 140 chars (truncated server-side)
- Rate limiter only applies to actual user chat (send_message, server_cmd, direct_message)
  — NOT to join_room, leave_room, set_style, ping, pong
"""
import asyncio
import hashlib
import json
import logging
import os
import re
import ssl
import time
from collections import deque
from datetime import datetime
from pathlib import Path
from typing import Deque, Dict, Optional, Set, Tuple

import aiohttp
from aiohttp import web

from .db import BridgeDB
from .latency import LatencyTracker
from .mrc_protocol import MRCProtocol
from .bbs_auth import (InvalidBBSCookie, access_level_for_identifier, bind_bbs_cookie_auth,
                       handle_for_identifier, terminal_token_ok)

# MRC_BRIDGE_LOG_LEVEL=DEBUG enables full raw packet tracing (every
# outgoing send_packet() call and every incoming line, both directions,
# tagged "MRC RAW OUT"/"MRC RAW IN") -- deliberately NOT logged at the
# default INFO level, since that would mean every private chat message
# lands in plaintext in the server's own logs permanently. Meant to be
# switched on temporarily (systemd override or `MRC_BRIDGE_LOG_LEVEL=
# DEBUG python3 -m mrc.bridge.main`) to capture a full connect/
# identify/leave/rejoin transcript when static source/spec analysis
# alone isn't enough to root-cause a live wire-level issue.
_LOG_LEVEL = os.environ.get("MRC_BRIDGE_LOG_LEVEL", "INFO").upper()
# Written from a background thread (anetbbs/log_queue.py): a stalled
# disk or journald must not freeze the bridge, or its WebSocket
# heartbeats go unanswered and every client is dropped.
from anetbbs import log_queue as _log_queue  # noqa: E402
_log_queue.install([logging.StreamHandler()], level=_LOG_LEVEL,
                   fmt="%(asctime)s - %(name)s - %(levelname)s - %(message)s")
logger = logging.getLogger("mrc_bridge")
# basicConfig() is a no-op if the root logger already has a handler
# (e.g. aiohttp or something else configured logging first under
# systemd) -- setting the level directly on this logger is what
# actually guarantees MRC_BRIDGE_LOG_LEVEL=DEBUG takes effect
# regardless of import order.
logger.setLevel(_LOG_LEVEL)

_BRIDGE_DIR = Path(__file__).parent


def _ws_close_reason(ws) -> str:
    """Why a WebSocket ended, for the log: its close code, and the error
    if there was one (e.g. no answer to the heartbeat ping)."""
    parts = [f"close code {ws.close_code}"]
    try:
        exc = ws.exception()
    except Exception:
        exc = None
    if exc is not None:
        parts.append(f"{type(exc).__name__}: {exc}")
    return ", ".join(parts)


def _int_or_zero(value) -> int:
    try:
        return max(0, int(value))
    except (TypeError, ValueError):
        return 0


def _term_size(cols, rows) -> str:
    """"80x24" for TERMSIZE, or "" when either value is missing or absurd."""
    c, r = _int_or_zero(cols), _int_or_zero(rows)
    if 1 <= c <= 1000 and 1 <= r <= 1000:
        return f"{c}x{r}"
    return ""


def _bridge_hash() -> str:
    """SHA256 hex digest of this bridge script, for CAPABILITIES."""
    try:
        return hashlib.sha256(Path(__file__).read_bytes()).hexdigest()
    except OSError:
        return ""
_WEB_DIR    = _BRIDGE_DIR.parent / "web"

MRC_MAX_MESSAGE_LEN = 140
BBS_AUTH_RECHECK_SECONDS = 5

# Longest style suffix (pipe codes included) a user can set, matching
# umrc-client's chatterNameSuffix (32 chars). Stored as plain JSON in
# the profile, so no fixed-width field depends on it. The style prefix
# stays at 16.
MRC_STYLE_SUFFIX_MAX_LEN = 32

# Minimum seconds between two chat packets from the same sender on
# their way to the hub (see _send_chat_packet). The hub's flood control
# discards a chat line that arrives too soon after the same sender's
# previous one -- found live with umrc-client, where 0.5s between
# chunks lost lines, and later with ANetBBS's own clients at 0.6s.
# 0.75s matches umrc-client's own chunk spacing, and the chunk delay
# ANetBBS's own clients use (anetbbs/features/mrc_chat.py
# WIRE_CHUNK_DELAY, mrc/web/index.html and
# anetbbs/templates/mrc/index.html WIRE_CHUNK_DELAY_MS).
MRC_CHAT_PACKET_SPACING = 0.75
# When stopping: how long each step waits for the other end (a client's
# goodbye, the hub closing) before the connection is simply cut.
CLOSE_WAIT_SECONDS = 2.0

# Real gap found in a security review: handle_mrc_tcp_connection's
# newline-delimited read loop (new this session, for native
# umrc-client support) had no cap on how large its buffer could grow
# while waiting for a '\n' -- the exact "unbounded buffer / no size
# cap on a receive loop waiting for a line terminator" bug class
# already fixed elsewhere in this codebase (BinkP, the web/terminal
# IRC clients, QWK, and this same bridge's own
# MRCConnection.receive_loop to the upstream hub), just missed here.
# A real MRC packet is small (MRC_MAX_MESSAGE_LEN=140 for the message
# field alone, plus a handful of short additional fields) -- this cap
# is generous headroom above that, not a tight fit. Loopback-only by
# default (mrc_tcp_listen_host), but the feature explicitly documents
# an opt-in to 0.0.0.0 for remote umrc-client connections, at which
# point an uncapped buffer here would be a remote memory DoS.
MRC_TCP_MAX_LINE_BYTES = 8192
# Found in a follow-up audit: the public /mrcws WebSocket endpoint built
# below had no explicit max_msg_size, so it fell back to aiohttp's own
# 4 MiB default -- 16x every sibling cap already chosen in this exact
# service (this raw-TCP listener's 8 KiB above; the terminal MRC
# client's own outbound leg to this same bridge, 262144). At the MRC_WS_MAX_CONNECTIONS global cap that's a real
# amplification (up to ~1 GiB of simultaneous in-flight oversized
# frames) versus the deliberately small caps used everywhere else.
MRC_WS_MAX_MSG_BYTES = 262144
# Found missing in a follow-up audit: unlike anetbbs/ftp/server.py
# (max_cons=256, max_cons_per_ip=8), this listener tracked every
# accepted connection in self.mrc_tcp_clients with no ceiling at all --
# before a single byte of the MRC handshake is even read. Same
# loopback-by-default/opt-in-to-0.0.0.0 caveat as MRC_TCP_MAX_LINE_
# BYTES above: once a sysop opts into remote umrc-client access, a
# single remote host opening many concurrent connections (no auth gate
# before the connection is counted) had no sysop-configurable ceiling
# to fall back on. Mirrors the FTP server's own convention/values.
MRC_TCP_MAX_CONNECTIONS = 256
MRC_TCP_MAX_CONNECTIONS_PER_IP = 8
# Found missing in the same follow-up audit as MRC_TCP_MAX_CONNECTIONS
# above: that fix only covered the raw-TCP listener. handle_websocket()
# -- the /mrcws path every web MRC user and the terminal MRC door both
# go through -- had the identical unbounded self.websockets tracking
# gap. This path is reached by any authenticated BBS session (not
# pre-auth; /mrcws sits behind nginx's auth_request), but it's also
# the one shared multiplexer carrying every web/terminal user's chat
# traffic, so unbounded concurrent connections from one account can
# still exhaust the bridge process for everyone on that transport.
MRC_WS_MAX_CONNECTIONS = 256
MRC_WS_MAX_CONNECTIONS_PER_IP = 8


def _find_config_path(explicit: Optional[str] = None) -> str:
    if explicit:
        return explicit
    local = _BRIDGE_DIR / "config.json"
    if local.exists():
        return str(local)
    example = _BRIDGE_DIR / "config.example.json"
    if example.exists():
        logger.warning(
            "No mrc/bridge/config.json: using config.example.json, so this "
            "BBS joins MRC under the example's placeholder name. Create "
            "config.json (the installer writes one) with your BBS's details.")
        return str(example)
    raise FileNotFoundError(f"No config.json or config.example.json found in {_BRIDGE_DIR}")


def _load_config(explicit: Optional[str] = None) -> dict:
    path = _find_config_path(explicit)
    # utf-8-sig: Windows editors (PowerShell 5.1, older Notepad) save UTF-8
    # with a byte-order mark, which json.load() refuses.
    with open(path, "r", encoding="utf-8-sig") as f:
        return json.load(f)


def _redact_command_for_logs(cmd: str) -> str:
    return MRCProtocol.redact_command_for_logs(cmd)


def _format_template(tpl: str, **kwargs) -> str:
    out = tpl or ""
    for k, v in kwargs.items():
        out = out.replace("{" + k + "}", str(v))
    return out


def _resolve_message_template(sess: dict, tpl_key: str, global_default: str,
                              handle: str, extra: str = "") -> str:
    """Per-user enter/leave message template (see BridgeApp._session_prefs),
    falling back to the install-wide default when the user hasn't set
    their own. `extra`, if given (e.g. an explicit /quit message),
    is appended in parens -- matches the reference MRC client's
    "Name has left chat (message)" convention."""
    tpl = (sess.get(tpl_key) or "").strip() or global_default
    msg = _format_template(tpl, handle=handle)
    if extra:
        msg = f"{msg} ({extra})"
    return _truncate_wire_message(msg)


def _dm_wrapper_prefix(sender_display: str) -> str:
    """Return only the prefix portion of a DM wrapper (everything before the message text)."""
    return f"|15* |08(|15{sender_display.strip()}|08/|14DirectMsg|08) |07"


def _sanitize_no_tilde(s: str, max_len: int) -> str:
    return (s or "").replace("~", "")[:max_len]


def _clamp_tz_offset(value) -> int:
    """Minutes-from-UTC client display offset, clamped to the real range
    of UTC offsets in use (UTC-12 .. UTC+14) so a bad client payload can't
    push every rendered timestamp off into nonsense."""
    try:
        v = int(value)
    except (TypeError, ValueError):
        return 0
    return max(-720, min(840, v))


def _parse_userlist_text(msg: str) -> list:
    """Parse a `USERLIST:user1,user2@site,...` reply into a plain nick
    list. Wire format confirmed by two independent working parsers
    already in production against a real hub: the web client's
    tryParseUserListFromServerMessage (anetbbs/static/mrc/client.js/
    index.html) and the terminal client's own USERLIST:/CHATTERS:
    handling (anetbbs/features/mrc_chat.py) -- comma-separated, no
    whitespace, optional "@site" suffix per entry."""
    if ":" not in msg:
        return []
    raw = msg.split(":", 1)[1].strip()
    seen = set()
    users = []
    for entry in raw.split(","):
        nick = entry.split("@", 1)[0].strip()
        if nick and nick not in seen:
            seen.add(nick)
            users.append(nick)
    return users


def _parse_umrc_stats_reply(msg: str):
    """Parse a hub `STATS:` reply for the umrc-client stats-file
    feature (BridgeApp._write_mrc_stats_file()). Confirmed directly
    against a real hub reply captured live (2026-09-21, debug wire
    trace): `STATS:176 14 50 2 172 34.4` -- space-separated, and
    umrc-client's own source (main.c) only ever reads the first 4
    fields (`gBBSes = atoi(stat[0])`, then rooms/users/activity),
    same order as its file-based read. The trailing 2 fields (a
    latency-looking float, an unidentified integer) are read by
    nothing in umrc-client's own source -- ignored here too, same as
    the client itself ignores them.

    An initial attempt at this feature tried to approximate these
    numbers locally from USERLIST reply data this bridge already
    receives -- wrong approach, confirmed wrong live: the real hub's
    USERLIST replies on this network never include the optional
    "@site" suffix _parse_userlist_text's own docstring describes, so
    a locally-computed "distinct BBS" count would always read 0
    regardless of the real number connected, and even a fully-working
    per-user site tally would only ever cover users in rooms this
    specific BBS's own sessions have joined -- nowhere close to a
    network-wide count (confirmed live: an actual STATS reply showed
    176 BBSes against roughly 17 users visible in this bridge's own
    single joined room). The hub already knows the real network-wide
    figures; relaying its own reply is both simpler and correct where
    local computation structurally could not be.
    """
    if ":" not in msg:
        return None
    raw = msg.split(":", 1)[1].strip()
    parts = raw.split()
    if len(parts) < 4:
        return None

    def _to_int(s):
        try:
            return int(float(s))
        except (TypeError, ValueError):
            return 0

    return tuple(_to_int(p) for p in parts[:4])


def _norm_pipe_color(code: str) -> str:
    c = (code or "").strip()
    if len(c) == 1 and c.isdigit():
        c = "0" + c
    if len(c) == 2 and c.isdigit():
        n = int(c)
        if 0 <= n <= 15:
            return f"{n:02d}"
    return "07"


def _casefold(s: str) -> str:
    return (s or "").strip().casefold()


_PIPE_CODE_RE = re.compile(r'\|\d{2}')


def _strip_pipe_codes(s: str) -> str:
    """Strip MRC |NN pipe-color codes. The hub decorates its own notice
    text with these (e.g. "welcome back |10StingRay|07") -- confirmed
    live via a real capture -- so any text pulled out of a server
    notice for comparison against a plain stored value (a handle, a
    room name, ...) needs this first or it will never match."""
    return _PIPE_CODE_RE.sub('', s or '')


def _local_time_hhmm() -> str:
    return datetime.now().strftime("%m/%d/%y %H:%M")


def _ctcp_room_from_config(config: dict) -> str:
    return (config.get("ctcp_echo_channel") or "ctcp_echo_channel").strip() or "ctcp_echo_channel"


def _parse_ctcp_payload(body: str) -> Optional[Tuple[str, str]]:
    b = (body or "").strip()
    if not b.startswith("[CTCP] "):
        return None
    rest = b[len("[CTCP] "):].strip()
    if not rest:
        return None
    parts = rest.split(None, 1)
    if len(parts) != 2:
        return None
    from_user = parts[0].strip()
    data      = parts[1].strip()
    if not from_user or not data:
        return None
    return from_user, data


def _ctcp_build_reply(cmd: str, bbs_name: str = "ANetBBS") -> str:
    raw = (cmd or "").strip()
    parts = raw.split(None, 1)
    c = (parts[0] if parts else "").upper()
    rest = (parts[1] if len(parts) > 1 else "").strip()

    if c == "VERSION":
        # Identify ourselves with bbs_name + our version so peers querying
        # us can see who they're talking to, rather than a generic blob.
        return f"VERSION {bbs_name} (ANetBBS MRC Bridge v1.4[sr])"
    if c == "TIME":
        return f"TIME {_local_time_hhmm()}"
    if c == "PING":
        return f"PING {rest}".rstrip()
    if c == "CLIENTINFO":
        return "CLIENTINFO VERSION TIME PING CLIENTINFO"
    return f"{c} Unsupported CTCP command"


def _truncate_wire_message(body: str, max_len: int = MRC_MAX_MESSAGE_LEN) -> str:
    b = body or ""
    return b if len(b) <= max_len else b[:max_len]


def _split_long_message(text: str, cap: int = MRC_MAX_MESSAGE_LEN,
                        repeat_prefix: str = '') -> list:
    """Split outgoing chat text into multiple wire-safe chunks (each
    <= cap chars, INCLUDING repeat_prefix on every chunk) instead of
    _truncate_wire_message()'s hard cut-and-discard. Real bug this
    fixes (github.com/codefenix-dev/uMRC issue #27): a native
    umrc-client connection sent a message that, once past this
    bridge's wire budget, had its tail silently dropped with zero
    indication anything was lost -- whole sentences vanished. uMRC's
    own chunking not lining up with this bridge's exact overhead math
    is a real, separate bug in a different project; this bridge
    should never discard content a client sent regardless of how
    (im)perfectly that client pre-chunked, so the fix belongs here,
    not in every client that might ever connect.

    Same word-boundary-aware splitting algorithm as
    anetbbs/features/mrc_chat.py's own _split_for_wire() (a different
    service/module -- ported standalone rather than imported across
    the mrc/ <-> anetbbs/ boundary, matching this codebase's existing
    self-contained-per-file convention for small shared helpers)."""
    text = (text or '').rstrip('\r\n')
    if not text:
        return []
    budget = max(1, cap - len(repeat_prefix))
    if len(text) <= budget:
        return [repeat_prefix + text]
    inner = max(1, budget - 8)          # reserve "(99/99) " tag
    words = text.split(' ')
    chunks, cur = [], ''
    for w in words:
        while len(w) > inner:
            if cur:
                chunks.append(cur); cur = ''
            chunks.append(w[:inner]); w = w[inner:]
        if not cur:
            cur = w
        elif len(cur) + 1 + len(w) <= inner:
            cur += ' ' + w
        else:
            chunks.append(cur); cur = w
    if cur:
        chunks.append(cur)
    if len(chunks) <= 1:
        return [repeat_prefix + c for c in chunks]
    t = len(chunks)
    return [f'{repeat_prefix}({i+1}/{t}) {c}' for i, c in enumerate(chunks)]


# umrc-client (github.com/codefenix-dev/uMRC, umrc-client/main.c)
# builds every outgoing chat line as <prefix><typed text>, where the
# typed text gets the full 140 chars on its own and the prefix is
# re-prepended to every chunk (sendChatMessage()). The prefix is built
# in a char prefix[80] buffer with snprintf, so it can never exceed 79
# chars -- e.g. a fully-decorated styled name: 1-char prefix symbol +
# up-to-35-char name + up-to-32-char suffix (pipe codes included) +
# five pipe color codes. Anything longer is not a real uMRC prefix.
_UMRC_PREFIX_MAX_LEN = 79
_PIPE_COLOR_RE = re.compile(r'\|[0-9]{2}')
_UMRC_PREFIX_RE = re.compile(r'^\S+ (?:\|[0-9]{2})*')
# Fixed prefix templates umrc-client's processUserCommand() uses for
# /me, /t /msg /r (DirectMsg), and /b (Broadcast).
_UMRC_FIXED_PREFIXES = (
    "|15* |13{nick} ",
    "|15* |08(|15{nick}|08/|14DirectMsg|08) |07",
    "|15* |08(|15{nick}|08/|14Broadcast|08) |07",
)


def _umrc_display_prefix(message: str, nick: str) -> str:
    """Return the prefix umrc-client embedded at the start of `message`,
    or '' if it doesn't start with a recognizable one.

    Plain chat is "<styled name> <text color><typed text>", e.g.
    "|12|16@|11|16Winzlo|09{|14Down|09-|14Lo|09} |14This is ..."
    (main.c's gDisplayChatterName + " |NN"), recognized when the first
    space-delimited token, with pipe color codes stripped, contains the
    sender's nick. Pipe color codes immediately after that space belong
    to the prefix too, so a continuation chunk keeps the sender's text
    color. /me, DirectMsg, and Broadcast lines use the fixed templates
    in _UMRC_FIXED_PREFIXES.

    This is a heuristic: ordinary text from a non-uMRC client on the
    raw TCP listener whose first word happens to contain the sender's
    nick would also be read as a prefix, giving that line up to 79
    extra chars before it splits. Impact is low -- the listener exists
    for umrc-client connections, and the hub accepts lines well past
    the nominal 140 (uMRC's own lines run up to 79 + 140)."""
    msg = message or ''
    if not nick:
        return ''
    for tpl in _UMRC_FIXED_PREFIXES:
        fixed = tpl.format(nick=nick)
        if msg[:len(fixed)].lower() == fixed.lower():
            return msg[:len(fixed)]
    m = _UMRC_PREFIX_RE.match(msg)
    if not m:
        return ''
    prefix = m.group(0)
    if len(prefix) > _UMRC_PREFIX_MAX_LEN:
        return ''
    head = _PIPE_COLOR_RE.sub('', prefix.split(' ', 1)[0])
    return prefix if nick.lower() in head.lower() else ''


_LEADING_PIPE_COLOR_RE = re.compile(r'^\|[0-9]{2}')


def _leading_pipe_color(text: str) -> str:
    """Return the one pipe color code at the very start of `text`
    (e.g. "|14" from "|14hello"), or '' if it doesn't start with one.
    Only one: ANetBBS's clients prepend a single typing color, so any
    further code right after it was typed by the user and counts."""
    m = _LEADING_PIPE_COLOR_RE.match(text or '')
    return m.group(0) if m else ''


_MIN_BACKGROUND_LOOP_INTERVAL = 5.0


def _safe_loop_interval(config: dict, key: str, default: float) -> float:
    """Read a `while True: await asyncio.sleep(interval)` background
    loop's interval out of config, clamped to a sane floor.

    Real gap found in a security/performance audit: keepalive_loop(),
    _periodic_userlist_refresh(), and _periodic_stats_refresh() below
    all read their interval straight from config with no lower bound at
    all -- an accidental "0" (or a negative value) in mrc/bridge/
    config.json turns a `while True:` loop with an
    `await asyncio.sleep(interval)` at the bottom into a busy loop with
    no real delay, hammering the upstream MRC hub with IAMHERE/USERLIST/
    STATS packets as fast as the event loop can cycle -- plausibly
    exactly the kind of flood that gets an IP rate-limited by the hub's
    own abuse protection, the same failure mode _reconnect_loop() above
    goes to considerable lengths to avoid triggering via its own
    exponential backoff. A misconfigured near-zero interval is a
    realistic typo (e.g. a sysop copying a millisecond-scoped value like
    join_packet_delay_ms's convention into a *_seconds field by
    mistake), not just a theoretical input.
    """
    try:
        interval = float(config.get(key, default))
    except (TypeError, ValueError):
        interval = default
    return max(_MIN_BACKGROUND_LOOP_INTERVAL, interval)


class MRCConnection:
    def __init__(self, config: dict, status_callback=None, latency_callback=None):
        self.config           = config
        self.status_callback  = status_callback
        self.latency_callback = latency_callback

        self.reader: Optional[asyncio.StreamReader] = None
        self.writer: Optional[asyncio.StreamWriter] = None
        self.connected  = False
        self._closing   = False

        self._rx_buf            = b""
        self._send_queue: Deque[str] = deque()
        self._send_queue_max    = int(self.config.get("mrc_send_queue_max", 500))
        # Real gap found in a security/performance audit (same mechanism as
        # ANetBBS's own v1.0.87 session write-hang fix): a bare drain() on
        # this single shared upstream hub connection has no timeout on
        # asyncio's StreamWriter, so a hub that stops reading (network
        # stall, hub-side bug) without actually closing the socket parks
        # whichever coroutine is sending -- and every packet from every
        # locally connected user funnels through this one connection.
        # Every drain() below is already inside an `except Exception:`
        # that requeues the packet and reconnects, so bounding the wait is
        # the entire fix -- no new control flow needed.
        self._drain_timeout_seconds = float(
            self.config.get("mrc_drain_timeout_seconds", 30))

        self._reconnector_task: Optional[asyncio.Task] = None
        self._io_task:          Optional[asyncio.Task] = None

        self.message_callbacks = []
        self._latency = LatencyTracker(int(self.config.get("mrc_latency_registry_max", 200)))

    @property
    def latency_ms(self) -> Optional[float]:
        return self._latency.latency_ms

    async def start(self):
        self._closing = False
        if not self._reconnector_task or self._reconnector_task.done():
            self._reconnector_task = asyncio.create_task(self._reconnect_loop())

    async def stop(self):
        self._closing = True
        for t in (self._reconnector_task, self._io_task):
            if t:
                t.cancel()
        # Graceful shutdown notice, matching the reference multiplexer's
        # own send_shutdown() on exit -- lets the hub clean up our side
        # immediately (release the connection slot, drop any per-user
        # room state) instead of waiting out its own dead-peer timeout.
        # Best-effort: if the write itself fails because the socket is
        # already gone, disconnect() right after still runs regardless.
        if self.connected and self.writer:
            try:
                pkt = MRCProtocol.create_control_command(
                    "SHUTDOWN", bbs=self.config.get("bridge_bbs", ""))
                self.writer.write(pkt.encode())
                await asyncio.wait_for(self.writer.drain(),
                                        timeout=self._drain_timeout_seconds)
            except Exception:
                pass
        await self.disconnect()

    async def _set_connected(self, value: bool):
        if self.connected == value:
            return
        self.connected = value
        if self.status_callback:
            await self.status_callback("upstream_connected" if value else "upstream_disconnected")

    async def connect(self) -> bool:
        host      = self.config["mrc_host"]
        port      = int(self.config["mrc_port"])
        use_ssl   = bool(self.config.get("use_ssl", False))
        timeout_s = float(self.config.get("mrc_connect_timeout_seconds", 5))

        logger.info(f"Connecting to MRC server {host}:{port} (SSL: {use_ssl})")

        ssl_context = None
        if use_ssl:
            ssl_context = ssl.create_default_context()
            ssl_context.check_hostname = False
            ssl_context.verify_mode    = ssl.CERT_NONE

        try:
            coro = asyncio.open_connection(host, port, ssl=ssl_context)
            self.reader, self.writer = await asyncio.wait_for(coro, timeout=timeout_s)

            hs = MRCProtocol.create_handshake(self.config["bridge_bbs"], self.config.get("platform_info", ""))
            self.writer.write(hs.encode())
            await asyncio.wait_for(self.writer.drain(),
                                    timeout=self._drain_timeout_seconds)

            # Real gap found live (2026-09-22): the "upstream_connected"
            # notification -- which triggers _rejoin_all_sessions(),
            # sending a real IAMHERE+NEWROOM for every handle that was
            # previously in a room -- used to fire here, BEFORE our own
            # INFO*/IMALIVE/CAPABILITIES announcements below and before
            # receive_loop() even started listening. Confirmed live: a
            # real reference umrc-bridge on a different install
            # survives its own restarts without ever needing a fresh
            # /identify (real MRC Trust genuinely does last the
            # documented ~30 days there), while this bridge demanded
            # /identify on close to every reconnect. The rejoin's own
            # NEWROOM for a given handle was racing the hub's own
            # per-connection setup of which BBS this connection even
            # is -- sent before the hub had any CAPABILITIES/BBSMETA/
            # INFO* from us to resolve "Handle + BBS Name + BBS IP
            # Address" (the documented MRC Trust key) against, so it
            # fell back to demanding a fresh identify essentially every
            # time, not because Trust had actually expired.
            #
            # Like uMRC's bridge, wait for the hub's HELLO before
            # announcing this BBS (INFO*, IMALIVE, CAPABILITIES). The
            # receive loop starts first so HELLO can be seen. If no HELLO
            # arrives within mrc_hello_timeout_seconds the announcements
            # go out anyway. self.connected stays False until they are
            # sent, so keepalive/rejoin packets can't race ahead of them
            # (anything sent meanwhile is queued and flushed below).
            self._hello = asyncio.Event()
            if not self._io_task or self._io_task.done():
                self._io_task = asyncio.create_task(self.receive_loop())
            hello_wait = asyncio.ensure_future(self._hello.wait())
            try:
                await asyncio.wait(
                    {hello_wait, self._io_task},
                    timeout=float(self.config.get("mrc_hello_timeout_seconds", 10)),
                    return_when=asyncio.FIRST_COMPLETED)
            finally:
                hello_wait.cancel()
            if self._io_task.done() or not self.writer:
                raise ConnectionError("hub closed the connection before HELLO")
            if not self._hello.is_set():
                logger.warning("No HELLO from the MRC hub; announcing this BBS anyway")

            self.connected = True
            logger.info("Connected to MRC server")

            await self.send_info_fields()
            await self.send_imalive()
            await self.send_capabilities()

            if self.status_callback:
                await self.status_callback("upstream_connected")

            await self._flush_queue()
            return True
        except Exception as e:
            logger.error(f"Failed to connect to MRC server: {e}")
            await self._set_connected(False)
            await self.disconnect()
            return False

    async def _reconnect_loop(self):
        delay        = float(self.config.get("mrc_reconnect_initial_delay", 1))
        max_delay    = float(self.config.get("mrc_reconnect_max_delay", 30))
        # Real bug found live against a real hub: a connection that
        # succeeds at the TCP/TLS + handshake level but gets reset
        # almost immediately afterward (e.g. a hub's own flood
        # protection reacting to reconnects coming too fast) was being
        # treated as a full success -- connect() returns True as soon
        # as the handshake packet is sent, before the concurrent
        # receive_loop() task (which is what actually notices the
        # reset) has any say in the matter. The backoff delay was reset
        # to its floor on every single cycle regardless, so the bridge
        # kept hammering the hub at a flat ~1-per-second cadence
        # forever with no growing backoff at all -- plausibly the exact
        # kind of traffic that gets an IP rate-limited by a hub's own
        # abuse protection in the first place, turning one bad
        # connection into a self-perpetuating one. A connection that
        # drops before staying up for a minimum stable duration now
        # counts as a failed cycle -- same real sleep+backoff-growth as
        # an outright failed connect() call -- instead of silently
        # falling through to the flat per-second heartbeat retry.
        stable_after = float(self.config.get("mrc_reconnect_stable_seconds", 10))
        connected_since = None

        while not self._closing:
            if not self.connected:
                if connected_since is not None:
                    stayed_up = time.monotonic() - connected_since
                    connected_since = None
                    if stayed_up < stable_after:
                        await asyncio.sleep(delay)
                        delay = min(max_delay, delay * 2)
                        continue
                    delay = float(self.config.get("mrc_reconnect_initial_delay", 1))
                ok = await self.connect()
                if not ok:
                    await asyncio.sleep(delay)
                    delay = min(max_delay, delay * 2)
                    continue
                connected_since = time.monotonic()
            await asyncio.sleep(1)

    async def send_capabilities(self):
        """CLIENT~bbs~hash~SERVER~~~CAPABILITIES:list~, as uMRC's bridge
        sends it after HELLO. The list is the configured capabilities
        plus what uMRC's bridge always reports: SSL when the hub link is
        TLS, GOODBYE (the hub may say GOODBYE before closing) and
        USERROOM (handled in _on_upstream_packet)."""
        caps = [str(c).strip() for c in (self.config.get("capabilities") or []) if str(c).strip()]
        if self.config.get("use_ssl", True):
            caps.append("SSL")
        caps += ["GOODBYE", "USERROOM"]
        seen, ordered = set(), []
        for c in caps:
            if c.upper() not in seen:
                seen.add(c.upper())
                ordered.append(c)
        cmd = "CAPABILITIES:" + " ".join(ordered)
        # Spec: hash is the SHA256 of the multiplexer. uMRC's bridge
        # sends the hash of its own executable; this sends the bridge
        # script's.
        pkt = MRCProtocol.create_packet(
            "CLIENT", self.config["bridge_bbs"], _bridge_hash(), "SERVER",
            "", "", cmd)
        await self.send_packet(pkt)

    async def send_imalive(self):
        """CLIENT~bbs~pid~SERVER~~~IMALIVE:bbs~, sent once after HELLO
        (uMRC's bridge does the same) and again on every hub PING."""
        await self.send_packet(MRCProtocol.create_imalive(
            self.config["bridge_bbs"], pid=str(os.getpid()),
            bbsname=self.config["bridge_bbs"]))

    async def send_info_fields(self):
        """This BBS's website/telnet/ssh/sysop/description, which other
        clients show as "BBS info". Sent in uMRC's bridge order (WEB,
        TEL, SSH, SYS, DSC), in the spec's form
        CLIENT~bbs~~SERVER~ALL~msgext~INFOWEB: value~. uMRC leaves "ALL"
        and msgext empty; the hub was seen live dropping these packets
        when that field held anything but "ALL", so the proven form is
        kept. Pipe-color codes are kept; the hub and other clients show
        them. An unconfigured field is not sent."""
        bbs = self.config["bridge_bbs"]
        fields = (
            ("INFOWEB", self.config.get("bbs_website", "")),
            ("INFOTEL", self.config.get("bbs_telnet", "")),
            ("INFOSSH", self.config.get("bbs_ssh", "")),
            ("INFOSYS", self.config.get("bbs_sysop", "")),
            ("INFODSC", self.config.get("bbs_description", "")),
        )
        for prefix, value in fields:
            value = (value or "").strip()
            if not value:
                continue
            pkt = MRCProtocol.create_packet(
                "CLIENT", bbs, "", "SERVER", "ALL", str(time.time()),
                f"{prefix}: {value}")
            logger.info("MRC outgoing %s packet: %r", prefix, pkt)
            await self.send_packet(pkt)

    def _queue_packet(self, packet: str):
        if len(self._send_queue) >= self._send_queue_max:
            self._send_queue.popleft()
        self._send_queue.append(packet)

    async def _flush_queue(self):
        if not self.connected or not self.writer:
            return
        while self._send_queue:
            pkt = self._send_queue.popleft()
            try:
                self._latency.note_sent(pkt)
                self.writer.write(pkt.encode())
                await asyncio.wait_for(self.writer.drain(),
                                        timeout=self._drain_timeout_seconds)
            except Exception:
                self._send_queue.appendleft(pkt)
                await self._set_connected(False)
                await self.disconnect()
                return

    async def send_packet(self, packet: str):
        if not packet:
            return
        logger.debug("MRC RAW OUT: %r", MRCProtocol.redact_packet_for_logs(packet))
        if not self.connected or not self.writer:
            self._queue_packet(packet)
            return
        try:
            # Registered right at the point of actual transmission, not
            # earlier (e.g. not when merely queued above) -- otherwise a
            # packet stuck waiting for reconnect would inflate the next
            # real measurement with its queue-wait time.
            self._latency.note_sent(packet)
            self.writer.write(packet.encode())
            await asyncio.wait_for(self.writer.drain(),
                                    timeout=self._drain_timeout_seconds)
        except Exception:
            await self._set_connected(False)
            await self.disconnect()
            self._queue_packet(packet)

    @staticmethod
    def _looks_like_packet(line: str) -> bool:
        return bool(line) and line.count("~") >= 6

    async def receive_loop(self):
        self._rx_buf = b""
        while not self._closing and self.reader:
            try:
                chunk = await self.reader.read(4096)
                if not chunk:
                    logger.warning("Upstream connection closed by server")
                    await self._set_connected(False)
                    await self.disconnect()
                    break

                self._rx_buf += chunk
                while b"\n" in self._rx_buf:
                    raw, self._rx_buf = self._rx_buf.split(b"\n", 1)
                    line = raw.decode(errors="ignore").strip()
                    if not line:
                        continue
                    if not self._looks_like_packet(line):
                        logger.warning(f"Skipping non-packet line: {line!r}")
                        continue
                    logger.debug("MRC RAW IN: %r", MRCProtocol.redact_packet_for_logs(line))
                    await self._handle_packet(line)
            except asyncio.CancelledError:
                break
            except Exception as e:
                logger.error(f"Error receiving packet: {e}")
                await self._set_connected(False)
                await self.disconnect()
                break

    async def _handle_packet(self, line: str):
        # Checked against the raw line, independent of parse success --
        # matches the reference client's own deliver_mrc(), which checks
        # its registry before doing anything else with the packet.
        if self._latency.check_received(line) and self.latency_callback:
            await self.latency_callback(self._latency.latency_ms)

        try:
            parsed = MRCProtocol.parse_packet(line)
        except Exception as e:
            logger.error(f"Error parsing packet: {e}")
            return

        # Hub-pushed version-enforcement notices. Confirmed against the
        # reference Python multiplexer (mrc_client.py's deliver_mrc):
        # these arrive from_user=SERVER with no particular to_user, and
        # were never handled here at all -- they used to fall straight
        # through to message_callbacks and get broadcast into chat as
        # if they were regular room text. NEWUPDATE is informational
        # (a newer client exists); OLDVERSION means the hub has judged
        # our advertised platform_info too old and is about to drop
        # this connection -- log it loudly rather than let it become a
        # silent reconnect-every-few-seconds loop with zero diagnostic,
        # since every such reconnect starts a brand-new upstream
        # session and could plausibly look like "trust" lapsing far
        # more often than the real weeks-long window.
        if parsed.get("from_user") == "SERVER":
            top_msg = (parsed.get("message") or "").strip()
            if top_msg.upper().startswith("NEWUPDATE:"):
                logger.warning(
                    "MRC hub reports a newer client version is available: %s "
                    "(we advertise: %s)",
                    top_msg.split(":", 1)[1].strip() if ":" in top_msg else "",
                    self.config.get("platform_info", ""))
                return
            if top_msg.upper().startswith("OLDVERSION:"):
                logger.error(
                    "MRC hub says our advertised version (%s) is too old and "
                    "is disconnecting us -- hub wants: %s. The bridge will "
                    "keep retrying per its normal reconnect backoff, but the "
                    "hub will keep rejecting every attempt until "
                    "platform_info in mrc/bridge/config.json is updated. "
                    "This is a likely cause of chat trust seeming to lapse "
                    "far more often than expected -- every rejected "
                    "reconnect starts a brand-new upstream session.",
                    self.config.get("platform_info", ""),
                    top_msg.split(":", 1)[1].strip() if ":" in top_msg else "")
                return

        if parsed.get("from_user") == "SERVER":
            top_msg = (parsed.get("message") or "").strip().upper()
            if top_msg == "HELLO":
                # The hub's reply to our handshake; connect() waits for
                # it before announcing this BBS. Not shown to anyone.
                hello = getattr(self, "_hello", None)
                if hello is not None:
                    hello.set()
                return
            if top_msg == "GOODBYE":
                # The hub is closing this connection on purpose; the
                # reconnect loop takes over when the socket closes.
                logger.info("MRC hub said GOODBYE; it is closing the connection")
                return

        if parsed.get("from_user") == "SERVER" and parsed.get("to_user") == "CLIENT":
            msg = (parsed.get("message") or "").strip()
            if msg.upper() == "PING":
                # uMRC's bridge answers with the time in milliseconds.
                pkt = MRCProtocol.create_imalive(
                    self.config["bridge_bbs"],
                    pid=str(os.getpid()),
                    msg_ext=str(int(time.time() * 1000)),
                    bbsname=self.config["bridge_bbs"],
                )
                await self.send_packet(pkt)
                return
            if msg.upper().startswith("PONG"):
                return

        for cb in self.message_callbacks:
            await cb(parsed)

    def add_message_callback(self, cb):
        self.message_callbacks.append(cb)

    async def disconnect(self):
        if self.writer:
            try:
                self.writer.close()
                await asyncio.wait_for(self.writer.wait_closed(), CLOSE_WAIT_SECONDS)
            except asyncio.TimeoutError:        # a hub that no longer answers
                self.writer.transport.abort()
            except Exception:
                pass
        self.writer = None
        self.reader = None
        await self._set_connected(False)
        logger.info("Disconnected from MRC server")


class BridgeApp:
    _stopping = False       # set once the bridge has been told to stop

    def __init__(self, config_path: Optional[str] = None):
        self.config_path = config_path
        self.config      = _load_config(config_path)

        # Real gap found live (2026-09-21): config.json has always
        # accepted a "log_level" key (install.sh's wizard writes it,
        # config.example.json documents it) but NOTHING ever read it
        # -- the module-level logger above is set once, at import
        # time, purely from the MRC_BRIDGE_LOG_LEVEL environment
        # variable. A sysop editing "log_level" in config.json (the
        # only place this setting is documented/visible) and
        # restarting saw zero effect, with no error or indication why
        # -- confirmed live trying to capture a debug wire trace. The
        # env var remains available for a one-off override with no
        # file edit (its own docstring above already covers that
        # use case) and takes precedence if explicitly set; otherwise
        # config.json's own value now actually applies.
        if "MRC_BRIDGE_LOG_LEVEL" not in os.environ:
            configured_level = str(self.config.get("log_level") or "").strip().upper()
            valid_levels = ("DEBUG", "INFO", "WARNING", "ERROR", "CRITICAL")
            if configured_level in valid_levels:
                logger.setLevel(configured_level)
            elif configured_level:
                logger.warning(
                    f"config.json log_level {configured_level!r} is not "
                    f"one of {valid_levels} -- ignoring, level unchanged.")

        data_dir = self.config.get("data_dir", str(_BRIDGE_DIR / "data"))
        self.db  = BridgeDB(data_dir)
        # See BridgeDB.discard_stale_sessions()'s own docstring -- a
        # session persisted by a PREVIOUS bridge process can never be
        # live in this one; this BridgeApp construction is the one
        # place that's unconditionally true, so it's the right (and
        # only) place to call this, not BridgeDB.__init__ itself.
        self.db.discard_stale_sessions()

        self.websockets:   Dict[int, web.WebSocketResponse] = {}
        self.rate_limiter: Dict[int, float]                 = {}
        # Per sender (casefolded nick): a FIFO lock and the monotonic time
        # their last chat packet went to the hub -- see _send_chat_packet.
        self._chat_send_locks: Dict[str, asyncio.Lock] = {}
        self._last_chat_sent: Dict[str, float] = {}
        # Real caller IP per WebSocket connection, keyed by ws_id --
        # populated in handle_websocket() at accept time (for the web
        # client, from the incoming HTTP request, honoring nginx's
        # X-Forwarded-For since /mrcws is reverse-proxied) and possibly
        # overridden per-session by an explicit "ip" field in the
        # join_room message (for the terminal client, whose WebSocket
        # connection to this bridge always originates from localhost --
        # ws://127.0.0.1:8080 -- so the bridge has no way to observe the
        # real caller's IP itself for that path; the terminal door has
        # to tell us). See _handle_join_room and the real bug this
        # closes: sess["remote_ip"] was read in two places
        # (_send_join_payloads) but never written ANYWHERE, so the
        # USERIP: packet the reference client sends on every join was
        # never sent at all, for any user, on either client -- if the
        # hub uses USERIP to recognize a returning already-identified
        # connection, this would force a fresh /identify on every single
        # join with no way around it.
        self._ws_remote_ip: Dict[int, str] = {}
        # Per-connection identity (audit N-4): the only handle a
        # cookie-authenticated browser may use, and which connections are
        # trusted local terminal clients (allowed to name the caller's IP).
        self._ws_allowed_handle: Dict[int, str] = {}
        self._ws_trusted_terminal: set = set()

        # Raw-TCP counterpart of self.websockets/_ws_remote_ip above --
        # lets a real umrc-client (github.com/codefenix-dev/uMRC) connect
        # directly to THIS bridge instead of the separate umrc-bridge
        # daemon, with zero changes to uMRC itself. Same id()-keyed,
        # str(id())-as-db-key convention as the WebSocket path; see
        # handle_mrc_tcp_connection.
        self.mrc_tcp_clients:    Dict[int, asyncio.StreamWriter] = {}
        self._mrc_tcp_remote_ip: Dict[int, str] = {}
        self.mrc_tcp_enabled     = bool(self.config.get("mrc_tcp_enabled", False))
        self.mrc_tcp_listen_host = self.config.get("mrc_tcp_listen_host", "127.0.0.1")
        self.mrc_tcp_listen_port = int(self.config.get("mrc_tcp_listen_port", 5010))
        self._mrc_tcp_server = None
        # Same reasoning/default as MRCConnection's own
        # _drain_timeout_seconds (the upstream hub connection) --
        # found missing here during the same live testing session
        # that found the upstream gap: _send_mrc_tcp_payload()'s
        # writer.drain() had no timeout either, on a *downstream*
        # write to a directly-connected umrc-client. Same underlying
        # mechanism as ANetBBS core's own v1.0.87 session write-hang
        # fix -- a umrc-client that stopped reading without actually
        # closing its socket would hang whichever coroutine tried to
        # send it something next, with no timeout and no recovery.
        self._mrc_tcp_write_timeout_seconds = float(
            self.config.get("mrc_drain_timeout_seconds", 30))

        # umrc-client's own main-menu screen (main.c) reads a small
        # stats file at startup -- normally written by the separate
        # umrc-bridge daemon this bridge replaces, in ITS OWN install
        # directory, so there's no single predictable path to default
        # to here; a sysop running umrc-client sets this to that
        # door's own directory + whatever filename its binary expects
        # (confirm the exact name/case with e.g. `strings
        # umrc-client | grep -i stats` -- it's an OpenDoors-era door,
        # case matters on a Linux filesystem even though DOS/Windows
        # never cared). Empty (default) disables this entirely -- no
        # file is written, matching mrc_tcp_enabled's own opt-in
        # stance. See _parse_umrc_stats_reply()/_write_mrc_stats_file()
        # for the format and where these 4 numbers actually come from.
        self.mrc_stats_file_path = (self.config.get("mrc_stats_file_path") or "").strip()
        # (bbses, rooms, users, activity) from the most recent hub
        # STATS: reply this bridge has seen -- see
        # _parse_umrc_stats_reply()'s docstring for why this is
        # relayed from the hub directly rather than computed locally.
        # (0, 0, 0, 0) until the first reply arrives (requested
        # periodically by _periodic_stats_refresh(), already existing
        # code -- this feature only adds the parsing/caching of its
        # reply, not the request itself).
        self._last_umrc_stats = (0, 0, 0, 0)

        # See _send_join_payloads' own comment at the BANNERS request
        # for the real gap this closes -- BANNER: replies carry no
        # room/session scoping from the hub at all, so this tracks
        # who's actually expecting one right now (nick + a short
        # deadline) so _on_upstream_packet can route it to just them
        # instead of broadcasting every join's banners to everyone
        # already in chat.
        self._pending_banner_nick  = None
        self._pending_banner_until = 0.0

        # Default False: verified against the real reference client
        # (anetmrc_v1.3.9/src/helper_protocol.c) -- it sends NEWROOM and
        # joins the room unconditionally right after the handshake,
        # never waiting on identify; /identify is purely optional
        # ("MRC Trust" for a registered handle), never a requirement to
        # participate. This bridge's identify-gate defaulted to True
        # with no documented way to discover or disable it (not even in
        # config.example.json), silently blocking every caller on every
        # install from chatting at all -- including unregistered/casual
        # handles, which the real network lets chat freely -- until they
        # identified with a registered account. Reported live as "I
        # still have to identify every single time" / "blocked from
        # chatting entirely until identified".
        self.identify_required_mode  = bool(self.config.get("identify_required_mode", False))
        self.post_identify_auto_join = bool(self.config.get("post_identify_auto_join", False))

        self.announce_join_part                = bool(self.config.get("announce_join_part", True))
        # Default False, pending real-hub re-verification -- see
        # _leave_room_and_cleanup's own comment for the full history.
        # Short version: an earlier LOGOFF send caused a real live
        # "please IDENTIFY" regression on the very next join, but used
        # a wire format that has since been found and fixed to not
        # match the documented spec (MRCProtocol.create_logoff() now
        # sends the correct "user~bbs~room~SERVER~msgext~room~LOGOFF~"
        # shape, with dedicated wire-format tests) -- that fix was
        # never reconnected to this call site to confirm it actually
        # resolves the original regression. This flag exists so that
        # can be verified against a real hub (leave, then immediately
        # try rejoining the same handle) without committing to the
        # behavior change until confirmed.
        self.send_logoff_on_leave              = bool(self.config.get("mrc_send_logoff_on_leave", True))
        self.request_banners_on_join           = bool(self.config.get("request_banners_on_join", True))
        self.request_motd_on_join              = bool(self.config.get("request_motd_on_join", True))
        self.userlist_refresh_on_server_events = bool(self.config.get("userlist_refresh_on_server_events", True))
        # Real gap found in a security/performance audit: dead attribute --
        # set here from config but never read anywhere else in this file.
        # keepalive_loop/_periodic_userlist_refresh/_periodic_stats_refresh
        # below each re-read their own interval straight from self.config
        # instead (correct place for a live-editable value), so this line
        # only ever misled a reader into thinking IT was the live control.

        self.join_packet_delay_ms = int(self.config.get("join_packet_delay_ms", 80))

        self.join_message_tpl = self.config.get("join_message", "|07- |11{handle} |03has arrived.")
        self.exit_message_tpl = self.config.get("exit_message", "|07- |12{handle} |04has left chat.")

        self.default_style_prefix = _sanitize_no_tilde(self.config.get("default_style_prefix", ""), 16)
        self.default_style_suffix = _sanitize_no_tilde(self.config.get("default_style_suffix", ""), MRC_STYLE_SUFFIX_MAX_LEN)
        self.default_style_color  = _norm_pipe_color(self.config.get("default_style_color", "07"))

        self.ctcp_room = MRCProtocol.norm_room(_ctcp_room_from_config(self.config))

        # mrc_backend: "native" (default) uses our own hand-rolled socket
        # client (MRCConnection) below. "mystic" instead supervises the
        # real vendored Mystic BBS multiplexer (mrc_client.py) as a
        # subprocess against a synthetic Mystic directory -- see
        # mystic_connection.py's module docstring. Either way, everything
        # below this point (session tracking, identify-gating, CTCP, DM
        # routing, userlist) is completely unchanged; only the transport
        # differs.
        backend = (self.config.get('mrc_backend') or 'native').strip().lower()
        if backend == 'mystic':
            from .mystic_connection import MysticMultiplexerConnection
            self.mrc = MysticMultiplexerConnection(
                self.config, status_callback=self._broadcast_bridge_status,
                latency_callback=self._broadcast_latency)
        else:
            self.mrc = MRCConnection(
                self.config, status_callback=self._broadcast_bridge_status,
                latency_callback=self._broadcast_latency)
        self.mrc.add_message_callback(self._on_upstream_packet)

        self.tasks = []
        self.ws_disconnect_grace_seconds      = float(self.config.get("ws_disconnect_grace_seconds", 12))
        self.pending_disconnects: Dict[str, asyncio.Task] = {}
        # Sessions rejoining the room they dropped out of within the grace
        # period: their join is not announced again.
        self._quiet_rejoins: Set[str] = set()

    # ------------------------------------------------------------------
    # Helpers
    # ------------------------------------------------------------------

    async def _sleep_delay(self):
        await asyncio.sleep(self.join_packet_delay_ms / 1000.0)

    def _session_effective_nick(self, sess: dict) -> str:
        return (sess.get("nick") or sess.get("handle") or "").strip()

    def _session_room(self, sess: dict) -> str:
        return MRCProtocol.norm_room(sess.get("room") or "lobby")

    def _session_style(self, sess: dict) -> dict:
        base = _norm_pipe_color(sess.get("style_color") or "07")
        return {
            "prefix":       (sess.get("style_prefix") or "").strip(),
            "suffix":       (sess.get("style_suffix") or "").strip(),
            "prefix_color": _norm_pipe_color(sess.get("style_prefix_color") or base),
            "handle_color": _norm_pipe_color(sess.get("style_handle_color") or base),
            "suffix_color": _norm_pipe_color(sess.get("style_suffix_color") or base),
            "typing_color": _norm_pipe_color(sess.get("typing_color") or "10"),
            "color":        base,
        }

    def _session_prefs(self, sess: dict) -> dict:
        """Chat preferences distinct from nick style (see _session_style) --
        kept as a separate request/response pair (set_prefs/prefs_updated,
        mirroring set_style/style_updated) rather than folded into style,
        since these are conceptually different settings groups, same as
        the reference MRC client's /SET splits fields into logical groups
        rather than one flat bag."""
        return {
            "twit_list":          list(sess.get("twit_list") or []),
            "twit_filter_enabled": bool(sess.get("twit_filter_enabled", True)),
            "broadcast_shield":   bool(sess.get("broadcast_shield", False)),
            "use_sound":          bool(sess.get("use_sound", True)),
            "ticker_enabled":     bool(sess.get("ticker_enabled", True)),
            "enter_msg_tpl":      (sess.get("enter_msg_tpl") or "").strip(),
            "leave_msg_tpl":      (sess.get("leave_msg_tpl") or "").strip(),
            "quit_msg":           (sess.get("quit_msg") or "").strip(),
            # Room a client should land in on its *next* connect -- purely
            # a client-applied hint (see mrc_chat.py's _apply_prefs
            # auto-/join-on-initial-join logic), same as tz_offset below;
            # the bridge itself always still honors whatever room a
            # join_room message explicitly asks for.
            "default_room":       (sess.get("default_room") or "").strip(),
            # '12' or '24' -- purely a client rendering hint, same as
            # tz_offset; the bridge never interprets it.
            "clock_format":       (sess.get("clock_format") or "24").strip(),
            # Minutes offset from UTC for client-side timestamp display
            # (e.g. -300 for US Eastern). Purely a client rendering hint --
            # the bridge never interprets it, only stores/echoes it, same
            # as the message templates above.
            "tz_offset":          _clamp_tz_offset(sess.get("tz_offset", 0)),
            # Terminal chrome/theme name (e.g. 'bitchx', '2leet4u') --
            # purely a client rendering hint, same as clock_format/
            # tz_offset above. The bridge doesn't know or care about the
            # set of valid names (that's the terminal client's
            # _TERM_PALETTES); it only stores/echoes whatever string the
            # client sends.
            "palette":            (sess.get("palette") or "").strip(),
        }

    def _session_display_handle(self, sess: dict) -> str:
        nick = self._session_effective_nick(sess)
        st   = self._session_style(sess)
        return f"|{st['prefix_color']}{st['prefix']}|{st['handle_color']}{nick}|{st['suffix_color']}{st['suffix']}|07"

    def _session_display_handle_wire_len(self, sess: dict) -> int:
        """
        Wire chars consumed by the styled display handle in a chat message.
        Field 7 = "{display_handle} {message}"  (+1 for the space separator).
        """
        return len(self._session_display_handle(sess)) + 1

    def _session_dm_overhead(self, sess: dict) -> int:
        """
        Wire chars consumed by the DM wrapper prefix.
        Field 7 = "{dm_wrapper_prefix}{message}" (wrapper already ends with a space).
        """
        return len(_dm_wrapper_prefix(self._session_display_handle(sess)))

    def _session_action_overhead(self, sess: dict) -> int:
        """
        Wire chars consumed by the /me action wrapper -- fixed |15/|13/|07
        colors, NOT the user's own style (see _handle_send_message's
        action branch). Field 7 = "|15* |13{nick} {action text}|07".
        Real gap this closes: neither client ever accounted for this
        wrapper at all when deciding how much of a /me action was safe
        to type -- they budgeted against the full 140-char wire limit
        with zero reservation, so any action text within ~12+len(nick)
        chars of that limit had its tail silently cut off by
        _truncate_wire_message() with no warning, the exact silent-
        truncation _chat_wire_cap()/_dm_wire_cap() already exist to
        prevent for plain chat and DMs.
        """
        nick = self._session_effective_nick(sess)
        return len(f"|15* |13{nick} ") + len("|07")

    def _is_action_body(self, message: str) -> bool:
        m = (message or "").lstrip()
        return m.startswith("|15*") or m.startswith("|15 *") or m.startswith("* ")

    def _session_matches_user(self, sess: dict, user: str) -> bool:
        u = _casefold(user)
        return u != "" and (u == _casefold(sess.get("handle")) or u == _casefold(sess.get("nick")))


    def _pending_disconnect_key(self, handle: str) -> str:
        return _casefold(handle)

    def _cancel_pending_disconnect(self, handle: str):
        """Cancel a dropped connection's delayed logoff for this handle.
        Returns the room it was in, or None if nothing was pending."""
        key = self._pending_disconnect_key(handle)
        task = self.pending_disconnects.pop(key, None)
        if task and not task.done():
            task.cancel()
            logger.info(f"Cancelled pending disconnect grace for handle={handle}")
            return getattr(task, "mrc_room", None)
        return None

    async def _delayed_session_logoff(self, ws_id: int, eff_nick: str, room: str):
        key = self._pending_disconnect_key(eff_nick)
        try:
            await asyncio.sleep(max(0.0, self.ws_disconnect_grace_seconds))
            sess = self.db.get_session(str(ws_id))
            if not sess:
                return
            if not sess.get("in_room"):
                await self.db.delete_session_async(str(ws_id))
                return
            if _casefold(self._session_effective_nick(sess)) != key:
                return
            if self.announce_join_part and eff_nick:
                # No `extra` message here -- this is an abrupt-disconnect
                # grace-timeout path, not an explicit /quit, so there's no
                # user-supplied quit message to append. A saved default
                # quit_msg still isn't appropriate here either: that's for
                # a deliberate /quit, not a dropped connection.
                exit_msg = _resolve_message_template(sess, "leave_msg_tpl", self.exit_message_tpl, eff_nick)
                await self.mrc.send_packet(MRCProtocol.create_message(eff_nick, self.config["bridge_bbs"], room, "NOTME", "", exit_msg))
            # LOGOFF deliberately NOT sent here -- see _handle_leave_room's
            # comment for why (real live evidence: sending it ends the
            # hub's MRC Trust state for this handle immediately, forcing
            # a fresh /identify on the very next join even though the
            # bridge's own connection to the hub never dropped).
            await self.db.delete_session_async(str(ws_id))
            await self._sync_mystic_rooms()
            logger.info(f"Applied delayed disconnect logoff for handle={eff_nick} room={room}")
        except asyncio.CancelledError:
            logger.info(f"Delayed disconnect cancelled for handle={eff_nick}")
            raise
        finally:
            cur = self.pending_disconnects.get(key)
            if cur is asyncio.current_task():
                self.pending_disconnects.pop(key, None)

    def _sessions_for_user(self, user: str) -> Set[str]:
        # _live_sessions(), not self.db.list_sessions() directly -- a
        # stale/ghost session (see _live_sessions()'s own docstring)
        # matching `user` here would make should_respond (this
        # function's caller at the "to_user" PM-delivery check) come
        # back True for a user with no real local connection at all.
        out: Set[str] = set()
        u = _casefold(user)
        if not u:
            return out
        for ws_id_str, sess in self._live_sessions().items():
            if self._session_matches_user(sess, user):
                out.add(ws_id_str)
        return out

    def _sessions_in_room(self, room: str) -> Set[str]:
        r   = MRCProtocol.norm_room(room)
        out: Set[str] = set()
        for ws_id_str, sess in self._live_sessions().items():
            if not sess.get("in_room"):
                continue
            if self._session_room(sess) == r:
                out.add(ws_id_str)
        return out

    async def _safe_send(self, ws, payload: dict):
        """Every ws.send_json() call must go through this. A client can
        close its socket (browser tab closed, terminal door killed) in
        the brief window between us receiving its message and sending a
        reply -- aiohttp then raises ClientConnectionResetError out of
        send_json() itself (web_ws.py's _write_websocket_frame). Left
        unguarded, that exception propagates out of handle_websocket's
        `async for msg in ws:` loop and aiohttp logs it as "Error
        handling request" for that connection -- confirmed live via a
        real production traceback (_handle_leave_room's "left" reply
        during a race with the client already disconnecting). Harmless
        to the rest of the process either way (aiohttp catches it at the
        per-request level, it doesn't crash the whole service), but it's
        needless log noise and violates the guard pattern already used
        by the handful of call sites that happened to remember it.

        Also wraps the send in the same drain-hang timeout used by this
        bridge's raw-TCP counterpart (_send_mrc_tcp_payload) -- a 2026-10
        audit couldn't confirm either way whether aiohttp's WebSocket
        write path has an unbounded-blocking case equivalent to a raw
        StreamWriter.drain() if a client stops reading without closing,
        and the bare `except Exception` above wouldn't catch a true
        hang anyway (no exception is raised while blocked). Bounding it
        here costs nothing even if that case turns out not to exist."""
        try:
            await asyncio.wait_for(
                ws.send_json(payload),
                # getattr(..., 30), not a bare attribute access: several
                # test harnesses in this codebase build a BridgeApp via
                # object.__new__(BridgeApp), skipping __init__ entirely,
                # so this attribute isn't guaranteed to exist on every
                # instance. A bare access would raise AttributeError
                # *while evaluating wait_for's own arguments* -- before
                # wait_for ever runs -- which would (a) get silently
                # swallowed by the broad `except Exception` below and
                # (b) leave the just-created send_json() coroutine
                # orphaned, unawaited. Found exactly this via a real
                # "coroutine was never awaited" RuntimeWarning while
                # verifying this fix, not guessed.
                timeout=getattr(self, '_mrc_tcp_write_timeout_seconds', 30))
        except asyncio.TimeoutError:
            try:
                await ws.close()
            except Exception:
                pass
        except Exception:
            pass

    async def _send_mrc_tcp_payload(self, writer: asyncio.StreamWriter, payload: dict):
        """The raw-TCP counterpart of _safe_send(). Most bridge->client
        payload shapes (userlist, room_changed, bridge_status, ...) are
        synthetic conveniences invented for the WS/JSON clients with no
        real-wire-protocol meaning -- a raw MRC client (umrc-client)
        already gets the same information from the underlying wire
        packets themselves (USERLIST:/USERROOM: server text, delivered
        as an ordinary "mrc_message" below), so those are correctly a
        no-op here.

        "latency" is the one payload this docstring used to claim (
        wrongly -- corrected here) needed no translation: found live
        (2026-09-21) that a real umrc-client's in-chat status bar
        showed every stat except latency, which stayed at "--"
        forever. Root cause: _broadcast_latency() only ever pushed to
        WebSocket sessions (ws.send_json), and this method silently
        dropped anything but "mrc_message" -- a raw-TCP client was
        simply never sent anything for it. umrc-client's own source
        (main.c's processPacket) parses a real `LATENCY:<ms>` server
        command into gLatency; that real wire shape is what's built
        and sent below instead of the synthetic JSON payload.
        """
        if payload.get("type") == "mrc_message":
            pkt = MRCProtocol.create_packet(
                payload.get("from_user", ""), payload.get("from_site", ""),
                payload.get("from_room", ""), payload.get("to_user", ""),
                "", payload.get("to_room", ""), payload.get("message", ""))
        elif payload.get("type") == "latency":
            pkt = MRCProtocol.create_packet(
                "SERVER", "", "", "CLIENT", "", "",
                f"LATENCY:{payload.get('ms', 0)}")
        else:
            return
        try:
            writer.write(pkt.encode())
        except (BrokenPipeError, ConnectionResetError, ConnectionAbortedError):
            return
        except Exception:
            return
        # Same drain-hang mechanism/fix as ANetBBS core's own
        # _drain_protected() (session.py) and MRCConnection's own
        # upstream-hub sends above -- see
        # _mrc_tcp_write_timeout_seconds's docstring at __init__.
        try:
            await asyncio.wait_for(writer.drain(),
                                    timeout=self._mrc_tcp_write_timeout_seconds)
        except asyncio.TimeoutError:
            try:
                writer.close()
            except Exception:
                pass
        except (BrokenPipeError, ConnectionResetError, ConnectionAbortedError):
            pass
        except Exception:
            pass

    async def _send_to_session(self, ws_id_str: str, payload: dict):
        try:
            ws_id = int(ws_id_str)
        except Exception:
            return
        ws = self.websockets.get(ws_id)
        if ws:
            await self._safe_send(ws, payload)
            return
        writer = self.mrc_tcp_clients.get(ws_id)
        if writer:
            await self._send_mrc_tcp_payload(writer, payload)

    async def _send_to_sessions(self, ws_ids: Set[str], payload: dict):
        for ws_id_str in ws_ids:
            await self._send_to_session(ws_id_str, payload)

    # ------------------------------------------------------------------
    # Upstream status / rejoin
    # ------------------------------------------------------------------

    async def _broadcast_bridge_status(self, status: str):
        payload = {"type": "bridge_status", "status": status}
        for ws in list(self.websockets.values()):
            await self._safe_send(ws, payload)
        if status == "upstream_connected":
            await self._rejoin_all_sessions()

    async def _broadcast_latency(self, latency_ms: float):
        """Real round-trip measurement from either connection backend's
        LatencyTracker (see latency.py) -- pushed to every connected
        session so the terminal status bar and web topic bar can show a
        live number instead of the clock they used to show. Also
        reaches raw-TCP (umrc-client) sessions -- see
        _send_mrc_tcp_payload's docstring for the real gap this
        closes; that WAS previously WS-only."""
        payload = {"type": "latency", "ms": round(latency_ms)}
        for ws in list(self.websockets.values()):
            await self._safe_send(ws, payload)
        for writer in list(self.mrc_tcp_clients.values()):
            await self._send_mrc_tcp_payload(writer, payload)

    async def _rejoin_all_sessions(self):
        # Third real gap in the same class as the other two
        # _sync_mystic_rooms() fixes: this runs on EVERY upstream
        # reconnect, not just process startup -- a bridge restart (or
        # just the mystic subprocess itself reconnecting after a
        # network blip) creates a fresh MysticMultiplexerConnection
        # with an empty _active_rooms set, while self.db's session
        # records persist right through it. Without this, a session
        # that was legitimately in_room=True before the reconnect gets
        # re-announced to the hub below (IAMHERE/NEWROOM/USERLIST) but
        # the mystic backend's file-IPC watcher never resumes polling
        # that room's directory, so every reply is silently dropped.
        await self._sync_mystic_rooms()
        for _, sess in self._live_sessions().items():
            if not sess.get("in_room"):
                continue
            eff_nick = self._session_effective_nick(sess)
            room     = self._session_room(sess)
            if not eff_nick or not room:
                continue
            await self.mrc.send_packet(MRCProtocol.create_iamhere(eff_nick, self.config["bridge_bbs"], room, "ACTIVE"))
            await self._sleep_delay()
            await self.mrc.send_packet(MRCProtocol.create_newroom(eff_nick, self.config["bridge_bbs"], "", room))
            await self._sleep_delay()
            await self._send_userlist_control(room)

    def _session_id_is_live(self, session_id: str) -> bool:
        """True if `session_id` (a BridgeDB session key -- str(id()) of
        either a WebSocketResponse or a raw-TCP StreamWriter) is
        currently backed by a real, connected client on EITHER
        transport. Shared by _live_sessions() below and the identify-
        replay guard in _on_upstream_packet, which both used to check
        `int(sid) in self.websockets` directly -- WebSocket-only, so a
        umrc-client session would have been silently treated as dead
        everywhere this was used."""
        if not session_id.isdigit():
            return False
        n = int(session_id)
        return n in self.websockets or n in self.mrc_tcp_clients

    def _live_sessions(self) -> Dict[str, dict]:
        """self.db.list_sessions(), filtered to sessions with a real,
        currently-connected client (WebSocket or raw-TCP) backing them.

        Real bug found live: db.py loads sessions.json straight off
        disk at process start with no liveness check at all -- a
        session mid-chat at the exact moment the bridge restarts
        (deploy, crash, `systemctl restart`) survives in the file, and
        every one of the 5 call sites below used to iterate
        self.db.list_sessions() directly, re-announcing that now-dead
        session to the hub forever (keepalive_loop's IAMHERE,
        _rejoin_all_sessions' IAMHERE/NEWROOM/USERLIST, the periodic
        userlist/stats refreshers) with nothing local behind it --
        invisible to anyone on this BBS (_send_to_session silently
        drops messages to a ws_id not in self.websockets) but
        permanently "present" to every other BBS on the network. A
        fresh process's own db.py now discards whatever it loaded from
        a previous run's sessions.json before this ever runs (see
        BridgeDB.__init__), so this check is defense in depth for any
        other way a session's connection could go away without its db
        row being cleaned up in lockstep, not just the restart case.
        """
        return {sid: sess for sid, sess in self.db.list_sessions().items()
                if self._session_id_is_live(sid)}

    def _rooms_with_active_sessions(self) -> Set[str]:
        rooms: Set[str] = set()
        for _, sess in self._live_sessions().items():
            if sess.get("in_room"):
                r = self._session_room(sess)
                if r:
                    rooms.add(r)
        return rooms

    @staticmethod
    def _write_mrc_stats_file_sync(path: str, bbses: int, rooms: int, users: int, activity: int):
        """Blocking file write -- always called via run_in_executor,
        matching this project's own async-write convention (see
        BridgeDB.save_profile_async's docstring). Same atomic
        temp-file + os.replace() pattern as BridgeDB._save_json, for
        the same reason: umrc-client reads this file on a timer
        (_periodic_mrc_stats_file_refresh) and must never observe a
        torn/partial write.

        Format confirmed directly against umrc-client's own source
        (main.c): one line, space-separated "bbses rooms users
        activity", read via `fgets(stats, 30, file)` then split on
        ' ' -- MUST stay well under that 30-byte buffer (realistic
        counts always will) and MUST always include all 4 fields --
        main.c indexes stat[3] unconditionally once it sees >= 3
        fields, so omitting the 4th would read past the end of its
        own split() result.
        """
        line = f"{bbses} {rooms} {users} {activity}\n"
        p = Path(path)
        tmp_path = p.with_suffix(p.suffix + ".tmp")
        with open(tmp_path, "w") as f:
            f.write(line)
        os.replace(tmp_path, p)

    async def _write_mrc_stats_file(self):
        if not self.mrc_stats_file_path:
            return
        bbses, rooms, users, activity = self._last_umrc_stats
        loop = asyncio.get_running_loop()
        try:
            await loop.run_in_executor(
                None, self._write_mrc_stats_file_sync,
                self.mrc_stats_file_path, bbses, rooms, users, activity)
        except OSError as e:
            # Once per outage, not every 20 s: a path the bridge can't
            # write (e.g. outside the unit's ReadWritePaths) would
            # otherwise fill the journal. Logged again when it recovers.
            problem = f"{type(e).__name__}: {e}"
            if getattr(self, "_mrc_stats_file_problem", None) != problem:
                logger.warning(
                    f"Failed to write MRC stats file {self.mrc_stats_file_path!r}: {e} "
                    "(not repeated until it changes or recovers; under systemd, "
                    "put the file in the data directory, see docs)")
            self._mrc_stats_file_problem = problem
            return
        if getattr(self, "_mrc_stats_file_problem", None):
            logger.info(f"MRC stats file {self.mrc_stats_file_path!r} is being written again")
        self._mrc_stats_file_problem = None

    async def _periodic_mrc_stats_file_refresh(self):
        # 20s default -- comfortably under umrc-client's own 60s
        # file-mtime staleness check (main.c: file older than 60s from
        # "now" reads as bridge OFFLINE regardless of what's in it),
        # with headroom for scheduling jitter.
        interval = _safe_loop_interval(
            self.config, "mrc_stats_file_interval_seconds", 20)
        while True:
            await self._write_mrc_stats_file()
            await asyncio.sleep(interval)

    async def _sync_mystic_rooms(self):
        """No-op for the native MRCConnection backend (it has no such
        method). Only the mystic_backend's file-IPC needs to know which
        rooms currently have a listener -- see MysticMultiplexerConnection.
        sync_active_rooms's docstring. Called after every room join/leave
        mutation below rather than threaded through each call site
        individually, since _rooms_with_active_sessions() is already the
        single source of truth and cheap to recompute."""
        sync = getattr(self.mrc, 'sync_active_rooms', None)
        if sync:
            await sync(self._rooms_with_active_sessions())

    async def _maybe_refresh_userlist_on_server_text(self, text: str):
        if not self.userlist_refresh_on_server_events:
            return
        triggers = ("Joining", "Leaving", "Timeout", "Rename", "Linked", "Unlink")
        if any(x in (text or "") for x in triggers):
            for r in self._rooms_with_active_sessions():
                await self._send_userlist_control(r)

    async def _send_userlist_control(self, room: str):
        pkt = MRCProtocol.create_control_command(
            "USERLIST",
            user="CLIENT",
            bbs=self.config["bridge_bbs"],
            room=room,
            msg_ext="ALL",
        )
        await self.mrc.send_packet(pkt)

    async def _send_stats_control(self, room: str):
        """Request server STATS -- mirrors _send_userlist_control's
        "as CLIENT" addressing exactly (proven to route/broadcast
        correctly for USERLIST). The reply is still relayed to
        WS/TCP clients as opaque ticker/banner text (same as MOTD/
        BANNERS/CHANGELOG/ROUTING) -- but IS also now parsed into
        structured fields for one specific purpose: umrc-client's own
        stats file (_parse_umrc_stats_reply(), added after capturing
        a real reply live: `STATS:176 14 50 2 172 34.4`). An earlier
        version of this docstring claimed no implementation parses a
        STATS reply into fields -- wrong, corrected here; a sysop
        report and live wire capture proved it's a real, stable,
        space-separated 6-field reply."""
        pkt = MRCProtocol.create_control_command(
            "STATS",
            user="CLIENT",
            bbs=self.config["bridge_bbs"],
            room=room,
        )
        await self.mrc.send_packet(pkt)

    async def _send_user_meta(self, eff_nick: str, room: str, sess: dict):
        """TERMSIZE and BBSMETA for one caller, in uMRC's client form:
        "TERMSIZE:80x24" and "BBSMETA: SecLevel(n) SysOp(name)". BBSMETA
        needs a sysop name and a security level above 0, as in uMRC;
        the name is reduced to letters and digits, as uMRC does."""
        bbs = self.config["bridge_bbs"]
        term_size = (sess.get("term_size") or "").strip()
        if term_size:
            await self.mrc.send_packet(MRCProtocol.create_server_command(
                eff_nick, bbs, room, f"TERMSIZE:{term_size}"))
            await self._sleep_delay()
        sysop = re.sub(r"[^A-Za-z0-9]", "",
                       _strip_pipe_codes(self.config.get("bbs_sysop", "") or ""))
        seclevel = _int_or_zero(sess.get("seclevel"))
        if sysop and seclevel > 0:
            await self.mrc.send_packet(MRCProtocol.create_server_command(
                eff_nick, bbs, room, f"BBSMETA: SecLevel({seclevel}) SysOp({sysop})"))
            await self._sleep_delay()

    async def _send_userip(self, eff_nick: str, remote_ip: str):
        if not remote_ip:
            return
        # Per the official MRC protocol spec, USERIP's documented
        # template is "user~bbs~~SERVER~msgext~~USERIP:ipaddress~" --
        # fromRoom empty, unlike the generic command path
        # (create_server_command) which populates it. Built directly
        # rather than through that helper for this reason.
        pkt = MRCProtocol.create_packet(
            eff_nick, self.config["bridge_bbs"], '', 'SERVER', '', '',
            f"USERIP:{remote_ip}")
        await self.mrc.send_packet(pkt)
        await self._sleep_delay()

    async def _send_join_payloads(self, eff_nick: str, room: str):
        if self.request_banners_on_join:
            # Real gap found live (2026-09-21) testing 2 simultaneous
            # local sessions: the hub's BANNER: reply carries NO room
            # or session scoping at all (to_user=CLIENT, from_room
            # and to_room both empty -- confirmed against a real wire
            # capture), so _on_upstream_packet's normal fallback for
            # an unscoped CLIENT reply (broadcast to every locally
            # in-room session) sent every join's own banner burst to
            # EVERYONE already in chat, not just the session that
            # asked -- with N simultaneous users, everyone saw N
            # duplicate banner bursts. Tracking who's actually
            # expecting one right now lets that reply route to just
            # them; see the read side in _on_upstream_packet.
            self._pending_banner_nick  = eff_nick
            self._pending_banner_until = time.monotonic() + 5.0
            await self.mrc.send_packet(MRCProtocol.create_server_command(eff_nick, self.config["bridge_bbs"], room, "BANNERS"))
            await self._sleep_delay()
        if self.request_motd_on_join:
            await self.mrc.send_packet(MRCProtocol.create_server_command(eff_nick, self.config["bridge_bbs"], room, "MOTD"))
            await self._sleep_delay()
        await self._send_userlist_control(room)
        await self._sleep_delay()
        await self.mrc.send_packet(MRCProtocol.create_server_command(eff_nick, self.config["bridge_bbs"], room, "CHATTERS"))

    async def _complete_join_after_identify(self, ws_id_str: str, sess: dict):
        eff_nick = self._session_effective_nick(sess)
        room     = self._session_room(sess)
        self._cancel_pending_disconnect(eff_nick)
        if not eff_nick or not room:
            return
        join_started_at = time.monotonic()

        # Real live bug found 2026-09-22: a fresh join from ANetBBS's
        # own clients (web/terminal/raw-TCP alike, since they all share
        # this one function) could get rejected by the hub for a
        # REGISTERED-but-not-yet-recognized handle ("Cannot join ROOM,
        # please IDENTIFY"), even for a handle with recent, genuinely
        # valid Trust -- while a real umrc-client, on the very same
        # handle through the very same bridge, joined clean with no
        # prompt at all. Root-caused directly against uMRC's own C
        # source (main.c, ~line 2573-2622): the reference client sends
        # USERIP: *before* its own join announcement and NEWROOM, as
        # one of its initial post-connect packets -- our code sent it
        # only afterward, inside _send_join_payloads, by which point
        # the hub had already evaluated (and rejected) the join without
        # knowing the caller's IP to match against Trust. Sending
        # USERIP first, matching the reference client's own order
        # exactly, lets the hub recognize Trust at the moment it
        # actually matters.
        #
        # uMRC's client sends IAMHERE before anything else on joining;
        # without it the hub heard nothing from this handle until the
        # first keepalive_loop tick, up to a minute later.
        await self.mrc.send_packet(MRCProtocol.create_iamhere(eff_nick, self.config["bridge_bbs"], room))
        await self._sleep_delay()
        await self._send_user_meta(eff_nick, room, sess)
        await self._send_userip(eff_nick, sess.get("remote_ip", ""))

        quiet_rejoins = getattr(self, "_quiet_rejoins", set())
        quiet = ws_id_str in quiet_rejoins
        quiet_rejoins.discard(ws_id_str)
        if quiet:
            logger.info(f"Rejoin within grace for handle={eff_nick} room={room}: no join announcement")
        if self.announce_join_part and not quiet:
            join_msg = _resolve_message_template(sess, "enter_msg_tpl", self.join_message_tpl, eff_nick)
            await self.mrc.send_packet(MRCProtocol.create_message(eff_nick, self.config["bridge_bbs"], room, "NOTME", "", join_msg))
            await self._sleep_delay()

        await self.mrc.send_packet(MRCProtocol.create_newroom(eff_nick, self.config["bridge_bbs"], "", room))
        await self._sleep_delay()

        # Real bug found live: "the topic does not show up unless I
        # change it" -- and a follow-on join-time TOPIC query (below)
        # didn't fix it either, because the actual root cause is here.
        # in_room used to only flip True AFTER _send_join_payloads()
        # finished (banners/MOTD/topic/userlist/chatters, each a real
        # round trip to the hub with a _sleep_delay() between them --
        # ~500ms+ minimum, more with real network latency). But the hub
        # can (and, per live testing, does) reply to NEWROOM with an
        # unprompted ROOMTOPIC: right away -- and every SERVER->CLIENT
        # room broadcast (ROOMTOPIC included) is only delivered to
        # sessions where in_room is already True (_on_upstream_packet's
        # "special == CLIENT" branch, via _sessions_in_room()). Any such
        # reply arriving during that whole payload-sending window was
        # therefore silently dropped for this session -- explaining
        # both "doesn't show right away" and "the join-time TOPIC query
        # didn't help" (its own reply would arrive during the same
        # window). Flipping in_room True here, right after the room is
        # actually joined from the hub's own perspective, instead of
        # after this entire followup sequence completes, means none of
        # these early replies get lost.
        #
        # Real live UX complaint found 2026-09-22: BANNERS/MOTD/CHATTERS
        # used to be requested unconditionally right here, every single
        # time this function ran -- so a join the hub went on to reject
        # ("Cannot join ROOM, please IDENTIFY") still showed a full
        # MOTD/chatter-list scroll, and then showed it AGAIN when the
        # eventual successful re-join (after /identify) ran this same
        # function a second time -- two or three complete MOTD/CHATTERS
        # scrolls for one join, with the actual "please identify" notice
        # buried in between them. Re-fetch the session (the copy this
        # function was called with can be stale by now) and check
        # whether the rejection handler above already flagged THIS
        # attempt as rejected while we were sending the packets above --
        # if so, stop here: don't claim the room, don't request the
        # payloads. The rejection handler already corrected in_room and
        # told the caller what's going on; the identify-triggered re-run
        # of this same function is what actually shows MOTD/CHATTERS,
        # exactly once, for the join that really succeeded.
        fresh = self.db.get_session(ws_id_str) or sess
        if fresh.get("last_join_rejected_at", 0) > join_started_at:
            return

        sess["waiting_for_identify"] = False
        sess["in_room"]              = True
        await self.db.save_session_async(ws_id_str, sess)
        await self._sync_mystic_rooms()

        await self._send_join_payloads(eff_nick, room)

    async def _broadcast_info(self, message: str):
        payload = {"type": "info", "message": message}
        for ws in list(self.websockets.values()):
            await self._safe_send(ws, payload)

    @staticmethod
    def _extract_identified_handle(server_msg: str) -> Optional[str]:
        # The hub decorates this notice with pipe-color codes around the
        # handle itself -- confirmed live: "...Successfully identified,
        # welcome back |10StingRay|07". Strip them before searching, or
        # the extracted "handle" comes out as "|10StingRay|07" and never
        # matches any real session's plain-text handle, silently
        # breaking both the strict-mode auto-join and the default-mode
        # self-heal that depend on this. Root cause of "still have to
        # identify" surviving the earlier fixes on the live server.
        msg = _strip_pipe_codes((server_msg or "").strip()).strip()
        low = msg.lower()
        idx = low.rfind("welcome back ")
        if idx == -1:
            return None
        tail = msg[idx + len("welcome back "):].strip()
        return (tail.split()[0].strip() or None) if tail else None

    # ------------------------------------------------------------------
    # CTCP
    # ------------------------------------------------------------------

    async def _handle_incoming_ctcp(self, parsed: dict):
        msg       = (parsed.get("message") or "").strip()
        to_user   = (parsed.get("to_user") or "").strip()
        from_room = MRCProtocol.norm_room((parsed.get("from_room") or "").strip())
        to_room   = MRCProtocol.norm_room((parsed.get("to_room") or "").strip())

        if from_room != self.ctcp_room and to_room != self.ctcp_room:
            return False

        req = _parse_ctcp_payload(msg)
        if not req:
            return False

        req_from_user, data = req
        parts = data.split(None, 1)
        if len(parts) < 2:
            return True

        target  = parts[0].strip()
        command = parts[1].strip()

        # Prevent self-CTCP loops/flooding
        if req_from_user and target and _casefold(req_from_user) == _casefold(target):
            return True

        should_respond = False

        if target == "*":
            should_respond = True
        elif to_user and _casefold(target) == _casefold(to_user):
            # only respond if the packet was actually routed to this local user
            should_respond = bool(self._sessions_for_user(to_user))

        if not should_respond:
            return False

        bbs_name = self.config.get('bridge_bbs', 'ANetBBS')
        reply_body = _truncate_wire_message(
            f"[CTCP-REPLY] {req_from_user} {_ctcp_build_reply(command, bbs_name)}".strip()
        )
        reply_from = (to_user or target or "SERVER").strip()
        pkt = MRCProtocol.create_message(
            reply_from,
            self.config["bridge_bbs"],
            self.ctcp_room,
            req_from_user,
            self.ctcp_room,
            reply_body
        )
        await self.mrc.send_packet(pkt)
        return True

    # ------------------------------------------------------------------
    # Upstream packet dispatch
    # ------------------------------------------------------------------

    async def _on_upstream_packet(self, parsed: dict):
        msg       = (parsed.get("message")  or "").strip()
        from_user = (parsed.get("from_user") or "").strip()
        to_user   = (parsed.get("to_user")   or "").strip()
        from_room = (parsed.get("from_room") or "").strip()
        to_room   = (parsed.get("to_room")   or "").strip()

        try:
            ctcp_handled = await self._handle_incoming_ctcp(parsed)
            if ctcp_handled:
                return
        except Exception as e:
            logger.warning(f"CTCP handler error: {e}")

        if from_user == "SERVER":
            low = msg.lower()
            # Temporary diagnostic: the "successfully identified"/
            # "welcome back " detection below predates this session and
            # has no confirmed-against-a-real-hub-reply verification --
            # log the raw text of anything identify/join-rejection
            # shaped so the actual wire wording can be confirmed rather
            # than assumed. Safe to remove once confirmed correct.
            if any(kw in low for kw in ("identif", "cannot join", "no route")):
                logger.info("MRC identify/join-related SERVER text: %r", msg)
            if "cannot join" in low and "identif" in low and to_user:
                # Real live symptom found 2026-09-22: a session's initial
                # optimistic join (_handle_join_room -> _complete_join_
                # after_identify, called immediately in default/non-strict
                # mode) can be rejected by the hub for a REGISTERED-but-
                # not-yet-identified handle -- but _complete_join_after_
                # identify already flipped in_room=True and requested
                # BANNERS/MOTD/CHATTERS before this rejection ever arrives,
                # so the caller sees what looks like a normal join (their
                # own "has arrived" echo, MOTD) with no indication anything
                # is wrong -- until they try to chat and the hub bounces it
                # ("No route to a room from your user, /join a room
                # first."), or until a second, genuinely-successful join
                # fires automatically after they /identify, producing a
                # visibly duplicated "has arrived" and a confusing "why do
                # I have to join twice" experience. Correct in_room back to
                # False (this join did NOT actually succeed) and tell the
                # affected session directly what's going on, instead of
                # silently leaving them in a believed-joined-but-actually-
                # not state. Only default-mode sessions can ever see this
                # rejection at all -- strict mode never optimistically
                # joins before identify succeeds -- but guard on
                # waiting_for_identify anyway (skip it, don't touch it)
                # so this can never interfere with strict mode's own
                # already-correct post-identify auto-join logic above.
                rejected_handle = to_user.strip().lower()
                for ws_id_str, sess in self.db.list_sessions().items():
                    if (sess.get("handle") or "").strip().lower() != rejected_handle:
                        continue
                    if sess.get("waiting_for_identify"):
                        continue
                    if int(ws_id_str) not in self.websockets:
                        continue
                    room = self._session_room(sess)
                    # Real live UX complaint found 2026-09-22: even with
                    # in_room corrected above, _complete_join_after_
                    # identify's own optimistic call had already fired
                    # off BANNERS/MOTD/CHATTERS before this rejection
                    # arrived -- and the eventual successful re-join
                    # (after /identify) requests them again, so the
                    # caller watched the same MOTD/chatter list scroll
                    # by two or three times in a row for one join. This
                    # timestamp lets _complete_join_after_identify check,
                    # right before it would otherwise request them, "did
                    # THIS join attempt get rejected while I was
                    # waiting?" and skip the request entirely if so --
                    # a timestamp rather than a bare bool so an OLDER
                    # rejection can never suppress a genuinely later,
                    # successful attempt's payloads.
                    sess["last_join_rejected_at"] = time.monotonic()
                    if sess.get("in_room"):
                        sess["in_room"] = False
                    await self.db.save_session_async(ws_id_str, sess)
                    ws = self.websockets.get(int(ws_id_str))
                    if ws:
                        await self._safe_send(ws, {
                            "type": "error",
                            "message": (
                                f"MRC Trust required for this handle -- "
                                f"use /identify <password> to finish "
                                f"joining #{room}." if room else
                                "MRC Trust required for this handle -- "
                                "use /identify <password> to finish joining."
                            ),
                        })
            if "successfully identified" in low:
                identified_handle = self._extract_identified_handle(msg)
                if identified_handle:
                    for ws_id_str, sess in self.db.list_sessions().items():
                        if (sess.get("handle") or "").strip().lower() != identified_handle.lower():
                            continue
                        # Only act on sessions with a genuinely live
                        # WebSocket right now. self.db's session records
                        # can outlive the actual connection -- a hard
                        # process restart (systemctl restart, common
                        # during troubleshooting) doesn't run the
                        # graceful WS-close cleanup path, so stale
                        # records for the same handle can pile up across
                        # restarts. Without this check, one real
                        # /identify replayed the join for every stale
                        # record too -- reported live as MOTD/CHATTERS
                        # showing up 4 times after a single /identify.
                        if not self._session_id_is_live(ws_id_str):
                            continue
                        if sess.get("waiting_for_identify"):
                            # Strict mode (identify_required_mode=True):
                            # unchanged, existing behavior.
                            if self.post_identify_auto_join:
                                await self._complete_join_after_identify(ws_id_str, sess)
                            else:
                                sess["waiting_for_identify"] = False
                                await self.db.save_session_async(ws_id_str, sess)
                                await self._broadcast_info("Identified. Now use /join <room> to enter chat.")
                        else:
                            # Default (non-strict) mode: the session's
                            # initial optimistic join (_handle_join_room
                            # calling _complete_join_after_identify
                            # immediately) can be silently rejected by
                            # the hub for a REGISTERED-but-unidentified
                            # handle -- confirmed live: hub replies
                            # "Cannot join ROOM, please IDENTIFY to use
                            # this handle", and the bridge, still
                            # believing in_room=True, goes on to forward
                            # chat sends that the hub then bounces back
                            # with "No route to a room from your user,
                            # /join a room first." Re-send the join now
                            # that identify actually succeeded, so the
                            # caller doesn't also have to remember to
                            # manually /join again. Harmless no-op
                            # re-announce for a session whose join
                            # already genuinely succeeded.
                            await self._complete_join_after_identify(ws_id_str, sess)

        if from_user == "SERVER" and to_user == "CLIENT":
            u = msg.upper()
            if u.startswith("USERROOM:"):
                pass  # room_changed is emitted only to initiator in _handle_server_cmd
            elif u.startswith("USERNICK:"):
                nick = msg.split(":", 1)[1].strip()
                for ws_id_str, sess in self.db.list_sessions().items():
                    handle = (sess.get("handle") or "").strip()
                    if handle and nick and (sess.get("nick") in (None, "", handle) or nick.startswith(handle)):
                        sess["nick"] = nick
                        await self.db.save_session_async(ws_id_str, sess)

        if from_user == "SERVER":
            await self._maybe_refresh_userlist_on_server_text(msg)

        payload = {
            "type":      "mrc_message",
            "from_user": parsed.get("from_user", ""),
            "from_site": parsed.get("from_site", ""),
            "from_room": parsed.get("from_room", ""),
            "to_user":   parsed.get("to_user",   ""),
            "to_room":   parsed.get("to_room",   ""),
            "message":   parsed.get("message",   ""),
            "timestamp": datetime.utcnow().isoformat(),
        }

        special = to_user.upper() if to_user else ""

        if special == "CLIENT":
            room = MRCProtocol.norm_room(to_room or from_room)
            if room:
                targets = self._sessions_in_room(room)
            elif (from_user == "SERVER" and msg.upper().startswith("BANNER:")
                  and self._pending_banner_nick
                  and time.monotonic() < self._pending_banner_until):
                # See _send_join_payloads' own comment at the BANNERS
                # request -- route to just the session that's actually
                # expecting this reply right now instead of every
                # locally in-room session. Falls through to the
                # broadcast-everyone default below once no join is
                # pending (a genuine unscoped server-wide announcement
                # with nobody currently awaiting banners should still
                # reach everyone, same as before this fix).
                targets = self._sessions_for_user(self._pending_banner_nick)
            else:
                targets = {sid for sid, s in self.db.list_sessions().items() if s.get("in_room")}
            await self._send_to_sessions(targets, payload)

            # Structured userlist event alongside the raw mrc_message
            # above -- both clients keep working off the raw text until
            # they migrate to consuming this (Phase B/D of the MRC
            # parity rework), it's purely additive. See
            # _parse_userlist_text for the wire-format justification.
            if from_user == "SERVER" and msg.upper().startswith("USERLIST:"):
                users = _parse_userlist_text(msg)
                if users:
                    await self._send_to_sessions(targets, {
                        "type":  "userlist",
                        "room":  room,
                        "users": users,
                    })
            elif from_user == "SERVER" and msg.upper().startswith("STATS:"):
                # See _parse_umrc_stats_reply()'s docstring -- this is
                # the umrc-client stats-file feature's real data
                # source, captured live off a real hub.
                parsed_stats = _parse_umrc_stats_reply(msg)
                if parsed_stats is not None:
                    self._last_umrc_stats = parsed_stats
            return

        if special == "NOTME":
            room = MRCProtocol.norm_room(to_room or from_room)
            if room:
                await self._send_to_sessions(self._sessions_in_room(room), payload)
            return

        if to_user:
            targets = self._sessions_for_user(to_user) | self._sessions_for_user(from_user)
            if targets:
                await self._send_to_sessions(targets, payload)
            return

        room = MRCProtocol.norm_room(to_room or from_room)
        if room:
            await self._send_to_sessions(self._sessions_in_room(room), payload)
            return

        safe = {sid for sid, s in self.db.list_sessions().items() if s.get("in_room")}
        await self._send_to_sessions(safe, payload)

    # ------------------------------------------------------------------
    # HTTP handlers
    # ------------------------------------------------------------------

    async def handle_index(self, request):
        return web.FileResponse(_WEB_DIR / "index.html")

    async def handle_static(self, request):
        filename = request.match_info.get("filename", "")
        path     = (_WEB_DIR / filename).resolve()
        if not str(path).startswith(str(_WEB_DIR.resolve())):
            raise web.HTTPForbidden()
        if not path.exists():
            raise web.HTTPNotFound()
        return web.FileResponse(path)

    # ------------------------------------------------------------------
    # Rate limiter — ONLY applies to actual user chat messages
    # ------------------------------------------------------------------

    def _rate_limit_ok(self, ws_id: int, msg_type: str) -> bool:
        # Control / housekeeping messages are never rate-limited
        if msg_type in ("ping", "pong", "join_room", "leave_room", "set_style", "set_prefs"):
            return True
        # Only rate-limit actual outgoing user content
        if msg_type not in ("send_message", "server_cmd", "direct_message"):
            return True
        rate = float(self.config.get("message_rate_seconds", 0.5))
        now  = time.time()
        last = self.rate_limiter.get(ws_id, 0.0)
        if now - last < rate:
            return False
        self.rate_limiter[ws_id] = now
        return True

    # ------------------------------------------------------------------
    # Command normalisation
    # ------------------------------------------------------------------

    def _normalize_server_cmd(self, current_room: str, command: str) -> str:
        cmd = (command or "").strip()
        if not cmd:
            return cmd

        parts = cmd.split()
        verb  = parts[0].upper()
        rest  = " ".join(parts[1:]).strip()

        if verb in ("JOIN", "J") and rest:
            return f"NEWROOM:{MRCProtocol.norm_room(current_room)}:{MRCProtocol.norm_room(rest)}"
        if verb == "TOPIC" and rest:
            return f"NEWTOPIC:{MRCProtocol.norm_room(current_room) or 'lobby'}:{rest}"
        if verb == "ROOMS":
            return "LIST"
        if verb == "CTCP" and rest:
            return f"CTCP {rest}"

        return cmd

    # ------------------------------------------------------------------
    # WebSocket handler
    # ------------------------------------------------------------------

    async def handle_websocket(self, request):
        if self._stopping:
            return web.Response(status=503, text='MRC bridge is restarting')
        # Browser connections carry the same signed cookies nginx checked
        # at upgrade. Bind that credential so changing a password also
        # revokes an already-open socket. Direct terminal clients do not
        # use BBS cookies and retain their existing transport trust model.
        try:
            bbs_auth = (await asyncio.to_thread(
                bind_bbs_cookie_auth, dict(request.cookies))
                if request.cookies else None)
        except InvalidBBSCookie:
            return web.Response(status=401, text='BBS login is invalid or expired')
        except Exception:
            # Not the visitor's fault: e.g. the bridge's user can't read .env.
            logger.exception("Web MRC refused: this bridge can't check BBS logins")
            return web.Response(status=503, text="MRC bridge can't check BBS logins right now")
        # heartbeat=30: aiohttp sends a protocol-level ping every 30s and
        # closes the connection if no pong comes back. Without this, a
        # client that goes silent without a clean close (cable pull,
        # force-killed terminal/browser, dead network) leaves `async for
        # msg in ws:` below blocked forever -- the disconnect `finally:`
        # block (and the grace-period session cleanup / upstream LOGOFF it
        # triggers) never runs, so the session sits in sessions.json
        # looking permanently logged in, and the upstream hub still thinks
        # this BBS has the handle connected ("you can only be logged on
        # once" when the same user tries from elsewhere). Standard
        # WebSocket clients (browsers, aiohttp's own ws_connect() used by
        # the terminal MRC door) answer protocol-level pings automatically
        # -- no client-side change needed for this to take effect.
        # Best-effort real caller IP for the web client, read from the
        # incoming HTTP request. /mrcws is reverse-proxied by nginx (see
        # anetbbs/web/mrc_web.py's own docstring), so request.remote
        # alone would just be nginx's own loopback address -- honor
        # X-Forwarded-For (nginx sets this on every proxied request per
        # the shipped nginx config) first. The terminal client's
        # connection always originates from localhost regardless (it
        # dials ws://127.0.0.1:8080 itself), so for that path this is
        # expected to stay a loopback address -- _handle_join_room lets
        # an explicit "ip" field in the join_room message override it.
        # X-Forwarded-For is only meaningful from a proxy on this host
        # (nginx); from anywhere else it is caller-controlled (audit N-4).
        peer = request.remote or ""
        peer_is_loopback = peer in ("127.0.0.1", "::1") or peer.startswith("127.")
        xff = request.headers.get("X-Forwarded-For", "") if peer_is_loopback else ""
        remote_ip = xff.split(",")[0].strip() if xff else peer

        # Without a BBS login, only a local terminal client may connect:
        # loopback with no proxy header (traditional install), or a
        # caller presenting the token derived from the shared SECRET_KEY
        # (docker-compose, where the terminal container is not loopback).
        trusted_terminal = False
        if bbs_auth is None:
            token = request.headers.get("X-ANetBBS-Bridge-Token", "")
            if (peer_is_loopback and not request.headers.get("X-Forwarded-For")) \
                    or (token and terminal_token_ok(token)):
                trusted_terminal = True
            else:
                return web.Response(status=401, text="BBS login required")
        allowed_handle = None
        browser_seclevel = 0
        if bbs_auth is not None:
            allowed_handle = await asyncio.to_thread(handle_for_identifier, bbs_auth.identifier)
            if not allowed_handle:
                return web.Response(status=401, text="BBS login is invalid or expired")
            browser_seclevel = await asyncio.to_thread(
                access_level_for_identifier, bbs_auth.identifier)

        # Connection-count caps -- see MRC_WS_MAX_CONNECTIONS's own
        # comment. Rejected BEFORE the WebSocket upgrade even happens
        # (ws.prepare() is never called), mirroring
        # handle_mrc_tcp_connection's own "rejected before a single
        # byte is read" shape.
        if len(self.websockets) >= MRC_WS_MAX_CONNECTIONS:
            logger.warning(
                f"MRC WebSocket connection from {remote_ip} refused: "
                f"at the global cap ({MRC_WS_MAX_CONNECTIONS})")
            return web.Response(status=503, text="MRC bridge: too many connections")
        if remote_ip:
            per_ip = sum(1 for ip in self._ws_remote_ip.values() if ip == remote_ip)
            if per_ip >= MRC_WS_MAX_CONNECTIONS_PER_IP:
                logger.warning(
                    f"MRC WebSocket connection from {remote_ip} refused: "
                    f"at the per-IP cap ({MRC_WS_MAX_CONNECTIONS_PER_IP})")
                return web.Response(status=503, text="MRC bridge: too many connections from your address")

        ws    = web.WebSocketResponse(heartbeat=30, max_msg_size=MRC_WS_MAX_MSG_BYTES)
        await ws.prepare(request)
        if self._stopping:      # told to stop while this login was checked
            await ws.close(code=aiohttp.WSCloseCode.GOING_AWAY)
            return ws

        ws_id = id(ws)
        self.websockets[ws_id] = ws
        self._ws_remote_ip[ws_id] = remote_ip
        if trusted_terminal:
            self.__dict__.setdefault('_ws_trusted_terminal', set()).add(ws_id)
        if allowed_handle:
            self.__dict__.setdefault('_ws_allowed_handle', {})[ws_id] = allowed_handle
            self.__dict__.setdefault('_ws_seclevel', {})[ws_id] = browser_seclevel
        logger.info(f"WebSocket connected: {ws_id}")

        auth_watch = None

        async def bbs_auth_is_current():
            try:
                return await asyncio.to_thread(bbs_auth.is_current)
            except Exception:
                return False

        async def watch_bbs_auth():
            while not ws.closed:
                await asyncio.sleep(BBS_AUTH_RECHECK_SECONDS)
                if not await bbs_auth_is_current():
                    await ws.close(code=1008, message=b'BBS login revoked')
                    return

        try:
            if bbs_auth is not None:
                auth_watch = asyncio.create_task(watch_bbs_auth())
            await self._safe_send(ws, {"type": "welcome", "message": "Connected to MRC Bridge", "server": self.config["mrc_host"]})
            await self._safe_send(ws, {"type": "bridge_status", "status": "upstream_connected" if self.mrc.connected else "upstream_disconnected"})

            async for msg in ws:
                if msg.type == aiohttp.WSMsgType.TEXT:
                    if bbs_auth is not None and not await bbs_auth_is_current():
                        await ws.close(code=1008, message=b'BBS login revoked')
                        break
                    try:
                        data = json.loads(msg.data)
                    except json.JSONDecodeError:
                        await self._safe_send(ws, {"type": "error", "message": "Invalid JSON"})
                        continue
                    await self.handle_ws_message(ws_id, data)
        finally:
            if auth_watch is not None:
                auth_watch.cancel()
                try:
                    await auth_watch
                except asyncio.CancelledError:
                    pass
                except Exception:
                    logger.warning('MRC browser authentication watchdog stopped')
            self.websockets.pop(ws_id, None)
            self._ws_remote_ip.pop(ws_id, None)
            getattr(self, '_ws_allowed_handle', {}).pop(ws_id, None)
            getattr(self, '_ws_seclevel', {}).pop(ws_id, None)
            getattr(self, '_ws_trusted_terminal', set()).discard(ws_id)
            # Real gap found in a security/performance audit: every
            # connection that ever sent a rate-limited message type
            # left a permanent entry here -- this dict was never
            # cleaned up on disconnect the way websockets/_ws_remote_ip
            # (right above) already are, so it grew without bound over
            # the life of this long-running bridge process.
            self.rate_limiter.pop(ws_id, None)
            sess = self.db.get_session(str(ws_id))
            if sess:
                eff_nick = self._session_effective_nick(sess)
                room     = self._session_room(sess)
                if self._stopping:
                    pass    # the next start discards saved sessions
                elif eff_nick and room and sess.get("in_room") and self.ws_disconnect_grace_seconds > 0:
                    key = self._pending_disconnect_key(eff_nick)
                    old = self.pending_disconnects.get(key)
                    if old and not old.done():
                        old.cancel()
                    task = asyncio.create_task(self._delayed_session_logoff(ws_id, eff_nick, room))
                    task.mrc_room = room
                    self.pending_disconnects[key] = task
                    logger.info(f"WebSocket disconnected: {ws_id} ({_ws_close_reason(ws)}; "
                                f"grace {self.ws_disconnect_grace_seconds:.1f}s for handle={eff_nick} room={room})")
                else:
                    await self.db.delete_session_async(str(ws_id))
                    await self._sync_mystic_rooms()
                    logger.info(f"WebSocket disconnected: {ws_id} ({_ws_close_reason(ws)})")
            else:
                logger.info(f"WebSocket disconnected: {ws_id} ({_ws_close_reason(ws)})")

        return ws

    async def handle_ws_message(self, ws_id: int, data: dict):
        ws = self.websockets.get(ws_id)
        if not ws:
            return

        msg_type = data.get("type")
        if not self._rate_limit_ok(ws_id, msg_type):
            await self._safe_send(ws, {"type": "error", "message": "Rate limit: please slow down."})
            return

        if msg_type == "ping":
            await self._safe_send(ws, {"type": "pong", "t": data.get("t")})
            return

        handlers = {
            "join_room":      self._handle_join_room,
            "send_message":   self._handle_send_message,
            "direct_message": self._handle_direct_message,
            "server_cmd":     self._handle_server_cmd,
            "set_style":      self._handle_set_style,
            "set_prefs":      self._handle_set_prefs,
            "leave_room":     self._handle_leave_room,
        }
        handler = handlers.get(msg_type)
        if handler:
            await handler(ws_id, data)
        else:
            await self._safe_send(ws, {"type": "error", "message": f"Unknown message type: {msg_type}"})

    # ------------------------------------------------------------------
    # join_room
    # ------------------------------------------------------------------

    async def _register_session_and_join(self, session_id: str, handle: str,
                                          room: str, remote_ip: str = "",
                                          term_size: str = "", seclevel: int = 0) -> dict:
        """Shared core of _handle_join_room (WebSocket) and the raw-TCP
        IAMHERE handler (_mrc_tcp_join) -- everything that's identical
        between the two transports: cancelling any pending disconnect
        grace, handle validation, profile-backed style/prefs lookup,
        building and persisting the session row, and (in the default
        non-strict identify mode) completing the room join via
        _complete_join_after_identify, which sends every real wire
        packet a client needs regardless of transport (join announce,
        NEWROOM, BANNERS, MOTD, USERLIST, CHATTERS). Raises ValueError
        with a human-readable message on an invalid handle -- callers
        decide how (or whether) that's surfaced on their own transport.
        Returns the final session dict."""
        handle = (handle or "").strip()
        room   = MRCProtocol.norm_room(room or "lobby")
        # Back in the same room within the grace period (a client that
        # reconnected after a dropped link): the room never saw it leave,
        # so it shouldn't see it join again either.
        if self._cancel_pending_disconnect(handle) == room:
            self.__dict__.setdefault("_quiet_rejoins", set()).add(session_id)

        if not MRCProtocol.validate_handle(handle):
            raise ValueError("Invalid handle.")

        prof = self.db.get_profile(handle) or {}

        style_prefix       = _sanitize_no_tilde(prof.get("style_prefix",       self.default_style_prefix), 16)
        style_suffix       = _sanitize_no_tilde(prof.get("style_suffix",       self.default_style_suffix), MRC_STYLE_SUFFIX_MAX_LEN)
        style_color        = _norm_pipe_color(prof.get("style_color",           self.default_style_color))
        style_prefix_color = _norm_pipe_color(prof.get("style_prefix_color",   style_color))
        style_handle_color = _norm_pipe_color(prof.get("style_handle_color",   style_color))
        style_suffix_color = _norm_pipe_color(prof.get("style_suffix_color",   style_color))
        typing_color       = _norm_pipe_color(prof.get("typing_color",         "10"))

        # Chat prefs (see _session_prefs) -- loaded from the profile same
        # as style fields above, so per-user enter/leave/quit templates
        # and twit/shield settings are available without an extra DB
        # round-trip on every join/leave/disconnect.
        raw_twits    = prof.get("twit_list") or []
        twit_list    = [str(t).strip() for t in raw_twits if str(t).strip()][:64] \
                       if isinstance(raw_twits, list) else []

        # Real bug found investigating a live "I have to /identify every
        # single time" report: sess["remote_ip"] was read in two places
        # (_send_join_payloads, which sends the reference client's own
        # USERIP: packet on every join) but never written ANYWHERE in
        # this file -- so USERIP: was never sent at all, for any user,
        # on either the terminal or web client. If the hub uses USERIP
        # to recognize a returning already-identified connection (the
        # reference client sends it unconditionally on every join,
        # right alongside its own "/identify for MRC Trust" tip, which
        # strongly suggests it's load-bearing for that), never sending
        # it would force a fresh /identify on literally every join with
        # no way around it, regardless of how recently the same handle
        # last identified. Matches the reference client's own guard
        # (helper_protocol.c: only sends USERIP if it's non-empty AND
        # not "127.0.0.1") -- loopback is never a meaningful caller
        # identity, and for the web path specifically it's also the
        # tell-tale sign that X-Forwarded-For isn't being forwarded
        # correctly (nginx's own proxy connection, not the real
        # browser's address) -- sending it anyway would be actively
        # misleading, not just unhelpful, since every caller behind
        # that misconfiguration would appear to share one identical IP.
        remote_ip = (remote_ip or "").strip()[:64]
        if remote_ip == "127.0.0.1":
            remote_ip = ""

        sess = {
            "handle":               handle,
            "nick":                 handle,
            "room":                 room,
            "remote_ip":            remote_ip,
            "term_size":            term_size,
            "seclevel":             seclevel,
            "joined_at":            datetime.utcnow().isoformat(),
            "waiting_for_identify": bool(self.identify_required_mode),
            "in_room":              False,
            "style_prefix":         style_prefix,
            "style_suffix":         style_suffix,
            "style_color":          style_color,
            "style_prefix_color":   style_prefix_color,
            "style_handle_color":   style_handle_color,
            "style_suffix_color":   style_suffix_color,
            "typing_color":         typing_color,
            "twit_list":            twit_list,
            "twit_filter_enabled":  bool(prof.get("twit_filter_enabled", True)),
            "broadcast_shield":     bool(prof.get("broadcast_shield", False)),
            "use_sound":            bool(prof.get("use_sound", True)),
            "ticker_enabled":       bool(prof.get("ticker_enabled", True)),
            "enter_msg_tpl":        _sanitize_no_tilde(prof.get("enter_msg_tpl") or "", 200),
            "leave_msg_tpl":        _sanitize_no_tilde(prof.get("leave_msg_tpl") or "", 200),
            "quit_msg":             _sanitize_no_tilde(prof.get("quit_msg") or "", 200),
            "default_room":         MRCProtocol.norm_room(_sanitize_no_tilde(prof.get("default_room") or "", 20)),
            "clock_format":         "12" if str(prof.get("clock_format", "24")).strip() == "12" else "24",
            "tz_offset":            _clamp_tz_offset(prof.get("tz_offset", 0)),
            "palette":              _sanitize_no_tilde(prof.get("palette") or "", 20),
        }
        await self.db.save_session_async(session_id, sess)

        # Normal case (identify_required_mode=False, the default): join
        # immediately, same as the reference client -- no reason to make
        # every caller wait on an optional trust check. post_identify_
        # auto_join only matters in the opt-in strict mode below, where
        # it decides whether a *successful* /identify auto-completes the
        # join or just clears the wait state and expects an explicit
        # /join (see _on_upstream_packet's "successfully identified"
        # handler).
        if not self.identify_required_mode:
            await self._complete_join_after_identify(session_id, sess)
            sess = self.db.get_session(session_id) or sess

        return sess

    async def _handle_join_room(self, ws_id: int, data: dict):
        ws     = self.websockets.get(ws_id)
        handle = (data.get("handle") or "").strip()
        room   = MRCProtocol.norm_room(data.get("room") or "lobby")

        if not ws:
            self._cancel_pending_disconnect(handle)
            return

        # A browser may only use its own BBS account's handle (audit N-4).
        allowed = getattr(self, '_ws_allowed_handle', {}).get(ws_id)
        if allowed is not None and handle.lower() != allowed.lower():
            await self._safe_send(ws, {"type": "error",
                                  "message": f"Use your BBS handle: {allowed}"})
            return
        # A browser login can't choose the IP reported upstream; local
        # terminal clients (which relay a caller's real IP) can.
        # Per-user TERMSIZE/BBSMETA (sent at join, as uMRC's client
        # does). A browser has no terminal, and its security level comes
        # from its BBS login, not from anything the page sends. Local
        # terminal clients report both.
        if allowed is not None:
            remote_ip = self._ws_remote_ip.get(ws_id, "")
            term_size = ""
            seclevel = getattr(self, '_ws_seclevel', {}).get(ws_id, 0)
        else:
            remote_ip = (data.get("ip") or "").strip()[:64] or self._ws_remote_ip.get(ws_id, "")
            term_size = _term_size(data.get("cols"), data.get("rows"))
            seclevel = _int_or_zero(data.get("seclevel"))

        try:
            sess = await self._register_session_and_join(
                str(ws_id), handle, room, remote_ip,
                term_size=term_size, seclevel=seclevel)
        except ValueError as e:
            await self._safe_send(ws, {"type": "error", "message": str(e)})
            return

        await self._safe_send(ws, {
            "type":            "joined",
            "handle":          handle,
            "room":            room,
            "display_handle":  self._session_display_handle(sess),
            "style":           self._session_style(sess),
            "prefs":           self._session_prefs(sess),
            "handle_overhead": self._session_display_handle_wire_len(sess),
            "dm_overhead":     self._session_dm_overhead(sess),
            "action_overhead": self._session_action_overhead(sess),
            # The immediate-join message still mentions /identify --
            # purely informational, matching the reference client's own
            # permanent (never-blocking) "Use /identify password for MRC
            # Trust" connect notice (helper_protocol.c). A registered
            # handle's trust status isn't a one-time thing on the real
            # network -- it lapses after a stretch of weeks per real
            # user experience, so periodically re-running /identify
            # still matters even though it's never required to chat.
            "message":         (f"Joined #{room} as {handle}. Use /identify <pass> for MRC Trust."
                                 if not self.identify_required_mode
                                 else f"Ready as {handle}. If registered: /identify <pass> then /join {room}.")
        })

        # No separate userlist request here: in the immediate-join case
        # above, _complete_join_after_identify already sent one via
        # _send_join_payloads -- requesting it again would be a
        # duplicate. In strict mode (identify_required_mode=True) the
        # user isn't in the room yet; _send_join_payloads sends it once
        # they actually identify.

    # ------------------------------------------------------------------
    # set_style
    # ------------------------------------------------------------------

    async def _handle_set_style(self, ws_id: int, data: dict):
        ws   = self.websockets.get(ws_id)
        sess = self.db.get_session(str(ws_id))
        if not ws or not sess:
            return

        prefix       = _sanitize_no_tilde(data.get("prefix", ""), 16)
        suffix       = _sanitize_no_tilde(data.get("suffix", ""), MRC_STYLE_SUFFIX_MAX_LEN)
        base_color   = _norm_pipe_color(data.get("color",        sess.get("style_color",  "07")))
        prefix_color = _norm_pipe_color(data.get("prefix_color", data.get("style_prefix_color", base_color)))
        handle_color = _norm_pipe_color(data.get("handle_color", data.get("style_handle_color", base_color)))
        suffix_color = _norm_pipe_color(data.get("suffix_color", data.get("style_suffix_color", base_color)))
        typing_color = _norm_pipe_color(data.get("typing_color", sess.get("typing_color", "10")))

        sess.update({
            "style_prefix":       prefix,
            "style_suffix":       suffix,
            "style_color":        base_color,
            "style_prefix_color": prefix_color,
            "style_handle_color": handle_color,
            "style_suffix_color": suffix_color,
            "typing_color":       typing_color,
        })
        await self.db.save_session_async(str(ws_id), sess)

        handle = (sess.get("handle") or "").strip()
        if handle:
            existing = self.db.get_profile(handle) or {}
            existing.update({
                "style_prefix":       prefix,
                "style_suffix":       suffix,
                "style_color":        base_color,
                "style_prefix_color": prefix_color,
                "style_handle_color": handle_color,
                "style_suffix_color": suffix_color,
                "typing_color":       typing_color,
            })
            await self.db.save_profile_async(handle, existing)

        await self._safe_send(ws, {
            "type":            "style_updated",
            "style":           self._session_style(sess),
            "display_handle":  self._session_display_handle(sess),
            "handle_overhead": self._session_display_handle_wire_len(sess),
            "dm_overhead":     self._session_dm_overhead(sess),
            "message":         "Style updated (applies to messages others see)."
        })

    # ------------------------------------------------------------------
    # set_prefs -- chat prefs distinct from nick style (see
    # _session_prefs): twit/ignore list, broadcast shield, ticker
    # toggle, custom enter/leave/quit messages. Same request/response
    # shape as set_style/style_updated, kept as a separate pair rather
    # than merged into style since they're a different settings group.
    # ------------------------------------------------------------------

    async def _handle_set_prefs(self, ws_id: int, data: dict):
        ws   = self.websockets.get(ws_id)
        sess = self.db.get_session(str(ws_id))
        if not ws or not sess:
            return

        updates = {}

        if "twit_list" in data:
            raw = data.get("twit_list")
            if isinstance(raw, list):
                seen = set()
                twits = []
                for entry in raw:
                    t = _casefold(str(entry).strip())
                    if not t or t.upper() in MRCProtocol.RESERVED_HANDLES or t in seen:
                        continue
                    seen.add(t)
                    twits.append(str(entry).strip()[:32])
                updates["twit_list"] = twits[:64]

        if "twit_filter_enabled" in data:
            updates["twit_filter_enabled"] = bool(data.get("twit_filter_enabled"))

        if "broadcast_shield" in data:
            updates["broadcast_shield"] = bool(data.get("broadcast_shield"))

        if "use_sound" in data:
            updates["use_sound"] = bool(data.get("use_sound"))

        if "ticker_enabled" in data:
            updates["ticker_enabled"] = bool(data.get("ticker_enabled"))

        if "enter_msg_tpl" in data:
            updates["enter_msg_tpl"] = _sanitize_no_tilde(data.get("enter_msg_tpl") or "", 200)

        if "leave_msg_tpl" in data:
            updates["leave_msg_tpl"] = _sanitize_no_tilde(data.get("leave_msg_tpl") or "", 200)

        if "quit_msg" in data:
            updates["quit_msg"] = _sanitize_no_tilde(data.get("quit_msg") or "", 200)

        if "default_room" in data:
            updates["default_room"] = MRCProtocol.norm_room(
                _sanitize_no_tilde(data.get("default_room") or "", 20))

        if "clock_format" in data:
            updates["clock_format"] = "12" if str(data.get("clock_format")).strip() == "12" else "24"

        if "tz_offset" in data:
            updates["tz_offset"] = _clamp_tz_offset(data.get("tz_offset"))

        if "palette" in data:
            updates["palette"] = _sanitize_no_tilde(data.get("palette") or "", 20)

        if not updates:
            await self._safe_send(ws, {"type": "error", "message": "No recognized preference fields in request."})
            return

        sess.update(updates)
        await self.db.save_session_async(str(ws_id), sess)

        handle = (sess.get("handle") or "").strip()
        if handle:
            existing = self.db.get_profile(handle) or {}
            existing.update(updates)
            await self.db.save_profile_async(handle, existing)

        await self._safe_send(ws, {
            "type":    "prefs_updated",
            "prefs":   self._session_prefs(sess),
            "message": "Preferences updated.",
        })

    # ------------------------------------------------------------------
    # send_message
    # ------------------------------------------------------------------

    async def _send_chat_packet(self, nick: str, pkt: str):
        """Send one chat packet to the hub, at least
        MRC_CHAT_PACKET_SPACING seconds after the same sender's previous
        chat packet. Keyed by sender, not by connection, because the
        hub's flood control sees the sender: this covers the pieces of
        a line the bridge splits itself, a client's next line arriving
        right behind them, and the same user on two transports at once.

        One asyncio.Lock per sender (FIFO) keeps that sender's packets in
        order, and the gap is measured from when the previous packet was
        actually sent. Reserving send times up front was not enough:
        asyncio.sleep() can wake late on a busy host (never early), and a
        late packet then left the next one less than the spacing behind
        it. A sender with no recent chat packet is sent immediately."""
        # Also created here, not only in __init__: several existing test
        # suites build BridgeApp via object.__new__() and skip __init__.
        locks = getattr(self, "_chat_send_locks", None)
        if locks is None:
            locks = self._chat_send_locks = {}
        sent = getattr(self, "_last_chat_sent", None)
        if sent is None:
            sent = self._last_chat_sent = {}
        now = time.monotonic()
        # Forget idle senders. A sender with a packet in flight sent one
        # moments ago, so the long horizon never drops a lock in use.
        for k in [k for k, t in sent.items() if now - t > 60 and not locks[k].locked()]:
            del sent[k]
            del locks[k]
        key = _casefold(nick)
        lock = locks.get(key)
        if lock is None:
            lock = locks[key] = asyncio.Lock()
        async with lock:
            prev = sent.get(key)
            if prev is not None:
                wait = MRC_CHAT_PACKET_SPACING - (time.monotonic() - prev)
                if wait > 0:
                    await asyncio.sleep(wait)
            sent[key] = time.monotonic()
            await self.mrc.send_packet(pkt)

    async def _handle_send_message(self, ws_id: int, data: dict):
        ws   = self.websockets.get(ws_id)
        sess = self.db.get_session(str(ws_id))
        if not ws or not sess:
            return

        if not sess.get("in_room"):
            await self._safe_send(ws, {"type": "error", "message": "Not in a room yet. If registered: /identify <pass> then /join <room>."})
            return

        nick    = self._session_effective_nick(sess)
        room    = self._session_room(sess)
        message = (data.get("message") or "").strip()
        if not message:
            return

        # MRC_MAX_MESSAGE_LEN is the typed-text budget; everything the
        # bridge composes in front of the text (styled name, /me
        # wrapper) and the client's typing color is carried on top of
        # it, the same way umrc-client counts its own lines (see
        # _umrc_display_prefix). Typed text, including any color codes
        # typed inside it, counts in full.
        if self._is_action_body(message):
            body = message.lstrip()
            if body.startswith("* "):
                action_text = body[2:].strip()
                action_prefix = f"|15* |13{nick} "
                suffix = "|07"
                chunks = [c + suffix for c in _split_long_message(
                    action_text, cap=MRC_MAX_MESSAGE_LEN + len(action_prefix),
                    repeat_prefix=action_prefix)]
            else:
                chunks = [_truncate_wire_message(body)]
        else:
            # Both ANetBBS clients start every chunk with the sender's
            # typing color (e.g. "|14"); it belongs to the prefix, like
            # the " |NN" text color at the end of umrc-client's prefix.
            color = _leading_pipe_color(message)
            prefix = f"{self._session_display_handle(sess)} {color}"
            chunks = _split_long_message(
                message[len(color):], cap=MRC_MAX_MESSAGE_LEN + len(prefix),
                repeat_prefix=prefix) or [prefix]

        for chunk in chunks:
            pkt = MRCProtocol.create_message(nick, self.config["bridge_bbs"], room, "", room, chunk)
            await self._send_chat_packet(nick, pkt)

    # ------------------------------------------------------------------
    # direct_message
    # ------------------------------------------------------------------

    async def _handle_direct_message(self, ws_id: int, data: dict):
        ws   = self.websockets.get(ws_id)
        sess = self.db.get_session(str(ws_id))
        if not ws or not sess:
            return

        nick    = self._session_effective_nick(sess)
        room    = self._session_room(sess)
        to_user = (data.get("to_user")  or "").strip()
        message = (data.get("message")  or "").strip()

        if not to_user or not message:
            await self._safe_send(ws, {"type": "error", "message": "Usage: /t <user> <message>"})
            return

        # Typed-text budget with the DirectMsg wrapper carried on top --
        # see _handle_send_message.
        prefix = _dm_wrapper_prefix(self._session_display_handle(sess))
        for chunk in _split_long_message(message, cap=MRC_MAX_MESSAGE_LEN + len(prefix),
                                         repeat_prefix=prefix):
            pkt = MRCProtocol.create_message(nick, self.config["bridge_bbs"], room, to_user, "", chunk)
            await self._send_chat_packet(nick, pkt)

    # ------------------------------------------------------------------
    # CTCP request
    # ------------------------------------------------------------------

    async def _send_ctcp_request(self, eff_nick: str, target: str, cmd: str):
        target = (target or "").strip()
        cmd    = (cmd    or "").strip()
        if not target or not cmd:
            return False

        body = _truncate_wire_message(f"[CTCP] {eff_nick} {target} {cmd}".strip())
        pkt  = MRCProtocol.create_message(
            eff_nick,
            self.config["bridge_bbs"],
            self.ctcp_room,
            # "*" or "#room" means everyone in the CTCP room (uMRC
            # sends those with an empty toUser too).
            ("" if target == "*" or target.startswith("#") else target),
            self.ctcp_room,
            body
        )
        await self.mrc.send_packet(pkt)
        return True

    # ------------------------------------------------------------------
    # server_cmd
    # ------------------------------------------------------------------

    async def _handle_server_cmd(self, ws_id: int, data: dict):
        ws   = self.websockets.get(ws_id)
        sess = self.db.get_session(str(ws_id))
        if not ws or not sess:
            return

        eff_nick = self._session_effective_nick(sess)
        room     = self._session_room(sess)
        cmd      = (data.get("command") or "").strip()
        if not cmd:
            return

        normalized = self._normalize_server_cmd(room, cmd)
        logger.info(f"WS {ws_id} server_cmd -> {_redact_command_for_logs(normalized)} (room={room}, nick={eff_nick})")

        if normalized.upper().startswith("CTCP "):
            rest  = normalized[5:].strip()
            parts = rest.split(None, 1)
            if len(parts) < 2:
                await self._safe_send(ws, {"type": "error", "message": "Usage: /ctcp <target> <command> (VERSION/TIME/PING/CLIENTINFO)"})
                return
            target = parts[0].strip()
            if _casefold(target) == _casefold(eff_nick):
                await self._safe_send(ws, {"type": "error", "message": "CTCP to yourself is not supported."})
                return
            ok = await self._send_ctcp_request(eff_nick, target, parts[1].strip())
            if not ok:
                await self._safe_send(ws, {"type": "error", "message": "CTCP failed."})
            return

        new_room = None
        if normalized.upper().startswith("NEWROOM:"):
            try:
                _, _oldr, newr = normalized.split(":", 2)
                new_room = MRCProtocol.norm_room(newr)
            except Exception:
                new_room = None

        pkt = MRCProtocol.create_server_command(eff_nick, self.config["bridge_bbs"], room, normalized)
        if normalized.upper().startswith("BROADCAST "):
            # A broadcast is a chat line the hub fans out to every room,
            # so it gets the same per-sender spacing as any other chat
            # packet -- both ANetBBS clients send a long /broadcast as
            # several BROADCAST commands in a row.
            await self._send_chat_packet(eff_nick, pkt)
        else:
            await self.mrc.send_packet(pkt)

        if normalized.upper() == "WHOON":
            # WHOON's reply is a plain, hub-formatted cosmetic text dump --
            # no structural per-user markers a client can safely parse (see
            # _send_userlist_control below, the ONLY source clients should
            # ever build a tab-complete roster from). Piggyback a real
            # structured USERLIST push on every /who so a sysop who just
            # *looked* at who's in the room also gets a correct, fresh
            # tab-complete roster out of it, instead of the WHOON display
            # being purely cosmetic.
            await self._send_userlist_control(room)

        if normalized.upper().startswith("NEWROOM:") and new_room:
            await self._apply_room_change(str(ws_id), sess, new_room)

    async def _apply_room_change(self, session_id: str, sess: dict, new_room: str):
        """Local bookkeeping half of a mid-chat room change (a caller
        already connected doing /join <room>) -- shared by the
        WebSocket NEWROOM server_cmd branch above and the raw-TCP
        room-change handler (_mrc_tcp_change_room). Callers are
        responsible for forwarding the actual NEWROOM command to the
        hub themselves first (the two transports build that outer
        packet slightly differently -- see _handle_server_cmd's own
        unconditional forward above vs. _handle_mrc_tcp_packet's)."""
        eff_nick = self._session_effective_nick(sess)

        # Real live UX complaint found 2026-09-22: after the auto-
        # rejoin-on-successful-identify self-heal already puts a caller
        # back in their room (showing MOTD/CHATTERS once, correctly),
        # nothing in the client visibly says "you don't need to do
        # anything else" -- so a caller who isn't sure it actually
        # worked types /join <the room they're already in> just to be
        # sure, and gets the *entire* has-arrived/BANNERS/MOTD/CHATTERS
        # sequence a second time for a room they never actually left.
        # A manual /join naming the room you're already in is a no-op
        # by definition -- skip the announce+payload cascade below
        # entirely (still confirm room_changed so the client's own UI
        # doesn't look like the command did nothing).
        # Real live correction 2026-09-22: a same-day fix here briefly
        # compared case-insensitively, on the mistaken belief MRC room
        # names are always case-insensitive -- reverted (see
        # norm_room()'s own docstring for the full story). Real custom
        # rooms ARE genuinely case-sensitive and distinct by case, so
        # an exact match is correct here too: being in "MyRoom" and
        # typing "/join myroom" is a real room change, not a no-op.
        if (sess.get("in_room")
                and MRCProtocol.norm_room(sess.get("room", "")) == new_room):
            await self._send_to_session(session_id, {"type": "room_changed", "room": new_room})
            return

        sess["waiting_for_identify"] = False
        sess["in_room"]              = True
        sess["room"]                 = new_room
        await self.db.save_session_async(session_id, sess)
        # Real bug found live: this room-CHANGE path is entirely
        # separate from _complete_join_after_identify's initial-join
        # path -- missing this call meant the mystic backend's file-IPC
        # watcher never started polling temp/<new_room>/ for the new
        # room, so the hub's own join confirmation/MOTD/userlist
        # arrived and was silently dropped with nothing listening
        # for it. Reported live as "/join ... does not appear to be
        # joining" even though the outbound packets went out fine.
        await self._sync_mystic_rooms()

        # Only the initiator gets room_changed -- a no-op for a raw-TCP
        # session (see _send_mrc_tcp_payload), the real wire traffic
        # below already tells a umrc-client everything it needs.
        await self._send_to_session(session_id, {"type": "room_changed", "room": new_room})
        await self._sleep_delay()

        # Same ordering fix as _complete_join_after_identify -- USERIP
        # before the join announcement/NEWROOM, not after.
        await self._send_userip(eff_nick, sess.get("remote_ip", ""))

        if self.announce_join_part:
            join_msg = _truncate_wire_message(_format_template(self.join_message_tpl, handle=eff_nick))
            await self.mrc.send_packet(MRCProtocol.create_message(eff_nick, self.config["bridge_bbs"], new_room, "NOTME", "", join_msg))
            await self._sleep_delay()

        # _send_join_payloads ends with USERLIST + CHATTERS; uMRC sends
        # one USERLIST after NEWROOM, so no second one here.
        await self._send_join_payloads(eff_nick, new_room)

    # ------------------------------------------------------------------
    # leave_room
    # ------------------------------------------------------------------

    async def _handle_leave_room(self, ws_id: int, data: dict = None):
        data = data or {}
        ws   = self.websockets.get(ws_id)
        sess = self.db.get_session(str(ws_id))
        if not ws or not sess:
            return

        # Explicit per-quit message (client's /quit <message>) takes
        # priority over the saved default quit_msg pref, which in turn
        # only applies to a deliberate leave -- never the abrupt-
        # disconnect grace path in _delayed_session_logoff.
        quit_override = _sanitize_no_tilde((data.get("message") or "").strip(), 100) \
                       or (sess.get("quit_msg") or "").strip()

        # "logoff": false means the caller's session ended (a terminal
        # caller hung up) rather than the caller choosing to leave; uMRC
        # sends LOGOFF only for the latter.
        await self._leave_room_and_cleanup(str(ws_id), sess, quit_override,
                                           logoff=data.get("logoff", True) is not False)
        await self._safe_send(ws, {"type": "left", "message": "Left the room"})

    async def _leave_room_and_cleanup(self, session_id: str, sess: dict, quit_override: str = "",
                                      logoff: bool = True):
        """Shared core of _handle_leave_room (WebSocket /quit) and the
        raw-TCP LOGOFF handler (_handle_mrc_tcp_packet -- umrc-client's
        own /quit sequence). Sends the bridge's own exit announcement,
        never the client's (umrc-client sends its own NOTME exit-
        message packet first, which is intentionally not forwarded --
        see _handle_mrc_tcp_packet -- so every session gets one
        consistent, uniformly-styled announcement regardless of
        transport), then drops the session."""
        eff_nick = self._session_effective_nick(sess)
        room     = self._session_room(sess)

        if self.announce_join_part and eff_nick and room and sess.get("in_room"):
            exit_msg = _resolve_message_template(
                sess, "leave_msg_tpl", self.exit_message_tpl, eff_nick, extra=quit_override)
            await self.mrc.send_packet(MRCProtocol.create_message(eff_nick, self.config["bridge_bbs"], room, "NOTME", "", exit_msg))
            await self._sleep_delay()

        # LOGOFF follows uMRC: its client sends the exit message and then
        # LOGOFF when the caller quits, and its bridge sends no LOGOFF
        # when a connection just drops. Here the drop case never reaches
        # this method (see _delayed_session_logoff), and a terminal
        # caller who hangs up arrives with logoff=False.
        #
        # In July a LOGOFF in the spec's form (toRoom filled) was followed
        # by an IDENTIFY demand on rejoin, so LOGOFF was switched off.
        # It now goes out in uMRC's form (toRoom empty, see
        # create_logoff), and the IDENTIFY demands seen since were
        # explained by MRC Trust's key (handle + BBS name + BBS IP): they
        # followed BBS name changes. mrc_send_logoff_on_leave=false in
        # config.json turns it off again.
        if logoff and self.send_logoff_on_leave and eff_nick and room:
            await self.mrc.send_packet(
                MRCProtocol.create_logoff(eff_nick, self.config["bridge_bbs"], room))
            await self._sleep_delay()

        await self.db.delete_session_async(session_id)
        await self._sync_mystic_rooms()

    # ------------------------------------------------------------------
    # Raw-TCP handler -- umrc-client (github.com/codefenix-dev/uMRC)
    # connecting directly to this bridge, in place of the separate
    # umrc-bridge daemon. See handle_mrc_tcp_connection's own docstring.
    # ------------------------------------------------------------------

    async def _mrc_tcp_join(self, conn_id: int, handle: str, room: str):
        session_id = str(conn_id)
        try:
            await self._register_session_and_join(
                session_id, handle, room, self._mrc_tcp_remote_ip.get(conn_id, ""))
        except ValueError:
            # No wire-native way to reject a handle the way a WebSocket
            # client's {"type": "error"} reply does -- simply don't
            # create a session. Every subsequent packet from this
            # connection falls through _handle_mrc_tcp_packet's
            # "sess is None" branch and is silently ignored, exactly as
            # a WebSocket client that never sent a valid join_room
            # would be.
            logger.warning(f"MRC TCP client {conn_id} sent an invalid handle: {handle!r}")

    async def _mrc_tcp_change_room(self, conn_id: int, sess: dict, new_room: str):
        eff_nick = self._session_effective_nick(sess)
        old_room = self._session_room(sess)
        await self.mrc.send_packet(MRCProtocol.create_server_command(
            eff_nick, self.config["bridge_bbs"], old_room, f"NEWROOM:{old_room}:{new_room}"))
        await self._apply_room_change(str(conn_id), sess, new_room)

    async def _handle_mrc_tcp_packet(self, conn_id: int, parsed: dict):
        session_id = str(conn_id)
        from_user  = (parsed.get("from_user") or "").strip()
        from_room  = (parsed.get("from_room") or "").strip()
        to_user    = (parsed.get("to_user")   or "").strip()
        to_room    = (parsed.get("to_room")   or "").strip()
        message    = (parsed.get("message")   or "").strip()

        sess = self.db.get_session(session_id)

        if sess is None:
            # The only packet a fresh umrc-client connection sends
            # before a session exists is its own IAMHERE handshake
            # (main.c's enterChat()) -- anything else this early is
            # ignored.
            if message.upper().startswith("IAMHERE"):
                await self._mrc_tcp_join(conn_id, from_user, from_room)
            return

        up = message.upper()

        if to_user.upper() == "SERVER":
            # Client-to-bridge command packet (sendCmdPacket in
            # main.c). IAMHERE here is the periodic 59s keepalive on an
            # already-joined session -- just a liveness signal, no
            # rejoin needed (the initial IAMHERE was already consumed
            # above, before a session existed). LOGOFF (sent right
            # before an explicit /quit closes the socket) triggers the
            # same cleanup _handle_leave_room uses for a WebSocket
            # client's deliberate leave. NEWROOM:<old>:<new> is a real
            # room change -- forward it to the hub first (matching
            # _handle_server_cmd's own unconditional forward), then
            # apply the same local bookkeeping the WebSocket path uses.
            # Everything else (motd, TERMSIZE:, BBSMETA:, USERIP:, ...)
            # is forwarded to the hub verbatim, same as any server_cmd
            # _handle_server_cmd doesn't specifically rewrite.
            if up.startswith("IAMHERE"):
                # "IAMHERE:ACTIVE" / "IAMHERE:AWAY" -- keepalive_loop
                # sends the hub IAMHERE for this session, so remember
                # which status the client last reported.
                status = message.split(":", 1)[1].strip().upper() if ":" in message else ""
                if status in ("ACTIVE", "AWAY") and sess.get("iamhere_status") != status:
                    sess["iamhere_status"] = status
                    await self.db.save_session_async(session_id, sess)
                return
            if up.startswith("NICKCHANGED:"):
                # Client-to-bridge only: the client took the nick the hub
                # gave it in USERNICK. uMRC's bridge updates its routing
                # name and never sends this on to the hub.
                new_nick = message.split(":", 1)[1].strip()
                if new_nick and MRCProtocol.validate_handle(new_nick):
                    sess["nick"] = new_nick
                    await self.db.save_session_async(session_id, sess)
                return
            if up == "LOGOFF":
                await self._leave_room_and_cleanup(session_id, sess)
                return
            eff_nick = self._session_effective_nick(sess)
            room     = self._session_room(sess)
            if up.startswith("NEWROOM:"):
                try:
                    _, _old, new_room = message.split(":", 2)
                except ValueError:
                    return
                new_room = MRCProtocol.norm_room(new_room)
                await self.mrc.send_packet(MRCProtocol.create_server_command(eff_nick, self.config["bridge_bbs"], room, message))
                if new_room and new_room != room:
                    await self._apply_room_change(session_id, sess, new_room)
                return
            await self.mrc.send_packet(MRCProtocol.create_server_command(eff_nick, self.config["bridge_bbs"], room, message))
            return

        # Ordinary chat / DM. umrc-client's own join/exit announcement
        # packets (to_user="NOTME", empty to_room -- see sendMsgPacket's
        # 3 call sites in main.c) are intentionally not forwarded: the
        # bridge already generates its own join/leave announcements
        # uniformly on every transport (_apply_room_change /
        # _leave_room_and_cleanup); forwarding the client's own copy
        # too would double up on every join/part.
        if to_user.upper() == "NOTME" and not to_room:
            return
        if not message:
            return

        nick = self._session_effective_nick(sess)
        room = self._session_room(sess)

        # Split rather than _truncate_wire_message() -- real bug found
        # live (github.com/codefenix-dev/uMRC issue #27): a message
        # whose own client-side chunking didn't quite stay under this
        # bridge's wire budget had its tail silently dropped, losing
        # whole sentences with zero indication anything was lost.
        #
        # umrc-client's own plain chat line already embeds its own
        # styled display name into `message` itself (main.c's
        # gDisplayChatterName prefix), and uMRC sizes each packet as up
        # to MRC_MAX_MESSAGE_LEN chars of TYPED text with that prefix
        # on top. When the prefix is recognizable, the 140 budget
        # applies to the typed text after it: an in-budget line passes
        # through as one packet, exactly what the real umrc-bridge
        # daemon sends, and anything longer is split with the prefix
        # repeated on every chunk, so each piece keeps the sender's
        # name and text color. Lines without a recognizable prefix use
        # the split-at-140 behavior.
        prefix = _umrc_display_prefix(message, nick)
        if prefix:
            chunks = (_split_long_message(message[len(prefix):],
                                          cap=MRC_MAX_MESSAGE_LEN + len(prefix),
                                          repeat_prefix=prefix)
                      or [message])
        else:
            chunks = _split_long_message(message) or ['']

        for chunk in chunks:
            if not to_user:
                # Room chat carries the sender's room as to_room. An
                # empty to_room is umrc-client's /b broadcast to every
                # room (main.c sends it with toRoom ""), and umrc-bridge
                # forwards it unchanged, so it is kept empty here too.
                pkt = MRCProtocol.create_message(nick, self.config["bridge_bbs"], room, "",
                                                 room if to_room else "", chunk)
            else:
                # Directed message (/t, /r).
                pkt = MRCProtocol.create_message(nick, self.config["bridge_bbs"], room, to_user, "", chunk)
            await self._send_chat_packet(nick, pkt)

    async def handle_mrc_tcp_connection(self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter):
        """Raw-TCP counterpart of handle_websocket(), for a directly-
        connecting umrc-client (github.com/codefenix-dev/uMRC) -- lets
        a sysop point umrc-client's own bridge-host/bridge-port config
        at THIS process instead of running the separate umrc-bridge
        daemon, with zero changes to uMRC itself. Session state
        (self.db), room/DM routing (_sessions_in_room/_sessions_for_user
        via _on_upstream_packet), and every real wire packet umrc-client
        expects are all fully shared with the WebSocket path above --
        only the framing (newline-delimited raw packets, same shape as
        MRCConnection.receive_loop's own upstream-hub read loop) and
        the outbound encoding (_send_mrc_tcp_payload, not
        ws.send_json) differ. Only started at all if mrc_tcp_enabled is
        set in config.json -- see start_background_tasks."""
        if self._stopping:
            writer.close()
            return
        peer = writer.get_extra_info("peername")
        remote_ip = peer[0] if peer else ""

        # Connection-count caps -- found missing in a follow-up audit,
        # see MRC_TCP_MAX_CONNECTIONS's own comment. Rejected BEFORE
        # the connection is added to any tracking dict, before a
        # single byte of the MRC handshake is read.
        if len(self.mrc_tcp_clients) >= MRC_TCP_MAX_CONNECTIONS:
            logger.warning(
                f"MRC TCP connection from {remote_ip} refused: at the "
                f"global cap ({MRC_TCP_MAX_CONNECTIONS})")
            try:
                writer.close()
            except Exception:
                pass
            return
        if remote_ip:
            per_ip = sum(1 for ip in self._mrc_tcp_remote_ip.values() if ip == remote_ip)
            if per_ip >= MRC_TCP_MAX_CONNECTIONS_PER_IP:
                logger.warning(
                    f"MRC TCP connection from {remote_ip} refused: at the "
                    f"per-IP cap ({MRC_TCP_MAX_CONNECTIONS_PER_IP})")
                try:
                    writer.close()
                except Exception:
                    pass
                return

        conn_id = id(writer)
        self.mrc_tcp_clients[conn_id] = writer
        self._mrc_tcp_remote_ip[conn_id] = remote_ip
        logger.info(f"MRC TCP client connected: {conn_id} ({self._mrc_tcp_remote_ip[conn_id]})")

        buf = b""
        try:
            while True:
                chunk = await reader.read(4096)
                if not chunk:
                    break
                buf += chunk
                while b"\n" in buf:
                    raw, buf = buf.split(b"\n", 1)
                    line = raw.decode(errors="ignore").strip()
                    if not line:
                        continue
                    try:
                        parsed = MRCProtocol.parse_packet(line)
                    except Exception as e:
                        logger.warning(f"MRC TCP client {conn_id} sent an unparsable packet: {e}")
                        continue
                    try:
                        await self._handle_mrc_tcp_packet(conn_id, parsed)
                    except Exception:
                        logger.exception(f"Error handling MRC TCP packet from {conn_id}")
                if len(buf) > MRC_TCP_MAX_LINE_BYTES:
                    logger.warning(
                        f"MRC TCP client {conn_id} sent {len(buf)} bytes with "
                        f"no line terminator (cap {MRC_TCP_MAX_LINE_BYTES}) -- "
                        f"closing connection")
                    break
        except (asyncio.CancelledError, ConnectionResetError):
            pass
        except Exception as e:
            logger.warning(f"MRC TCP client {conn_id} read error: {e}")
        finally:
            self.mrc_tcp_clients.pop(conn_id, None)
            self._mrc_tcp_remote_ip.pop(conn_id, None)
            session_id = str(conn_id)
            sess = self.db.get_session(session_id)
            if sess:
                eff_nick = self._session_effective_nick(sess)
                room     = self._session_room(sess)
                if self._stopping:
                    pass    # the next start discards saved sessions
                elif eff_nick and room and sess.get("in_room") and self.ws_disconnect_grace_seconds > 0:
                    key = self._pending_disconnect_key(eff_nick)
                    old = self.pending_disconnects.get(key)
                    if old and not old.done():
                        old.cancel()
                    task = asyncio.create_task(
                        self._delayed_session_logoff(conn_id, eff_nick, room))
                    task.mrc_room = room
                    self.pending_disconnects[key] = task
                    logger.info(f"MRC TCP client disconnected: {conn_id} (grace {self.ws_disconnect_grace_seconds:.1f}s for handle={eff_nick} room={room})")
                else:
                    await self.db.delete_session_async(session_id)
                    await self._sync_mystic_rooms()
                    logger.info(f"MRC TCP client disconnected: {conn_id}")
            else:
                logger.info(f"MRC TCP client disconnected: {conn_id}")
            try:
                writer.close()
            except Exception:
                pass

    # ------------------------------------------------------------------
    # Background tasks
    # ------------------------------------------------------------------

    async def keepalive_loop(self):
        interval = _safe_loop_interval(self.config, "iamhere_interval_seconds", 60)
        while True:
            await asyncio.sleep(interval)
            if not self.mrc.connected:
                continue
            for _, sess in self._live_sessions().items():
                if not sess.get("in_room"):
                    continue
                eff_nick = self._session_effective_nick(sess)
                room     = self._session_room(sess)
                if eff_nick and room:
                    # A uMRC client reports AWAY after 10 minutes idle in
                    # its own IAMHERE; pass that on instead of ACTIVE.
                    status = sess.get("iamhere_status") or "ACTIVE"
                    await self.mrc.send_packet(MRCProtocol.create_iamhere(eff_nick, self.config["bridge_bbs"], room, status))

    async def _periodic_userlist_refresh(self):
        interval = _safe_loop_interval(self.config, "userlist_refresh_interval_seconds", 30)
        while True:
            await asyncio.sleep(interval)
            if not self.mrc.connected:
                continue
            for _, sess in self._live_sessions().items():
                if not sess.get("in_room"):
                    continue
                room = self._session_room(sess)
                if room:
                    await self._send_userlist_control(room)

    async def _periodic_stats_refresh(self):
        """Feeds the ticker/banner text pool AND (see
        _send_stats_control's docstring) the umrc-client stats-file
        feature's real data source. One request per
        room-with-active-sessions, same shape as
        _periodic_userlist_refresh, just a longer default interval --
        stats are far less time-sensitive than a room's user list."""
        interval = _safe_loop_interval(self.config, "stats_refresh_interval_seconds", 120)
        while True:
            await asyncio.sleep(interval)
            if not self.mrc.connected:
                continue
            for _, sess in self._live_sessions().items():
                if not sess.get("in_room"):
                    continue
                room = self._session_room(sess)
                if room:
                    await self._send_stats_control(room)

    async def start_background_tasks(self, app):
        await self.mrc.start()
        self.tasks.append(asyncio.create_task(self.keepalive_loop()))
        self.tasks.append(asyncio.create_task(self._periodic_userlist_refresh()))
        self.tasks.append(asyncio.create_task(self._periodic_stats_refresh()))
        if self.mrc_tcp_enabled:
            # Real live misconfiguration this catches: unlike
            # web_listen_host (which legitimately wants a real
            # reachable IP for browser clients possibly on other
            # machines), umrc-client's own connect() call
            # (main.c's enterChat()) is hardcoded to the literal
            # string "localhost" -- its cfg.host config field is
            # display-only, never used for the actual connection. A
            # listener bound to anything other than a loopback address
            # (or 0.0.0.0, which includes loopback) can NEVER accept
            # that connection no matter how reachable it otherwise is
            # -- umrc-client will report "cannot connect to the
            # bridge" with no indication why. Confirmed live: a sysop
            # who (reasonably) mirrored the web_listen_host pattern by
            # setting this to the box's real LAN IP hit exactly this.
            if self.mrc_tcp_listen_host not in ("127.0.0.1", "localhost", "::1", "0.0.0.0", "::"):
                logger.warning(
                    f"mrc_tcp_listen_host is {self.mrc_tcp_listen_host!r} -- "
                    f"umrc-client always connects to literal 'localhost' "
                    f"(its own bridge-host setting is display-only), so a "
                    f"listener not bound to a loopback address (or "
                    f"0.0.0.0) will NEVER accept its connection. Use "
                    f"127.0.0.1 (or 0.0.0.0 to also allow non-local "
                    f"clients) unless you have a specific reason not to.")
            self._mrc_tcp_server = await asyncio.start_server(
                self.handle_mrc_tcp_connection, self.mrc_tcp_listen_host, self.mrc_tcp_listen_port)
            logger.info(
                f"MRC TCP listener (umrc-client compatible) on "
                f"{self.mrc_tcp_listen_host}:{self.mrc_tcp_listen_port}")
        if self.mrc_stats_file_path:
            self.tasks.append(asyncio.create_task(self._periodic_mrc_stats_file_refresh()))
            logger.info(f"MRC stats file enabled: {self.mrc_stats_file_path}")

    async def close_clients(self, app):
        """The bridge was told to stop: say goodbye to everyone connected.
        Without this the web server waits for open chats to end by
        themselves, and wait_closed() below for the raw TCP clients.
        Browsers and terminal sessions reconnect on their own."""
        self._stopping = True
        if self._mrc_tcp_server:
            self._mrc_tcp_server.close()        # no new ones

        async def close_ws(ws):
            await ws.close(code=aiohttp.WSCloseCode.GOING_AWAY,
                           message=b'MRC bridge is restarting')

        async def close_tcp(writer):
            writer.close()
            await writer.wait_closed()

        tcp_clients = list(self.mrc_tcp_clients.values())
        closing = ([asyncio.ensure_future(close_ws(ws))
                    for ws in list(self.websockets.values())]
                   + [asyncio.ensure_future(close_tcp(w)) for w in tcp_clients])
        if not closing:
            return
        logger.info(f"Stopping: closing {len(closing)} client connection(s)")
        _, slow = await asyncio.wait(closing, timeout=CLOSE_WAIT_SECONDS)
        for task in slow:
            task.cancel()
        await asyncio.gather(*closing, return_exceptions=True)
        for writer in tcp_clients:      # whoever didn't take the last bytes
            writer.transport.abort()

    async def cleanup_background_tasks(self, app):
        for t in self.tasks:
            t.cancel()
        await asyncio.gather(*self.tasks, return_exceptions=True)
        if self._mrc_tcp_server:
            self._mrc_tcp_server.close()
            try:
                await asyncio.wait_for(self._mrc_tcp_server.wait_closed(),
                                       CLOSE_WAIT_SECONDS)
            except asyncio.TimeoutError:
                logger.warning("MRC TCP listener did not finish closing")
        await self.mrc.stop()


# ------------------------------------------------------------------
# App factory + entry point
# ------------------------------------------------------------------

def create_app(config_path: Optional[str] = None) -> web.Application:
    bridge = BridgeApp(config_path)
    app    = web.Application()
    app["bridge"] = bridge

    app.router.add_get("/ws",                bridge.handle_websocket)
    app.router.add_get("/mrcws",             bridge.handle_websocket)  # nginx proxy alias
    app.router.add_get("/",                  bridge.handle_index)
    app.router.add_get("/static/{filename}", bridge.handle_static)

    app.on_startup.append(bridge.start_background_tasks)
    app.on_shutdown.append(bridge.close_clients)
    app.on_cleanup.append(bridge.cleanup_background_tasks)
    return app


if __name__ == "__main__":
    cfg_path = os.environ.get("MRC_BRIDGE_CONFIG")
    app = create_app(cfg_path)
    cfg = _load_config(cfg_path)

    # Default to localhost-only so the bridge can't be reached except via
    # nginx's /mrcws proxy (which does auth_request). Users on the same VM
    # who explicitly want a public bind can set web_listen_host: "0.0.0.0"
    # in mrc/bridge/config.json.
    # MRC_BRIDGE_LISTEN_HOST: set by the Windows service, where no nginx
    # proxies /mrcws and browsers connect to this port directly (web
    # clients still need a valid BBS login cookie; see handle_websocket).
    host = os.environ.get("MRC_BRIDGE_LISTEN_HOST") or cfg.get("web_listen_host", "127.0.0.1")
    port = int(cfg.get("web_listen_port", 8080))

    logger.info(f"Starting MRC Bridge on {host}:{port}")
    # close_clients() has said goodbye by then; this is for the rest.
    web.run_app(app, host=host, port=port, shutdown_timeout=CLOSE_WAIT_SECONDS)
