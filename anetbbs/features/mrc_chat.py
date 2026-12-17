"""
Telnet/SSH/rlogin MRC chat — terminal client for the ANetBBS MRC bridge.

Architecture: connects to the LOCAL mrc/bridge/ via WebSocket (JSON).
The bridge holds one TCP+trust connection to the upstream hub and fans every
message to all attached clients (web + terminal). Reusing the bridge means:
  - one BBS identity on the hub (trust state persists)
  - web and terminal users on this BBS share rooms
  - no reconnect storms when terminal users join/leave

Bridge JSON API:
  inbound  → {"type": "join_room"|"send_message"|"direct_message"|
                       "server_cmd"|"leave_room"|"ping", ...}
              join_room's "ip" field carries this caller's real remote
              address (see _caller_ip()) -- the bridge has no way to
              observe it itself for this client, since the WebSocket
              connection to the bridge always originates from
              localhost. Needed so the bridge can forward the
              reference client's own USERIP: packet on join; omitting
              it silently means the hub never learns which real caller
              a given handle is connecting from.
  outbound → {"type": "chat"|"system"|"private"|"action"|"error"|...,
               "user": ..., "bbs": ..., "room": ..., "body": ...}

Display layout (80×24 default):
  row 1         : status bar  [#room]  topic  · PAUSED+N · mentions · latency
  rows 2..N-1   : chat area (direct-draw, cleared+redrawn from _display_lines deque)
  row N         : input line  "> ..."  (only redrawn by _draw_input_line; never
                  touched by _redraw_chat_area so SSH client echo is preserved)

Scrollback:
  _scroll_offset > 0  = paused; _emit increments offset so the view stays locked.
  Up/Down arrows scroll 1 line; /scroll [n] scrolls n lines; /scroll 0 = live view.
  Sending a message snaps view to live so the user sees their own message.
"""
from ..core.mrc_bridge_token import bridge_headers as _bridge_headers
import asyncio
import json
import logging
import re
import time
from collections import deque
from datetime import datetime, timedelta
from typing import Optional

from .base_chat import BaseChatSystem
from ..core.protocols import SessionProtocol

# mrc/ is a sibling top-level package to anetbbs/ (both under the repo
# root), not a submodule of it -- see mrc/mystic_client/theme_layout.py's
# own module docstring for the .ini/.ans coordinate format this parses.
from mrc.mystic_client.theme_layout import load_theme_layout, extract_art_segment, best_fit_mode, art_char_at


MAX_OUTGOING_CHARS = 140        # MRC hub hard limit
# Real vulnerability found in a security audit: _read_chat_line() (and
# its AsciiMRCChat/PetsciiMRCChat overrides) reads raw bytes straight
# off self.session.reader one at a time, accumulating into a plain
# list/buffer with NO length cap while waiting for '\r'/'\n' -- unlike
# core/session.py's own read_line(), which was already fixed for this
# exact bug class in a prior auth-security audit (see that method's own
# docstring: "no cap existed on line length ... a client that never
# sends \\r could hold this loop open indefinitely, growing the buffer
# without bound"). _read_chat_line() bypasses read_line() entirely (see
# mrc_chat_petscii.py's module docstring for why -- AFK avoidance), so
# it never inherited that fix. A caller that just never sends a line
# terminator could grow this buffer without bound, a per-connection
# memory DoS identical in shape to the one read_line() already closed.
# 2048 matches read_line()'s own cap; extra input beyond it is silently
# dropped (still consumed from the stream, still echoed) rather than
# raising, so the loop keeps making forward progress exactly like
# read_line() does.
MAX_CHAT_INPUT_LEN = 2048
# Longest input line a user can type or paste, matching umrc-client's
# 280-char input limit. Smaller than MAX_CHAT_INPUT_LEN above, so it
# also bounds the raw buffer; input past it is ignored and not echoed.
# A full line still splits into at most three wire chunks.
MAX_CHAT_LINE_LEN = 280
# Literal prefix the bridge's _normalize_server_cmd/_handle_server_cmd
# path sends verbatim as Field7 for a broadcast ("BROADCAST {text}") --
# fixed, not session-dependent, unlike handle/dm/action overhead which
# the bridge computes and pushes to the client (see _chat_wire_cap etc.
# below). Must match mrc/bridge/main.py's own "BROADCAST " literal.
_BROADCAST_PREFIX = 'BROADCAST '
SCROLLBACK_LINES   = 500        # local ring buffer
PING_INTERVAL      = 60         # seconds between WS pings
AWAY_AFTER         = 600        # seconds idle before IAMHERE AWAY
INBOX_MAX          = 2000       # bridge events waiting to be drawn
# Waits before each reconnect try after the bridge link drops: about
# 10 s in all, inside the bridge's 12 s grace before it logs the caller off.
RECONNECT_DELAYS   = (0.5, 1.5, 3, 5)


def _ws_close_reason(ws) -> str:
    """Why a WebSocket ended, for logs and the caller: close code and
    error, if any."""
    parts = [f'close code {ws.close_code}']
    try:
        exc = ws.exception()
    except Exception:
        exc = None
    if exc is not None:
        parts.append(f'{type(exc).__name__}: {exc}')
    return ', '.join(parts)
TICKER_TICK_SECONDS = 1.5       # ticker redraw/advance interval
# Real bug found live: a message needing 2+ wire chunks (a decorated
# display handle's prefix/suffix overhead can eat enough of the
# 140-char budget to force a split well under what looks like a "long"
# message) got sent with zero delay between chunks -- the bridge's
# default per-connection rate limiter (message_rate_seconds=0.5s)
# always rejected the 2nd+ chunk with "Rate limit: please slow down.",
# since two sends 0ms apart can never clear a 0.5s minimum gap. This
# is intentionally a bit above the bridge's own default so a normal,
# unconfigured install never hits this from its own splitting.
# 0.75s also matches umrc-client's own chunk spacing and the bridge's
# MRC_CHAT_PACKET_SPACING, which the hub's flood control requires.
WIRE_CHUNK_DELAY = 0.75

# Static fallback content for the scrolling ticker (see _ticker_items) --
# always in rotation alongside any live hub-pushed BANNER:/STATS: text,
# so the ticker is never empty on a quiet install with no live banners.
TICKER_TIPS = (
    'Tip: /helpserver shows the full command list.',
    'Tip: Tab-complete a nick while typing.',
    'Tip: /mentions shows who mentioned you.',
    'Tip: [<] [>] arrows cycle your outgoing text color.',
    'Tip: /r replies to the last direct message you received.',
)

logger = logging.getLogger(__name__)

# ── ANSI helpers ────────────────────────────────────────────────────────────

# Also matches a bare BEL (\x07, prepended ahead of mention/DM alerts --
# see _handle_event) -- zero-width on a real terminal (it just rings the
# bell) but was being counted as one visible column by _visible_len,
# throwing the sidebar/status-bar/ticker border one column out of
# alignment on exactly the rows that happened to bell. Reported live on
# the Pi as one specific row still misaligned after the other border
# fixes, on a message that happened to mention the caller's own handle.
_ANSI_SEQ_RE = re.compile(r'\x1b(?:\[[0-9;?]*[ -/]*[@-~]|[78])|\x07')

# Pipe-color → ANSI SGR (Synchronet/MRC |NN convention)
_PIPE_COLORS = {
    '00': '30', '01': '34', '02': '32', '03': '36',
    '04': '31', '05': '35', '06': '33', '07': '37',
    # Bright (08-15) are bold + base color -- bare aixterm 90-97 isn't
    # recognized by MagiTerm/NetRunner/PuTTY (silently no color shown);
    # SyncTerm supports both, which is why this only showed up there.
    '08': '1;30', '09': '1;34', '10': '1;32', '11': '1;36',
    '12': '1;31', '13': '1;35', '14': '1;33', '15': '1;37',
}
_PIPE_RE = re.compile(r'\|(\d{2})')

# ← → arrow keys cycle through these pipe codes for outgoing text color
_COLOR_SEQ = ['07','15','14','13','12','11','10','09',
              '08','06','05','04','03','02','01','00']

# /set palette -- a light, cosmetic-only recolor of the chrome elements
# that are drawn from one centralized place each (status-bar room tag +
# clock, sidebar header/nicks, ticker line), mirroring the scope of the
# web client's 5 CSS themes (mrc/index.html's theme-* classes) without
# attempting their broader page-wide effect -- there's no CSS cascade in
# a terminal, so recoloring every individual hardcoded escape sequence
# scattered across chat-message rendering (CTCP formatting, /set output,
# per-message-type colors, etc.) would be a much larger, riskier rewrite
# than what "light picker" was scoped for. 'default' preserves this
# file's original hardcoded colors byte-for-byte.
_TERM_PALETTES = {
    'default': {'accent': '36', 'accent_b': '1;96', 'dim': '2;36'},
    'green':   {'accent': '32', 'accent_b': '1;32', 'dim': '2;32'},
    'amber':   {'accent': '33', 'accent_b': '1;33', 'dim': '2;33'},
    'cyan':    {'accent': '36', 'accent_b': '1;36', 'dim': '2;36'},
    'mono':    {'accent': '37', 'accent_b': '1;37', 'dim': '2;37'},
    # Named after pn-mrc137-alpha.zip's bundled Mystic BBS MRC themes.
    # These 5 also trigger the full Mystic screen recreation (real
    # border art + exact element positions from the matching .ini --
    # see _MYSTIC_PALETTE_NAMES/_sync_mystic_layout below and
    # theme_layout.py), not just a color swap like the 5 above -- these
    # accent colors are the InitialFGClr the matching .ini's own
    # TOPANSI/BOTANSI entries specify, not an independent invention.
    'original': {'accent': '34', 'accent_b': '1;34', 'dim': '2;34'},
    'minimal':  {'accent': '37', 'accent_b': '2;37', 'dim': '2;30'},
    'bitchx':   {'accent': '32', 'accent_b': '1;32', 'dim': '2;32'},
    '2leet4u':  {'accent': '35', 'accent_b': '1;35', 'dim': '2;35'},
    'least':    {'accent': '37', 'accent_b': '37',   'dim': '2;37'},
}

# Palettes that trigger the full Mystic screen recreation (border art +
# repositioned elements), not just the chrome-color swap the other 5
# palettes get.
_MYSTIC_PALETTE_NAMES = frozenset({'original', 'minimal', 'bitchx', '2leet4u', 'least'})


# Real vulnerability found in a security audit: _pipe_to_ansi() only
# ever rewrote |NN pipe-color tokens -- it never touched any raw
# \x1b (ESC) byte already present in the inbound text, and every
# display call site in this file funnels chat bodies through it. MRC
# connects this BBS to an external, multi-BBS relay network, so any
# user on ANY affiliated BBS could put a raw ANSI/CSI/OSC escape
# sequence in a chat message or DM and have it written straight to an
# ANSI-mode ANetBBS user's real terminal (screen clears, spoofed
# prompts, cursor tricks). _INJECTED_ANSI_RE matches well-formed CSI/
# OSC sequences so they're removed cleanly (no leftover bracket/digit
# text visible in chat); _CONTROL_RE is the actual safety net --
# chat bodies are legitimately single-line plain text, so stripping
# the WHOLE C0 control range (+ DEL) guarantees a bare or malformed
# ESC can never survive even if it doesn't match the tidy pattern.
# Applied here (the one place every inbound body already passes
# through) rather than needing every call site patched individually.
_INJECTED_ANSI_RE = re.compile(r'\x1b(?:\[[0-9;?]*[A-Za-z]|\][^\x07\x1b]*(?:\x07|\x1b\\)|[()][0-9A-Za-z]|[A-Za-z0-9=><~])')
_CONTROL_RE = re.compile(r'[\x00-\x1f\x7f]')


def _pipe_to_ansi(s: str) -> str:
    if not s:
        return ''
    s = _CONTROL_RE.sub('', _INJECTED_ANSI_RE.sub('', s))
    def _sub(m):
        return f'\x1b[{_PIPE_COLORS.get(m.group(1), "37")}m'
    return _PIPE_RE.sub(_sub, s) + '\x1b[0m'


def _strip_pipe(s: str) -> str:
    # Same fix as _pipe_to_ansi() above -- some call sites pre-strip
    # ANSI via _ANSI_SEQ_RE before calling this, but not all (e.g. the
    # /mentions log stores this value for LATER display without that
    # pre-strip), so the same two-pass removal is baked in here too
    # rather than relying on every caller to remember it.
    return _CONTROL_RE.sub('', _INJECTED_ANSI_RE.sub('', _PIPE_RE.sub('', s)))


def _visible_len(text: str) -> int:
    n, pos = 0, 0
    while pos < len(text):
        m = _ANSI_SEQ_RE.match(text, pos)
        if m:
            pos = m.end()
            continue
        n += 1
        pos += 1
    return n


def _truncate_visible(text: str, max_v: int) -> str:
    """Truncate text to max_v visible characters; always appends ANSI reset."""
    if max_v <= 0:
        return '\x1b[0m'
    out, vis, pos = [], 0, 0
    while pos < len(text):
        m = _ANSI_SEQ_RE.match(text, pos)
        if m:
            out.append(m.group(0)); pos = m.end(); continue
        if vis >= max_v:
            break
        out.append(text[pos]); vis += 1; pos += 1
    return ''.join(out) + '\x1b[0m'


def _word_wrap(text: str, width: int, indent: str = '') -> list:
    """Return list of display lines, each ≤ width visible chars.
    Continuation lines are prefixed with *indent* (already counted in width)."""
    if width <= 0:
        return [text]

    # A literal '\n'/'\r\n' in *text* (e.g. a multi-line MOTD/banner from
    # the MRC bridge, sent as one string with its own intentional line
    # breaks) is a hard break, not reflowable whitespace -- found live on
    # the Pi at 40 columns: the tokenizer below only charges a whitespace
    # token 1 column against the width budget, but the terminal itself
    # resets to column 0 at the embedded '\n', so its internal column
    # count and the real cursor position diverge and the next word lands
    # stranded alone at the left margin. Splitting into hard-break
    # segments first and word-wrapping each independently keeps the
    # source's own line structure (including blank lines) intact.
    if '\n' in text or '\r' in text:
        lines = []
        for segment in re.split(r'\r\n|\r|\n', text):
            lines.extend(_word_wrap(segment, width, indent=indent) if segment else [''])
        return lines

    if _visible_len(text) <= width:
        return [text]

    tokens = re.split(r'(\s+)', text)
    lines, cur_parts, cur_vis = [], [], 0
    indent_vis = _visible_len(indent)

    def flush():
        if cur_parts:
            lines.append(''.join(cur_parts))

    for tok in tokens:
        if not tok:
            continue
        tok_vis = _visible_len(tok)
        if tok.isspace():
            if not cur_parts:
                continue
            if cur_vis + tok_vis <= width:
                cur_parts.append(tok); cur_vis += tok_vis
            else:
                flush(); cur_parts = [indent]; cur_vis = indent_vis
            continue
        if cur_vis + tok_vis <= width:
            cur_parts.append(tok); cur_vis += tok_vis
        else:
            flush()
            if indent_vis + tok_vis > width:
                # hard-cut oversized word
                cur_parts = [indent + _truncate_visible(tok, width - indent_vis)]
                lines.append(''.join(cur_parts))
                cur_parts = []; cur_vis = indent_vis
            else:
                cur_parts = [indent, tok]; cur_vis = indent_vis + tok_vis
    flush()
    return lines if lines else [text]


def _split_for_wire(text: str, cap: int = MAX_OUTGOING_CHARS,
                    repeat_prefix: str = '') -> list:
    """Split text into wire-safe chunks (≤ cap chars each, INCLUDING
    `repeat_prefix` on every chunk).

    `repeat_prefix`, if given, is something that must be present at the
    start of every chunk on the wire -- e.g. the sender's active color
    pipe-code for a room-chat message. Real bug this closes: each chunk
    is sent as its own fully independent MRC message (a separate
    send_message call, not a client-side word-wrap of one received
    message -- see _chat_loop), so a color code set once at the start
    of the ORIGINAL long line only ever survived into the first chunk.
    Every later chunk arrived with no color of its own and rendered in
    whatever default/leftover color happened to be active on each
    recipient's client -- reported live as "loses its color" partway
    through a long message. Passing the same prefix in here budgets
    room for it up front and re-applies it to every chunk, not just
    the first.
    """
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


_TZ_OFFSET_RE = re.compile(r'^([+-]?)(\d{1,2})(?::?(\d{2}))?$')

# Common named-zone shortcuts for /set tz -- fixed offsets, not DST-aware
# (this feature is deliberately a plain UTC-offset, per the locked-in
# design decision; a caller observing daylight time picks the *DT name,
# not the *ST one, same as anyone reading a timezone abbreviation table).
# Requested directly (a raw "+/-5" offset was reported as "confusing"
# live on the Pi) -- North America is the primary set given this is a
# US-hosted BBS network, plus a handful of the other most common ones.
_TZ_ALIASES = {
    'UTC': 0, 'GMT': 0, 'Z': 0,
    'EST': -300, 'EDT': -240,
    'CST': -360, 'CDT': -300,
    'MST': -420, 'MDT': -360,
    'PST': -480, 'PDT': -420,
    'AKST': -540, 'AKDT': -480,
    'HST': -600,
    'AST': -240, 'ADT': -180,
    'BST': 60, 'CET': 60, 'CEST': 120,
    'EET': 120, 'EEST': 180,
    'IST': 330, 'JST': 540,
    'AWST': 480, 'ACST': 570, 'ACDT': 630,
    'AEST': 600, 'AEDT': 660,
    'NZST': 720, 'NZDT': 780,
}


def _parse_tz_offset(value: str):
    """Parse a /set tz value -- a named zone ('EST', 'PDT', 'UTC', ...,
    see _TZ_ALIASES) or a raw offset ('-5', '+05:30', '0530') -- into
    minutes from UTC, or None if unparseable/out of range."""
    v = (value or '').strip()
    if not v:
        return None
    alias = _TZ_ALIASES.get(v.upper())
    if alias is not None:
        return alias
    m = _TZ_OFFSET_RE.match(v)
    if not m:
        return None
    sign = -1 if m.group(1) == '-' else 1
    hours = int(m.group(2))
    minutes = int(m.group(3)) if m.group(3) else 0
    if hours > 14 or minutes > 59:
        return None
    total = sign * (hours * 60 + minutes)
    return total if -720 <= total <= 840 else None


# ── MRCChat class ───────────────────────────────────────────────────────────

class MRCChat(BaseChatSystem):

    DEFAULT_BRIDGE_URL = 'ws://127.0.0.1:8080/ws'
    DEFAULT_ROOM       = 'lobby'

    def __init__(self, session: SessionProtocol):
        super().__init__(session)
        self._ws               = None
        self._aiohttp_session  = None
        self._recv_task        = None
        self._bridge_url       = None
        self._inbox_dropped    = 0
        self._ping_task        = None
        self._connected        = False
        self._handle           = ''
        self._room             = self.DEFAULT_ROOM
        self._topic            = ''
        self._mention_count    = 0
        self._mention_log      = deque(maxlen=50)
        self._known_users      = set()
        self._last_dm_from     = ''  # for /r (reply-to-last-DM), see _handle_event
        # /set pin <user> -- "sticky DM", terminal equivalent of the web
        # client's click-a-name-to-stick-DM feature (stickyDmUser in
        # anetbbs/templates/mrc/index.html). '' means off. Deliberately
        # NOT persisted via set_prefs/BridgeDB like palette/ticker/tz/etc
        # -- matches the web version exactly (stickyDmUser is a plain JS
        # variable, reset on page reload, never saved server-side); a
        # pin silently surviving into a LATER, unrelated session would
        # be a privacy surprise (messages meant for the room quietly
        # going to someone you pinned days ago), not a convenience.
        # Cleared on disconnect/reconnect for the same reason -- see
        # _chat_loop()'s plain-message branch for where this is read.
        self._pin_target       = ''

        # Input-history recall on Ctrl+Up/Down (locked-in keybinding --
        # plain Up/Down stay bound to chat-scroll, this file's existing,
        # already-shipped convention). _history_pos is None when not
        # currently navigating (i.e. sitting on a fresh, unsent line);
        # _history_draft holds whatever the user had typed before the
        # first Ctrl+Up, restored on Ctrl+Down past the newest entry.
        self._input_history    = deque(maxlen=50)
        self._history_pos      = None
        self._history_draft    = ''

        # /set palette -- see _TERM_PALETTES. This is only the
        # hardcoded pre-join fallback; _apply_prefs() overwrites it with
        # the caller's own persisted choice (via set_prefs/BridgeDB
        # profile, same round-trip as prefix/suffix/ticker/etc) once the
        # 'joined' event arrives. Default is 'original' (Jerry: "make
        # original the default theme, please") -- was 'default'
        # (ANetBBS's own plain layout) before that.
        self._palette_name    = 'original'
        # Set by _sync_mystic_layout() (called from _enter_split_screen
        # and the /set palette handler) whenever _palette_name is one of
        # the 5 Mystic-named palettes -- a real ThemeLayout (see
        # theme_layout.py) whose coordinates then drive scroll region /
        # input row / ticker row / status placement instead of this
        # file's own generated layout. None for the other 5 palettes,
        # which keep today's existing rendering untouched.
        self._mystic_layout   = None
        # Wire chars the bridge prepends before the typed message (styled
        # display handle for room chat, DM wrapper prefix for /t) -- sent by
        # the bridge on 'joined' (see mrc/bridge/main.py
        # _session_display_handle_wire_len/_session_dm_overhead). The bridge
        # hard-truncates the final packet at 140 chars *after* prepending
        # this, so outgoing chunks must be capped at 140 minus this to avoid
        # the tail silently getting cut off server-side. Matches the web
        # client's handleOverheadChars/dmOverheadChars (mrc/index.html).
        self._handle_overhead  = 0
        self._dm_overhead      = 0
        # Same idea, for /me: the bridge wraps action text in its own
        # fixed-color "|15* |13{nick} ...|07" (NOT the user's style --
        # see mrc/bridge/main.py's _session_action_overhead), so this
        # also has to be reserved from the 140-char budget. Previously
        # unaccounted for entirely -- /me always budgeted against the
        # full 140 with zero reservation, so a long action's tail got
        # silently cut off server-side with no warning.
        self._action_overhead  = 0
        self._scrollback       = deque(maxlen=SCROLLBACK_LINES)
        self._display_lines    = deque(maxlen=SCROLLBACK_LINES)  # rendered lines for screen
        # Short-lived notices (see _show_transient_notice) -- kept OUT of
        # _scrollback/_display_lines deliberately: these are general
        # cross-protocol "X just logged into the BBS" alerts (see
        # core/session.py's _start_presence_alert_watchdog), not MRC room
        # chat history, so they shouldn't pollute /mentions or the
        # permanent scrollback log. Each entry is
        # [expire_at_monotonic, unique_token, [rendered_lines]].
        self._transient_notices = []
        # The asyncio.Task each _show_transient_notice() call spawns to
        # expire itself -- stored (not fire-and-forget) so it can be
        # cancelled on session teardown, same as _recv_task/_ping_task/
        # _ticker_task below. Self-discards via add_done_callback.
        self._pending_notice_tasks = set()
        self._split_screen     = True
        self._input_lock       = asyncio.Lock()
        self._input_buf        = []
        self._color_idx        = 0          # index into _COLOR_SEQ; '07' = default
        self._latency_ms       = None
        self._last_input_time  = time.time()
        self._is_away          = False
        self._quit_requested   = False
        self._scroll_offset    = 0   # 0 = latest; >0 = lines scrolled up

        # Terminal geometry — overwritten by _enter_split_screen
        self._term_lines   = 24
        self._term_columns = 80
        self._status_row   = 1
        self._scroll_top   = 2
        self._scroll_bottom = 23
        self._input_row    = 24

        # Nick-list sidebar (see _enter_split_screen/_sidebar_lines) --
        # only enabled on wide-enough terminals (matches the >=100-col
        # threshold this file already uses for the CPR terminal-size
        # probe). _chat_width is what _emit()'s word-wrap and
        # _redraw_chat_area actually target; it's the full terminal
        # width when no sidebar, or narrowed to leave room for it.
        self._sidebar_enabled = False
        self._sidebar_width   = 20
        self._chat_width      = 80

        # Scrolling ticker/banner (see _draw_ticker_line/_ticker_loop) --
        # a second fixed row, above the chat scroll region, rotating
        # through static tips + live hub-pushed BANNER: text + STATS:
        # text (both previously discarded/inert client-side -- see the
        # Phase A bridge notes on why STATS is opaque text, not
        # structured fields). Toggle wired to a real persisted pref in
        # a later phase; defaults on for now.
        self._show_ticker      = True
        self._ticker_row       = None   # set by _enter_split_screen
        self._ticker_task      = None
        self._ticker_pool      = deque(maxlen=20)
        self._ticker_idx       = 0
        self._ticker_scroll_pos = 0
        self._ticker_dwell     = 0

        # Twit/ignore list + broadcast shield (see mrc/bridge/main.py's
        # set_prefs/prefs_updated + _session_prefs) -- initialized from
        # the 'joined' event's prefs field, kept in sync via
        # prefs_updated after any /twit or future /set change.
        # Filtered-but-counted, not silently invisible -- matches the
        # reference client's model.
        self._twit_list             = set()
        self._twit_filter_enabled   = True
        self._broadcast_shield      = False
        self._twit_blocked_count    = 0
        self._shield_blocked_count  = 0
        # Real bug found live: the bell byte used to be baked directly
        # into the string handed to _emit(), which stores it in
        # _scrollback/_display_lines -- _redraw_chat_area() repaints the
        # last N stored lines on every new message, resize, /scroll,
        # sidebar toggle, etc, so a caller heard a bell every single
        # time a mentioned/DM/CTCP-reply line was still on screen, not
        # just once when it arrived. Fixed by never storing the bell:
        # every call site below rings it as a separate, non-stored
        # write right after _emit() returns, gated on this new
        # preference (uMRC has a "Use sound" setting; this mirrors it)
        # -- same set_prefs/_apply_prefs round-trip as twit/shield above.
        self._use_sound              = True
        # Room a fresh connect should land in, and clock rendering format --
        # both purely-local rendering hints synced from the bridge profile
        # (see mrc/bridge/main.py's _session_prefs), same pattern as
        # tz_offset below.
        self._default_room          = ''
        self._clock_format          = '24'

        # Remaining Phase A profile fields, surfaced via /set (see
        # _handle_slash's 'set' branch) -- local mirrors for /set list
        # display, kept in sync the same way as twit/shield above.
        self._enter_msg_tpl = ''
        self._leave_msg_tpl = ''
        self._quit_msg      = ''

        # Minutes offset from UTC for the clock widget + message
        # timestamps, settable via /set tz. All server-side timestamps in
        # this file are computed in UTC (see _local_now()) rather than
        # datetime.now(), which silently used the *server's* system
        # timezone -- correct on nobody's terminal except a caller who
        # happens to share the server's TZ (found live: server on UTC,
        # sysop on US Central, clock off by 5-6 hours). Defaults to 0
        # (UTC) until the caller sets their own offset; persisted via
        # set_prefs like the other /set fields above.
        self._tz_offset_minutes = 0

        # Full nick-style dict (prefix/suffix/colors), see mrc/bridge/
        # main.py's _session_style. Previously the terminal only ever
        # extracted typing_color out of this and discarded the rest --
        # /set prefix|suffix|color (below) needed somewhere to read
        # current values back from for /set list.
        self._style = {}

    # ── Menu entry point ────────────────────────────────────────────────────

    async def show_menu(self):
        # Called from ChatManager.show_menu() with no Flask app context
        # active (unlike _chat_flags() a few lines above it in chat.py,
        # which correctly scopes its own DB read in one) -- current_app
        # access here always raised RuntimeError, silently swallowed by
        # the bare except below, so this NEVER actually read
        # MRC_BRIDGE_PORT/MRC_BRIDGE_WS_URL from real config on any
        # install: every terminal MRC session silently fell back to the
        # hardcoded DEFAULT_BRIDGE_URL (port 8080) regardless of the
        # real bridge port (WEB_PORT+1, 5001 by default) -- a permanent,
        # silent connection failure for anyone actually using terminal
        # MRC, root-caused against a live sysop report of "connects on
        # web, not on terminal."
        from .bbs_ui import _app
        bridge_url = self.DEFAULT_BRIDGE_URL
        try:
            with _app().app_context():
                from flask import current_app
                url = current_app.config.get('MRC_BRIDGE_WS_URL')
                if url:
                    bridge_url = url
                else:
                    host   = current_app.config.get('MRC_BRIDGE_HOST', 'localhost')
                    port   = current_app.config.get('MRC_BRIDGE_PORT', 8080)
                    path   = current_app.config.get('MRC_BRIDGE_WS_PATH', '/ws')
                    scheme = 'wss' if current_app.config.get('MRC_BRIDGE_USE_SSL', False) else 'ws'
                    bridge_url = f'{scheme}://{host}:{port}{path.lstrip("/") and "/" + path.lstrip("/")}'
        except Exception:
            logger.warning('MRC terminal: could not resolve bridge URL from '
                           'config, falling back to %s', bridge_url, exc_info=True)

        username = (self.session.user.get('username')
                    if isinstance(self.session.user, dict)
                    else getattr(self.session.user, 'username', None)) or 'guest'
        handle = re.sub(r'\s+', '_', username)[:32]

        await self._connect_and_chat(bridge_url, handle, self.DEFAULT_ROOM)

    # ── Connect & chat ───────────────────────────────────────────────────────

    async def _connect_and_chat(self, bridge_url, handle, room):
        try:
            import aiohttp
        except ImportError:
            await self.session.write(
                '\r\n\x1b[31maiohttp not installed - cannot reach MRC bridge.\x1b[0m\r\n')
            return

        self._handle = handle
        self._room   = (room or self.DEFAULT_ROOM).strip().lstrip('#').lower()
        self._bridge_url = bridge_url

        await self.session.write(
            f'\r\n\x1b[36mConnecting to MRC bridge at {bridge_url} ...\x1b[0m\r\n')

        self._aiohttp_session = aiohttp.ClientSession()
        # Set before the try below so the finally: block can always check
        # it -- a failed connect returns from inside the try without ever
        # reaching the "chat_entered" line further down.
        _chat_started = None
        try:
            try:
                # Real gap found in a security/performance audit: no
                # explicit max_msg_size was set, leaving this connection
                # to the MRC bridge relying on aiohttp's own 4 MiB
                # default rather than a limit chosen for what this
                # protocol actually needs -- chat events are plain text,
                # never anywhere close to that size.
                self._ws = await self._open_ws(bridge_url, timeout=10)
            except (aiohttp.ClientError, asyncio.TimeoutError, OSError) as exc:
                # This message only ever reached the user's own terminal
                # screen -- gone the instant the menu redraws, and
                # invisible to the sysop entirely. Log it too so a
                # persistent connect failure (wrong port, bridge down)
                # shows up in the journal instead of only ever being
                # described secondhand as "an error that flashed by."
                logger.warning('MRC terminal: bridge connect to %s failed: %s',
                               bridge_url, exc)
                await self.session.write(
                    f'\x1b[31mBridge connect failed: {exc}\x1b[0m\r\n'
                    'Is the anetbbs-mrc-bridge service running?\r\n')
                return

            self._connected = True
            self._last_input_time = time.time()
            self._is_away = False

            await self._send_json(self._join_message())

            await self._enter_split_screen()
            # Lets core/session.py's _start_presence_alert_watchdog (the
            # general cross-protocol "X just logged in/out" alert) route
            # through _show_transient_notice instead of a raw write --
            # see that method's own docstring for the bug this fixes.
            # Cleared in finally: below on the way out.
            self.session._mrc_chat_notice_sink = self._show_transient_notice
            await self._emit(
                f'\x1b[32mJoined #{self._room} as {self._handle}.\x1b[0m  '
                'Type /helpserver for commands, /quit to leave.')
            await self._emit(
                '\x1b[33mTip:\x1b[0m use [<] [>] arrow keys to change outgoing text color.')
            # Matches the reference client's own permanent, non-blocking
            # connect notice ("Use /identify password for MRC Trust",
            # helper_protocol.c) -- purely informational; a registered
            # handle's trust status lapses after a stretch of weeks on
            # the real network, so it's worth surfacing even though
            # chat is never gated on it.
            await self._emit(
                '\x1b[33mTip:\x1b[0m /identify <pass> if your handle is registered (MRC Trust).')

            # "Who's on" detail: chat is a long-running activity
            # menu_engine.py's dispatch point can't describe beyond "in
            # chat" -- this is the one place that knows the room.
            presence = getattr(self.session, 'presence', None)
            if presence is not None:
                try:
                    presence.set_page(f'chat:mrc #{self._room}')
                except Exception:
                    pass
            if hasattr(self.session, '_heartbeat_node'):
                try:
                    self.session._heartbeat_node(action=f'MRC chat: #{self._room}')
                except Exception:
                    pass
            import time as _time
            _chat_started = _time.monotonic()
            if hasattr(self.session, '_log_activity'):
                try:
                    self.session._log_activity('chat_entered', f'mrc #{self._room}')
                except Exception:
                    pass

            self._recv_task = asyncio.create_task(self._recv_loop())
            self._ping_task = asyncio.create_task(self._ping_loop())
            self._ticker_task = asyncio.create_task(self._ticker_loop())
            await self._chat_loop()
        finally:
            await self._exit_split_screen()
            await self._disconnect()
            if getattr(self.session, '_mrc_chat_notice_sink', None) == self._show_transient_notice:
                self.session._mrc_chat_notice_sink = None
            presence = getattr(self.session, 'presence', None)
            if presence is not None:
                try:
                    presence.set_page('chat')
                except Exception:
                    pass
            if _chat_started is not None and hasattr(self.session, '_log_activity'):
                try:
                    _elapsed = int(_time.monotonic() - _chat_started)
                    _mins = _elapsed // 60
                    self.session._log_activity(
                        'chat_exited', f'mrc #{self._room} ({_mins}m)')
                except Exception:
                    pass

    # ── Keepalive ping loop ──────────────────────────────────────────────────

    async def _ping_loop(self):
        """Send a WS ping every PING_INTERVAL seconds to keep the connection
        alive through NAT/firewalls. Also manages IAMHERE AWAY tracking:
        after AWAY_AFTER seconds of no user input, tell the bridge the user
        is away (matching anetmrc behavior)."""
        try:
            while self._connected:
                await asyncio.sleep(PING_INTERVAL)
                if not self._connected:
                    break
                # WebSocket-level ping. Real bug found live: this sent
                # 'msgext' as the timestamp field, but the bridge's pong
                # handler (mrc/bridge/main.py) only ever echoes back
                # whatever key the web client actually uses -- 't' (see
                # client.js's own ping: `{type:'ping', t: Date.now()}`).
                # With the wrong key, the bridge's reply carried `t: null`,
                # the pong handler below never found a usable timestamp,
                # and self._latency_ms stayed None for the entire session
                # -- the status bar's own latency widget (see
                # _draw_status_line) silently never rendered. 't' matches
                # the web client's own wire convention exactly.
                await self._send_json({'type': 'ping', 't': time.time()})
                # IAMHERE AWAY / ACTIVE tracking
                idle = time.time() - self._last_input_time
                if idle >= AWAY_AFTER and not self._is_away:
                    self._is_away = True
                    await self._send_json({
                        'type': 'server_cmd', 'command': 'STATUS AFK'})
                    await self._emit('\x1b[2;37m(you are now marked away)\x1b[0m')
                elif idle < AWAY_AFTER and self._is_away:
                    self._is_away = False
                    await self._send_json({
                        'type': 'server_cmd', 'command': 'STATUS AFK'})
        except asyncio.CancelledError:
            pass
        except Exception:
            logger.debug('MRC ping loop error', exc_info=True)

    async def _ticker_loop(self):
        """Advances and redraws the ticker row every TICKER_TICK_SECONDS.
        See _advance_ticker for the dwell/scroll state machine."""
        try:
            while self._connected:
                await asyncio.sleep(TICKER_TICK_SECONDS)
                if not self._connected:
                    break
                if not self._show_ticker or not self._ticker_row:
                    continue
                self._advance_ticker()
                async with self._input_lock:
                    await self._draw_ticker_line()
                    await self.session.write(f'\x1b[{self._input_row};3H')
        except asyncio.CancelledError:
            pass
        except Exception:
            logger.debug('MRC ticker loop error', exc_info=True)

    # ── Split-screen helpers ─────────────────────────────────────────────────

    async def _enter_split_screen(self):
        ws = getattr(self.session, 'window_size', None) or (80, 24)
        try:
            cols, lines = int(ws[0]), int(ws[1])
        except (TypeError, ValueError):
            cols, lines = 80, 24

        # If session reports a suspiciously small size (NAWS not negotiated yet,
        # or telnet path that skips NAWS), actively query the terminal using the
        # ANSI CPR trick: move cursor to 999,999 then request position — the
        # terminal clamps to its actual size and reports back ESC[rows;colsR.
        if cols < 100:
            try:
                await self.session.write('\x1b[s\x1b[999;999H\x1b[6n\x1b[u')
                resp = b''
                deadline = asyncio.get_event_loop().time() + 1.5
                while asyncio.get_event_loop().time() < deadline:
                    try:
                        chunk = await asyncio.wait_for(
                            self.session.read_raw(32), timeout=0.2)
                        if chunk:
                            resp += chunk
                        if b'R' in resp:
                            break
                    except Exception:
                        break
                import re as _re
                m = _re.search(rb'\x1b\[(\d+);(\d+)R', resp)
                if m:
                    lines = max(lines, int(m.group(1)))
                    cols  = max(cols,  int(m.group(2)))
            except Exception:
                pass

        self._term_columns  = max(64, min(240, cols))
        self._term_lines    = max(10, min(120, lines))
        self._status_row    = 1

        self._sync_mystic_layout()
        mystic_geometry = self._mystic_geometry() if self._mystic_layout else None

        if mystic_geometry is not None:
            (self._scroll_top, self._scroll_bottom, self._input_row,
             self._ticker_row, self._chat_width) = mystic_geometry
            self._sidebar_enabled = False
        else:
            self._mystic_layout = None  # theme file missing expected elements
            # Ticker gets its own fixed row directly below the status bar,
            # shrinking the chat scroll region by one row -- same technique
            # as the status bar itself (a plain redrawn row, not a second
            # DECSTBM region; a terminal only gets one scroll region).
            if self._show_ticker:
                self._ticker_row = 2
                self._scroll_top = 3
            else:
                self._ticker_row = None
                self._scroll_top = 2
            self._scroll_bottom = self._term_lines - 1
            self._input_row     = self._term_lines

            # Sidebar only on wide-enough terminals -- same >=100-col
            # threshold this function already treats as "wide" above.
            # Below that, a fixed-width nick column would eat too much of
            # an 80-col chat line to be worth it.
            self._sidebar_enabled = self._term_columns >= 100
            self._chat_width = (
                self._term_columns - self._sidebar_width - 1
                if self._sidebar_enabled else self._term_columns)

        await self.session.write(
            '\x1b[r'                                              # reset DECSTBM
            '\x1b[2J\x1b[H'                                       # clear screen
            f'\x1b[{self._scroll_top};{self._scroll_bottom}r'    # set scroll region
        )
        if self._mystic_layout is not None:
            await self._mystic_draw_frame()
        await self._draw_status_line()
        await self._draw_ticker_line()
        await self._draw_input_line()

    async def _exit_split_screen(self):
        try:
            await self.session.write(
                '\x1b[r'                              # reset scroll region to full screen
                '\x1b[?25h'                           # ensure cursor is visible
                '\x1b[1;1H\x1b[2K'                   # clear status bar row 1
                f'\x1b[{self._input_row};1H\x1b[2K'  # clear input row
                '\x1b[2J\x1b[H'                       # clear full screen, cursor home
                '\x1b[0m\r\n'                         # reset attributes
            )
        except Exception:
            pass

    def _sync_mystic_layout(self):
        """(Re)compute self._mystic_layout from the current palette.
        Cheap (dict/file lookup) -- safe to call from
        _enter_split_screen or the /set palette handler any time the
        palette might have changed.

        Picks the widest bundled size variant that fits the caller's
        actual detected terminal size (self._term_columns/_term_lines,
        already resolved by the time this runs -- see
        _enter_split_screen) instead of always loading the 80-col
        'default' layout. Real gap found live: a 132x37 terminal was
        stuck on the 80-col layout (no nick-list sidebar) even though
        a matching 132x36 variant ships in the vendored package --
        load_theme_layout() always supported a `mode` argument, it was
        just never passed."""
        if self._palette_name in _MYSTIC_PALETTE_NAMES:
            try:
                mode = best_fit_mode(
                    self._palette_name, self._term_columns, self._term_lines)
                self._mystic_layout = load_theme_layout(
                    self._palette_name, mode=mode)
            except Exception:
                self._mystic_layout = None
        else:
            self._mystic_layout = None

    def _mystic_geometry(self):
        """Derive (scroll_top, scroll_bottom, input_row, ticker_row,
        chat_width) from the active Mystic theme's CHATTL/CHATBL/INPUT/
        SCROLL element coordinates. Returns None if the theme file is
        missing any of the required (non-optional) elements, so the
        caller can fall back to the generic layout rather than draw
        something broken."""
        layout = self._mystic_layout
        if layout is None:
            return None
        chattl = layout.element('CHATTL')
        chatbl = layout.element('CHATBL')
        input_el = layout.element('INPUT')
        if not (chattl and chatbl and input_el):
            return None
        scroll_el = layout.element('SCROLL')
        ticker_row = scroll_el[1] if (scroll_el and self._show_ticker) else None
        return (chattl[1], chatbl[1], input_el[1], ticker_row, chattl[2])

    async def _mystic_draw_frame(self):
        """Draw the active Mystic theme's static border art (TOPANSI/
        BOTANSI segments) -- called once on split-screen entry, not on
        every redraw (it's a static backdrop; ROOM/TOPIC/etc overlay on
        top of it via their own targeted cursor-position writes in
        _draw_status_line)."""
        layout = self._mystic_layout
        if layout is None:
            return
        out = []
        for key in ('TOPANSI', 'BOTANSI'):
            art = layout.art.get(key)
            if not art:
                continue
            first_line, num_lines, x, y = art[0], art[1], art[2], art[3]
            segment = extract_art_segment(layout.ansifile, first_line, num_lines)
            for i, raw_line in enumerate(segment):
                out.append(f'\x1b[{y + i};{x}H{raw_line}\x1b[0m')
        if out:
            try:
                await self.session.write(''.join(out))
            except Exception:
                pass

    @staticmethod
    def _mystic_color_sgr(color_num) -> str:
        """Mystic's .ini color fields use the same 0-15 CGA-derived
        palette numbering as Synchronet/MRC |NN pipe codes -- reuse
        _PIPE_COLORS rather than a second color table."""
        try:
            key = f'{int(color_num):02d}'
        except (TypeError, ValueError):
            key = '07'
        return _PIPE_COLORS.get(key, '37')

    async def _mystic_draw_status(self):
        """Overlay ROOM/TOPIC/LATENCY/CLOCK/CHATTERS/BUFFER at the
        active Mystic theme's own element coordinates, on top of the
        static border art _mystic_draw_frame already drew. BBSES/ROOMS/
        ACTIVITY/HEARTBEAT are genuine hub-wide/session stats ANetBBS's
        bridge doesn't track structurally -- left blank (their static
        border-art label stays, just nothing dynamic after it) rather
        than faked. BUFFER is NOT one of those (Jerry, live: "buffer
        still does not work, that is the character count down if I am
        not mistaken" -- correct, it's the same wire-length countdown
        the generic status bar already shows, see
        _input_remaining_chars, just never wired in here).

        MENTIONS: an earlier pass here deliberately left this one
        unplaced (Jerry, at the time: not wanted on this screen). Real
        bug reported live since (2026-09-25): every Mystic theme's
        border art bakes in a static "00" placeholder at this element's
        position (confirmed in each bundled .ans), and since nothing
        ever wrote over it, every non-default theme looked permanently
        stuck at 00 no matter how many real mentions came in -- only
        the plain SGR-palette themes (default/green/amber/cyan/mono),
        which use the generic (non-Mystic) status bar path below
        instead, ever updated live. Jerry now wants it live here too --
        placed the same unconditional way every other element above
        already is, so it also correctly clears back to 00 rather than
        getting stuck the other direction once real._place()'s own
        earlier fix (see its own docstring) is what makes that safe."""
        layout = self._mystic_layout
        if layout is None:
            return
        out = []

        def _place(name, text):
            el = layout.element(name)
            if not el:
                return
            x, y, length = el[0], el[1], el[2]
            fg = self._mystic_color_sgr(el[3])
            text = text or ''
            # Always write the full element width, space-padded --
            # NOT conditional on text being non-empty. Real bug this
            # fixes: the old MENTIONS placement only wrote when
            # mention_count > 0, so once a mention count dropped back
            # to 0 nothing ever overwrote the stale "!1" already on
            # screen. Writing (and clearing) unconditionally applies to
            # every element here, not just the one that got reported.
            if length > 0:
                if len(text) > length:
                    text = text[:length]
                text = text.ljust(length)
            out.append(f'\x1b[{y};{x}H\x1b[{fg}m{text}\x1b[0m')

        _place('ROOM', f'#{self._room}')
        _place('TOPIC', self._topic)
        if self._latency_ms is not None:
            # Every bundled theme's art prints its own "ms" right after
            # a 3-character LATENCY slot (drawn as a "000" placeholder),
            # so the slot takes the bare number, right-aligned against
            # that unit. Adding "ms" here showed "1msms" whenever the
            # number was short enough for it to fit (under 10 ms).
            latency_el = layout.element('LATENCY')
            ms_text = str(self._latency_ms)
            if latency_el and latency_el[2] > 0:
                ms_text = ms_text.rjust(latency_el[2])
            _place('LATENCY', ms_text)
        _place('CLOCK', self._format_clock(self._local_now()))
        # Real per-room user count -- data ANetBBS already tracks
        # (self._known_users), unlike the hub-wide stats above.
        _place('CHATTERS', str(len(self._known_users)))
        self._mystic_place_buffer(layout, out)
        # Capped at 99 (not just left to _place()'s own length-based
        # truncation) -- the bundled themes' MENTIONS field is 2 chars
        # wide, and truncating "100" to "10" would silently understate
        # a real count instead of just capping the display.
        _place('MENTIONS', f'{min(self._mention_count, 99):02d}')

        if out:
            try:
                await self.session.write(''.join(out))
            except Exception:
                pass

    async def _mystic_draw_nickstrip(self):
        """NICKTL and NICKBL describe the SAME horizontal region (same
        x/y/length in every bundled theme) as two different color
        aspects of one bracketed nick list -- NICKTL is the nick text's
        own fg/bg, NICKBL is the bracket/separator fg/bg -- not two
        separate rows. Renders "[Alice] [Bob] [+N more]" truncated to
        fit, replacing ANetBBS's own vertical sidebar for Mystic mode
        (disabled via _sidebar_enabled=False in _enter_split_screen)."""
        layout = self._mystic_layout
        if layout is None:
            return
        el = layout.element('NICKTL')
        bracket_el = layout.element('NICKBL') or el
        if not el:
            return
        x, y, length = el[0], el[1], el[2]
        if length <= 0:
            return
        nick_fg = self._mystic_color_sgr(el[3])
        bracket_fg = self._mystic_color_sgr(bracket_el[3])

        users = sorted(self._known_users, key=str.lower)
        parts = []
        used = 0
        shown = 0
        for u in users:
            piece_len = len(u) + 2 + (1 if shown else 0)  # "[u]" + leading space
            if used + piece_len > length:
                break
            parts.append((' ' if shown else '') + f'\x1b[{bracket_fg}m[\x1b[{nick_fg}m{u}\x1b[{bracket_fg}m]\x1b[0m')
            used += piece_len
            shown += 1
        remaining = len(users) - shown
        if remaining > 0:
            more = f' +{remaining}'
            if used + len(more) <= length:
                parts.append(f'\x1b[2m{more}\x1b[0m')
                used += len(more)

        text = ''.join(parts)
        pad = max(0, length - used)
        try:
            await self.session.write(f'\x1b[{y};{x}H' + text + (' ' * pad))
        except Exception:
            pass

    async def _draw_status_line(self):
        if not self._split_screen:
            return
        if self._mystic_layout is not None:
            await self._mystic_draw_status()
            return
        room_s = f'\x1b[{self._pal("accent_b")}m[#{self._room}]\x1b[0m'
        topic_s = f' \x1b[1;36m{self._topic}\x1b[0m' if self._topic else ''

        right_bits = []
        if self._scroll_offset:
            right_bits.append(f'\x1b[1;37;43m PAUSED+{self._scroll_offset} \x1b[0m')
        if self._pin_target:
            # Magenta/bright-magenta bg+fg -- matches _send_dm()'s own
            # "[DM -> target]" local-echo color, so a pinned caller sees
            # the same visual language telling them "this is going
            # privately" whether it's a one-shot /t or the ongoing pin.
            # Plain ASCII '->' deliberately, not a Unicode arrow glyph --
            # see the door-games-menu arrow-mangled-to-'?' bug (CP437
            # encoding has no mapping for most Unicode arrows).
            right_bits.append(f'\x1b[1;37;45m PIN->{self._pin_target} \x1b[0m')
        if self._mention_count:
            # Explicit fg/bg (not reverse-video) -- matches the PAUSED badge's
            # approach above. The old '1;7;91' (bold+reverse+bright-red-fg)
            # relied on reverse-video swapping to produce a visible
            # background, which several terminals render as illegibly dark
            # red-on-red -- reported as invisible "unless you highlight it".
            right_bits.append(f'\x1b[1;37;41m !{self._mention_count} \x1b[0m')
        # Character count: show remaining chars out of the wire limit for
        # whatever's currently typed (plain chat / DM / /me each have a
        # different cap since the bridge prepends a different wrapper
        # before its hard 140-char cutoff -- see _chat_wire_cap/
        # _dm_wire_cap/_action_wire_cap).
        # Shown as remaining/limit -- see _buffer_countdown.
        typed = len(self._input_buf)
        if typed > 0:
            first, second, level, second_red = self._buffer_countdown()
            first_sgr = {'red': '1;91', 'yellow': '1;93'}.get(level, '1;36')
            second_sgr = '1;91' if second_red else '1;36'
            right_bits.append(f'\x1b[{first_sgr}m{first:03d}\x1b[0m/'
                              f'\x1b[{second_sgr}m{second:03d}\x1b[0m')
        # Replaces the status bar's old clock widget (Jerry: per-message
        # timestamps already show the time on every line, so a second
        # clock at the top was redundant -- latency is the thing that
        # was actually missing). _format_clock() itself, and the
        # clockformat/tz settings, are unaffected -- still used for the
        # per-message timestamps. Only _show_clock (which had exactly
        # one effect, this row) and its now-purposeless /set clock
        # on|off toggle and _clock_loop() background refresher are gone.
        if self._latency_ms is not None:
            right_bits.append(f'\x1b[2;37m{self._latency_ms}ms\x1b[0m')
        if self._is_away:
            right_bits.append('\x1b[1;33mAWAY\x1b[0m')
        right = '  '.join(right_bits)

        # When the sidebar is up, this bar was previously drawn full
        # terminal-width -- blue background running straight across
        # where every row below it has a '│' border + nick column,
        # with no matching border of its own. Reported live on the Pi
        # as the status row being "the one spot" the border looked
        # broken at. Pad/measure against chat_width instead so the
        # bar's own content stops at the same column as the border,
        # then draw a matching border + blank nick-column-width gap.
        width = self._chat_width if self._sidebar_enabled else self._term_columns

        left_v  = _visible_len(room_s) + _visible_len(topic_s)
        right_v = _visible_len(right)
        gap = max(0, width - left_v - right_v)

        overflow = (left_v + right_v) - width
        if overflow > 0 and self._topic:
            cut = max(1, len(self._topic) - overflow - 1)
            topic_s = f' \x1b[1;36m{self._topic[:cut]}>\x1b[0m'
            gap = 0

        if self._sidebar_enabled:
            # Border color matches the literal '\x1b[2;37m│' every chat
            # row draws in _redraw_chat_area (not palette-driven -- that
            # border was never part of /set palette's scope either) so
            # this row's border lines up in color as well as column.
            tail = (
                '\x1b[0m\x1b[2;37m│\x1b[0m'
                + (' ' * self._sidebar_width)
                + '\x1b[0m\x1b[K'
            )
        else:
            # room_s, topic_s, and right all contain \x1b[0m resets which kill
            # the background color.  Re-assert \x1b[44m before the final
            # \x1b[K so those cells get blue background.
            tail = '\x1b[44m\x1b[K'

        # room_s, topic_s, and right all contain \x1b[0m resets which kill the
        # background color.  Re-assert \x1b[44m before the gap so those cells
        # get blue background.
        await self.session.write(
            '\x1b[1;1H'
            '\x1b[44m'
            + room_s + topic_s
            + '\x1b[44m'        # restore blue bg after \x1b[0m inside room_s/topic_s
            + ' ' * gap
            + right
            + tail
            + '\x1b[0m'
        )

    def _ticker_items(self) -> list:
        """Live pool (hub-pushed BANNER:/STATS: text, see _add_ticker_text)
        plus the static TICKER_TIPS fallback -- always non-empty, so the
        ticker still has something to show on a quiet install with no
        live banners yet."""
        return list(self._ticker_pool) + list(TICKER_TIPS)

    def _add_ticker_text(self, text: str):
        text = _strip_pipe(_ANSI_SEQ_RE.sub('', text or '')).strip()
        if not text:
            return
        # Skip an exact immediate repeat (e.g. an unchanged STATS reply
        # every refresh interval) rather than letting the pool fill up
        # with duplicates of the same line -- it can still reappear
        # later if the pool rotates past other content and back.
        if self._ticker_pool and self._ticker_pool[-1] == text:
            return
        self._ticker_pool.append(text)

    def _advance_ticker(self):
        """Advance ticker state by one tick -- called right before each
        redraw. Short items (fit within the terminal width) just dwell
        for a few ticks before rotating to the next item; long items
        scroll a few characters per tick until they've fully passed,
        then rotate. Not async: pure state mutation, no I/O."""
        items = self._ticker_items()
        if not items:
            return
        cur = items[self._ticker_idx % len(items)]
        width = max(10, self._term_columns)
        if len(cur) <= width:
            self._ticker_dwell += 1
            if self._ticker_dwell >= 4:  # ~4 ticks * TICKER_TICK_SECONDS dwell
                self._ticker_dwell = 0
                self._ticker_scroll_pos = 0
                self._ticker_idx = (self._ticker_idx + 1) % len(items)
        else:
            self._ticker_scroll_pos += 4
            if self._ticker_scroll_pos >= len(cur) + 8:
                self._ticker_scroll_pos = 0
                self._ticker_dwell = 0
                self._ticker_idx = (self._ticker_idx + 1) % len(items)

    async def _mystic_draw_ticker(self):
        """Overlay the scroller text at the active theme's SCROLL
        element -- a region inside the top border art, not a dedicated
        full-width row like the generic ticker, so this must NOT
        \\x1b[2K-clear the whole line (that would blank out the border
        art on either side of it). Always pads to the element's own
        length so a shorter frame fully overwrites a longer previous one."""
        layout = self._mystic_layout
        el = layout.element('SCROLL') if layout else None
        if not el:
            return
        x, y, length = el[0], el[1], el[2]
        if length <= 0:
            return
        items = self._ticker_items()
        if not items:
            text = ''
        else:
            cur = items[self._ticker_idx % len(items)]
            if len(cur) <= length:
                text = cur
            else:
                padded  = cur + (' ' * 8)
                doubled = padded * 2
                pos = self._ticker_scroll_pos % len(padded)
                text = doubled[pos:pos + length]
        fg = self._mystic_color_sgr(el[3])
        text = text[:length].ljust(length)
        try:
            await self.session.write(f'\x1b[{y};{x}H\x1b[{fg}m{text}\x1b[0m')
        except Exception:
            pass

    async def _draw_ticker_line(self):
        if not self._split_screen or not self._ticker_row:
            return
        if self._mystic_layout is not None:
            await self._mystic_draw_ticker()
            return
        items = self._ticker_items()
        # Same border-alignment fix as _draw_status_line: this row was
        # previously scrolled/measured against the full terminal width
        # with no border of its own, so it had nothing lining up with
        # the '|' every chat/status row draws when the sidebar is up --
        # "border still has one spot" reported live on the Pi, on this
        # exact row (the "Explore the many new commands..." tip line).
        width = self._chat_width if self._sidebar_enabled else self._term_columns
        if not items:
            text = ''
        else:
            cur = items[self._ticker_idx % len(items)]
            if len(cur) <= width:
                text = cur
            else:
                # 8-space gap before the same text loops back around,
                # so a long banner reads as a continuous scroll rather
                # than an abrupt jump-cut back to its own start.
                padded  = cur + (' ' * 8)
                doubled = padded * 2
                pos = self._ticker_scroll_pos % len(padded)
                text = doubled[pos:pos + width]

        if self._sidebar_enabled:
            pad = max(0, width - _visible_len(text))
            tail = (
                (' ' * pad)
                + '\x1b[0m\x1b[2;37m│\x1b[0m'
                + (' ' * self._sidebar_width)
            )
        else:
            tail = ''

        await self.session.write(
            f'\x1b[{self._ticker_row};1H\x1b[2K'
            f'\x1b[{self._pal("dim")}m{text}\x1b[0m{tail}')

    async def _draw_input_line(self):
        if not self._split_screen:
            return
        text = ''.join(self._input_buf)
        # Mask password fields.  For /register mask only the password word
        # and leave the email visible; for other secure commands mask all.
        low = text.lower()
        if low.startswith('/register '):
            pfx_len = len('/register ')
            rest = text[pfx_len:]
            sp = rest.find(' ')
            if sp >= 0:
                text = '/register ' + '*' * min(sp, 20) + rest[sp:]
            else:
                text = '/register ' + '*' * min(len(rest), 20)
        elif self._should_mask(text):
            for pfx in ('/identify ', '/update password ', '/trust identify '):
                if low.startswith(pfx):
                    text = pfx + '*' * (len(text) - len(pfx))
                    break

        color_a = self._current_color_ansi()
        prompt = '\x1b[1;96m> \x1b[0m'
        prompt_v = 2

        mystic_el = self._mystic_layout.element('INPUT') if self._mystic_layout else None
        if mystic_el is not None:
            # Mystic's INPUT region sits at its own x column, not
            # necessarily col 1 -- \x1b[2K (clear whole line) would blank
            # out border art to its left, so overwrite exactly the
            # element's own width instead, padded so a shorter frame
            # fully replaces a longer previous one.
            x, y, length = mystic_el[0], mystic_el[1], mystic_el[2]
            max_text = max(8, length - prompt_v - 1)
            if len(text) > max_text:
                text = '<' + text[-(max_text - 1):]
            body = prompt + color_a + text + '\x1b[0m'
            pad = max(0, length - _visible_len(body))
            await self.session.write(f'\x1b[{y};{x}H' + body + (' ' * pad))
            return

        max_text = max(8, self._term_columns - prompt_v - 1)
        if len(text) > max_text:
            text = '<' + text[-(max_text - 1):]

        await self.session.write(
            f'\x1b[{self._input_row};1H'
            '\x1b[2K'
            + prompt + color_a + text + '\x1b[0m'
        )

    # ── Emit — direct-draw scroll region ────────────────────────────────────

    def _scroll_rows(self) -> int:
        return max(1, self._scroll_bottom - self._scroll_top + 1)

    async def _scroll_chat(self, delta: int):
        """Scroll the chat view by delta lines (+ve = up, -ve = down / towards latest)."""
        scroll_rows = self._scroll_rows()
        total = len(self._display_lines)
        max_off = max(0, total - scroll_rows)
        self._scroll_offset = max(0, min(max_off, self._scroll_offset + delta))
        await self._redraw_chat_area()

    async def _emit(self, text: str, extra_indent: str = ''):
        """Append text to the chat history and redraw the entire scroll region.

        Approach: maintain _display_lines (rendered display strings).  For each
        emit, take the last N lines (N = scroll region height) and draw them
        row-by-row with explicit cursor positioning + line-clear.  No DECSTBM
        scroll dependency — every row is cleared before writing, so no bleed
        from previous content is possible.

        `extra_indent` is additional continuation-line indent (visible chars,
        as a plain space string) beyond the auto-added "HH:MM " timestamp --
        for callers whose *text* itself has its own leading column structure
        (e.g. /mentions' time/room/from columns) that plain word-wrap has no
        way to know about on its own. Without it, a wrapped continuation line
        only aligns under the "HH:MM " timestamp, not under wherever the
        caller's own content actually starts.
        """
        self._scrollback.append(text)

        if not self._split_screen:
            await self.session.write(text + '\r\n')
            return

        ts     = self._format_clock(self._local_now()) + ' '
        ts_len = len(ts)                     # 6 for 24h "HH:MM ", 5-6 for 12h "H:MMa "/"HH:MMa "
        # extra_indent goes on BOTH the first-line prefix and the
        # continuation indent -- not prepended to *text* itself, since
        # _word_wrap() deliberately drops leading whitespace on a fresh
        # line (it's what keeps a normal wrapped sentence from picking up
        # a stray leading space), which would silently eat a manually
        # prepended indent otherwise.
        pfx0   = f'\x1b[2;37m{ts}\x1b[0m' + extra_indent  # first line
        indent = ' ' * ts_len + extra_indent  # alignment for continuation lines
        max_w  = max(20, self._chat_width - ts_len - len(extra_indent))

        new_lines = 0
        for i, wline in enumerate(_word_wrap(text, max_w, indent=indent)):
            pfx = pfx0 if i == 0 else indent
            self._display_lines.append(pfx + wline)
            new_lines += 1

        # When the user has scrolled up, advance the offset by however many
        # new lines just arrived so the historical view stays locked in place.
        if self._scroll_offset > 0:
            scroll_rows = self._scroll_rows()
            max_off = max(0, len(self._display_lines) - scroll_rows)
            self._scroll_offset = min(max_off, self._scroll_offset + new_lines)

        await self._redraw_chat_area()

    async def _show_transient_notice(self, text: str, ttl: float = 30.0):
        """Show a short-lived line -- currently only used for the
        cross-protocol login/logout alert (core/session.py's
        _start_presence_alert_watchdog) -- that renders like a normal
        chat line but clears itself after `ttl` seconds instead of
        sitting on screen indefinitely.

        Real bug this replaces: that watchdog used to write straight to
        the raw session stream, bypassing this class's own scroll-region
        model entirely. In split-screen mode that raw write landed
        wherever the physical cursor happened to be (not a row this
        class's own row/column bookkeeping knew about), so it could only
        ever get papered over by the NEXT real _redraw_chat_area() call
        -- during a quiet stretch of chat, it just sat there
        indefinitely instead of clearing on its own. Routing it through
        here fixes the rendering; the separate _transient_notices list
        (instead of just appending via _emit) is what gives it a real
        timed expiry -- these are general BBS-wide presence alerts, not
        MRC room chat history, so they shouldn't linger in /mentions or
        the permanent scrollback either.

        Plain-scroll sessions (PETSCII/ASCII, or split-screen toggled
        off) have no managed "chat area" to redraw from -- a plain
        terminal scroll naturally carries old text away as new text
        arrives, and there's no way to reach back and erase something
        that already scrolled past, so those fall back to the same raw
        write the watchdog used to always do.
        """
        if not self._split_screen:
            try:
                await self.session.write(f'\r\n{text}\r\n')
            except Exception:
                pass
            return

        ts     = self._format_clock(self._local_now()) + ' '
        ts_len = len(ts)
        max_w  = max(20, self._chat_width - ts_len)
        lines  = []
        for i, wline in enumerate(_word_wrap(text, max_w, indent=' ' * ts_len)):
            pfx = f'\x1b[2;37m{ts}\x1b[0m' if i == 0 else ' ' * ts_len
            lines.append(pfx + wline)

        token = object()
        self._transient_notices.append([time.monotonic() + ttl, token, lines])

        if self._scroll_offset > 0:
            scroll_rows = self._scroll_rows()
            total = len(self._display_lines) + sum(
                len(n[2]) for n in self._transient_notices)
            max_off = max(0, total - scroll_rows)
            self._scroll_offset = min(max_off, self._scroll_offset + len(lines))

        await self._redraw_chat_area()

        async def _expire():
            try:
                await asyncio.sleep(ttl)
            except asyncio.CancelledError:
                return
            before = len(self._transient_notices)
            self._transient_notices = [
                n for n in self._transient_notices if n[1] is not token]
            if len(self._transient_notices) != before and self._scroll_offset > 0:
                self._scroll_offset = max(0, self._scroll_offset - len(lines))
            if self._connected:
                try:
                    await self._redraw_chat_area()
                except Exception:
                    pass
        # Real gap found in a review: the task this create_task() call
        # returns used to be discarded immediately -- unlike every
        # other task in this class (_recv_task/_ping_task/_ticker_task,
        # and core/session.py's own _presence_alert_task, the last of
        # which was fixed for this exact reason once already) -- an
        # unreferenced task is only weakly held by the event loop and
        # can in principle be garbage-collected before it completes
        # (per asyncio's own documented caveat), which would silently
        # mean a notice never expires at all. Stored + cancelled on
        # teardown in _connect_and_chat's finally: block, same as the
        # others.
        task = asyncio.create_task(_expire())
        self._pending_notice_tasks.add(task)
        task.add_done_callback(self._pending_notice_tasks.discard)

    def _active_transient_lines(self) -> list:
        """Non-expired _show_transient_notice() lines, filtered by
        wall-clock time on every call (not just relying on that
        method's own delayed removal task) so a redraw that happens to
        fire just before the expiry task wakes up can never show a
        notice past its own ttl."""
        now = time.monotonic()
        self._transient_notices = [
            n for n in self._transient_notices if n[0] > now]
        out = []
        for _, _, lines in self._transient_notices:
            out.extend(lines)
        return out

    def _sidebar_lines(self, n_rows: int) -> list:
        """Pre-formatted, width-bounded strings for the nick-list
        sidebar -- a header line, then one nick per row, with a final
        '+N more' line if the roster doesn't fit. Always returns
        exactly n_rows entries (blank-padded) so callers can index by
        row directly against the chat scroll region's rows."""
        if n_rows <= 0:
            return []
        users = sorted(self._known_users, key=str.lower)
        lines = [_truncate_visible(
            f'\x1b[{self._pal("accent_b")}mUsers ({len(users)})\x1b[0m', self._sidebar_width)]
        avail = n_rows - 1
        if avail > 0:
            if len(users) <= avail:
                for u in users:
                    lines.append(_truncate_visible(
                        f'\x1b[{self._pal("accent")}m{u}\x1b[0m', self._sidebar_width))
            else:
                shown = users[:max(0, avail - 1)]
                for u in shown:
                    lines.append(_truncate_visible(
                        f'\x1b[{self._pal("accent")}m{u}\x1b[0m', self._sidebar_width))
                remaining = len(users) - len(shown)
                lines.append(_truncate_visible(
                    f'\x1b[2m+{remaining} more\x1b[0m', self._sidebar_width))
        while len(lines) < n_rows:
            lines.append('')
        return lines[:n_rows]

    async def _redraw_chat_area(self):
        """Redraw the scroll region from _display_lines and restore status bar.

        The input row is intentionally NOT cleared or redrawn here.  Clearing it
        on every incoming message erased what the SSH client had locally echoed,
        making typed text invisible.  The input row is only redrawn by
        _draw_input_line(), which is called from _read_chat_line() on each
        keystroke and from _enter_split_screen() on entry.
        """
        scroll_rows = self._scroll_rows()
        # Transient notices (_show_transient_notice) render after real
        # scrollback so they appear as the newest content, like any
        # other just-arrived line.
        all_lines   = list(self._display_lines) + self._active_transient_lines()
        total       = len(all_lines)

        if self._scroll_offset > 0:
            # Paused: show a historical window ending before the offset
            end   = max(0, total - self._scroll_offset)
            start = max(0, end - scroll_rows)
            visible = all_lines[start:end]
        else:
            visible = all_lines[-scroll_rows:]

        pad = scroll_rows - len(visible)

        # Sidebar rows are computed once per redraw and merged onto the
        # SAME row writes as the chat text below -- DECSTBM only
        # constrains vertical scrolling, there's no separate
        # left/right scroll-region concept, so the sidebar has to ride
        # along on each chat row's own \x1b[2K-clear-then-write rather
        # than being its own independently redrawn region.
        sidebar = self._sidebar_lines(scroll_rows) if self._sidebar_enabled else None

        out = []
        for idx in range(scroll_rows):
            row = self._scroll_top + idx
            out.append(f'\x1b[{row};1H\x1b[2K')
            line = visible[idx - pad] if idx >= pad else ''
            if sidebar is not None:
                # Stored lines are word-wrapped against _chat_width at emit
                # time, but that width can change afterward (sidebar
                # toggled on mid-session, terminal resize) without
                # re-wrapping already-buffered lines -- an over-width line
                # here would push the border past its column, and on a
                # real terminal can even auto-wrap onto the next physical
                # row and corrupt that row's redraw. Truncate defensively
                # so the border always lands in the same column regardless
                # of what width a given line was originally wrapped for.
                if line and _visible_len(line) > self._chat_width:
                    line = _truncate_visible(line, self._chat_width)
                fill = max(0, self._chat_width - _visible_len(line))
                out.append(line + (' ' * fill))
                out.append('\x1b[2;37m│\x1b[0m ')
                out.append(sidebar[idx])
            elif line:
                out.append(line)

        mystic_input_el = self._mystic_layout.element('INPUT') if self._mystic_layout else None
        input_col = mystic_input_el[0] if mystic_input_el else 1
        # After drawing chat rows, position cursor at input row so the
        # status-bar write (which moves cursor to row 1) is the last
        # cursor move before we hand control back.
        out.append(f'\x1b[{self._input_row};{input_col}H')

        if self._mystic_layout is not None:
            await self._mystic_draw_nickstrip()

        async with self._input_lock:
            await self.session.write(''.join(out))
            await self._draw_status_line()
            # Restore cursor to just after the "> " prompt (2 chars) so
            # the terminal's own echo (or our next _draw_input_line call)
            # continues from the correct position.
            await self.session.write(f'\x1b[{self._input_row};{input_col + 2}H')

    # ── Receive loop ─────────────────────────────────────────────────────────

    async def _open_ws(self, bridge_url, timeout):
        # Real gap found in a security/performance audit: no
        # explicit max_msg_size was set, leaving this connection
        # to the MRC bridge relying on aiohttp's own 4 MiB
        # default rather than a limit chosen for what this
        # protocol actually needs -- chat events are plain text,
        # never anywhere close to that size.
        return await asyncio.wait_for(
            self._aiohttp_session.ws_connect(
                bridge_url, max_msg_size=262144,
                headers=_bridge_headers()), timeout=timeout)

    def _join_message(self):
        # cols/rows/seclevel: the bridge sends the hub TERMSIZE and
        # BBSMETA for this caller, as uMRC's client does.
        cols, rows = self._window_size()
        return {
            'type': 'join_room',
            'handle': self._handle,
            'room': self._room,
            'ip': self._caller_ip(),
            'cols': cols,
            'rows': rows,
            'seclevel': self._security_level(),
        }

    async def _ws_reader(self, ws, inbox):
        """Only receive() from the bridge, into inbox; None marks the end.
        aiohttp answers the bridge's heartbeat pings inside receive(), so
        this must never wait on anything else: when it did (drawing each
        event on the caller's screen between receives), a slow terminal
        delayed the pong and the bridge closed the connection."""
        import aiohttp
        try:
            while True:
                msg = await ws.receive()
                if msg.type == aiohttp.WSMsgType.TEXT:
                    try:
                        inbox.put_nowait(msg.data)
                    except asyncio.QueueFull:
                        self._inbox_dropped += 1
                elif msg.type in (aiohttp.WSMsgType.CLOSED,
                                  aiohttp.WSMsgType.CLOSING,
                                  aiohttp.WSMsgType.CLOSE,
                                  aiohttp.WSMsgType.ERROR):
                    break
        except asyncio.CancelledError:
            raise
        except Exception:
            logger.debug('MRC terminal: bridge reader stopped', exc_info=True)
        # The end marker must get through even with a full inbox.
        while True:
            try:
                inbox.put_nowait(None)
                return
            except asyncio.QueueFull:
                try:
                    inbox.get_nowait()
                except asyncio.QueueEmpty:
                    pass

    async def _recv_loop(self):
        try:
            while self._connected and self._ws is not None:
                ws = self._ws
                inbox = asyncio.Queue(maxsize=INBOX_MAX)
                reader = asyncio.create_task(self._ws_reader(ws, inbox))
                try:
                    while True:
                        raw = await inbox.get()
                        if raw is None:
                            break
                        if self._inbox_dropped:
                            logger.warning('MRC terminal: %d bridge events skipped for %s '
                                           '(caller\'s terminal fell behind)',
                                           self._inbox_dropped, self._handle)
                            self._inbox_dropped = 0
                        try:
                            data = json.loads(raw)
                        except (json.JSONDecodeError, ValueError):
                            continue
                        await self._handle_event(data)
                finally:
                    if not reader.done():
                        reader.cancel()
                if not self._connected or self._ws is not ws:
                    break     # /quit, or teardown already under way
                reason = _ws_close_reason(ws)
                logger.warning('MRC terminal: bridge closed the connection for %s in #%s (%s)',
                               self._handle, self._room, reason)
                if ws.close_code == 1008 or not await self._reconnect():
                    await self._emit(
                        f'\x1b[33m*** Bridge closed the connection ({reason}).\x1b[0m')
                    self._connected = False
                    break
        except asyncio.CancelledError:
            raise
        except Exception:
            logger.exception('MRC recv loop crashed')
            self._connected = False

    async def _reconnect(self):
        """After an unexpected close, connect again and rejoin within the
        bridge's grace period (12 s by default), so the room never sees
        this caller leave. True once rejoined."""
        import aiohttp
        await self._emit('\x1b[33m*** Lost the bridge connection; reconnecting...\x1b[0m')
        for delay in RECONNECT_DELAYS:
            await asyncio.sleep(delay)
            if not self._connected:
                return False
            try:
                ws = await self._open_ws(self._bridge_url, timeout=5)
            except (aiohttp.ClientError, asyncio.TimeoutError, OSError) as exc:
                logger.info('MRC terminal: reconnect to %s failed: %s', self._bridge_url, exc)
                continue
            old, self._ws = self._ws, ws
            if old is not None:
                try:
                    await old.close()
                except Exception:
                    pass
            await self._send_json(self._join_message())
            logger.info('MRC terminal: reconnected %s to #%s', self._handle, self._room)
            await self._emit('\x1b[32m*** Reconnected.\x1b[0m')
            return True
        return False

    def _local_now(self) -> datetime:
        """Current time adjusted by the caller's /set tz offset. Base is
        UTC (not datetime.now()) so the offset is meaningful regardless
        of what timezone the server's own system clock happens to be
        set to -- see _tz_offset_minutes for the bug this replaced."""
        return datetime.utcnow() + timedelta(minutes=self._tz_offset_minutes)

    def _format_clock(self, dt: datetime) -> str:
        """Render a timestamp per /set clockformat (12|24, default 24).
        12-hour form drops leading zero and trailing :00 seconds noise
        the same way the reference client's CLOCKFORMAT option does --
        `HH:MMa`, e.g. '2:07p' -- since every clock/timestamp display in
        this file already assumed bare 24h HH:MM before this setting
        existed, this is the single seam all of them route through now."""
        if self._clock_format == '12':
            return dt.strftime('%I:%M%p').lstrip('0').lower()
        return dt.strftime('%H:%M')

    def _pal(self, key: str) -> str:
        return _TERM_PALETTES.get(self._palette_name, _TERM_PALETTES['default'])[key]

    def _format_tz_offset(self) -> str:
        sign = '-' if self._tz_offset_minutes < 0 else '+'
        h, m = divmod(abs(self._tz_offset_minutes), 60)
        return f'UTC{sign}{h:02d}:{m:02d}'

    def _apply_style(self, style):
        """Sync local style state (prefix/suffix/colors) from a
        'joined' or 'style_updated' event's style field (see
        mrc/bridge/main.py's _session_style). Not async: pure state
        mutation, no I/O."""
        if not isinstance(style, dict):
            return
        self._style = style
        tc = style.get('typing_color')
        if tc in _COLOR_SEQ:
            self._color_idx = _COLOR_SEQ.index(tc)

    def _style_payload(self, **overrides) -> dict:
        """A full set_style request built from the last-known style
        (self._style, kept in sync by _apply_style) with specific
        fields overridden. ALWAYS use this to send set_style, never a
        bare partial dict -- see _cycle_color's comment for why: the
        bridge hard-defaults prefix/suffix to '' when the field is
        simply absent from the request, unlike every other style field
        (which correctly falls back to the existing session value)."""
        st = self._style or {}
        base = st.get('color', '07')
        payload = {
            'type':         'set_style',
            'prefix':       st.get('prefix', ''),
            'suffix':       st.get('suffix', ''),
            'color':        base,
            'prefix_color': st.get('prefix_color', base),
            'handle_color': st.get('handle_color', base),
            'suffix_color': st.get('suffix_color', base),
            'typing_color': st.get('typing_color', '10'),
        }
        payload.update(overrides)
        return payload

    async def _apply_prefs(self, prefs, is_initial_join=False):
        """Sync local state from a 'joined' or 'prefs_updated' event's
        prefs field (see mrc/bridge/main.py's _session_prefs).

        Async (unlike a plain state-sync would need to be) because
        ticker_enabled needs special handling: _enter_split_screen()
        already ran once by the time 'joined' arrives (it fires before
        the bridge round-trip completes, see _connect_and_chat), using
        the hardcoded self._show_ticker default -- so a persisted
        "ticker off" preference wouldn't actually take effect until
        this re-runs the same split-screen layout negotiation with the
        correct value and repaints the chat history into the
        (possibly resized) scroll region.

        `is_initial_join` gates the default_room auto-/join below: it
        must only fire once, right after the very first connect of the
        session (which always lands in DEFAULT_ROOM='lobby' before this
        runs -- see _connect_and_chat), never on a later prefs_updated
        (a sysop changing /set defaultroom mid-session should not be
        unexpectedly teleported to it -- matches the reference client's
        own DEFAULTROOM semantics of "room auto-joined at login").
        """
        if not isinstance(prefs, dict):
            return
        twit_list = prefs.get('twit_list')
        if isinstance(twit_list, list):
            self._twit_list = {str(t).strip().lower() for t in twit_list if str(t).strip()}
        twit_filter = prefs.get('twit_filter_enabled')
        if isinstance(twit_filter, bool):
            self._twit_filter_enabled = twit_filter
        shield = prefs.get('broadcast_shield')
        if isinstance(shield, bool):
            self._broadcast_shield = shield
        use_sound = prefs.get('use_sound')
        if isinstance(use_sound, bool):
            self._use_sound = use_sound
        for key, attr in (('enter_msg_tpl', '_enter_msg_tpl'),
                          ('leave_msg_tpl', '_leave_msg_tpl'),
                          ('quit_msg', '_quit_msg')):
            val = prefs.get(key)
            if isinstance(val, str):
                setattr(self, attr, val)

        default_room = prefs.get('default_room')
        if isinstance(default_room, str):
            self._default_room = default_room.strip().lstrip('#').lower()

        clock_format = prefs.get('clock_format')
        if clock_format in ('12', '24'):
            self._clock_format = clock_format

        tz = prefs.get('tz_offset')
        if isinstance(tz, (int, float)):
            self._tz_offset_minutes = int(tz)

        ticker = prefs.get('ticker_enabled')
        if isinstance(ticker, bool) and ticker != self._show_ticker and self._split_screen:
            self._show_ticker = ticker
            # NOT wrapped in _input_lock here: _redraw_chat_area()
            # already acquires it internally, and asyncio.Lock is NOT
            # reentrant in this codebase's own established experience
            # (a prior real deadlock came from exactly this mistake) --
            # double-acquiring here would hang the whole session.
            # _enter_split_screen() itself never touches the lock.
            await self._enter_split_screen()
            await self._redraw_chat_area()

        # Persisted palette (see /set palette's set_prefs call) --
        # same "already ran _enter_split_screen() once with a hardcoded
        # default before this arrives" problem as ticker_enabled above,
        # so a saved non-default palette needs the same re-run to take
        # effect (Mystic-named palettes have real per-theme geometry,
        # not just colors -- see the /set palette handler's own
        # geometry_changed comment).
        palette = prefs.get('palette')
        if (isinstance(palette, str) and palette in _TERM_PALETTES
                and palette != self._palette_name):
            self._palette_name = palette
            if self._split_screen:
                await self._enter_split_screen()
                await self._redraw_chat_area()

        if is_initial_join and self._default_room and self._default_room != self._room:
            new_room = self._default_room
            await self._send_json({
                'type': 'server_cmd',
                'command': f'JOIN {new_room}',
            })
            self._room = new_room
            await self._emit(f'\x1b[1;36mJoining your default room #{new_room}...\x1b[0m')

    async def _handle_event(self, data: dict):
        evt  = data.get('type', '')

        # ── pong: WS-level keepalive only, NOT a latency source ──
        # A prior version of this handler computed self._latency_ms from
        # this round-trip -- but 'ping'/'pong' here are purely local:
        # this WebSocket connects the terminal to the bridge daemon on
        # the SAME machine (mrc/bridge/main.py's handle_websocket just
        # echoes 't' straight back, see its own docstring), not to the
        # real upstream MRC hub. That measured near-zero loopback time
        # and displayed it as if it were real network latency -- exactly
        # backwards from what a status-bar latency widget is for (see
        # the 'latency' branch below for the real measurement). Ping
        # itself is still sent every PING_INTERVAL purely to keep the
        # WebSocket alive through NAT/firewalls; its reply is just
        # discarded now.
        if evt == 'pong':
            return

        # ── latency: real round-trip to the upstream MRC hub ──
        # Pushed by the bridge (mrc/bridge/main.py's _broadcast_latency)
        # whenever LatencyTracker observes the hub echo a packet back --
        # a genuine measurement of the actual MRC connection, unlike the
        # discarded local pong above.
        if evt == 'latency':
            try:
                ms = data.get('ms')
                if ms is not None:
                    self._latency_ms = max(0, int(ms))
                    async with self._input_lock:
                        await self._draw_status_line()
                        await self._draw_input_line()
            except (TypeError, ValueError):
                pass
            return

        # ── strip noise / extract actionable server state ──
        body_raw = data.get('body') or data.get('message') or ''
        if isinstance(body_raw, str):
            head = body_raw.lstrip().upper()

            if head.startswith('ROOMTOPIC:'):
                payload = body_raw.split(':', 1)[1] if ':' in body_raw else ''
                if ':' in payload:
                    room, _, topic = payload.partition(':')
                    new_topic = topic.strip()
                    # The hub can re-send ROOMTOPIC: without the topic
                    # actually changing (periodic refresh, alongside an
                    # unrelated userlist update, etc.) -- only announce
                    # a genuine change.
                    changed = new_topic != self._topic
                    self._topic = new_topic
                    if changed and room.strip().lower() == self._room.lower():
                        await self._emit(
                            f'\x1b[1;96m── Topic: {_pipe_to_ansi(self._topic)}\x1b[0m')
                return

            if head.startswith('USERROOM:'):
                # Cleaned for the same reason as USERIN:'s nicks -- this
                # room name is remote-hub-controlled and, once stored in
                # self._room, gets re-embedded raw into the status bar on
                # every redraw (see _draw_status_line), not just this
                # one-shot announcement.
                room = _strip_pipe(body_raw.split(':', 1)[1].strip())
                if room and room.lower() != self._room.lower():
                    self._room = room
                    await self._emit(f'\x1b[1;36m*** Now in #{room}\x1b[0m')
                return

            if head.startswith('USERIN:'):
                raw_nick = body_raw.split(':', 1)[1].strip()
                # Real vulnerability found in the same audit as the
                # user/bbs/room fix below: every nick that lands in
                # _known_users eventually gets embedded raw into an
                # f-string somewhere downstream (the nick-list sidebar,
                # tab-complete insertion into the caller's own input
                # line, /who, /mentions' 'from' field) -- none of which
                # re-sanitize at render time. Cleaning nicks ONCE, right
                # here at the single point they enter the set, protects
                # every one of those call sites at once rather than
                # needing each patched individually.
                nick = _strip_pipe(re.split(r'[\s@]', raw_nick, 1)[0])
                if nick:
                    self._known_users.add(nick)
                return

            if head.startswith('USEROUT:'):
                raw_nick = body_raw.split(':', 1)[1].strip()
                # Cleaned the same way as USERIN: above so this discard
                # actually matches what was stored.
                nick = _strip_pipe(re.split(r'[\s@]', raw_nick, 1)[0])
                if nick:
                    self._known_users.discard(nick)
                return

            if head.startswith('USERLIST:'):
                # Per the MRC protocol spec (USERLIST transaction): the
                # reply is a COMMA-separated list with no spaces --
                # "{user1},{user2},..." -- not whitespace-separated. This
                # was parsed with raw_list.split() (whitespace) before,
                # which never once correctly split a real hub response:
                # with no whitespace in the payload at all, the entire
                # comma-joined string became a single bogus "nick" and no
                # individual user ever made it into _known_users. This is
                # why the WHOON-triggers-a-USERLIST-refresh fix alone
                # didn't fix tab-complete -- the refresh was arriving
                # correctly, the parser just couldn't read it. The web
                # client has always split on ',' correctly (mrc/index.html
                # tryParseUserListFromServerMessage) -- matched that here.
                # Real bug found live: this only ever ADDED entries to
                # _known_users, never removed any -- so if a single
                # user's own USEROUT: event was ever missed (dropped
                # frame, ordering hiccup, or a leave reason the hub
                # just doesn't send USEROUT for), that stale name stuck
                # around in the userlist FOREVER, since even a fresh,
                # completely correct USERLIST: bulk refresh could never
                # clean it up -- purely additive, no way to shrink.
                # USERLIST: is the hub's own authoritative full-room
                # snapshot, so it must REPLACE the known set, not just
                # union into whatever was already there.
                raw_list = body_raw.split(':', 1)[1].strip()
                fresh_users = set()
                for entry in raw_list.split(','):
                    entry = entry.strip()
                    # See USERIN:'s comment above for why every nick is
                    # cleaned right here, at the point it enters the set.
                    nick = _strip_pipe(re.split(r'[@]', entry, 1)[0])
                    if nick:
                        fresh_users.add(nick)
                self._known_users = fresh_users
                return

            if head.startswith('USERNICK:'):
                # Per the actual protocol spec, this carries exactly ONE
                # nick value (Request: SERVER~~~CLIENT~~~USERNICK:nick~),
                # not an "old new" pair -- real bug found auditing against
                # the spec: raw.split(None, 1) on a single-token value
                # always produced parts=[nick] (no space to split on), so
                # new_nick was unconditionally '' and never re-added,
                # while old_nick (actually just the SAME nick) got
                # unconditionally DISCARDED from the roster every time --
                # a slow leak that silently shrank tab-completion/mention
                # coverage with every USERNICK broadcast, never restoring
                # what it removed. There's no "old" value to reconcile
                # against on the wire; just record the announced nick as
                # known (USERLIST's periodic full-roster refresh already
                # corrects any staleness this leaves behind).
                raw = body_raw.split(':', 1)[1].strip()
                # See USERIN:'s comment above for why every nick is
                # cleaned right here, at the point it enters the set.
                nick = _strip_pipe(re.split(r'[\s@]', raw, 1)[0]) if raw else ''
                if nick:
                    self._known_users.add(nick)
                return

            if head.startswith('BANNER:'):
                # Previously fully discarded, no ticker existed yet to
                # feed. Now captured into the ticker pool (see
                # _add_ticker_text) instead of shown inline -- matches
                # its old fully-silent inline behavior, just usefully
                # captured now rather than thrown away.
                self._add_ticker_text(body_raw.split(':', 1)[1] if ':' in body_raw else '')
                return

            if head.startswith('STATS:'):
                # Originally left showing inline as ordinary text (see
                # git history) since it predated the ticker and there
                # was nowhere else to put it. Now that the ticker pool
                # captures it (_add_ticker_text), the inline copy is
                # just noise -- reported live on the Pi as a raw
                # "STATS:175 15 39 2 170 34.0" line popping up mid-chat.
                # Silenced the same way BANNER: already is, above.
                self._add_ticker_text(body_raw.split(':', 1)[1] if ':' in body_raw else '')
                return

            if head.startswith(('USERIP:', 'TYPING:', 'CAPABILITIES:',
                                  'NEWROOM:', 'NEWTOPIC:', 'KEEPALIVE:')):
                return

        if evt == 'error':
            await self._emit(
                f'\x1b[31m*** Error: {data.get("message", "")}\x1b[0m')
            return

        if evt == 'joined':
            # Silent -- _connect_and_chat already prints its own "Joined
            # #room as handle" greeting optimistically before this arrives.
            # Just absorb the wire-overhead figures for outgoing length caps.
            ho = data.get('handle_overhead')
            do = data.get('dm_overhead')
            ao = data.get('action_overhead')
            if isinstance(ho, int):
                self._handle_overhead = ho
            if isinstance(do, int):
                self._dm_overhead = do
            if isinstance(ao, int):
                self._action_overhead = ao
            # Restore the sysop's saved outgoing text color (persisted
            # server-side via set_style, same field the web client's
            # typing-color dropdown reads/writes -- see _cycle_color()).
            # Without this the arrow-key color always reset to default
            # ('07') every reconnect even though the handle prefix/suffix/
            # color style loaded correctly, since those live in a
            # different part of the same 'joined' payload this handler
            # was already ignoring wholesale before now.
            self._apply_style(data.get('style'))
            await self._apply_prefs(data.get('prefs'), is_initial_join=True)
            return

        if evt == 'style_updated':
            self._apply_style(data.get('style'))
            await self._emit('\x1b[1;36m(style updated)\x1b[0m')
            return

        if evt == 'prefs_updated':
            await self._apply_prefs(data.get('prefs'))
            await self._emit('\x1b[1;36m(preferences updated)\x1b[0m')
            return

        if evt == 'system':
            body = data.get('body', '')
            await self._emit(_pipe_to_ansi(body) if body else '')
            return

        if evt in ('chatters', 'rooms'):
            # Cleaned for the same reason as USERIN:'s nicks above --
            # `items` here is raw nick/room-name text straight off the
            # wire, joined directly into the line below with no
            # stripping of its own.
            items = [_strip_pipe(str(it)) for it in (data.get('items') or [])]
            label = 'Online' if evt == 'chatters' else 'Rooms'
            if evt == 'chatters':
                for it in items:
                    nick = re.split(r'[\s@]', it.strip(), 1)[0]
                    if nick:
                        self._known_users.add(nick)
            await self._emit(
                f'\x1b[1;36m{label}:\x1b[0m {", ".join(items) or "(none)"}')
            return

        if evt in ('mrc_message', 'message', 'notice', 'banner',
                   'whoon_line', 'rooms_line', 'motd', 'motd_line',
                   'server_text', 'info'):
            body = (data.get('body') or data.get('message')
                    or data.get('text') or '')
            # Track sender for tab-complete (bridge sends from_user, not user).
            # Cleaned for the same reason as USERIN:'s nicks above -- this
            # value also lands in _mention_log's 'from' field below,
            # rendered later by /mentions with no sanitization of its own.
            uname = _strip_pipe(str(data.get('from_user') or data.get('user') or ''))
            if uname and uname not in ('?', 'SERVER', 'CLIENT', 'NOTME'):
                self._known_users.add(uname)

            # Twit/ignore filter -- dropped silently but counted (see
            # __init__), matches the reference client's model. Checked
            # for every message type in this bucket (not just plain
            # chat) since a twitted user's CTCP/notice/etc. traffic is
            # just as unwanted.
            if self._twit_filter_enabled and uname and uname.lower() in self._twit_list:
                self._twit_blocked_count += 1
                return

            # Broadcast shield -- a true network-wide broadcast has no
            # specific to_user AND no specific to_room (both blank on
            # the wire, forwarded verbatim by the bridge in the
            # mrc_message payload) -- matches the reference client's
            # own definition of a broadcast.
            if evt == 'mrc_message' and self._broadcast_shield:
                to_user = data.get('to_user') or ''
                to_room = data.get('to_room') or ''
                if not to_user and not to_room:
                    self._shield_blocked_count += 1
                    return

            # Format CTCP lines
            plain = _strip_pipe(_ANSI_SEQ_RE.sub('', body))
            if plain.startswith('[CTCP] '):
                pieces = plain[7:].split(None, 3)
                if len(pieces) >= 3:
                    sender, _, ctcp_cmd = pieces[0], pieces[1], pieces[2]
                    args = pieces[3] if len(pieces) > 3 else ''
                    await self._emit(
                        f'\x1b[1;30m[\x1b[1;33mCTCP\x1b[1;30m]\x1b[0m '
                        f'\x1b[1m{sender}\x1b[0m -> \x1b[33m{ctcp_cmd.upper()}\x1b[0m'
                        + (f' \x1b[2m{args}\x1b[0m' if args else ''))
                return
            if plain.startswith('[CTCP-REPLY] '):
                rest = plain[13:]
                await self._emit(
                    f'\x1b[1;30m[\x1b[1;33mCTCP-REPLY\x1b[1;30m]\x1b[0m '
                    f'\x1b[1;96m{rest}\x1b[0m')
                if self._use_sound:
                    await self.session.write('\x07')
                return
            if body:
                # NOTE: this used to also try to "fish a nick out of the
                # formatted body" here with a regex, as a tab-complete
                # roster source. Removed 2026-07-04: it's an anchored
                # match against arbitrary free-form text (chat lines,
                # WHOON dumps, MOTD, banners, ...), so it both MISSES real
                # users (anything not shaped like "Nick: text" or
                # "[Nick] text" -- e.g. every line of a WHOON roster dump,
                # which starts with "*.:") and MATCHES false positives
                # (the first word of an ordinary sentence looks exactly
                # like a "nick" to this regex). Both reference
                # implementations (the web MRC client's
                # tryParseUserListFromServerMessage, and the anetmrc_v1.3.9
                # C client's mrc_send_userlist) deliberately never scrape
                # chat/WHOON body text for the roster -- they only trust
                # the structured USERLIST:/CHATTERS: control messages
                # (parsed below via the USERLIST:/USERIN:/USERNICK:
                # prefix checks earlier in this function, and via
                # 'chatters'/'rooms' events). Matched that model instead;
                # see _handle_server_cmd's WHOON handling in
                # mrc/bridge/main.py, which now also pushes a fresh
                # structured USERLIST whenever a client runs /who, so the
                # roster stays current without needing this fallback.
                # Mention detection: real chat traffic arrives as
                # 'mrc_message' (mrc/bridge/main.py), NOT as 'chat'/'action'/
                # 'private' -- those typed-event branches below never fire
                # against the actual bridge, which is why /mentions always
                # showed 0. The bridge embeds a literal '/DirectMsg' marker
                # in the formatted body for PMs (see mrc/bridge/main.py
                # _dm_wrapper_prefix) -- same marker the web client checks
                # (mrc/index.html dmToMe) -- rather than a distinct event
                # type. A message from yourself, or from SERVER, never
                # counts, matching the web client's isFromMe/isServer guards.
                is_dm = evt == 'mrc_message' and '/DirectMsg' in plain
                is_server = uname.upper() == 'SERVER'
                is_from_me = bool(uname) and bool(self._handle) \
                    and uname.lower() == self._handle.lower()
                mentioned = (evt == 'mrc_message' and not is_server
                            and not is_from_me
                            and (self._was_mentioned(plain) or is_dm))
                # Track the most recent inbound DM's sender for /r
                # (reply-to-last-DM) -- never from yourself/SERVER, same
                # guards as the mention log above.
                if is_dm and not is_server and not is_from_me and uname:
                    self._last_dm_from = uname
                if mentioned:
                    self._mention_count += 1
                    from_room = _strip_pipe(str(data.get('from_room') or ''))
                    from_site = _strip_pipe(str(data.get('from_site') or ''))
                    self._mention_log.append({
                        'time': self._format_clock(self._local_now()),
                        'room': f"#{from_room}" if from_room else '',
                        'from': f"{uname}@{from_site}" if uname else 'someone',
                        'body': ('[DM] ' if is_dm else '') + plain[:200],
                    })
                    await self._emit(
                        self._highlight_mentions(_pipe_to_ansi(body)))
                    if self._use_sound:
                        await self.session.write('\x07')
                else:
                    await self._emit(_pipe_to_ansi(body))
            return

        # ── Typed events: chat / action / private ──
        # Real vulnerability found in the same audit that found the
        # _pipe_to_ansi() gap above: that fix only ever covered the
        # `body` field. `user`/`bbs`/`room` come from this same
        # untrusted wire (a remote peer's own handle/BBS-name/room-name,
        # relayed by the bridge with no ANSI/control-byte stripping of
        # its own -- see mrc/bridge/main.py's _sanitize_no_tilde(),
        # which only strips '~' and truncates length) and were embedded
        # straight into the f-strings below with zero sanitization --
        # both in the immediate render AND in _mention_log (stored raw,
        # rendered later by /mentions with the same lack of stripping).
        # A malicious/compromised peer on the wider MRC network could
        # set their handle or BBS name to a raw ANSI/CSI sequence and
        # have it written straight to a local caller's real terminal.
        # _strip_pipe() (not _pipe_to_ansi(), which is for the message
        # body's LEGITIMATE color codes) is the right tool here -- a
        # nick/bbs/room name has no legitimate use for embedded color
        # or control bytes at all.
        user      = _strip_pipe(str(data.get('user', '?')))
        bbs       = _strip_pipe(str(data.get('bbs', '?')))
        body      = data.get('body', '') or data.get('message', '')
        room      = _strip_pipe(str(data.get('room', '')))
        plain_body = _strip_pipe(body or '')

        if user and user not in ('?', 'SERVER', 'CLIENT', 'NOTME'):
            self._known_users.add(user)

        if evt == 'private':
            self._mention_count += 1
            self._mention_log.append({
                'time': self._format_clock(self._local_now()),
                'room': '(PM)',
                'from': f'{user}@{bbs}',
                'body': plain_body[:200],
            })
            rendered = self._highlight_mentions(_pipe_to_ansi(body))
            await self._emit(
                f'\x1b[1;30m[\x1b[1;33mPM\x1b[1;30m]\x1b[0m '
                f'\x1b[1;93m{user}@{bbs}\x1b[0m: {rendered}')
            if self._use_sound:
                await self.session.write('\x07')
            return

        if evt == 'action':
            mentioned = self._was_mentioned(plain_body)
            if mentioned:
                self._mention_count += 1
                self._mention_log.append({
                    'time': self._format_clock(self._local_now()),
                    'room': f'#{room}' if room else '',
                    'from': f'{user}@{bbs}',
                    'body': f'* {plain_body[:200]}',
                })
            await self._emit(
                f'\x1b[35m* \x1b[1m{user}\x1b[22m@\x1b[2m{bbs}\x1b[0m '
                f'\x1b[35m{self._highlight_mentions(_pipe_to_ansi(body))}\x1b[0m')
            if mentioned and self._use_sound:
                await self.session.write('\x07')
            return

        if evt == 'chat':
            mentioned = self._was_mentioned(plain_body)
            if mentioned:
                self._mention_count += 1
                self._mention_log.append({
                    'time': self._format_clock(self._local_now()),
                    'room': f'#{room}' if room else '',
                    'from': f'{user}@{bbs}',
                    'body': plain_body[:200],
                })
            rendered = self._highlight_mentions(_pipe_to_ansi(body))
            # Format: |08[|11Nick|08]|07@bbs text  (anetmrc style with bbs suffix)
            await self._emit(
                f'\x1b[1;30m[\x1b[1;36m{user}\x1b[1;30m]\x1b[2;37m@{bbs}\x1b[0m '
                f'{rendered}')
            if mentioned and self._use_sound:
                await self.session.write('\x07')
            return

        # Unknown event with body — show it
        if body:
            await self._emit(
                f'\x1b[1;30m[{evt}]\x1b[0m {_pipe_to_ansi(body)}')

    # ── Input: char-by-char with split-screen ────────────────────────────────

    async def _chat_loop(self):
        while self._connected:
            try:
                line = await self._read_chat_line()
            except Exception:
                break
            if line is None:
                break
            line = (line or '').strip()
            if not line:
                continue

            # Record every submitted line (commands and chat alike -- the
            # reference client's history recall doesn't distinguish) for
            # Ctrl+Up/Down recall. Skip an exact repeat of the last entry
            # so repeatedly hitting enter on the same line doesn't pad
            # the history with duplicates. Recall state resets on submit
            # regardless of what was being navigated.
            if not self._input_history or self._input_history[-1] != line:
                self._input_history.append(line)
            self._history_pos = None
            self._history_draft = ''

            # Any keypress resets AFK timer and clears away state locally.
            # Do NOT send STATUS AFK here — sending two rate-limited packets
            # back-to-back (this + the message) trips the bridge rate limiter.
            # The hub auto-clears AFK when the user sends a message; for an
            # explicit hub-side clear use /back.
            self._last_input_time = time.time()
            self._is_away = False

            if line.startswith('/'):
                if not await self._handle_slash(line):
                    # A typed /quit: the bridge sends the hub LOGOFF.
                    self._quit_requested = True
                    break
            elif self._pin_target:
                # /set pin <user> -- route the plain typed line as a DM
                # instead of a room broadcast, same as the web client's
                # sticky-DM feature. A literal /t, /msg, etc above still
                # targets whoever it says regardless of a pin (only this
                # branch -- a line with NO leading slash -- is affected),
                # same scoping as the web client's own `parsed.kind ===
                # 'chat'` check.
                if self._scroll_offset:
                    self._scroll_offset = 0
                    await self._redraw_chat_area()
                await self._send_dm(self._pin_target, line)
            else:
                # Sending a message snaps view back to live (bottom) so the
                # user can see their own message echoed back from the server.
                if self._scroll_offset:
                    self._scroll_offset = 0
                    await self._redraw_chat_area()
                # The typing color is carried on top of the typed-text
                # budget (see _chat_wire_cap), so add its length to the
                # cap -- _split_for_wire counts repeat_prefix inside it.
                color = self._current_color_pipe()
                for i, chunk in enumerate(_split_for_wire(
                        line, cap=self._chat_wire_cap() + len(color),
                        repeat_prefix=color)):
                    if i:
                        await asyncio.sleep(WIRE_CHUNK_DELAY)
                    await self._send_json({
                        'type': 'send_message',
                        'room': self._room,
                        'message': chunk,
                    })

    async def _read_chat_line(self) -> Optional[str]:
        """Returns the submitted line, or None specifically to mean
        "the connection is gone, stop reading" (end-of-stream on
        reader.read(1), or a ConnectionError/OSError) -- _chat_loop()'s
        own `if line is None: break` is the exit signal it already
        expects for exactly this. Never '' for that case: an empty
        STRING there used to be indistinguishable from a user just
        pressing blank Enter, which _chat_loop() correctly treats as
        "nothing submitted, keep looping" -- so a genuinely dead
        connection kept re-entering this same read loop, and
        reader.read(1) on an already-closed stream returns b'' (EOF)
        immediately rather than blocking, producing an unthrottled
        busy loop pinning the event-loop thread at 100% CPU with the
        node never released. Confirmed live via a real py-spy stack
        trace (idle SSH+MRC session, hours later): the process was
        parked exactly in this read() call in a tight loop, and a
        local test reproduction (kill the client mid-MRC-session
        without /quit) hung the node exactly as reported until this
        fix, clearing it immediately afterward.
        """
        reader = getattr(self.session, 'reader', None)
        if reader is None or not hasattr(reader, 'read'):
            self._split_screen = False
            return await self.session.read_line('')

        self._input_buf = []
        await self._draw_input_line()

        try:
            while True:
                ch = await reader.read(1)
                if not ch:
                    return None

                if ch == b'\x1b':
                    seq = await self._read_escape_seq(reader)
                    if seq.endswith(b'A') and b';5' in seq:   # Ctrl+Up: older input-history entry
                        await self._history_recall(older=True)
                    elif seq.endswith(b'B') and b';5' in seq:  # Ctrl+Down: newer input-history entry
                        await self._history_recall(older=False)
                    elif seq in (b'[D', b'OD'):    # ← left arrow: cycle color left
                        await self._cycle_color(-1)
                    elif seq in (b'[C', b'OC'):  # → right arrow: cycle color right
                        await self._cycle_color(+1)
                    elif seq in (b'[A', b'OA'):  # ↑ up arrow: scroll up 1 line
                        await self._scroll_chat(1)
                    elif seq in (b'[B', b'OB'):  # ↓ down arrow: scroll down 1 line
                        await self._scroll_chat(-1)
                    # Other seqs (PgUp=b'[5', PgDn=b'[6' partial) swallowed
                    continue

                if ch in (b'\r', b'\n'):
                    line = ''.join(self._input_buf)
                    self._input_buf = []
                    await self._draw_input_line()
                    return line

                if ch in (b'\x08', b'\x7f'):
                    if self._input_buf:
                        self._input_buf.pop()
                        await self._draw_input_line()
                        await self._draw_status_line()
                    continue

                if ch == b'\x15':   # Ctrl-U: kill line
                    self._input_buf = []
                    await self._draw_input_line()
                    await self._draw_status_line()
                    continue

                if ch == b'\t':
                    await self._tab_complete()
                    continue

                if ch < b' ':
                    continue

                try:
                    c = ch.decode('utf-8', errors='replace')
                except Exception:
                    c = '?'

                async with self._input_lock:
                    if len(self._input_buf) < MAX_CHAT_LINE_LEN:
                        self._input_buf.append(c)
                    await self._draw_input_line()
                    await self._draw_status_line()

        except (ConnectionError, OSError):
            return None

    async def _read_escape_seq(self, reader, timeout=0.1) -> bytes:
        """Read the bytes after ESC.  Returns the sequence without the leading ESC.

        Handles:
          ESC [ A          → b'[A'      (cursor keys, single letter)
          ESC O A          → b'OA'      (alternate cursor keys)
          ESC [ 5 ~        → b'[5'      (PgUp — trailing ~ consumed and discarded)
          ESC [ 1 ; 5 A    → b'[1;5A'   (modified cursor, e.g. Ctrl+Up — kept
                                          in full so callers can tell modified
                                          arrows apart from plain ones and
                                          from each other; see Ctrl+Up/Down
                                          input-history recall in
                                          _read_chat_line)
        """
        try:
            second = await asyncio.wait_for(reader.read(1), timeout=timeout)
        except (asyncio.TimeoutError, Exception):
            return b''
        if not second:
            return b''
        if second not in (b'[', b'O'):
            return second
        try:
            third = await asyncio.wait_for(reader.read(1), timeout=timeout)
        except (asyncio.TimeoutError, Exception):
            return second
        if not third:
            return second
        seq = second + third
        # If third is a digit, this is a multi-byte sequence like
        # ESC [ 5 ~ (PgUp/PgDn/Del/...) or ESC [ 1 ; 5 A (modified cursor
        # key). Drain remaining bytes (up to 6) until we hit a byte that's
        # neither a digit nor ';'; that terminating byte tells them apart:
        # '~' means the legacy PgUp/PgDn-style form (return just the
        # original 2 bytes, matching prior behavior/existing callers), a
        # letter means a modified cursor key (return the full sequence so
        # the modifier is not lost).
        if third and third[0:1].isdigit():
            collected = b''
            for _ in range(6):
                try:
                    extra = await asyncio.wait_for(reader.read(1), timeout=timeout)
                except (asyncio.TimeoutError, Exception):
                    break
                if not extra:
                    break
                collected += extra
                if extra[0:1] not in b'0123456789;':
                    break
            if collected[-1:].isalpha():
                seq = second + third + collected
        return seq

    _TAB_MATCH_DISPLAY_CAP = 12  # don't flood the screen with every candidate

    async def _tab_complete(self):
        # NOTE: deliberately NOT wrapped in self._input_lock. _emit() (used
        # below for the no-match/multi-match feedback) calls
        # _redraw_chat_area() when in split-screen mode, which itself
        # acquires self._input_lock -- asyncio.Lock is not reentrant, so
        # holding the lock across an _emit() call here deadlocks the whole
        # session solid on the very next Tab press. Hit exactly this in
        # production (2026-07-04) from an earlier version of this function
        # that wrapped the entire body in the lock; the unit tests didn't
        # catch it because they all use _split_screen = False, which makes
        # _emit() take an early-return path that never touches the lock at
        # all -- see test_mrc_terminal_mentions.py's
        # TabCompleteDeadlockRegressionTests for a split_screen=True test
        # that actually exercises this path with a timeout.
        # No other coroutine mutates _input_buf concurrently with this one
        # (see the reader loop -- everything that touches it runs
        # sequentially from the same character-read loop), so this doesn't
        # need its own locking to be correct.
        cur = ''.join(self._input_buf)
        for sep in range(len(cur) - 1, -1, -1):
            if cur[sep].isspace():
                start = sep + 1; break
        else:
            start = 0
        prefix = cur[start:]
        if not prefix or not self._known_users:
            return
        pl = prefix.lower()
        matches = sorted(u for u in self._known_users if u.lower().startswith(pl))
        if not matches:
            await self._emit(
                f'\x1b[2;90mTab: no match for "{prefix}"\x1b[0m')
            return
        common = matches[0]
        for m in matches[1:]:
            lim = min(len(common), len(m))
            i = 0
            while i < lim and common[i].lower() == m[i].lower():
                i += 1
            common = common[:i]
        if len(matches) == 1:
            full   = matches[0]
            suffix = ': ' if start == 0 else ' '
            # Replace the typed prefix (possibly wrong case) with canonical case
            del self._input_buf[start:]
            for c in full + suffix:
                self._input_buf.append(c)
            del self._input_buf[MAX_CHAT_LINE_LEN:]
            await self._draw_input_line()
            return
        if len(common) > len(prefix):
            # Partial completion — replace typed prefix with canonical common prefix
            del self._input_buf[start:]
            for c in common:
                self._input_buf.append(c)
            del self._input_buf[MAX_CHAT_LINE_LEN:]
            await self._draw_input_line()
            return
        # Multiple candidates, none of which share more in common than
        # what's already typed -- list them so the user can pick, but
        # cap it. A busy room can have dozens of names sharing a short
        # prefix; dumping every single one is unreadable and doesn't
        # actually help narrow anything down.
        shown = matches[:self._TAB_MATCH_DISPLAY_CAP]
        more  = len(matches) - len(shown)
        tail  = f'  \x1b[2m(+{more} more, keep typing to narrow)\x1b[0m' if more else ''
        await self._emit(f'\x1b[2;96mTab: {", ".join(shown)}\x1b[0m{tail}')

    async def _cycle_color(self, delta: int):
        self._color_idx = (self._color_idx + delta) % len(_COLOR_SEQ)
        await self._draw_input_line()
        code = _COLOR_SEQ[self._color_idx]
        ansi = self._current_color_ansi()
        await self._emit(f'{ansi}>> text color\x1b[0m |{code}')
        # Persist to the profile (same 'typing_color' field the web
        # client's style dropdown reads/writes) so it's restored on the
        # next 'joined' event instead of resetting to default every
        # reconnect. Must go through _style_payload(), NOT a bare
        # {'typing_color': code} dict: mrc/bridge/main.py's
        # _handle_set_style falls back to the existing session value
        # for every OTHER field except prefix/suffix, which it hard-
        # defaults to '' when absent from the request -- sending only
        # typing_color here used to silently wipe any prefix/suffix
        # decoration the user had set via the web style panel, every
        # single time they cycled their outgoing color with the arrows.
        await self._send_json(self._style_payload(typing_color=code))

    async def _history_recall(self, older: bool):
        """Ctrl+Up/Down input-history recall. Plain Up/Down stay bound to
        chat-scroll (this file's existing convention) -- Ctrl+Up/Down was
        chosen instead of reusing them so the two don't collide.
        _history_pos is None while sitting on a fresh, not-yet-navigated
        line; the first Ctrl+Up stashes that line as _history_draft and
        jumps to the newest history entry, and stepping past the newest
        entry with Ctrl+Down restores the stashed draft."""
        if not self._input_history:
            return
        n = len(self._input_history)
        if self._history_pos is None:
            if not older:
                return
            self._history_draft = ''.join(self._input_buf)
            self._history_pos = n - 1
        elif older:
            if self._history_pos > 0:
                self._history_pos -= 1
        else:
            if self._history_pos < n - 1:
                self._history_pos += 1
            else:
                self._history_pos = None
                self._input_buf = list(self._history_draft)
                await self._draw_input_line()
                return
        self._input_buf = list(self._input_history[self._history_pos])
        await self._draw_input_line()

    def _buffer_countdown(self) -> tuple:
        """Input countdown for the status displays ("chatty mod"):
        (first, second, level, second_red).

        Up to 140 typed: first counts down what's left of the 140-char
        typed-text budget and second is 140. Past 140 (the line will go
        out in pieces): first counts down what's left of the 280-char
        line limit and second is 280, shown in red. level colors the
        first number: 'yellow' at 20 or fewer left, 'red' at 5 or
        fewer, else 'normal' -- the same thresholds umrc-client uses
        for its counter (umrc-client/main.c, updateBuffer()), which
        counts up instead."""
        remaining = self._input_remaining_chars()
        if remaining >= 0:
            first, second, second_red = remaining, MAX_OUTGOING_CHARS, False
        else:
            first = max(0, MAX_CHAT_LINE_LEN - len(self._input_buf))
            second, second_red = MAX_CHAT_LINE_LEN, True
        if first <= 5:
            level = 'red'
        elif first <= 20:
            level = 'yellow'
        else:
            level = 'normal'
        return first, second, level, second_red

    def _mystic_place_buffer(self, layout, out: list) -> None:
        """Write the BUFFER countdown at the Mystic theme's element.
        Every bundled theme's art has "/" and three more cells right
        after the element ("000/000"), so the limit goes there too
        (see _buffer_countdown). A theme without that "/" gets one
        number: what's left of the 280-char line limit."""
        el = layout.element('BUFFER')
        if not el:
            return
        x, y, length = el[0], el[1], el[2]
        if length <= 0:
            return
        normal = self._mystic_color_sgr(el[3])
        has_limit = self._mystic_buffer_has_limit_slot(layout, x + length, y)
        if has_limit:
            first, second, level, second_red = self._buffer_countdown()
        else:
            first = max(0, MAX_CHAT_LINE_LEN - len(self._input_buf))
            level = 'red' if first <= 5 else ('yellow' if first <= 20 else 'normal')
        first_sgr = {'red': '1;91', 'yellow': '1;93'}.get(level, normal)
        text = f'{first:0{length}d}'[-length:]
        out.append(f'\x1b[{y};{x}H\x1b[{first_sgr}m{text}\x1b[0m')
        if has_limit:
            second_sgr = '1;91' if second_red else normal
            out.append(f'\x1b[{y};{x + length + 1}H\x1b[{second_sgr}m{second:03d}\x1b[0m')

    def _mystic_buffer_has_limit_slot(self, layout, x: int, y: int) -> bool:
        """True if the theme's art has "/" at (x, y). Cached per layout,
        since the status line redraws on every keystroke."""
        cache = getattr(self, '_buffer_slot_cache', None)
        if cache is None or cache[0] is not layout:
            cache = (layout, art_char_at(layout, x, y) == '/')
            self._buffer_slot_cache = cache
        return cache[1]

    def _current_color_ansi(self) -> str:
        return f'\x1b[{_PIPE_COLORS.get(_COLOR_SEQ[self._color_idx], "37")}m'

    def _current_color_pipe(self) -> str:
        return f'|{_COLOR_SEQ[self._color_idx]}'

    def _chat_wire_cap(self) -> int:
        """Max typed chars per outgoing room-chat chunk. The display
        handle the bridge prepends (and this client's own typing color)
        travel on top of the 140-char typed-text budget, the same way
        umrc-client counts its lines -- see mrc/bridge/main.py's
        _handle_send_message."""
        return MAX_OUTGOING_CHARS

    def _dm_wire_cap(self) -> int:
        """Same as _chat_wire_cap() but for /t DMs (the bridge's
        DirectMsg wrapper also travels on top of the budget)."""
        return MAX_OUTGOING_CHARS

    def _action_wire_cap(self) -> int:
        """Same as _chat_wire_cap() but for /me actions (the bridge's
        fixed-color action wrapper also travels on top of the budget)."""
        return MAX_OUTGOING_CHARS

    def _input_remaining_chars(self) -> int:
        """Chars still available in the current input line's wire budget
        -- shared by the generic status bar's char-count widget and the
        Mystic BUFFER element (Jerry, live: "buffer still does not
        work, that is the character count down if I am not mistaken" --
        BUFFER had been left unpopulated as an assumed hub-side stat,
        but it's this same locally-known countdown). Chat / DM / /me
        each get wrapped in a different fixed prefix before the wire's
        hard length cap, so the cap differs by what's currently typed
        -- see _chat_wire_cap/_dm_wire_cap/_action_wire_cap."""
        typed = len(self._input_buf)
        buf_text = ''.join(self._input_buf)
        low = buf_text.lstrip()
        lower = low.lower()
        if any(lower.startswith(f'/{p} ') for p in
               ('msg', 't', 'tell', 'dm', 'pm', 'whisper', 'w')):
            parts = low.split(' ', 2)
            msg_part = parts[2] if len(parts) > 2 else ''
            return self._dm_wire_cap() - len(msg_part)
        elif lower.startswith('/me '):
            return self._action_wire_cap() - len(low[4:])
        elif lower.startswith('/'):
            return MAX_OUTGOING_CHARS - typed
        else:
            return self._chat_wire_cap() - typed

    def _highlight_mentions(self, text: str) -> str:
        if not self._handle or not text:
            return text
        try:
            pat = re.compile(
                r'(?<!\w)(@?' + re.escape(self._handle) + r')(?!\w)',
                re.IGNORECASE)
            # Explicit fg/bg, not reverse-video -- same visibility fix as the
            # status-bar mention badge (_draw_status_line).
            return pat.sub(r'\x1b[1;37;41m\1\x1b[0m', text)
        except re.error:
            return text

    def _was_mentioned(self, text: str) -> bool:
        if not self._handle or not text:
            return False
        try:
            return bool(re.search(
                r'(?<!\w)@?' + re.escape(self._handle) + r'(?!\w)',
                text, re.IGNORECASE))
        except re.error:
            return False

    @staticmethod
    def _should_mask(buf: str) -> bool:
        if not buf:
            return False
        low = buf.lower()
        for pfx in ('/identify ', '/register ', '/update password ',
                    '/trust identify '):
            if low.startswith(pfx) and len(buf) > len(pfx):
                if pfx == '/register ':
                    return ' ' not in buf[len(pfx):]
                return True
        return False

    # ── Disconnect ───────────────────────────────────────────────────────────

    async def _disconnect(self):
        for task in list(self._pending_notice_tasks):
            if not task.done():
                task.cancel()
        self._pending_notice_tasks.clear()
        if self._ping_task and not self._ping_task.done():
            self._ping_task.cancel()
        self._ping_task = None
        if self._ticker_task and not self._ticker_task.done():
            self._ticker_task.cancel()
        self._ticker_task = None
        if self._connected:
            try:
                # logoff only for a typed /quit; a hangup or a dropped
                # bridge link is not a logoff (uMRC sends none either).
                await self._send_json({
                    'type': 'leave_room',
                    'logoff': bool(getattr(self, '_quit_requested', False)),
                })
            except Exception:
                pass
            self._connected = False
        if self._recv_task and not self._recv_task.done():
            self._recv_task.cancel()
        self._recv_task = None
        if self._ws is not None:
            try:
                await self._ws.close()
            except Exception:
                pass
            self._ws = None
        if self._aiohttp_session is not None:
            try:
                await self._aiohttp_session.close()
            except Exception:
                pass
            self._aiohttp_session = None

    def _window_size(self):
        ws = getattr(self.session, 'window_size', None) or (80, 24)
        try:
            return int(ws[0]), int(ws[1])
        except (TypeError, ValueError, IndexError):
            return 80, 24

    def _security_level(self) -> int:
        user = getattr(self.session, 'user', None)
        level = (user.get('access_level') if isinstance(user, dict)
                 else getattr(user, 'access_level', 0))
        try:
            return max(0, int(level or 0))
        except (TypeError, ValueError):
            return 0

    def _caller_ip(self) -> str:
        """Real remote IP of the connecting telnet/SSH/rlogin caller,
        same extraction pattern anetbbs/core/session.py's own login flow
        already uses (writer.get_extra_info('peername') -> 'ip:port').

        Real bug this closes: the bridge's join_room handler never had
        ANY way to learn a terminal caller's real IP on its own -- this
        door's WebSocket connection to the bridge always dials
        ws://127.0.0.1:8080 (see this module's own DEFAULT_BRIDGE_URL),
        so from the bridge's side every terminal user looks identical
        (localhost). Without this, the reference client's own USERIP:
        packet (sent unconditionally on every join, right alongside its
        "/identify for MRC Trust" tip) could never be sent for terminal
        callers at all -- if the hub uses USERIP to recognize a
        returning already-identified connection, that would force a
        fresh /identify on literally every join, which is exactly what
        got reported live.
        """
        try:
            addr = self.session.writer.get_extra_info('peername')
        except Exception:
            return ''
        if not addr:
            return ''
        # Matches session.py's own defensive handling of this exact
        # call: normally a (host, port[, ...]) tuple for TCP, but
        # custom writer wrappers (ssh/rlogin) aren't guaranteed to
        # follow that -- guard rather than assume. USERIP wants the
        # host alone, not the port.
        try:
            return str(addr[0]) if isinstance(addr, tuple) else str(addr)
        except Exception:
            return ''

    async def _send_json(self, obj: dict):
        if self._ws is None or self._ws.closed:
            return
        try:
            await self._ws.send_str(json.dumps(obj))
        except Exception:
            # A dying connection: _recv_loop sees it close and reconnects
            # (or ends the chat), so nothing more to do here.
            logger.debug('MRC terminal: send failed', exc_info=True)

    async def _send_dm(self, target: str, body: str):
        """Send a direct message and locally echo it. Shared by /msg
        (and its aliases) and /r (reply-to-last-DM)."""
        for i, chunk in enumerate(_split_for_wire(body, cap=self._dm_wire_cap())):
            if i:
                await asyncio.sleep(WIRE_CHUNK_DELAY)
            await self._send_json({
                'type': 'direct_message',
                'to_user': target,
                'message': chunk,
            })
        # Local echo so sender sees their own DM in the chat + scrollback
        await self._emit(
            f'\x1b[1;35m[DM \x1b[0m\x1b[1;95m-> {target}\x1b[0m\x1b[1;35m] '
            f'\x1b[0m{body}\x1b[0m'
        )

    async def _download_chat_log(self):
        """/dlchatlog -- send the session's scrollback as a text file via
        whatever ZMODEM-family protocol is available, mirroring
        BBSMenuUI._ebook_download's tempfile-then-send_file pattern
        (anetbbs/features/bbs_ui.py). Exits split-screen for the
        transfer (a raw file-transfer handshake sharing the screen with
        an active DECSTBM scroll region + status/ticker/input rows is
        asking for visual corruption) and re-enters it afterward,
        repainting the chat history the same way _apply_prefs already
        does after a live ticker-toggle relayout."""
        import os
        import tempfile
        from .xfer import send_file, available_protocols, MISSING_HINT

        protocols = available_protocols()
        if not protocols:
            await self._emit(
                '\x1b[33mNo file-transfer protocol available on this server '
                f'({MISSING_HINT}).\x1b[0m')
            return

        lines = [_strip_pipe(_ANSI_SEQ_RE.sub('', ln)) for ln in self._scrollback]
        content = '\r\n'.join(lines) + '\r\n'

        fd, path = tempfile.mkstemp(suffix='.txt', prefix='mrc_chatlog_')
        try:
            with open(fd, 'w', encoding='utf-8', newline='') as f:
                f.write(content)
            was_split = self._split_screen
            if was_split:
                await self._exit_split_screen()
            await self.session.write(
                f'\r\nStarting {protocols[0]} download: mrc_chatlog.txt\r\n')
            await send_file(self.session, path, protocol=protocols[0])
            if was_split:
                await self._enter_split_screen()
                await self._redraw_chat_area()
        finally:
            try:
                os.remove(path)
            except OSError:
                pass

    # ── Slash commands ───────────────────────────────────────────────────────

    async def _handle_slash(self, line: str) -> bool:
        parts = line.split(' ', 1)
        cmd  = parts[0].lower().lstrip('/')
        rest = parts[1].strip() if len(parts) > 1 else ''

        if cmd in ('quit', 'q', 'exit', 'leave'):
            await self._emit('\x1b[36mLeaving MRC...\x1b[0m')
            return False

        # '/help' asks the MRC hub for its own server-side help (was
        # '/helpserver'); '/helpserver' now shows this client's local
        # command reference (was '/help') -- swapped per sysop request
        # 2026-07-03. '/h' and '/?' stay bound to the local list, matching
        # their conventional meaning as a quick client-side reference.
        if cmd == 'help':
            await self._send_json({'type': 'server_cmd', 'command': 'HELPSERVER'})
            return True

        if cmd in ('helpserver', 'h', '?'):
            for ln in (
                '',
                '\x1b[1mMessaging\x1b[0m',
                '  /msg user text      private message  (aliases: /t /pm /dm /tell /w)',
                '  /r text             reply to your last received DM',
                '  /me action          emote (*action*)',
                '  /broadcast text     broadcast to all rooms (sysop, alias /b)',
                '  /ctcp user CMD      CTCP query (VERSION/TIME/PING/CLIENTINFO)',
                '',
                '\x1b[1mRooms\x1b[0m',
                '  /join room          switch room',
                '  /list  /rooms       list all rooms',
                '  /topic [text]       view or set topic',
                '  /topics             all room topics',
                '  /channel            show current room',
                '  /roompass <pw>      room password',
                '  /roomconfig [p v]   sysop room flags',
                '',
                '\x1b[1mPeople\x1b[0m',
                '  /who  /whoon        who is in this room',
                '  /chatters           who is online across all rooms',
                '  /users /userlist    user listing',
                '  /bbses /connected   connected BBSes',
                '  /lastseen [user]    last-seen lookup',
                '  /afk [msg]          mark away   /back  return',
                '',
                '\x1b[1mAuth (MRC Trust)\x1b[0m',
                '  /identify [pw]      log in (masked prompt if no arg)',
                '  /register pw [em]   register your handle',
                '  /update param val   change account field',
                '  /trust [INFO|...]    trust-list management',
                '',
                '\x1b[1mInfo\x1b[0m',
                '  /motd  /banners  /info [n]  /time  /version  /stats',
                '  /changelog  /routing  /quickstats  /help',
                '  /last [n]           recent chat history',
                '',
                '\x1b[1mClient\x1b[0m',
                '  [<]/[>] arrows       cycle outgoing text color',
                '  [up]/[dn] arrows     scroll chat 1 line',
                '  Ctrl+[up]/[dn]       recall previous/next sent line',
                '  Tab                 nick autocomplete',
                '  /mentions           show & clear mention log',
                '  /welcome            re-show the connect tips/status',
                '  /changes            recent client changes',
                '  /scroll [n]         scroll up n lines (default 5)',
                '  /scroll down [n]    scroll down n lines',
                '  /scroll 0           scroll to bottom (live view)',
                '  /clear              clear chat area (alias /cls)',
                '  /twit add|del|list|clear [user]   ignore-list management',
                '  /shield [on|off]    broadcast shield (blocks /broadcast)',
                '  /sound [on|off]     terminal bell on mention/DM (saved)',
                '  /set [field value]  nick style, enter/leave/quit msgs, ticker, clockformat, tz',
                '  /set list           show current /set values',
                '  /dlchatlog          download this session\'s scrollback as text',
                '  /termsize w,h       report terminal size to server',
                '  /raw text           raw server command',
                '  /quit               leave MRC (alias /q)',
                '',
            ):
                await self._emit(ln)
            return True

        if cmd in ('msg', 't', 'tell', 'dm', 'pm', 'whisper', 'w'):
            parts2 = rest.split(' ', 1)
            if len(parts2) < 2 or not parts2[0]:
                await self._emit(f'Usage: /{cmd} user text')
                return True
            target, body = parts2
            await self._send_dm(target, body)
            return True

        if cmd == 'r':
            if not rest:
                await self._emit('Usage: /r <text>  (reply to last DM)')
                return True
            if not self._last_dm_from:
                await self._emit('\x1b[33mNo DM to reply to yet.\x1b[0m')
                return True
            await self._send_dm(self._last_dm_from, rest)
            return True

        if cmd in ('dlchatlog', 'dlchat', 'transcript'):
            if not self._scrollback:
                await self._emit('\x1b[33mNothing to download yet.\x1b[0m')
                return True
            await self._download_chat_log()
            return True

        if cmd == 'me':
            if not rest:
                await self._emit('Usage: /me <action>')
                return True
            # The bridge replaces this "* " marker with its own
            # fixed-color wrapper ("|15* |13{nick} ...|07"), which it
            # carries on top of the 140-char typed-text budget -- see
            # _action_wire_cap.
            for i, chunk in enumerate(_split_for_wire(rest, cap=self._action_wire_cap())):
                if i:
                    await asyncio.sleep(WIRE_CHUNK_DELAY)
                await self._send_json({
                    'type': 'send_message',
                    'room': self._room,
                    'message': f'* {chunk}',
                })
            return True

        if cmd in ('broadcast', 'b'):
            if not rest:
                await self._emit('Usage: /broadcast text  (sysop only)')
                return True
            if self._broadcast_shield:
                await self._emit(
                    '\x1b[33mBroadcast shield is on -- /shield off to send one.\x1b[0m')
                return True
            # cap accounts for the literal "BROADCAST " prefix the bridge
            # sends verbatim as part of Field7 -- same silent-truncation
            # risk as /me above if left unaccounted for.
            for i, chunk in enumerate(_split_for_wire(
                    rest, cap=MAX_OUTGOING_CHARS - len(_BROADCAST_PREFIX))):
                if i:
                    await asyncio.sleep(WIRE_CHUNK_DELAY)
                await self._send_json({
                    'type': 'server_cmd',
                    'command': f'{_BROADCAST_PREFIX}{chunk}',
                })
            return True

        if cmd == 'twit':
            sub_parts = rest.split(None, 1)
            sub = sub_parts[0].lower() if sub_parts else ''
            arg = sub_parts[1].strip() if len(sub_parts) > 1 else ''

            if sub in ('list', ''):
                users = sorted(self._twit_list)
                await self._emit(
                    f'\x1b[1;36mTwit list ({len(users)}):\x1b[0m '
                    + (', '.join(users) if users else '(empty)')
                    + f'  \x1b[2m[{self._twit_blocked_count} blocked this session]\x1b[0m')
                return True

            if sub == 'clear':
                await self._send_json({'type': 'set_prefs', 'twit_list': []})
                return True

            if sub in ('add', 'del', 'remove') and arg:
                target = arg.strip().lower()
                if target.upper() in ('SERVER', 'CLIENT', 'NOTME'):
                    await self._emit('\x1b[33mCannot twit a reserved name.\x1b[0m')
                    return True
                new_list = set(self._twit_list)
                if sub == 'add':
                    new_list.add(target)
                else:
                    new_list.discard(target)
                await self._send_json({
                    'type': 'set_prefs', 'twit_list': sorted(new_list)})
                return True

            await self._emit('Usage: /twit add|del|list|clear [user]')
            return True

        if cmd == 'shield':
            arg = (rest or '').strip().lower()
            if arg in ('on', 'off'):
                await self._send_json({
                    'type': 'set_prefs', 'broadcast_shield': arg == 'on'})
            else:
                state = 'on' if self._broadcast_shield else 'off'
                await self._emit(
                    f'\x1b[1;36mBroadcast shield:\x1b[0m {state}  '
                    f'\x1b[2m[{self._shield_blocked_count} blocked this session]\x1b[0m'
                    '  (usage: /shield on|off)')
            return True

        if cmd == 'sound':
            arg = (rest or '').strip().lower()
            if arg in ('on', 'off'):
                await self._send_json({
                    'type': 'set_prefs', 'use_sound': arg == 'on'})
            else:
                state = 'on' if self._use_sound else 'off'
                await self._emit(
                    f'\x1b[1;36mSound:\x1b[0m {state}'
                    '  (usage: /sound on|off)')
            return True

        if cmd == 'set':
            parts2 = rest.split(None, 1)
            field = parts2[0].lower() if parts2 else ''
            value = parts2[1].strip() if len(parts2) > 1 else ''

            if field in ('', 'help'):
                for ln in (
                    '',
                    '\x1b[1m/set <field> <value>\x1b[0m   (also: /set list)',
                    '  prefix <text>       nick prefix decoration (max 16 chars)',
                    '  suffix <text>       nick suffix decoration (max 32 chars)',
                    '  color <00-15>       nick color (pipe code)',
                    '  entermsg <text>     shown on chat entry; {handle} placeholder',
                    '  leavemsg <text>     shown on chat leave; {handle} placeholder',
                    '  quitmsg <text>      appended to your leave message on /quit',
                    '  ticker <on|off>     scrolling ticker/banner (saved)',
                    '  clockformat <12|24> clock/timestamp hour format (saved)',
                    '  tz <zone|offset>    timestamp timezone: EST/CDT/PST/UTC/etc, or -5, +5:30',
                    '  twitfilter <on|off> master twit-list enforcement (saved)',
                    '  defaultroom <room>  room to auto-join on your next connect (saved)',
                    '  palette <name>      chrome color scheme (saved): '
                        + ', '.join(sorted(_TERM_PALETTES)),
                    '  pin <user>|off      sticky DM -- plain messages go to <user> '
                        'until turned off (NOT saved)',
                    '',
                ):
                    await self._emit(ln)
                return True

            if field == 'list':
                st = self._style
                for ln in (
                    f'\x1b[1;36mprefix:\x1b[0m {st.get("prefix") or "(none)"}',
                    f'\x1b[1;36msuffix:\x1b[0m {st.get("suffix") or "(none)"}',
                    f'\x1b[1;36mcolor:\x1b[0m {st.get("color") or "07"}',
                    f'\x1b[1;36mentermsg:\x1b[0m {self._enter_msg_tpl or "(default)"}',
                    f'\x1b[1;36mleavemsg:\x1b[0m {self._leave_msg_tpl or "(default)"}',
                    f'\x1b[1;36mquitmsg:\x1b[0m {self._quit_msg or "(none)"}',
                    f'\x1b[1;36mticker:\x1b[0m {"on" if self._show_ticker else "off"}',
                    f'\x1b[1;36mclockformat:\x1b[0m {self._clock_format}',
                    f'\x1b[1;36mtz:\x1b[0m {self._format_tz_offset()}',
                    f'\x1b[1;36mtwitfilter:\x1b[0m {"on" if self._twit_filter_enabled else "off"}',
                    f'\x1b[1;36mdefaultroom:\x1b[0m {self._default_room or "(none -- lands in lobby)"}',
                    f'\x1b[1;36mpalette:\x1b[0m {self._palette_name}',
                    f'\x1b[1;36mpin:\x1b[0m {("-> " + self._pin_target) if self._pin_target else "off"}',
                ):
                    await self._emit(ln)
                return True

            if field in ('prefix', 'suffix'):
                if not value:
                    await self._emit(f'Usage: /set {field} <text>')
                    return True
                # Suffix matches umrc-client's 32-char chatterNameSuffix;
                # prefix stays at 16 (see the bridge's
                # MRC_STYLE_SUFFIX_MAX_LEN).
                max_len = 32 if field == 'suffix' else 16
                await self._send_json(self._style_payload(**{field: value[:max_len]}))
                return True

            if field == 'color':
                if not value.isdigit() or not (0 <= int(value) <= 15):
                    await self._emit('Usage: /set color 00-15')
                    return True
                cc = value.zfill(2)
                await self._send_json(self._style_payload(
                    color=cc, prefix_color=cc, handle_color=cc, suffix_color=cc))
                return True

            if field in ('entermsg', 'leavemsg', 'quitmsg'):
                prefs_key = {'entermsg': 'enter_msg_tpl',
                            'leavemsg': 'leave_msg_tpl',
                            'quitmsg':  'quit_msg'}[field]
                await self._send_json({'type': 'set_prefs', prefs_key: value[:200]})
                return True

            if field == 'ticker':
                if value.lower() not in ('on', 'off'):
                    await self._emit('Usage: /set ticker on|off')
                    return True
                await self._send_json({
                    'type': 'set_prefs', 'ticker_enabled': value.lower() == 'on'})
                return True

            if field == 'clockformat':
                if value not in ('12', '24'):
                    await self._emit('Usage: /set clockformat 12|24')
                    return True
                await self._send_json({'type': 'set_prefs', 'clock_format': value})
                return True

            if field == 'tz':
                offset = _parse_tz_offset(value)
                if offset is None:
                    await self._emit(
                        'Usage: /set tz <zone|offset>  e.g. EST, CDT, PST, UTC, or -5, +5:30')
                    return True
                await self._send_json({'type': 'set_prefs', 'tz_offset': offset})
                return True

            if field == 'twitfilter':
                if value.lower() not in ('on', 'off'):
                    await self._emit('Usage: /set twitfilter on|off')
                    return True
                await self._send_json({
                    'type': 'set_prefs', 'twit_filter_enabled': value.lower() == 'on'})
                return True

            if field == 'defaultroom':
                if not value:
                    await self._emit('Usage: /set defaultroom <room>  (takes effect on your next connect)')
                    return True
                new_default = value.strip().lstrip('#').lower()
                await self._send_json({'type': 'set_prefs', 'default_room': new_default})
                return True

            if field == 'palette':
                name = value.lower()
                if not name:
                    names = ', '.join(sorted(_TERM_PALETTES))
                    await self._emit(f'Usage: /set palette <name>  ({names})')
                    await self._emit(
                        '\x1b[2m(original/minimal/bitchx/2leet4u/least are '
                        "inspired by StackFault's Mystic MRC themes, "
                        'bottomlessabyss.net)\x1b[0m')
                    return True
                if name not in _TERM_PALETTES:
                    await self._emit(
                        f'\x1b[33mUnknown palette:\x1b[0m {name}. '
                        f'Try: {", ".join(sorted(_TERM_PALETTES))}')
                    return True
                old_name = self._palette_name
                self._palette_name = name
                # Persist per-handle server-side (same profile/prefs
                # round-trip as ticker/clockformat/tz/defaultroom below)
                # so the palette survives a reconnect instead of
                # resetting to the hardcoded default every time.
                await self._send_json({'type': 'set_prefs', 'palette': name})
                # Switching into, out of, or between Mystic-named
                # palettes changes the actual screen geometry (each
                # theme's CHATTL/INPUT/etc coordinates differ, not just
                # colors) -- a full _enter_split_screen() re-run is
                # needed to recompute scroll region/input row/border art,
                # not just a redraw. Plain color-only palette switches
                # (e.g. green -> cyan) keep the cheaper existing path.
                geometry_changed = (name in _MYSTIC_PALETTE_NAMES
                                    or old_name in _MYSTIC_PALETTE_NAMES)
                if geometry_changed and self._split_screen:
                    await self._enter_split_screen()
                else:
                    # _emit() below already cascades into a full
                    # _redraw_chat_area() -> _draw_status_line(),
                    # recoloring the room tag/clock/sidebar -- only the
                    # ticker line needs an explicit redraw here since
                    # it's driven by its own periodic loop, not touched
                    # by that cascade.
                    await self._draw_ticker_line()
                await self._emit(f'\x1b[1;36mPalette:\x1b[0m {name}')
                return True

            if field == 'pin':
                if not value:
                    cur = f'-> {self._pin_target}' if self._pin_target else 'off'
                    await self._emit(
                        f'Usage: /set pin <user>  (or: /set pin off)  -- currently: {cur}')
                    return True
                if value.lower() == 'off':
                    if not self._pin_target:
                        await self._emit('\x1b[33mPin DM is already off.\x1b[0m')
                        return True
                    old = self._pin_target
                    self._pin_target = ''
                    await self._emit(f'\x1b[1;36mPin DM off\x1b[0m (was -> {old})')
                    await self._draw_status_line()
                    return True
                target = value.strip()
                self._pin_target = target
                # Same visual language _send_dm()'s own local echo uses
                # for "[DM -> target]" -- a pin is conceptually the same
                # "this is going privately to them" state, just lasting
                # across multiple messages instead of one.
                await self._emit(
                    f'\x1b[1;35mPin DM on \x1b[0m\x1b[1;95m-> {target}\x1b[0m'
                    '\x1b[2m  (plain messages go to them until /set pin off)\x1b[0m')
                await self._draw_status_line()
                return True

            await self._emit(f'\x1b[33mUnknown /set field:\x1b[0m {field}. Try /set help.')
            return True

        if cmd == 'join':
            if not rest:
                await self._emit('Usage: /join <room>')
                return True
            new_room = rest.strip().lstrip('#').lower()
            await self._send_json({
                'type': 'server_cmd',
                'command': f'JOIN {new_room}',
            })
            self._room = new_room
            await self._emit(f'\x1b[1;36mJoining #{new_room}...\x1b[0m')
            return True

        if cmd in ('list', 'rooms'):
            await self._send_json({'type': 'server_cmd', 'command': 'ROOMS'})
            return True

        if cmd == 'topics':
            await self._send_json({'type': 'server_cmd', 'command': 'TOPICS'})
            return True

        if cmd == 'channel':
            await self._send_json({'type': 'server_cmd', 'command': 'CHANNEL'})
            return True

        if cmd == 'info':
            await self._send_json({
                'type': 'server_cmd',
                'command': f'INFO {rest}' if rest else 'INFO',
            })
            return True

        for simple in ('users', 'userlist', 'bbses', 'connected', 'time',
                       'version', 'stats', 'changelog', 'routing',
                       'quickstats'):
            if cmd == simple:
                await self._send_json({
                    'type': 'server_cmd',
                    'command': simple.upper(),
                })
                return True

        if cmd in ('who', 'whoon'):
            await self._send_json({'type': 'server_cmd', 'command': 'WHOON'})
            return True

        if cmd == 'chatters':
            await self._send_json({'type': 'server_cmd', 'command': 'CHATTERS'})
            return True

        if cmd == 'motd':
            await self._send_json({'type': 'server_cmd', 'command': 'MOTD'})
            return True

        if cmd == 'banners':
            await self._send_json({'type': 'server_cmd', 'command': 'BANNERS'})
            return True

        if cmd == 'lastseen':
            await self._send_json({
                'type': 'server_cmd',
                'command': f'LASTSEEN {rest}' if rest else 'LASTSEEN',
            })
            return True

        if cmd == 'last':
            await self._send_json({
                'type': 'server_cmd',
                'command': f'LAST {rest}' if rest else 'LAST',
            })
            return True

        if cmd == 'afk':
            cmd_str = f'AFK {rest}' if rest else 'AFK'
            await self._send_json({'type': 'server_cmd', 'command': cmd_str})
            self._is_away = True
            await self._emit(
                f'\x1b[1;36m(afk{": " + rest if rest else ""})\x1b[0m')
            return True

        if cmd == 'back':
            await self._send_json({'type': 'server_cmd', 'command': 'BACK'})
            self._is_away = False
            self._last_input_time = time.time()
            await self._emit('\x1b[1;36m(back)\x1b[0m')
            return True

        if cmd == 'status':
            if not rest:
                await self._emit(
                    'Usage: /status <param> [value]   e.g. /status AFK gone fishing')
                return True
            await self._send_json({'type': 'server_cmd', 'command': f'STATUS {rest}'})
            return True

        if cmd == 'topic':
            await self._send_json({
                'type': 'server_cmd',
                'command': f'TOPIC {rest}' if rest else 'TOPIC',
            })
            return True

        if cmd == 'roompass':
            if not rest:
                await self._emit('Usage: /roompass <password>')
                return True
            await self._send_json({
                'type': 'server_cmd', 'command': f'ROOMPASS {rest}'})
            return True

        if cmd == 'roomconfig':
            await self._send_json({
                'type': 'server_cmd',
                'command': f'ROOMCONFIG {rest}' if rest else 'ROOMCONFIG',
            })
            return True

        if cmd == 'termsize':
            if not rest:
                await self._emit(
                    f'Usage: /termsize w,h  '
                    f'(currently {self._term_columns},{self._term_lines})')
                return True
            await self._send_json({
                'type': 'server_cmd', 'command': f'TERMSIZE {rest}'})
            return True

        if cmd == 'identify':
            password = rest
            if not password:
                read_pw = getattr(self.session, 'read_password', None)
                if callable(read_pw):
                    try:
                        password = await read_pw('MRC password: ')
                    except Exception:
                        password = await self.session.read_line('MRC password: ')
                else:
                    await self._emit(
                        '\x1b[33m(password will echo - type it and press Enter)\x1b[0m')
                    password = await self.session.read_line('MRC password: ')
                password = (password or '').strip()
            if not password:
                await self._emit('No password provided.')
                return True
            await self._send_json({
                'type': 'server_cmd', 'command': f'IDENTIFY {password}'})
            await self._emit('\x1b[1;36m(identify sent)\x1b[0m')
            return True

        if cmd == 'register':
            if not rest:
                await self._emit('Usage: /register <password> [email]')
                return True
            parts = rest.split(None, 1)
            pw    = parts[0][:20]
            email = parts[1] if len(parts) > 1 else ''
            cmd_str = f'REGISTER {pw}' + (f' {email}' if email else '')
            await self._send_json({'type': 'server_cmd', 'command': cmd_str})
            return True

        if cmd == 'update':
            if not rest:
                await self._emit('Usage: /update <param> <value>')
                return True
            await self._send_json({
                'type': 'server_cmd', 'command': f'UPDATE {rest}'})
            return True

        if cmd == 'trust':
            sub = rest or 'INFO'
            await self._send_json({
                'type': 'server_cmd', 'command': f'TRUST {sub}'})
            return True

        if cmd == 'ctcp':
            parts2 = rest.split(None, 1)
            if len(parts2) < 2:
                await self._emit(
                    'Usage: /ctcp <target> <cmd>   (VERSION/TIME/PING/CLIENTINFO)')
                return True
            await self._send_json({
                'type': 'server_cmd',
                'command': f'CTCP {parts2[0]} {parts2[1].upper()}',
            })
            return True

        if cmd == 'raw':
            if rest:
                await self._send_json({'type': 'server_cmd', 'command': rest})
            return True

        # ── Client-side commands ──

        if cmd == 'mentions':
            n   = self._mention_count
            log = list(self._mention_log)
            if not log:
                await self._emit('\x1b[1;36mMentions:\x1b[0m 0')
                self._mention_count = 0
                return True
            await self._emit(
                f'\x1b[1;36mMentions:\x1b[0m {n} unread '
                f'({len(log)} in log)')
            # Two lines per mention (short metadata header, then the message
            # body on its own indented, wrap-aware line) instead of one long
            # "time  room  from  body" line -- a single long line put the
            # body so far right that a normal 80-col terminal had almost no
            # room left for it, and _emit()'s wrap indent had no way to know
            # about the room/from columns baked into the line, so wrapped
            # continuation lines landed under the timestamp instead of under
            # the body text, looking misaligned/ragged.
            for m in log:
                room_bit = f' \x1b[1;36m{m["room"]}\x1b[0m' if m['room'] else ''
                await self._emit(
                    f'  \x1b[2m{m["time"]}\x1b[0m{room_bit}  '
                    f'\x1b[1m{m["from"]}\x1b[0m')
                body = m['body']
                if len(body) > 300:
                    body = body[:297] + '...'
                await self._emit(body, extra_indent='    ')
            await self._emit('\x1b[2m(cleared)\x1b[0m')
            self._mention_count = 0
            self._mention_log.clear()
            return True

        if cmd == 'welcome':
            await self._emit('')
            await self._emit(
                f'\x1b[32mYou are {self._handle} in #{self._room}.\x1b[0m')
            await self._emit(
                '\x1b[33mTip:\x1b[0m use [<] [>] arrow keys to change outgoing text color.')
            await self._emit(
                '\x1b[33mTip:\x1b[0m /identify <pass> if your handle is registered (MRC Trust).')
            await self._emit(
                '\x1b[33mTip:\x1b[0m /helpserver lists every command; /set help lists preferences.')
            if not self._twit_filter_enabled:
                twit_state = 'off'
            elif self._twit_list:
                twit_state = 'on'
            else:
                twit_state = 'on (empty list)'
            shield_state = 'on' if self._broadcast_shield else 'off'
            sound_state  = 'on' if self._use_sound else 'off'
            await self._emit(
                f'\x1b[2mTwit filter: {twit_state}   Broadcast shield: {shield_state}   '
                f'Sound: {sound_state}   Terminal: {self._chat_width} cols\x1b[0m')
            return True

        if cmd == 'changes':
            for ln in (
                '',
                '\x1b[1mRecent MRC client changes\x1b[0m',
                '  - Status bar: clock replaced with real ping/latency to the MRC',
                '    hub itself (a prior build measured local loopback time instead)',
                '  - /set defaultroom, /set twitfilter, /set clockformat',
                '  - /welcome, /changes, /q, /b, /cls command aliases',
                '  - Nick-list sidebar, status bar (room/topic/mentions/latency)',
                '  - Scrolling ticker/banner fed by hub BANNER:/STATS: text',
                '  - /set (prefix/suffix/color/entermsg/leavemsg/quitmsg/ticker/tz/palette)',
                '  - /twit and /shield ignore/broadcast-shield lists',
                '  - /sound on|off -- terminal bell on mention/DM (saved);',
                '    also fixed the bell re-ringing on every redraw while',
                '    a mentioned line stayed on screen, not just once',
                '  - /bbses and /info <n> BBS directory lookup',
                '  - Tab-complete on usernames seen in chat or via /who',
                '',
            ):
                await self._emit(ln)
            return True

        if cmd == 'scroll':
            arg = (rest or '').strip().lower()
            if arg in ('0', 'bottom', 'end', 'latest', 'live'):
                self._scroll_offset = 0
                await self._redraw_chat_area()
            elif arg.startswith('down'):
                n_str = arg[4:].strip()
                n = int(n_str) if n_str.strip().isdigit() else 5
                await self._scroll_chat(-n)
            else:
                # /scroll [n]  or  /scroll up [n]
                n_str = arg.replace('up', '').strip()
                n = int(n_str) if n_str.strip().isdigit() else 5
                await self._scroll_chat(n)
            return True

        if cmd in ('clear', 'cls'):
            self._display_lines.clear()
            self._scroll_offset = 0
            if self._split_screen:
                await self._redraw_chat_area()
                await self._draw_input_line()
            else:
                await self.session.write('\x1b[2J\x1b[H')
            return True

        if cmd in ('tab-users', 'tabusers'):
            users = sorted(self._known_users, key=str.lower)
            await self._emit(
                f'\x1b[1;36mTab pool ({len(users)}):\x1b[0m '
                + (', '.join(users) if users else '(empty)'))
            return True

        await self._emit(
            f'\x1b[33mUnknown command:\x1b[0m /{cmd}. Try /helpserver.')
        return True
