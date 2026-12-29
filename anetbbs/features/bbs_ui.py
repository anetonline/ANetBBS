"""
Telnet/SSH/rlogin BBS UI menus that read from the SAME tables the web uses.

Currently provides view-mode for:
  - Online users (web + telnet/SSH/rlogin combined, via UserSession)
  - Message boards (browse boards → list threads → read thread)
  - Bulletins (read pinned/announcement messages)
  - Private messages (inbox + sent)
  - Echomail areas (browse areas → list messages → read)
  - File library (list files)
  - User profile (view own info)

All operations push a Flask app context (via _app(), below) so they can
use the SQLAlchemy-mapped models without needing to be inside a Flask
request.
"""
import asyncio
import os
import logging
import re
import threading
from contextlib import asynccontextmanager
from datetime import datetime, timedelta
from ..core.tz import fmt_eastern
from ..core.text_safety import strip_ctrla
from .wire_encoding import local_chrs as _local_chrs

logger = logging.getLogger(__name__)

# Real vulnerability found in a security audit, same shape as the one
# already fixed in wall.py/mrc_chat.py: several list/detail views in
# this module render short metadata fields (a FidoNet echomail
# from_name/subject, an InterBBS MSP instant message's sender label)
# straight into a lightbar row or a "From: .../Host: ..." header line
# with no ANSI/control-byte stripping. Both fields are genuinely
# remote-controlled -- from_name/subject come off the wire from ANY
# FidoNet peer (anetbbs/echomail/poller.py's _import_message), and
# sender_label is raw, unauthenticated text from a remote MSP peer
# (anetbbs/msp/server.py's _deliver(), which even has its own comment
# flagging these exact two fields as untrusted). A malicious/
# compromised peer could embed a raw CSI/OSC escape sequence in either
# field to repaint the lightbar, spoof a fake prompt, or hide/alter
# surrounding menu chrome on the local caller's own terminal the
# instant they open Echomail or their instant-message inbox --
# they don't even need to open the specific message, just see it in
# the list. Deliberately NOT applied to full message *bodies* read
# through launch_aneview()'s ANSI-aware pager (echomail/PM bodies are
# expected, decades-old BBS-precedent to carry real ANSI art -- see
# _view_bulletin()'s own docstring on that distinction) -- only to
# structural fields rendered inline in list/header chrome, where a raw
# escape is never expected. Same regex as wall.py/mrc_chat.py's own
# _strip_untrusted(), duplicated locally rather than imported across
# modules -- matching this codebase's existing convention of not
# reaching into another module's underscore-prefixed internals (see
# file_quota.py's own docstring on that same convention).
_INJECTED_ANSI_RE = re.compile(
    r'\x1b(?:\[[0-9;?]*[A-Za-z]|\][^\x07\x1b]*(?:\x07|\x1b\\)|[()][0-9A-Za-z]|[A-Za-z0-9=><~])')
_CONTROL_RE = re.compile(r'[\x00-\x1f\x7f]')


# 8-bit C1 forms (audit F-21): CSI 0x9B with params+final, OSC 0x9D and
# DCS/SOS/PM/APC 0x90/0x98/0x9E/0x9F up to ST 0x9C or BEL, then any lone
# C1 code point. For DECODED Unicode text only -- see
# _strip_untrusted_raw_cp437() for latin-1-wrapped raw CP437 fields.
_C1_SEQ_RE = re.compile(r'\x9b[0-?]*[ -/]*[@-~]?|[\x90\x98\x9d\x9e\x9f][^\x9c\x07]*[\x9c\x07]?')
_C1_RE = re.compile(r'[\x80-\x9f]')


def _strip_untrusted(s):
    """Strip well-formed CSI/OSC escape sequences (7-bit and 8-bit C1
    forms), then the whole C0 range (+ DEL) and C1 range as a safety net
    for anything malformed. For decoded Unicode text (Internet Mail,
    PMs, posts, IMs): printable CP437 glyphs are ordinary code points
    >= U+00A0 there and are untouched. Safe to call on already-clean
    locally-typed text -- it's a no-op there."""
    if not s:
        return ''
    s = _CONTROL_RE.sub('', _INJECTED_ANSI_RE.sub('', s))
    return _C1_RE.sub('', _C1_SEQ_RE.sub('', s))


def _strip_untrusted_raw_cp437(s):
    """The pre-F-21 sanitizer, for fields stored as latin-1-wrapped RAW
    CP437 bytes (echomail subject/from, echomail/binkp.py:753). There,
    U+0080-U+009F are printable CP437 letters (Ç ü é ... ¢ £ ¥), not C1
    controls, so they must not be stripped; ESC sequences and C0 are."""
    if not s:
        return ''
    return _CONTROL_RE.sub('', _INJECTED_ANSI_RE.sub('', s))


def _msp_sender_real_name(user_dict):
    """Value for send_msp()'s sender_real_name -- MSP's SENDER-TERM
    field, echoed RAW right after the sender's name on Synchronet's
    side (confirmed live 2026-09-27: a message with no distinct display
    name showed as "Instant Message from StingRay StingRay [ip]
    (<no name>)", the second "StingRay" being this field echoing back
    the same username already sent as `sender`). RFC 1312 explicitly
    allows SENDER-TERM to be empty -- only return a name here when it's
    genuinely distinct from the username, never fall back to
    re-sending the username itself."""
    username = user_dict.get('username', '')
    display_name = (user_dict.get('display_name') or '').strip()
    return display_name if display_name and display_name != username else ''


_EBOOK_WORKERS = 4
_ebook_pool = None
_ebook_pool_guard = threading.Lock()


async def _run_ebook_work(fn, *args):
    """Run a blocking ebook fetch in the reader's own small thread pool.

    Never on the event loop every session in this process shares (one
    slow Gutendex request used to freeze every caller), and not in
    asyncio's default pool either, which other work such as uploads
    shares: many readers at once wait for one of these few workers
    instead. A caller who hangs up stops waiting; a fetch already
    running finishes within its own time limits and is cached, and one
    still queued is dropped.
    """
    global _ebook_pool
    with _ebook_pool_guard:
        if _ebook_pool is None:
            from concurrent.futures import ThreadPoolExecutor
            _ebook_pool = ThreadPoolExecutor(max_workers=_EBOOK_WORKERS,
                                             thread_name_prefix='ebook')
    loop = asyncio.get_running_loop()
    return await loop.run_in_executor(_ebook_pool, lambda: fn(*args))


_cached_app = None
_cached_app_key = None


def _app():
    """Return a shared Flask app for pushing `with _app().app_context():`.

    Real incident, live 2026-08-07: this used to build a brand-new
    Flask app AND call db.init_app(app) -- registering a brand-new
    SQLAlchemy engine/connection pool -- on every single call, never
    disposed. anetbbs/core/session.py's kick-watchdog polls this every
    5 seconds for the ENTIRE LIFETIME of every logged-in session,
    across ~150 call sites total in this module; over hours, with
    multiple concurrent sessions, that's tens of thousands of leaked
    engines -- confirmed live via `systemctl status anetbbs` showing
    RAM climbing 14.5GB -> 19.8GB in ~12 minutes with only 2-3 sessions
    connected. Same root shape as the BinkP per-call-connection leak
    fixed previously (see docs/CHANGELOG-beta.md) -- that fix was never
    generalized here. Reusing one Flask app across many app_context()
    pushes is the normal, intended usage pattern (it's exactly what the
    real web/gunicorn process already does for every concurrent
    request) -- building a fresh one per call was the actual anomaly.
    Cached lazily rather than at import time so anything that imports
    this module before config/env is ready still works unchanged.

    Keyed on (FLASK_ENV, resolved SQLALCHEMY_DATABASE_URI) rather than
    cached unconditionally -- a blanket cache broke
    tests/test_ebook_terminal_menu.py and friends, which call into this
    module's own methods (not mocking `_app` the way bbs_ui's dedicated
    test file does) and rely on getting a fresh app bound to a new
    per-test temp DB every time they repoint
    TestingConfig.SQLALCHEMY_DATABASE_URI. In production FLASK_ENV and
    the DB URI never change during the process lifetime, so this is a
    cache hit (and thus a single long-lived engine) after the first
    call -- identical fix for the leak -- while tests that swap the URI
    between calls correctly get a fresh app (with the previous one's
    engine disposed, so cache-invalidation itself can't leak either).

    Under FLASK_ENV=testing, re-syncs the cached app's config from the
    config class on every call, even on a cache *hit* -- found via
    tests/test_chat_mrc_toggle.py, which patches
    TestingConfig.MRC_BRIDGE_ENABLED (not the DB URI) between test
    methods and expects chat.py's `current_app.config.get(...)` read
    (through this same `_app()`) to see the new value immediately. A
    plain dict re-sync is cheap and doesn't touch the engine, unlike a
    DB-URI change, which genuinely needs a new engine pointed at the
    new database.
    """
    global _cached_app, _cached_app_key
    from anetbbs.config import get_config
    from anetbbs.models import db
    env = os.environ.get('FLASK_ENV', 'production')
    cfg = get_config(env)
    key = (env, getattr(cfg, 'SQLALCHEMY_DATABASE_URI', None))
    if _cached_app is None or key != _cached_app_key:
        if _cached_app is not None:
            with _cached_app.app_context():
                try:
                    db.engine.dispose()
                except Exception:
                    pass
        from flask import Flask
        app = Flask(__name__)
        app.config.from_object(cfg)
        db.init_app(app)
        _cached_app = app
        _cached_app_key = key
    elif env == 'testing':
        # Outside tests the config class never changes while the process
        # runs, and copying every setting on each call cost about 3% of
        # the terminal server's CPU under load.
        _cached_app.config.from_object(cfg)
    return _cached_app


# ---------------------------------------------------------------------------
# Top-level BBS menu
# ---------------------------------------------------------------------------


def _download_name(name):
    """Name the snapshot so the caller receives the file under its real
    name. Only fall back to the sanitized form when the name is unsafe
    as a single path component (sanitizing always turned spaces into
    underscores, for example)."""
    from werkzeug.utils import secure_filename
    name = name or ''
    if (name and name == os.path.basename(name) and not name.startswith('.')
            and all(ord(c) >= 32 and c != '\x7f' for c in name)
            and '/' not in name and '\\' not in name
            and len(name.encode('utf-8', 'surrogatepass')) <= 255):
        return name
    return secure_filename(name) or 'download'


def _remove_download_snapshot(private, directory):
    if private is not None and os.path.lexists(private):
        os.unlink(private)
    if directory is not None and os.path.isdir(directory):
        os.rmdir(directory)

class BBSMenuUI:
    """Reusable menu helpers attached to a BBSSession."""

    def __init__(self, session):
        self.session = session

    async def show_main(self):
        """Top-level 'Main BBS' menu — wired into BBSSession.show_main_menu()."""
        while True:
            try:
                from .notify import check_new_notifications
                await check_new_notifications(self.session)
            except Exception:
                pass
            menu = (
                "\r\n"
                "╔══════════════════════════════════════════╗\r\n"
                "║              Main BBS Menu               ║\r\n"
                "╠══════════════════════════════════════════╣\r\n"
                "║  M. Message Boards                       ║\r\n"
                "║  B. Bulletins                            ║\r\n"
                "║  P. Private Messages                     ║\r\n"
                "║  E. Echomail                             ║\r\n"
                "║  F. File Library                         ║\r\n"
                "║  R. RSS News Reader                      ║\r\n"
                "║  U. Who's Online                         ║\r\n"
                "║  Y. Your Profile                         ║\r\n"
                "║  Q. Return                               ║\r\n"
                "╚══════════════════════════════════════════╝\r\n"
                "\r\n"
                "Choice: "
            )
            choice = (await self.session.read_line(menu) or '').strip().upper()
            if choice == 'Q':
                return
            elif choice == 'M':
                await self.list_boards()
            elif choice == 'B':
                await self.list_bulletins()
            elif choice == 'P':
                await self.list_pm_inbox()
            elif choice == 'E':
                await self.list_echo_areas()
            elif choice == 'F':
                await self.list_files()
            elif choice == 'R':
                await self.show_rss()
            elif choice == 'U':
                await self.show_online()
            elif choice == 'Y':
                await self.show_profile()

    # ------------------------------------------------------------------
    # Online users
    # ------------------------------------------------------------------

    async def show_online(self):
        from anetbbs.models import UserSession, User
        with _app().app_context():
            five_min_ago = datetime.utcnow() - timedelta(minutes=5)
            # One joined query; looking each user up separately was about
            # 10% of the terminal server's CPU with 40 callers.
            from anetbbs.models import db
            sessions = (db.session.query(User.username, UserSession.page,
                                         UserSession.last_seen)
                        .join(User, User.id == UserSession.user_id)
                        .filter(UserSession.last_seen >= five_min_ago)
                        .order_by(UserSession.last_seen.desc())
                        .all())
            rows = []
            for username, s_page, s_last_seen in sessions:
                # page field is "[telnet] chat" or "/boards/" etc — encodes protocol
                page = (s_page or '').strip()
                if page.startswith('['):
                    proto, _, where = page.partition(']')
                    proto = proto.lstrip('[')
                    where = (where or '').strip() or '-'
                else:
                    proto = 'web'
                    where = page or '-'
                rows.append((username, proto, where, s_last_seen))

        from .ansi_ui import banner, footer, FG, RESET, BOLD, ui_width
        _w = ui_width(self.session)
        # Fixed columns: indent(2)+user(16)+sp(1)+proto(8)+sp(1)+last(12)+margins(6) = 46
        _where_w = max(22, _w - 46)
        _sep_w   = max(60, _w - 4)
        await self.session.write('\x1b[2J\x1b[H')
        await self.session.write(banner("Who's Online", _w))
        if not rows:
            await self.session.write(
                f"  {FG['gry']}(no one is online right now){RESET}\r\n")
        else:
            await self.session.write(
                f"  {FG['cyan']}{BOLD}{'User':<16} {'Proto':<8} "
                f"{'Where':<{_where_w}} {'Last seen':<12}{RESET}\r\n"
                f"  {FG['gry']}{'─' * _sep_w}{RESET}\r\n")
            for u, proto, where, ts in rows:
                tstr = fmt_eastern(ts, '%H:%M:%S', '?')
                proto_color = (FG['grn'] if proto == 'telnet'
                               else FG['mag'] if proto == 'ssh'
                               else FG['yel'] if proto == 'web'
                               else FG['cyan'])
                await self.session.write(
                    f"  {FG['wht']}{u[:16]:<16}{RESET} "
                    f"{proto_color}{proto[:8]:<8}{RESET} "
                    f"{FG['dim']}{where[:_where_w]:<{_where_w}}{RESET} "
                    f"{FG['cyan']}{tstr:<12}{RESET}\r\n")
        await self.session.write('\r\n' + footer(_w) + '\r\n')
        await self.session.read_line(
            f"{FG['cyan']}Press Enter to continue...{RESET}")

    # ------------------------------------------------------------------
    # Message boards
    # ------------------------------------------------------------------

    async def list_boards(self):
        """Scrollable lightbar board list (converted from type-a-number
        selection at Jerry's request, 2026-09-29 -- same _rss_lightbar
        widget as the other inbox/thread-list/file-browser
        conversions). S opens search_messages() -- the new message
        search feature requested alongside these conversions."""
        from anetbbs.models import Board, Post, db
        from sqlalchemy import func
        from datetime import datetime as _dt
        from .ansi_ui import banner, FG, RESET, ui_width
        with _app().app_context():
            _user_level = int((self.session.user or {}).get('access_level', 10))
            _is_admin = bool((self.session.user or {}).get('is_admin'))
            _bq = Board.query.filter_by(is_active=True)
            if not _is_admin:
                _bq = _bq.filter(Board.min_access_level <= _user_level)
            boards = _bq.order_by(Board.order, Board.name).all()
            board_ids = [b.id for b in boards]
            # Terminal counterpart to boards.py's web ?sort=activity fix --
            # Jerry: "recent posts are kind of hard to find... maybe a
            # filter for order by date." 'A' toggles between the
            # sysop-configured manual order and most-recent-post-first.
            last_activity = {}
            post_counts = {}
            if board_ids:
                # Post count and latest post for every board in one query
                # (b.posts.count() was one more query per board).
                for bid, n, last in (
                        db.session.query(Post.board_id, func.count(Post.id),
                                         func.max(Post.created_at))
                        .filter(Post.board_id.in_(board_ids))
                        .group_by(Post.board_id).all()):
                    post_counts[bid] = n
                    last_activity[bid] = last
            board_list_default = [
                (b.id, b.name, b.description or '', post_counts.get(b.id, 0),
                 last_activity.get(b.id))
                for b in boards]

        if not board_list_default:
            await self.session.write("\r\nNo boards configured yet.\r\n")
            await self.session.read_line("\r\nPress Enter...")
            return

        sort_by_activity = False
        sel = 0

        def _current_list():
            if sort_by_activity:
                return sorted(board_list_default, key=lambda t: t[4] or _dt.min,
                             reverse=True)
            return board_list_default

        while True:
            board_list = _current_list()
            _w = ui_width(self.session)
            # Row shape: "  " + name + " " + "(NNNN threads)" + "  " + desc.
            # Old math (name_w = _w-20, desc_w = _w-name_w-20) didn't account
            # for the "(NNNN threads)" field itself, overrunning 80 cols by
            # ~19 chars and getting clipped mid-word by the real terminal
            # (Jerry, live 80x24 test). Budget exactly to _w instead.
            _fixed = 17  # "  " (2) + " " before count (1) + "(NNNN threads)" (14)
            _budget = max(10, _w - _fixed - 2)  # 2 = "  " separator before desc
            _name_w = min(28, _budget)
            _desc_w = max(0, _budget - _name_w)

            async def render_header():
                await self.session.write(banner('Message Boards', _w))
                sort_label = 'Recent Activity' if sort_by_activity else 'Category'
                await self.session.write(
                    f"  {FG['gry']}Sort: {sort_label} (A to toggle){RESET}\r\n"
                    f"  {FG['gry']}{'─' * max(72, _w - 4)}{RESET}\r\n")

            def render_row(idx, b, selected):
                _, name, desc, count, _last = b
                if selected:
                    # _rss_lightbar's reverse-video SEL wrapper doesn't
                    # render visibly on the user's real terminal client
                    # (SyncTERM), confirmed live through two prior failed
                    # fix attempts on the tagline picker (see
                    # _maybe_prompt_tagline's render_row for the full
                    # history). Cancel SEL and draw a plain, single
                    # bright marker instead of depending on reverse-video
                    # working at all.
                    extra = f"  {desc[:_desc_w]}" if desc else ''
                    text = f"{name[:_name_w]:<{_name_w}} ({count:4d} threads){extra}"
                    return f"\x1b[0m{FG['yel']}> {text}{RESET}"
                extra = f"  {FG['dim']}{desc[:_desc_w]}{RESET}" if desc else ''
                return (f"  {FG['grn']}{name[:_name_w]:<{_name_w}}{RESET} "
                        f"{FG['cyan']}({count:4d} threads){RESET}{extra}")

            def render_hint(s, tot):
                return (f"  {FG['cyan']}{s+1}/{tot}{RESET} "
                        f"{FG['cyan']}Up/Dn{RESET}=Move  {FG['cyan']}Enter{RESET}=Open  "
                        f"{FG['cyan']}A{RESET}=Sort  {FG['cyan']}S{RESET}=Search  "
                        f"{FG['cyan']}Q{RESET}=Back")

            result = await self._rss_lightbar(
                board_list, render_header, render_row, render_hint,
                initial_sel=min(sel, len(board_list) - 1))

            if result[0] == 'quit':
                return
            elif result[0] == 'enter':
                sel = result[1]
                await self.list_threads(board_list[sel][0], board_list[sel][1])
            else:
                key, sel = result[1], result[2]
                if key == 'A':
                    sort_by_activity = not sort_by_activity
                    sel = 0
                elif key == 'S':
                    await self.search_messages()

    async def search_messages(self):
        """Search local message board posts AND echomail messages
        (subject + body) across every board/area the caller can
        access. New capability requested live 2026-09-29 alongside the
        lightbar conversions ("no option to search for messages...
        need to make ANetBBS more message/forum/reading friendly"),
        extended to cover echomail too per Jerry's follow-up
        confirmation the same day."""
        from anetbbs.models import Board, Post, User, EchoArea, EchomailMessage, db
        from .ansi_ui import banner, FG, RESET, BOLD, ui_width

        term = (await self.session.read_line(
            "\r\nSearch messages for: ") or '').strip()
        if not term:
            return

        with _app().app_context():
            _user_level = int((self.session.user or {}).get('access_level', 10))
            _is_admin = bool((self.session.user or {}).get('is_admin'))
            like = f'%{term}%'
            results = []

            _bq = Board.query.filter_by(is_active=True)
            if not _is_admin:
                _bq = _bq.filter(Board.min_access_level <= _user_level)
            board_names = {b.id: b.name for b in _bq.all()}
            if board_names:
                matches = (Post.query
                           .filter(Post.board_id.in_(board_names.keys()))
                           .filter(db.or_(Post.subject.ilike(like),
                                         Post.content.ilike(like)))
                           .order_by(Post.created_at.desc())
                           .limit(50).all())
                for p in matches:
                    author = User.query.get(p.author_id)
                    # A matched REPLY must open via its ROOT post's id --
                    # read_thread_v2() treats whatever id it's given as
                    # the thread root and shows only ITS OWN replies, so
                    # passing a reply's own id would silently show a
                    # single-post "thread" missing the real original
                    # post and every sibling reply.
                    results.append({
                        'kind': 'board', 'subject': p.subject or '(no subject)',
                        'source': board_names[p.board_id],
                        'who': author.username if author else '?',
                        'when': p.created_at,
                        'root_id': p.parent_id or p.id,
                        'board_id': p.board_id, 'board_name': board_names[p.board_id],
                    })

            _eq = EchoArea.query.filter_by(is_active=True, is_subscribed=True)
            if not _is_admin:
                _eq = _eq.filter(EchoArea.is_sysop_only.is_(False),
                                 EchoArea.min_access_level <= _user_level)
            echo_tags = {a.id: a.tag for a in _eq.all()}
            if echo_tags:
                from ..messaging.access import echomail_privacy_clause
                ematches = (EchomailMessage.query
                           .filter(EchomailMessage.area_id.in_(echo_tags.keys()))
                           .filter(echomail_privacy_clause(
                               (self.session.user or {}).get('id'), _is_admin))
                           .filter(db.or_(EchomailMessage.subject.ilike(like),
                                         EchomailMessage.body.ilike(like)))
                           .order_by(EchomailMessage.created_at.desc())
                           .limit(50).all())
                for m in ematches:
                    # subject/from_name are remote-controlled (any FidoNet
                    # peer can forge an inbound message's headers) -- same
                    # sanitization read_echo_area()'s own row render
                    # already applies, needed here too since this is a new
                    # render path for the same untrusted data.
                    results.append({
                        'kind': 'echo',
                        'subject': _strip_untrusted_raw_cp437(m.subject) or '(no subject)',
                        'source': echo_tags[m.area_id],
                        'who': _strip_untrusted_raw_cp437(m.from_name) or '?',
                        'when': m.created_at,
                        'msg_id': m.id, 'area_id': m.area_id,
                        'area_tag': echo_tags[m.area_id],
                    })

            results.sort(key=lambda r: r['when'] or datetime.min, reverse=True)
            results = results[:50]

        _w = ui_width(self.session)
        if not results:
            await self.session.write('\x1b[2J\x1b[H')
            await self.session.write(banner('Search Results', _w))
            await self.session.write(
                f"  {FG['gry']}No matches for \"{term}\".{RESET}\r\n")
            await self.session.read_line("\r\nPress Enter...")
            return

        sel = 0
        while True:
            _subj_w = max(24, _w - 50)

            async def render_header():
                await self.session.write(
                    banner(f'Search: {term[:30]}', _w))
                await self.session.write(
                    f"  {FG['cyan']}{BOLD}{'':6}{'Subject':<{_subj_w}}  "
                    f"{'Board/Area':<16}  {'Author':<12}{RESET}\r\n"
                    f"  {FG['gry']}{'─' * max(72, _w - 4)}{RESET}\r\n")

            def render_row(idx, r, selected):
                tag = f"{FG['yel']}[Echo]{RESET}" if r['kind'] == 'echo' else f"{FG['cyan']}[Brd] {RESET}"
                return (f"  {tag} "
                        f"{FG['wht']}{r['subject'][:_subj_w]:<{_subj_w}}{RESET}  "
                        f"{FG['cyan']}{r['source'][:16]:<16}{RESET}  "
                        f"{FG['grn']}{r['who'][:12]:<12}{RESET}")

            def render_hint(s, tot):
                return (f"  {FG['cyan']}{s+1}/{tot}{RESET} "
                        f"{FG['cyan']}Up/Dn{RESET}=Move  {FG['cyan']}Enter{RESET}=Read  "
                        f"{FG['cyan']}Q{RESET}=Back")

            result = await self._rss_lightbar(
                results, render_header, render_row, render_hint,
                initial_sel=min(sel, len(results) - 1))

            if result[0] == 'quit':
                return
            if result[0] != 'enter':
                sel = result[2]
                continue
            sel = result[1]
            r = results[sel]
            if r['kind'] == 'board':
                await self.read_thread_v2(r['root_id'], r['board_id'], r['board_name'])
            else:
                await self.read_echo_area(r['area_id'], r['area_tag'],
                                          jump_to_msg_id=r['msg_id'])

    # list_threads/read_thread used to live here as class-body methods,
    # but both are dead code: `BBSMenuUI.list_threads = _list_threads_v2`
    # (bottom of this file) shadows the class-body list_threads at every
    # call site, so read_thread (only ever called from the shadowed
    # method) was never reachable either. The real, reachable
    # implementations are _list_threads_v2/_read_thread_v2 further down.
    # See feedback_bbs_ui_monkeypatch memory -- this is that exact trap.

    # ------------------------------------------------------------------
    # Bulletins
    # ------------------------------------------------------------------

    async def list_bulletins(self):
        from anetbbs.models import Message as Bulletin
        from anetbbs.models import User
        with _app().app_context():
            now = datetime.utcnow()
            bulletins = (Bulletin.query
                         .filter((Bulletin.expires_at == None) | (Bulletin.expires_at > now))
                         .order_by(Bulletin.is_pinned.desc(), Bulletin.created_at.desc())
                         .limit(20).all())
            b_list = []
            for b in bulletins:
                author = User.query.get(b.author_id)
                b_list.append((b.id, b.title, author.username if author else '?',
                               b.created_at, b.is_pinned, b.content))

        if not b_list:
            await self.session.write("\r\nNo bulletins.\r\n")
            await self.session.read_line("\r\nPress Enter...")
            return

        from .ansi_ui import banner, footer, prompt as _prompt, FG, RESET, BOLD, ui_width
        while True:
            _w = ui_width(self.session)
            _title_w = max(40, _w - 34)
            await self.session.write('\x1b[2J\x1b[H')
            await self.session.write(banner('Bulletins', _w))
            for i, (_, title, who, when, pinned, _) in enumerate(b_list, 1):
                ts = fmt_eastern(when, '%m-%d', '?')
                pin = (FG['yel'] + '*' + RESET) if pinned else ' '
                await self.session.write(
                    f"  {FG['yel']}{BOLD}{i:2d}{RESET}{FG['gry']}.{RESET}{pin} "
                    f"{FG['wht']}{title[:_title_w]:<{_title_w}}{RESET} "
                    f"{FG['gry']}by{RESET} {FG['grn']}{who[:12]:<12}{RESET} "
                    f"{FG['cyan']}{ts}{RESET}\r\n")
            await self.session.write('\r\n' + footer(_w) + '\r\n')
            choice = (await self.session.read_line(
                _prompt('Pick bulletin (number / Q): ')) or '').strip()
            if choice.upper() == 'Q' or not choice:
                return
            try:
                idx = int(choice) - 1
                if 0 <= idx < len(b_list):
                    _, title, who, when, _, content = b_list[idx]
                    ts = fmt_eastern(when, '%Y-%m-%d %H:%M', '?')
                    await self._view_bulletin(title, who, ts, content or '')
            except ValueError:
                pass

    async def _view_bulletin(self, title, who, ts, content):
        """Scrollable ANView reader instead of the old page-break [MORE]
        pager -- matches how echo/private messages are already read.

        Bulletins are authored via the web admin's plain-textarea form
        (anetbbs/web/admin.py's BulletinForm), NOT typed at a terminal
        -- unlike echo/private messages, which launch_aneview() assumes
        are stored as CP437-byte-as-latin1 mojibake (the real wire
        convention for FidoNet/terminal-composed text). Round-tripping
        plain Unicode bulletin text through that CP437 decode would
        silently corrupt any non-ASCII character (curly quotes, em
        dashes, accented letters) into an unrelated CP437 glyph, so
        this builds ANView lines directly with the same word-wrap +
        raw-ANSI-passthrough logic _page_text used, skipping the
        CP437/pipe-code pipeline entirely. Raw ANSI escapes in a
        bulletin (sysop-authored colored announcements) still render.
        """
        from .anedit import ANView
        col_w = max(40, (getattr(self.session, 'window_size', (80, 24))[0] or 80) - 2)
        lines = [
            f'\x1b[36mBy:  \x1b[0m{who or "?"}',
            f'\x1b[36mDate:\x1b[0m{ts}',
            '\x1b[36m' + '─' * col_w + '\x1b[0m',
            '',
        ]
        raw_lines = content.splitlines() or ['(empty)']
        for _ln in raw_lines:
            if '\x1b' in _ln:
                lines.append(_ln)
            else:
                lines.extend(self._wrap_text(_ln, col_w) or [''])
        viewer = ANView(self.session, lines, subject=title or '(no subject)')
        await viewer.run()

    # ------------------------------------------------------------------
    # File Bulletins (.txt/.asc/.ans dropped into FILE_BULLETINS_DIR)
    # ------------------------------------------------------------------

    async def list_file_bulletins(self):
        """Lightbar-browsable list of file-based bulletins -- distinct
        from list_bulletins() above (DB-authored via the web admin
        textarea): these are real files a sysop drops into
        FILE_BULLETINS_DIR (or a door game writes its own .ans
        scoreboard/news into), enabled per-file at Admin -> Bulletins ->
        Files. Real files are auto-registered (inactive until the sysop
        confirms) the moment this menu -- or the admin list -- is
        opened; see file_bulletins.sync_bulletin_rows()."""
        from . import file_bulletins as _fb
        from .ansi_ui import banner, FG, RESET, BOLD, ui_width as _ui_width

        user = self.session.user or {}
        user_level = int(user.get('access_level', 0) or 0)
        is_admin = bool(user.get('is_admin'))

        with _app().app_context():
            from flask import current_app
            _fb.sync_bulletin_rows(current_app.config)
            rows = _fb.get_visible_bulletins(
                current_app.config, user_level=user_level, is_admin=is_admin)
            lb_rows = [{'title': r.title, 'filename': r.filename, 'path': p}
                       for r, p in rows]

        if not lb_rows:
            await self.session.write('\x1b[2J\x1b[H')
            await self.session.write(
                banner('ANSI/File Bulletins', _ui_width(self.session)))
            await self.session.write(
                f"  {FG['gry']}(no file bulletins available){RESET}\r\n")
            await self.session.read_line(
                f"\r\n{FG['cyan']}Press Enter to go back...{RESET}")
            return

        _w = _ui_width(self.session)
        _title_w = max(30, _w - 20)

        async def render_header():
            await self.session.write(banner('ANSI/File Bulletins', _w))
            await self.session.write(
                f"  {FG['cyan']}{BOLD}{'#':>3}  {'Title':<{_title_w}} {'File':<12}{RESET}\r\n"
                f"  {FG['gry']}{'─' * max(50, _w - 4)}{RESET}\r\n")

        def render_row(idx, row, selected):
            n_col = FG['wht'] if not selected else ''
            return (f"  {FG['yel']}{idx + 1:>3}{RESET}  "
                    f"{n_col}{row['title'][:_title_w]:<{_title_w}}{RESET} "
                    f"{FG['gry']}{row['filename'][:12]:<12}{RESET}")

        def render_hint(sel, total):
            return (f"  {FG['cyan']}{sel + 1}/{total}{RESET}  "
                    f"{FG['cyan']}Up/Dn PgUp/PgDn{RESET}=scroll  "
                    f"{FG['cyan']}Enter{RESET}=read  "
                    f"{FG['cyan']}Q{RESET}=back")

        sel = 0
        while True:
            result = await self._rss_lightbar(
                lb_rows, render_header, render_row, render_hint, initial_sel=sel)
            if result[0] == 'quit':
                return
            elif result[0] == 'enter':
                sel = result[1]
                row = lb_rows[sel]
                await self._view_file_bulletin(row['title'], row['path'])

    async def _view_file_bulletin(self, title, full_path):
        """Read a real file and view it through the same CP437/ANSI-
        aware pipeline (launch_aneview) used for FidoNet/terminal-
        composed messages -- unlike _view_bulletin() above, this content
        genuinely IS raw bytes from a file (classic BBS text or real
        ANSI art), not web-authored Unicode, so the CP437 decode is
        correct here rather than something to avoid."""
        from . import file_bulletins as _fb
        from .anedit import launch_aneview
        try:
            body = _fb.read_bulletin_body(full_path)
        except OSError:
            await self.session.write(
                '\r\n\x1b[31mCould not read that file (it may have been removed).\x1b[0m\r\n')
            await self.session.read_line('\r\nPress Enter...')
            return
        await launch_aneview(self.session, body, subject=title or '(untitled)')

    async def _page_text(self, body, title='', subtitle='', page_size=22):
        """Page through `body` one screenful at a time with a [MORE] prompt.

        Honors raw ANSI escape codes (so an ANSI bulletin renders) but
        breaks on every 22 visible-text lines so users can read at their
        own pace. After the last page, waits for a single keypress.
        """
        # Base 30-37 -- BOLD is already combined alongside every use of
        # these below, so bare aixterm 90-97 (unrecognized by MagiTerm/
        # NetRunner/PuTTY) isn't needed here.
        CYAN = '\x1b[36m'; WHT = '\x1b[37m'
        DIM = '\x1b[37m'; BOLD = '\x1b[1m'; RESET = '\x1b[0m'

        # Header
        await self.session.write(
            f'\r\n{BOLD}{CYAN}╔{"═" * 76}╗{RESET}\r\n')
        if title:
            await self.session.write(
                f'{BOLD}{CYAN}║ {WHT}{title[:74]:<74} {CYAN}║{RESET}\r\n')
        if subtitle:
            await self.session.write(
                f'{BOLD}{CYAN}║ {DIM}{subtitle[:74]:<74} {CYAN}║{RESET}\r\n')
        await self.session.write(
            f'{BOLD}{CYAN}╚{"═" * 76}╝{RESET}\r\n')

        # Word-wrap plain-text lines to the terminal width; pass ANSI lines
        # through unchanged (their visible width is hard to compute).
        col_w = max(40, (getattr(self.session, 'window_size', (80, 24))[0] or 80) - 2)
        raw_lines = (body or '').splitlines() or ['(empty)']
        lines = []
        for _ln in raw_lines:
            if '\x1b' in _ln:
                lines.append(_ln)
            else:
                lines.extend(self._wrap_text(_ln, col_w) or [''])
        await self._page_lines(lines, page_size=page_size)

    async def _page_lines(self, lines, page_size=22, end_message='--- end ---'):
        """Write a pre-built list of terminal lines, pausing with a
        [MORE] prompt every `page_size` lines. Shared by any reader that
        needs to paginate wrapped text (bulletins, threads, PMs, IMs).
        """
        # Bold+base combined (1;33) -- no separate BOLD var in this
        # function, and bare aixterm 93 isn't recognized by MagiTerm/
        # NetRunner/PuTTY.
        YEL = '\x1b[1;33m'; DIM = '\x1b[37m'; RESET = '\x1b[0m'
        total = len(lines)
        if not total:
            return
        page = 0
        while page * page_size < total:
            chunk = lines[page * page_size:(page + 1) * page_size]
            for line in chunk:
                await self.session.write(line + '\r\n')
            page += 1
            if page * page_size >= total:
                await self.session.read_line(
                    f'{YEL}{end_message}{RESET}  Press Enter to continue: ')
                return
            shown = min(page * page_size, total)
            prompt = (f'{YEL}--MORE--{RESET}  '
                      f'({shown}/{total} lines)  '
                      f'{DIM}[Enter]=more  [Q]=quit:{RESET} ')
            ans = (await self.session.read_line(prompt) or '').strip().upper()
            if ans == 'Q':
                return

    # ------------------------------------------------------------------
    # Private messages
    # ------------------------------------------------------------------

    async def list_pm_inbox(self):
        """Scrollable lightbar PM inbox (converted from type-a-number
        selection at Jerry's request, 2026-09-29 -- same _rss_lightbar
        widget as the file-area browser and board thread list)."""
        from anetbbs.models import db, PrivateMessage, User
        from .ansi_ui import banner, ui_width, FG, RESET, BOLD
        my_id = self.session.user['id']
        sel = 0

        while True:
            with _app().app_context():
                inbox = (PrivateMessage.query
                         .filter_by(recipient_id=my_id, is_deleted_recipient=False)
                         .order_by(PrivateMessage.created_at.desc())
                         .limit(50).all())
                i_list = []
                for m in inbox:
                    sender = User.query.get(m.sender_id)
                    # Real gap found in a follow-up audit: PrivateMessage.subject
                    # is local-user-authored free text with no charset
                    # restriction when composed via the web UI (web/pm.py only
                    # runs word_filter.apply(), not a control-character
                    # sanitizer) -- same category of risk _strip_untrusted()
                    # already closes for echomail/InterBBS subject fields
                    # above, just missed here. sender.username needs no
                    # stripping -- usernames are already charset-restricted
                    # at registration (see web/auth.py's RegisterForm).
                    i_list.append((m.id, _strip_untrusted(m.subject),
                                   sender.username if sender else '?',
                                   m.created_at, m.read_at is not None, m.body))

            _w = ui_width(self.session)
            _subj_w = max(30, _w - 44)

            if not i_list:
                await self.session.write('\x1b[2J\x1b[H')
                await self.session.write(banner('PM Inbox', _w))
                await self.session.write(
                    f"  {FG['gry']}Your inbox is empty.{RESET}\r\n")
                await self.session.read_line("\r\nPress Enter...")
                return

            async def render_header():
                await self.session.write(banner('PM Inbox', _w))
                await self.session.write(
                    f"  {FG['cyan']}{BOLD}{'':2}{'Subject':<{_subj_w}}  "
                    f"{'From':<12}  {'When':<12}{RESET}\r\n"
                    f"  {FG['gry']}{'─' * max(72, _w - 4)}{RESET}\r\n")

            def render_row(idx, m, selected):
                _, subj, who, when, was_read, _ = m
                ts = fmt_eastern(when, '%m-%d %H:%M', '?')
                if selected:
                    # _rss_lightbar's reverse-video SEL wrapper doesn't
                    # render visibly on the user's real terminal client
                    # (SyncTERM), confirmed live through two prior failed
                    # fix attempts on the tagline picker (see
                    # _maybe_prompt_tagline's render_row for the full
                    # history) -- same root cause Jerry hit here and on
                    # the file browser ("you cannot see the words when
                    # the highlighted section is over the text"). Cancel
                    # SEL and draw a plain, single bright marker instead
                    # of depending on reverse-video working at all.
                    mark = '*' if not was_read else ' '
                    text = (f"{mark} {subj[:_subj_w]:<{_subj_w}}  "
                            f"{who[:12]:<12}  {ts}")
                    return f"\x1b[0m{FG['yel']}> {text}{RESET}"
                mark = ' ' if was_read else f"{FG['yel']}*{RESET}"
                return (f"  {mark} "
                        f"{FG['wht']}{subj[:_subj_w]:<{_subj_w}}{RESET}  "
                        f"{FG['grn']}{who[:12]:<12}{RESET}  "
                        f"{FG['gry']}{ts}{RESET}")

            def render_hint(s, tot):
                return (f"  {FG['cyan']}{s+1}/{tot}{RESET} "
                        f"{FG['cyan']}Up/Dn{RESET}=Move  {FG['cyan']}Enter{RESET}=Read  "
                        f"{FG['cyan']}Q{RESET}=Back")

            result = await self._rss_lightbar(
                i_list, render_header, render_row, render_hint,
                initial_sel=min(sel, len(i_list) - 1))

            if result[0] == 'quit':
                return
            if result[0] != 'enter':
                sel = result[2]
                continue
            sel = result[1]
            pm_id, subj, who, when, _, body = i_list[sel]
            ts = fmt_eastern(when, '%Y-%m-%d %H:%M', '?')
            # ANView instead of the old --MORE-- pager (Jerry, live 80x24
            # test 2026-09-29: "we should be using ANetVIEW message reader
            # here") -- matches board threads/echomail, which already read
            # through launch_aneview(). PMs are typed via launch_anedit
            # same as echomail, so the CP437/pipe-code decode it expects
            # is correct here too.
            from .anedit import launch_aneview, launch_anedit
            # Private messages are Unicode text (web or ANEdit); the web
            # reader shows them with 'LATIN-1' (no byte decode), and so
            # does this one now. The CP437 decode it used turned
            # 'Conexion' with an accented o into a <= sign.
            view_result = await launch_aneview(
                self.session, body or '',
                subject=subj or '(no subject)', from_name=who,
                to_name=self.session.user.get('username', 'guest'),
                date_str=ts, chrs='LATIN-1',
            )
            # Mark as read
            with _app().app_context():
                pm = PrivateMessage.query.get(pm_id)
                if pm and pm.read_at is None:
                    pm.read_at = datetime.utcnow()
                    db.session.commit()

            if view_result == 'reply':
                with _app().app_context():
                    sender = User.query.filter_by(username=who).first()
                    recipient_id = sender.id if sender else None
                if not recipient_id:
                    await self.session.write(
                        f"\r\n{FG['red']}Can't reply -- sender no longer "
                        f"exists.{RESET}\r\n")
                    await self.session.read_line("Press Enter...")
                    continue
                reply_subj = subj if subj and subj.lower().startswith('re:') \
                    else ('Re: ' + subj if subj else 'Re: (no subject)')
                username = self.session.user.get('username', 'guest')
                reply_body = await launch_anedit(
                    self.session, quote=body or '', subject=reply_subj,
                    username=username,
                    tagline_picker=lambda: _maybe_prompt_tagline(self))
                if reply_body is not None:
                    with _app().app_context():
                        new_pm = PrivateMessage(
                            sender_id=my_id, recipient_id=recipient_id,
                            subject=reply_subj[:200], body=reply_body)
                        db.session.add(new_pm)
                        db.session.commit()
                    await self.session.write(
                        f"\r\n{FG['grn']}{BOLD}[OK]{RESET} Reply sent to {who}.\r\n")
                    await self.session.read_line("Press Enter...")
            elif view_result == 'new':
                await self.send_pm()

    # ------------------------------------------------------------------
    # Internet Mail (username@domain, real RFC 5322 email)
    # ------------------------------------------------------------------

    async def list_mail_inbox(self):
        """Scrollable lightbar Internet Mail inbox -- same _rss_lightbar
        widget as the PM/InterBBS-IM inboxes above. Internet Mail's
        From/body come from an arbitrary internet sender, not another
        BBS account -- same untrusted-origin treatment as
        list_imsg_inbox() (InterBBS instant messages, also from a
        remote, unauthenticated-to-us system): sanitize once when
        building rows, and view through the plain _wrap_text/
        _page_lines pager, NOT launch_aneview()'s ANSI-art-expecting
        pager -- that one's reserved for PM/echomail bodies, which are
        BBS-authored and decades-old BBS-precedent to legitimately
        carry ANSI art (see this file's own _strip_untrusted()
        docstring on that distinction). A stranger emailing this BBS
        has no such precedent or reason to send control codes."""
        from anetbbs.models import db, InternetMail
        from anetbbs.mail.policy import (mark_inbound_read,
                                         mark_inbound_notification_read,
                                         sender_warning)
        from anetbbs.mail.presentation import display_lines
        from .ansi_ui import banner, ui_width, FG, RESET, BOLD
        my_id = self.session.user['id']
        sel = 0

        while True:
            with _app().app_context():
                inbox = (InternetMail.query
                         .filter_by(user_id=my_id, direction='inbound')
                         .order_by(InternetMail.created_at.desc())
                         .limit(50).all())
                i_list = [(m.id, _strip_untrusted(m.subject or ''),
                           _strip_untrusted(m.from_addr or '?'),
                           m.created_at, m.read_at is not None,
                           '\n'.join(_strip_untrusted(ln)
                                    for ln in (m.body or '').split('\n')),
                           sender_warning(m))
                          for m in inbox]

            _w = ui_width(self.session)
            _subj_w = max(24, _w - 56)

            if not i_list:
                await self.session.write('\x1b[2J\x1b[H')
                await self.session.write(banner('Internet Mail Inbox', _w))
                await self.session.write(
                    f"  {FG['gry']}Your inbox is empty.{RESET}\r\n")
                await self.session.read_line("\r\nPress Enter...")
                return

            async def render_header():
                await self.session.write(banner('Internet Mail Inbox', _w))
                await self.session.write(
                    f"  {FG['cyan']}{BOLD}{'':2}{'Subject':<{_subj_w}}  "
                    f"{'From':<24}  {'When':<12}{RESET}\r\n"
                    f"  {FG['gry']}{'─' * max(72, _w - 4)}{RESET}\r\n")

            def render_row(idx, m, selected):
                _, subj, who, when, was_read, _, warn = m
                ts = fmt_eastern(when, '%m-%d %H:%M', '?')
                if warn:
                    who = '!' + who
                if selected:
                    mark = '*' if not was_read else ' '
                    text = (f"{mark} {subj[:_subj_w]:<{_subj_w}}  "
                            f"{who[:24]:<24}  {ts}")
                    return f"\x1b[0m{FG['yel']}> {text}{RESET}"
                mark = ' ' if was_read else f"{FG['yel']}*{RESET}"
                return (f"  {mark} "
                        f"{FG['wht']}{subj[:_subj_w]:<{_subj_w}}{RESET}  "
                        f"{FG['grn']}{who[:24]:<24}{RESET}  "
                        f"{FG['gry']}{ts}{RESET}")

            def render_hint(s, tot):
                return (f"  {FG['cyan']}{s+1}/{tot}{RESET} "
                        f"{FG['cyan']}Up/Dn{RESET}=Move  {FG['cyan']}Enter{RESET}=Read  "
                        f"{FG['cyan']}R{RESET}=Reply  {FG['cyan']}D{RESET}=Delete  "
                        f"{FG['cyan']}Q{RESET}=Back")

            result = await self._rss_lightbar(
                i_list, render_header, render_row, render_hint,
                initial_sel=min(sel, len(i_list) - 1))

            if result[0] == 'quit':
                return
            elif result[0] == 'enter':
                cmd, sel = 'V', result[1]
            else:
                key, sel = result[1], result[2]
                cmd = key if key in ('R', 'D') else None
                if cmd is None:
                    continue

            mail_id, subj, who, when, _, body, warn = i_list[sel]

            if cmd == 'V':
                await self.session.write('\x1b[2J\x1b[H')
                await self.session.write("\r\n" + "═" * _w + "\r\n")
                ts = fmt_eastern(when, '%Y-%m-%d %H:%M', '?')
                if warn:
                    for wl in self._wrap_text(warn, _w - 2):
                        await self.session.write(f"  {FG['red']}{BOLD}{wl}{RESET}\r\n")
                await self.session.write(
                    f"  From: {who}\r\n  Subject: {subj or '(no subject)'}\r\n"
                    f"  Date: {ts}\r\n")
                await self.session.write("─" * _w + "\r\n")
                display = []
                for raw_line, quoted in display_lines(body or ''):
                    safe_line = _strip_untrusted(raw_line)
                    prefix = '  │ ' if quoted and safe_line else ''
                    line_width = max(12, _w - len(prefix))
                    wrapped = self._wrap_text(safe_line, line_width) or ['']
                    for wrapped_line in wrapped:
                        shown = self._linkify_url_line(wrapped_line)
                        if quoted and shown:
                            shown = f"{FG['gry']}{prefix}{shown}{RESET}"
                            prefix = '  │ '  # keep a quote rail on wrapped continuations
                        display.append(shown)
                await self._page_lines(display)
                with _app().app_context():
                    m = InternetMail.query.get(mail_id)
                    if m and mark_inbound_read(m, datetime.utcnow()):
                        db.session.commit()
                        i_list[sel] = (mail_id, subj, who, when, True, body, warn)

            elif cmd == 'D':
                with _app().app_context():
                    m = InternetMail.query.get(mail_id)
                    if m:
                        mark_inbound_notification_read(m)
                        db.session.delete(m)
                        db.session.commit()
                i_list.pop(sel)
                await self.session.write("\r\nDeleted.\r\n")
                if not i_list:
                    return
                sel = min(sel, len(i_list) - 1)

            elif cmd == 'R':
                reply_subj = subj if subj and subj.lower().startswith('re:') \
                    else ('Re: ' + subj if subj else 'Re: (no subject)')
                await self.send_internet_mail(to_address=who, subject=reply_subj,
                                              quote_body=body or '')

    # ------------------------------------------------------------------
    # Inter-BBS Instant Messages (RFC 1312 / MSP)
    # ------------------------------------------------------------------

    async def list_imsg_inbox(self):
        """Read / reply / delete InterBBS instant messages from the
        terminal. Scrollable lightbar (converted from type-a-number
        selection at Jerry's request, 2026-09-29 -- same _rss_lightbar
        widget as the PM inbox/thread-list/file-browser conversions)."""
        from anetbbs.models import db, InstantMessage
        from anetbbs.msp.client import send_msp
        from anetbbs.msp.protocol import MSP_DEFAULT_PORT
        from .ansi_ui import banner, FG, RESET, BOLD, ui_width
        my_id = self.session.user['id']

        with _app().app_context():
            ims = (InstantMessage.query
                   .filter_by(recipient_id=my_id)
                   .order_by(InstantMessage.received_at.desc())
                   .limit(50).all())
            # sender_label and body are raw, unauthenticated text from a
            # remote MSP peer (anetbbs/msp/server.py's _deliver() -- see
            # its own comment flagging these exact fields as untrusted).
            # Sanitized once here, at the point rows is built, so every
            # downstream render (list preview, detail header, reply
            # flow) gets the clean value -- same real gap and fix shape
            # as wall.py's own InterBBS-synced WallPost line1/line2.
            # sender_host is a raw socket peer IP from the OS (never
            # attacker-supplied text), so it's left as-is.
            rows = [(m.id, _strip_untrusted(m.sender_label) or '?', m.sender_host or '?',
                     m.received_at, m.is_read,
                     '\n'.join(_strip_untrusted(ln) for ln in (m.body or '').split('\n')))
                    for m in ims]

        if not rows:
            await self.session.write('\x1b[2J\x1b[H')
            await self.session.write(banner('Inter-BBS Instant Messages', ui_width(self.session)))
            await self.session.write(
                f"  {FG['gry']}No InterBBS instant messages.{RESET}\r\n")
            await self.session.read_line("\r\nPress Enter...")
            return

        sel = 0
        while True:
            _w = ui_width(self.session)
            _prev_w = max(24, _w - 44)

            async def render_header():
                await self.session.write(banner('Inter-BBS Instant Messages', _w))
                await self.session.write(
                    f"  {FG['cyan']}{BOLD}{'':2}{'From':<18}  {'When':<12}  "
                    f"{'Preview':<{_prev_w}}{RESET}\r\n"
                    f"  {FG['gry']}{'─' * max(72, _w - 4)}{RESET}\r\n")

            def render_row(idx, row, selected):
                _, who, host, when, was_read, body = row
                ts = fmt_eastern(when, '%m-%d %H:%M', '?')
                mark = ' ' if was_read else f"{FG['yel']}*{RESET}"
                preview = body.replace('\r', ' ').replace('\n', ' ')[:_prev_w]
                return (f"  {mark} "
                        f"{FG['wht']}{who[:18]:<18}{RESET}  "
                        f"{FG['gry']}{ts:<12}{RESET}  {preview}")

            def render_hint(s, tot):
                return (f"  {FG['cyan']}{s+1}/{tot}{RESET} "
                        f"{FG['cyan']}Up/Dn{RESET}=Move  {FG['cyan']}Enter{RESET}=Read  "
                        f"{FG['cyan']}R{RESET}=Reply  {FG['cyan']}D{RESET}=Delete  "
                        f"{FG['cyan']}Q{RESET}=Back")

            result = await self._rss_lightbar(
                rows, render_header, render_row, render_hint,
                initial_sel=min(sel, len(rows) - 1))

            if result[0] == 'quit':
                return
            elif result[0] == 'enter':
                cmd, sel = 'V', result[1]
            else:
                key, sel = result[1], result[2]
                cmd = key if key in ('R', 'D') else None
                if cmd is None:
                    continue

            mid, who, host, when, _, body = rows[sel]

            if cmd == 'V':
                await self.session.write('\x1b[2J\x1b[H')
                await self.session.write("\r\n" + "═" * _w + "\r\n")
                ts = fmt_eastern(when, '%Y-%m-%d %H:%M', '?')
                await self.session.write(f"  From: {who}\r\n  Host: {host}\r\n  Date: {ts}\r\n")
                await self.session.write("─" * _w + "\r\n")
                await self._page_lines(
                    [self._linkify_url_line(l) for l in self._wrap_text(body or '', _w)])
                with _app().app_context():
                    im = InstantMessage.query.get(mid)
                    if im and not im.is_read:
                        im.is_read = True
                        db.session.commit()
                        rows[sel] = (mid, who, host, when, True, body)

            elif cmd == 'D':
                with _app().app_context():
                    im = InstantMessage.query.get(mid)
                    if im:
                        db.session.delete(im)
                        db.session.commit()
                rows.pop(sel)
                await self.session.write("\r\nDeleted.\r\n")
                if not rows:
                    return
                sel = min(sel, len(rows) - 1)

            elif cmd == 'R':
                # Reply: who is "user@bbsname" or just "user"; strip any @ part.
                target_user = who.split('@', 1)[0]
                target_host = host
                await self.session.write(
                    f"\r\nReply to {target_user}@{target_host}\r\n"
                    "Type your message (single line, blank to abort):\r\n")
                msg = (await self.session.read_line("> ") or '').strip()
                if not msg:
                    continue
                me = self.session.user
                bbs_name = _app().config.get('BBS_NAME', '')
                ok = send_msp(
                    host=target_host,
                    port=MSP_DEFAULT_PORT,
                    recipient=target_user,
                    message=msg,
                    sender=me.get('username', 'sysop'),
                    sender_real_name=_msp_sender_real_name(me),
                    sender_system=bbs_name,
                )
                await self.session.write(
                    "\r\nSent.\r\n" if ok else "\r\nDelivery failed.\r\n")
                await self.session.read_line("Press Enter...")

    async def _msp_pick_directory_bbs(self):
        """BBS directory lightbar picker. Returns the picked dict (with
        hostname/name/sysop/location/systat_port keys), the string
        'MANUAL' if the caller should fall through to manual user@host
        entry (empty directory, or the 'M' hotkey), or None if the user
        genuinely cancelled (Q/ESC) -- callers must NOT treat None as
        "fall through to manual", that was the real bug reported live
        live (Jerry, testing v1.1.8): "you cannot Q quit back or use esc to quit, it goes
        to manual .. lol I think that should be M instead of Q and Q
        and ESC will work to quit."

        'S' filters by name/hostname/sysop/location -- added per Jerry's
        live 80x24 feedback 2026-09-29 ("this could also use a search
        option at the top, like we offer on the webUI"), directed at
        this exact 99-entry picker screen."""
        from anetbbs.models import BbsDirectoryEntry
        from .ansi_ui import banner, FG, RESET, BOLD, ui_width

        with _app().app_context():
            entries = BbsDirectoryEntry.query.order_by(BbsDirectoryEntry.name).all()
            all_rows = [{'hostname': e.hostname, 'ip_address': e.ip_address or '',
                         'name': e.name or e.hostname,
                         'sysop': e.sysop or '', 'location': e.location or '',
                         'systat_port': e.systat_port or 11} for e in entries]
        if not all_rows:
            await self.session.write('\x1b[2J\x1b[H')
            await self.session.write(banner('Pick a BBS', ui_width(self.session)))
            await self.session.write(
                f"  {FG['gry']}No BBSes in the directory yet.{RESET}\r\n")
            await self.session.read_line(f"  {FG['cyan']}Press Enter...{RESET}")
            return 'MANUAL'

        search_term = None
        while True:
            if search_term:
                st = search_term.lower()
                rows = [r for r in all_rows
                        if st in r['name'].lower() or st in r['hostname'].lower()
                        or st in r['sysop'].lower() or st in r['location'].lower()]
            else:
                rows = all_rows

            if not rows:
                await self.session.write('\x1b[2J\x1b[H')
                await self.session.write(banner('Pick a BBS', ui_width(self.session)))
                await self.session.write(
                    f"  {FG['gry']}No matches for \"{search_term}\".{RESET}\r\n\r\n")
                ans = (await self.session.read_line(
                    f"  {FG['cyan']}S{RESET}=New search  {FG['cyan']}C{RESET}=Clear  "
                    f"{FG['cyan']}M{RESET}=Manual entry  {FG['cyan']}Q{RESET}=Cancel: "
                ) or '').strip().upper()
                if ans == 'S':
                    search_term = (await self.session.read_line(
                        "  Search name/hostname/sysop/location: "
                    ) or '').strip() or None
                    continue
                if ans == 'C':
                    search_term = None
                    continue
                if ans == 'M':
                    return 'MANUAL'
                return None

            async def render_header():
                _w = ui_width(self.session)
                await self.session.write(banner('Pick a BBS', _w))
                if search_term:
                    await self.session.write(
                        f"  {FG['gry']}Search: \"{search_term}\" "
                        f"({len(rows)} of {len(all_rows)}, C=clear){RESET}\r\n")
                await self.session.write(
                    f"  {FG['cyan']}{BOLD}{'#':>2}  {'Name':<24}  {'Sysop':<18}  {'Location':<16}{RESET}\r\n"
                    f"  {FG['gry']}{'─' * max(72, _w - 4)}{RESET}\r\n")

            def render_row(idx, row, selected):
                if selected:
                    # Reverse-video SEL doesn't render visibly on the
                    # user's real terminal client (SyncTERM), confirmed
                    # live (see _maybe_prompt_tagline's render_row for
                    # the full history) -- cancel it and draw a plain
                    # bright marker instead.
                    text = (f"{idx+1:>2}  {row['name'][:24]:<24}  "
                            f"{row['sysop'][:18]:<18}  {row['location'][:16]:<16}")
                    return f"\x1b[0m{FG['yel']}> {text}{RESET}"
                return (f"  {FG['grn']}{idx+1:>2}{RESET}  {row['name'][:24]:<24}  "
                        f"{FG['dim']}{row['sysop'][:18]:<18}{RESET}  {row['location'][:16]:<16}")

            def render_hint(sel, total):
                return (f"  {FG['cyan']}{sel+1}/{total}{RESET} "
                        f"{FG['cyan']}Up/Dn{RESET}=move  {FG['cyan']}Enter{RESET}=pick  "
                        f"{FG['cyan']}S{RESET}=Search  "
                        f"{FG['cyan']}M{RESET}=Manual entry  {FG['cyan']}Q{RESET}=Cancel")

            result = await self._rss_lightbar(rows, render_header, render_row, render_hint)
            if result[0] == 'enter':
                return rows[result[1]]
            elif result[0] == 'key' and result[1] == 'S':
                search_term = (await self.session.read_line(
                    "\r\n  Search name/hostname/sysop/location "
                    "(blank=clear): ") or '').strip() or None
                continue
            elif result[0] == 'key' and result[1] == 'C' and search_term:
                search_term = None
                continue
            elif result[0] == 'key' and result[1] == 'M':
                return 'MANUAL'
            # Q/ESC/CTRL_C (result[0] == 'quit') and any other stray key
            # fall through to here -- a genuine cancel, not manual entry.
            return None

    async def _msp_pick_online_user(self, bbs_row):
        """Live-SYSTAT-probe bbs_row and let the sysop/user pick a
        currently-online user there. Returns the picked username, or
        None to fall back to manual entry (probe failed/empty/timed
        out, or the user picked the manual-entry row, or backed out)."""
        from anetbbs.msp.systat import query_systat, parse_systat_response
        from .ansi_ui import banner, FG, RESET, BOLD, ui_width

        await self.session.write(
            f"\r\n{FG['cyan']}Probing {bbs_row['hostname']}...{RESET}\r\n")
        loop = asyncio.get_running_loop()
        # query_systat() is a blocking socket call (up to 5s) -- offload
        # it so it doesn't stall every other node in this process, same
        # idiom as games/builtin_runner.py's run_in_executor use.
        text = await loop.run_in_executor(
            None, query_systat, bbs_row['hostname'], bbs_row['systat_port'], 5.0)
        # Real bug reported live (2026-09-27): every directory entry
        # failed here, even ones confirmed online via the web UI's own
        # /imsg/directory/<id>/who, which already falls back to
        # ip_address when the hostname alone doesn't resolve/reply
        # (imsg.py's directory_who() -- same query_systat() call, same
        # SSRF-guarded resolver). This picker never had that fallback.
        if not text and bbs_row.get('ip_address'):
            text = await loop.run_in_executor(
                None, query_systat, bbs_row['ip_address'],
                bbs_row['systat_port'], 5.0)
        online = parse_systat_response(text) if text else []
        if not online:
            await self.session.write(
                f"{FG['dim']}No reply, or nobody online there -- "
                f"switching to manual entry.{RESET}\r\n")
            await self.session.read_line("Press Enter...")
            return 'MANUAL'

        MANUAL = object()  # sentinel row for the injected manual-entry option
        display_rows = [MANUAL] + online

        async def render_header():
            _w = ui_width(self.session)
            await self.session.write(banner(f"Online at {bbs_row['hostname']}", _w))
            await self.session.write(
                f"  {FG['cyan']}{BOLD}{'User':<22}  {'Action':<24}{RESET}\r\n"
                f"  {FG['gry']}{'─' * max(72, _w - 4)}{RESET}\r\n")

        def render_row(idx, row, selected):
            if row is MANUAL:
                text = '[Manual entry -- type user@host]'
                if selected:
                    return f"\x1b[0m{FG['yel']}> {text}{RESET}"
                return f"  {FG['yel']}{text}{RESET}"
            if selected:
                # Reverse-video SEL doesn't render visibly on the user's
                # real terminal client (SyncTERM), confirmed live (see
                # _maybe_prompt_tagline's render_row for the full
                # history) -- cancel it and draw a plain bright marker.
                text = f"{row['user'][:22]:<22}  {row['action'][:24]}"
                return f"\x1b[0m{FG['yel']}> {text}{RESET}"
            return (f"  {FG['grn']}{row['user'][:22]:<22}{RESET}  "
                    f"{FG['dim']}{row['action'][:24]}{RESET}")

        def render_hint(sel, total):
            return (f"  {FG['cyan']}{sel+1}/{total}{RESET} "
                    f"{FG['cyan']}Up/Dn{RESET}=move  {FG['cyan']}Enter{RESET}=pick  "
                    f"{FG['cyan']}Q{RESET}=cancel")

        result = await self._rss_lightbar(display_rows, render_header, render_row, render_hint)
        if result[0] != 'enter':
            # Q/ESC/CTRL_C -- a genuine cancel, not manual entry (same
            # fix as _msp_pick_directory_bbs(), one step further down
            # this same picker chain).
            return None
        picked = display_rows[result[1]]
        return 'MANUAL' if picked is MANUAL else picked['user']

    async def _msp_pick_recipient(self):
        """Directory -> live-probe -> online-user picker, in one flow.
        Returns (username, host) on a pick, the string 'MANUAL' if the
        caller should fall through to its own manual user@host prompt
        (empty directory, an empty/failed probe, or the 'M' hotkey at
        either step), or None if the user genuinely cancelled (Q/ESC at
        either step) -- callers must NOT treat None the same as
        'MANUAL', that conflation was the real bug reported live
        (Q/ESC silently landing in manual entry instead of
        actually cancelling)."""
        bbs_row = await self._msp_pick_directory_bbs()
        if bbs_row is None:
            return None
        if bbs_row == 'MANUAL':
            return 'MANUAL'
        username = await self._msp_pick_online_user(bbs_row)
        if username is None:
            return None
        if username == 'MANUAL':
            return 'MANUAL'
        return (username, bbs_row['hostname'])

    async def browse_bbs_directory(self):
        """Real gap reported live (2026-09-25): terminal-mode users
        could already send/receive MSP messages but had no way to
        browse the BBS directory itself, unlike the web UI's own
        /imsg/directory page. Reuses the exact same lightbar pattern
        _msp_pick_directory_bbs() already established for the
        recipient picker -- same query, same columns philosophy --
        just as a standalone read-only browser (Enter shows a full
        detail screen per entry and returns to the list, rather than
        picking-and-continuing into a send flow)."""
        from anetbbs.models import BbsDirectoryEntry
        from .ansi_ui import banner, FG, RESET, BOLD, ui_width

        with _app().app_context():
            entries = BbsDirectoryEntry.query.order_by(BbsDirectoryEntry.name).all()
            all_rows = [{
                'hostname': e.hostname, 'name': e.name or e.hostname,
                'sysop': e.sysop or '', 'location': e.location or '',
                'software': e.software or '',
                'software_version': e.software_version or '',
                'systat_port': e.systat_port or 11, 'msp_port': e.msp_port or 18,
                'notes': e.notes or '', 'source': e.source or '',
                # Eastern display, not raw UTC -- same shared conversion
                # every other timestamp in this file already goes
                # through (see fmt_eastern's own import at the top).
                'last_seen': fmt_eastern(e.last_seen_at, '%Y-%m-%d %H:%M', 'never'),
            } for e in entries]

        if not all_rows:
            await self.session.write('\x1b[2J\x1b[H')
            await self.session.write(banner('BBS Directory', ui_width(self.session)))
            await self.session.write(
                f"  {FG['gry']}No BBSes in the directory yet.{RESET}\r\n")
            await self.session.read_line(f"  {FG['cyan']}Press Enter...{RESET}")
            return

        # 'S' filters by name/hostname/sysop/location -- added per
        # Jerry's live 80x24 feedback 2026-09-29 ("this could also use
        # a search option at the top, like we offer on the webUI"),
        # same treatment as the recipient-picker version of this screen.
        sel = 0
        search_term = None
        while True:
            if search_term:
                st = search_term.lower()
                rows = [r for r in all_rows
                        if st in r['name'].lower() or st in r['hostname'].lower()
                        or st in r['sysop'].lower() or st in r['location'].lower()]
            else:
                rows = all_rows

            if not rows:
                await self.session.write('\x1b[2J\x1b[H')
                await self.session.write(banner('BBS Directory', ui_width(self.session)))
                await self.session.write(
                    f"  {FG['gry']}No matches for \"{search_term}\".{RESET}\r\n\r\n")
                ans = (await self.session.read_line(
                    f"  {FG['cyan']}S{RESET}=New search  {FG['cyan']}C{RESET}=Clear  "
                    f"{FG['cyan']}Q{RESET}=Back: ") or '').strip().upper()
                if ans == 'S':
                    search_term = (await self.session.read_line(
                        "  Search name/hostname/sysop/location: "
                    ) or '').strip() or None
                    continue
                if ans == 'C':
                    search_term = None
                    continue
                return

            async def render_header():
                _w = ui_width(self.session)
                await self.session.write(banner('BBS Directory', _w))
                if search_term:
                    await self.session.write(
                        f"  {FG['gry']}Search: \"{search_term}\" "
                        f"({len(rows)} of {len(all_rows)}, C=clear){RESET}\r\n")
                await self.session.write(
                    f"  {FG['cyan']}{BOLD}{'#':>3}  {'Name':<22}  {'Sysop':<16}  "
                    f"{'Software':<16}  {'Last Seen':<16}{RESET}\r\n"
                    f"  {FG['gry']}{'─' * max(72, _w - 4)}{RESET}\r\n")

            def render_row(idx, row, selected):
                sw = row['software']
                if row['software_version']:
                    sw = f"{sw} {row['software_version']}"
                if selected:
                    # Reverse-video SEL doesn't render visibly on the
                    # user's real terminal client (SyncTERM), confirmed
                    # live (see _maybe_prompt_tagline's render_row for
                    # the full history) -- cancel it and draw a plain
                    # bright marker instead.
                    text = (f"{idx+1:>3}  {row['name'][:22]:<22}  "
                            f"{row['sysop'][:16]:<16}  "
                            f"{sw[:16]:<16}  {row['last_seen'][:16]:<16}")
                    return f"\x1b[0m{FG['yel']}> {text}{RESET}"
                return (f"  {FG['grn']}{idx+1:>3}{RESET}  {row['name'][:22]:<22}  "
                        f"{FG['dim']}{row['sysop'][:16]:<16}{RESET}  "
                        f"{sw[:16]:<16}  {row['last_seen'][:16]:<16}")

            def render_hint(s, total):
                return (f"  {FG['cyan']}{s+1}/{total}{RESET} "
                        f"{FG['cyan']}Up/Dn{RESET}=move  {FG['cyan']}Enter{RESET}=details  "
                        f"{FG['cyan']}S{RESET}=Search  {FG['cyan']}Q{RESET}=back")

            result = await self._rss_lightbar(rows, render_header, render_row,
                                              render_hint,
                                              initial_sel=min(sel, len(rows) - 1))
            if result[0] == 'enter':
                sel = result[1]
                await self._show_bbs_directory_detail(rows[sel])
            elif result[0] == 'key' and result[1] == 'S':
                search_term = (await self.session.read_line(
                    "\r\n  Search name/hostname/sysop/location "
                    "(blank=clear): ") or '').strip() or None
                sel = 0
            elif result[0] == 'key' and result[1] == 'C' and search_term:
                search_term = None
                sel = 0
            else:
                return

    async def _show_bbs_directory_detail(self, row):
        from .ansi_ui import banner, FG, RESET, BOLD, ui_width
        _w = ui_width(self.session)
        await self.session.write('\x1b[2J\x1b[H')
        await self.session.write(banner(row['name'], _w))
        fields = [
            ('Hostname', row['hostname']),
            ('Sysop', row['sysop'] or '(unknown)'),
            ('Location', row['location'] or '(unknown)'),
            ('Software', (f"{row['software']} {row['software_version']}".strip()
                         or '(unknown)')),
            ('MSP Port', str(row['msp_port'])),
            ('SYSTAT Port', str(row['systat_port'])),
            ('Last Seen', row['last_seen']),
            ('Source', row['source'] or '(unknown)'),
        ]
        for label, value in fields:
            await self.session.write(
                f"  {FG['cyan']}{BOLD}{label:<14}{RESET} {value}\r\n")
        if row['notes']:
            await self.session.write(
                f"\r\n  {FG['cyan']}{BOLD}Notes{RESET}\r\n  {row['notes']}\r\n")
        await self.session.write(f"\r\n  {FG['dim']}Press Enter to go back...{RESET}")
        await self.session.read_line("")

    async def send_imsg(self):
        """Compose a fresh InterBBS IM from the terminal. Tries the BBS
        directory + live-online picker first; falls back to manual
        user@host entry if the directory is empty, the probe finds
        nobody, or the sysop/user explicitly asks for manual entry (the
        'M' hotkey) -- but Q/ESC at either picker step now genuinely
        cancels the whole send instead of landing in manual entry, per
        real live feedback ("you cannot Q quit back or use
        esc to quit, it goes to manual .. lol I think that should be M
        instead of Q and Q and ESC will work to quit")."""
        from anetbbs.msp.client import send_msp
        from anetbbs.msp.protocol import MSP_DEFAULT_PORT
        from .ansi_ui import banner, FG, RESET, ui_width

        picked = await self._msp_pick_recipient()
        if picked is None:
            return
        if picked != 'MANUAL':
            target_user, target_host = picked
            _w = ui_width(self.session)
            await self.session.write('\x1b[2J\x1b[H')
            await self.session.write(banner('Send Inter-BBS Instant Message', _w))
            await self.session.write(
                f"  {FG['cyan']}To:{RESET} {target_user}@{target_host}\r\n")
        else:
            _w = ui_width(self.session)
            await self.session.write('\x1b[2J\x1b[H')
            await self.session.write(banner('Send Inter-BBS Instant Message', _w))
            dest = (await self.session.read_line(
                f"  {FG['cyan']}Destination (user@host):{RESET} ") or '').strip()
            if '@' not in dest:
                await self.session.write(
                    f"\r\n{FG['red']}Need user@host format.{RESET}\r\n")
                return
            target_user, target_host = dest.rsplit('@', 1)
        msg = (await self.session.read_line(
            f"  {FG['cyan']}Message:{RESET} ") or '').strip()
        if not msg:
            return
        me = self.session.user
        bbs_name = _app().config.get('BBS_NAME', '')
        ok = send_msp(
            host=target_host,
            port=MSP_DEFAULT_PORT,
            recipient=target_user,
            message=msg,
            sender=me.get('username', 'sysop'),
            sender_real_name=_msp_sender_real_name(me),
            sender_system=bbs_name,
        )
        await self.session.write(
            f"\r\n{'Delivered' if ok else 'Delivery failed'}.\r\n")
        await self.session.read_line("\r\nPress Enter...")

    # ------------------------------------------------------------------
    # Echomail areas
    # ------------------------------------------------------------------

    async def list_echo_areas(self):
        """Network chooser → per-network area list → read area.

        Converted to the same _rss_lightbar widget as the boards/threads/
        PM/file-browser screens (Jerry, live 80x24 test 2026-09-29: "echomail,
        is missing the lightbar and a search"). 'S' routes to
        search_messages(), which already covers echomail alongside local
        boards, for parity with the boards-list search entry point. The
        old bare "A=apply" hotkey label is now explicit about what it
        applies for (a QWK node), per the same feedback."""
        from anetbbs.models import EchoArea, EchomailNetwork
        from .ansi_ui import banner, prompt as _prompt, FG, RESET, BOLD, ui_width

        _user_level = int((self.session.user or {}).get('access_level', 10))
        _is_admin   = bool((self.session.user or {}).get('is_admin'))

        with _app().app_context():
            nets = EchomailNetwork.query.filter_by(is_active=True)\
                .order_by(EchomailNetwork.name).all()
            net_rows = []
            for net in nets:
                _eq = EchoArea.query.filter_by(
                    network_id=net.id, is_active=True, is_subscribed=True)
                if not _is_admin:
                    _eq = _eq.filter(
                        EchoArea.is_sysop_only == False,
                        EchoArea.min_access_level <= _user_level,
                    )
                count = _eq.count()
                if count:
                    net_rows.append((net.id, net.name, net.network_type, count))

        # NOTE: deliberately do NOT early-return here when net_rows is
        # empty. A fresh install (or any sysop who hasn't yet been
        # granted/subscribed to a network) has zero active networks and
        # zero subscribed areas by design -- exactly the sysop this
        # screen's "Apply for ANotherNetwork QWK node" option exists
        # for. Returning early used to make that option unreachable for
        # precisely the audience who'd need it.
        if not net_rows:
            while True:
                _w = ui_width(self.session)
                await self.session.write('\x1b[2J\x1b[H')
                await self.session.write(banner('Echomail Networks', _w))
                await self.session.write(
                    f"  {FG['gry']}No echomail areas configured yet -- apply "
                    f"for a network below to get started.{RESET}\r\n\r\n"
                    f"  {FG['cyan']}A{RESET}=Apply for ANotherNetwork QWK node  "
                    f"{FG['cyan']}S{RESET}=Search messages  "
                    f"{FG['cyan']}Q{RESET}=Back\r\n")
                choice = (await self.session.read_line(
                    _prompt('Choice: ')) or '').strip().upper()
                if choice == 'A':
                    await self._apply_qwk_node()
                elif choice == 'S':
                    await self.search_messages()
                else:
                    return

        sel = 0
        while True:
            _w = ui_width(self.session)
            _net_w = max(24, _w - 22)

            async def render_header():
                await self.session.write(banner('Echomail Networks', _w))
                await self.session.write(
                    f"  {FG['gry']}A = Apply for ANotherNetwork QWK node{RESET}\r\n"
                    f"  {FG['cyan']}{BOLD}{'#':>2}  {'Network':<{_net_w}} "
                    f"{'Type':<6} {'Areas':>5}{RESET}\r\n"
                    f"  {FG['gry']}{'─' * max(50, _w - 4)}{RESET}\r\n")

            def render_row(idx, row, selected):
                _, name, ntype, count = row
                if selected:
                    # Reverse-video SEL doesn't render visibly on the
                    # user's real terminal client (SyncTERM), confirmed
                    # live (see _maybe_prompt_tagline's render_row for
                    # the full history) -- cancel it and draw a plain
                    # bright marker instead.
                    text = (f"{idx+1:>2}  {name[:_net_w]:<{_net_w}}  "
                            f"{ntype[:5]:<5}  {count:5d}")
                    return f"\x1b[0m{FG['yel']}> {text}{RESET}"
                type_col = FG['cyan'] if ntype == 'binkp' else FG['yel']
                return (f"  {FG['yel']}{idx+1:>2}{RESET}  "
                        f"{FG['wht']}{name[:_net_w]:<{_net_w}}{RESET}  "
                        f"{type_col}{ntype[:5]:<5}{RESET}  "
                        f"{FG['grn']}{count:5d}{RESET}")

            def render_hint(s, tot):
                return (f"  {FG['cyan']}{s+1}/{tot}{RESET} "
                        f"{FG['cyan']}Up/Dn{RESET}=Move  {FG['cyan']}Enter{RESET}=Open  "
                        f"{FG['cyan']}A{RESET}=Apply(QWK Node)  "
                        f"{FG['cyan']}S{RESET}=Search  {FG['cyan']}Q{RESET}=Back")

            result = await self._rss_lightbar(
                net_rows, render_header, render_row, render_hint,
                initial_sel=min(sel, len(net_rows) - 1))

            if result[0] == 'quit':
                return
            elif result[0] == 'enter':
                sel = result[1]
                await self._list_network_areas(
                    net_rows[sel][0], net_rows[sel][1], _user_level, _is_admin)
            else:
                key, sel = result[1], result[2]
                if key == 'A':
                    await self._apply_qwk_node()
                elif key == 'S':
                    await self.search_messages()

    async def _list_network_areas(self, network_id, net_name,
                                   user_level, is_admin):
        """Show areas for one network as a scrollable lightbar."""
        from anetbbs.models import EchoArea, EchomailMessage
        from .ansi_ui import banner, FG, RESET, BOLD, ui_width

        with _app().app_context():
            _eq = (EchoArea.query
                   .filter_by(network_id=network_id,
                               is_active=True, is_subscribed=True))
            if not is_admin:
                _eq = _eq.filter(
                    EchoArea.is_sysop_only == False,
                    EchoArea.min_access_level <= user_level,
                )
            areas = _eq.order_by(EchoArea.category, EchoArea.order,
                                  EchoArea.name).all()
            from ..messaging.access import echomail_privacy_clause
            _privacy = echomail_privacy_clause(
                (self.session.user or {}).get('id'), bool(is_admin))
            a_list = []
            for area in areas:
                cat = area.category or 'General'
                msg_count = EchomailMessage.query.filter_by(
                    area_id=area.id).filter(_privacy).count()
                a_list.append((area.id, area.tag, area.name, msg_count, cat))

        if not a_list:
            await self.session.write(
                f"\r\n  {FG['gry']}No areas in this network.{RESET}\r\n")
            await self.session.read_line(
                f"  {FG['cyan']}Press Enter...{RESET}")
            return

        COL_TAG  = 16
        COL_CAT  = 10
        # Name column expands: fixed = indent(2)+num(5)+tag(17)+cat(11)+msgs(7) = 42
        COL_NAME = max(24, ui_width(self.session) - 42)

        async def render_header_areas():
            _w = ui_width(self.session)
            _cn = max(24, _w - 42)
            await self.session.write(banner(net_name, _w))
            await self.session.write(
                f"  {FG['cyan']}{BOLD}"
                f"{'#':>3}  {'Tag':<{COL_TAG}} {'Name':<{_cn}} "
                f"{'Category':<{COL_CAT}} {'Msgs':>5}{RESET}\r\n"
                f"  {FG['gry']}{'─' * max(72, _w - 4)}{RESET}\r\n")

        def render_row_area(idx, row, selected):
            _, tag, name, n, cat = row
            n_col = FG['wht'] if not selected else ''
            return (f"  {FG['yel']}{idx+1:>3}{RESET}  "
                    f"{n_col}{tag[:COL_TAG]:<{COL_TAG}}{RESET} "
                    f"{FG['wht']}{name[:COL_NAME]:<{COL_NAME}}{RESET} "
                    f"{FG['gry']}{cat[:COL_CAT]:<{COL_CAT}}{RESET} "
                    f"{FG['grn']}{n:>5}{RESET}")

        def render_hint_area(sel, total):
            return (f"  {FG['cyan']}{sel+1}/{total}{RESET}  "
                    f"{FG['cyan']}Up/Dn PgUp/PgDn{RESET}=scroll  "
                    f"{FG['cyan']}Enter{RESET}=open  "
                    f"{FG['cyan']}Q{RESET}=back")

        last_sel = 0
        while True:
            result = await self._rss_lightbar(
                a_list, render_header_areas, render_row_area, render_hint_area,
                initial_sel=last_sel)
            if result[0] == 'quit':
                return
            elif result[0] == 'enter':
                last_sel = result[1]
                aid, tag, _, _, _ = a_list[last_sel]
                await self.read_echo_area(aid, tag)

    # ------------------------------------------------------------------
    # ANotherNetwork QWK node self-registration
    # ------------------------------------------------------------------

    async def _apply_qwk_node(self):
        """Walk the sysop through a QWK node application wizard.

        On the designated hub install (REGISTRY_MODE_ENABLED=true) this
        writes directly to the local QWKNodeRequest table -- no network
        round trip needed, since this IS the hub. On every other
        install it POSTs to the real hub's /qwkhub/apply API instead of
        writing locally, which is what this used to do incorrectly: the
        request would land in whichever BBS happened to run the wizard,
        not the actual hub ("all the sysops try to put in for a node
        and it goes to their system"). The local QWKNodeRequest row
        created afterward here is just a cache of the hub's answer,
        refreshed from the hub's /qwkhub/status/<token> on each visit
        -- not the authoritative copy.
        """
        import re
        from anetbbs.models import db, QWKNode, QWKNodeRequest
        from .ansi_ui import banner, prompt as _prompt, FG, RESET, BOLD, ui_width

        user     = self.session.user or {}
        user_id  = user.get('id')
        username = user.get('username', 'Guest')

        with _app().app_context():
            from flask import current_app
            is_hub = bool(current_app.config.get('REGISTRY_MODE_ENABLED'))
            registry_url = (current_app.config.get('REGISTRY_URL') or '').rstrip('/')
            # Terminal wizard is default-hub-identity-only by design (see
            # HubIdentity) -- an install running more than one hub
            # identity still only offers ITS default identity's network
            # from this screen; extra identities are web-admin-only.
            # Previously hardcoded "bbs.a-net.fyi" / "ANET.qwk" regardless
            # of what REGISTRY_URL/QWK_HUB_ID this particular install
            # actually had configured.
            hub_hostname = (registry_url.split('//', 1)[-1] or 'the hub') if registry_url else 'the hub'
            if is_hub:
                from anetbbs.echomail.qwk_hub_ftp import resolve_hub_id
                poll_hint = f'download {resolve_hub_id(None)}.qwk  /  upload <YOURID>.rep'
            else:
                poll_hint = "download the hub's QWK packet  /  upload <YOURID>.rep"
            existing = None
            if user_id:
                existing = (QWKNodeRequest.query
                            .filter_by(applied_by_user_id=user_id)
                            .order_by(QWKNodeRequest.created_at.desc())
                            .first())
            existing_id = existing.id if existing else None
        if existing_id is not None:
            # Pass the id, not the ORM row -- the row above was loaded
            # inside the app_context that just closed, so its attributes
            # aren't safe to touch afterward (SQLAlchemy raises
            # DetachedInstanceError on the first expired-attribute access
            # once the session is gone). _show_qwk_request_status()
            # re-queries fresh inside its own app_context instead.
            await self._show_qwk_request_status(existing_id, is_hub=is_hub,
                                                 registry_url=registry_url)
            return

        if not is_hub and not registry_url:
            await self.session.write(
                f"\r\n  {FG['red']}This BBS hasn't configured a hub to apply "
                f"to (REGISTRY_URL is blank) -- contact your sysop.{RESET}\r\n")
            await self.session.read_line(_prompt('Press Enter to continue...'))
            return

        _w = ui_width(self.session)
        await self.session.write('\x1b[2J\x1b[H')
        await self.session.write(banner('ANotherNetwork — QWK Node Application', _w))
        await self.session.write(
            f"\r\n"
            f"  {FG['wht']}ANotherNetwork (Zone 1200) connects BBS systems via QWK echomail.{RESET}\r\n"
            f"  {FG['wht']}Register as a QWK node to exchange messages with other systems.{RESET}\r\n"
            f"\r\n"
            f"  {FG['cyan']}Hub  : {hub_hostname}  (FTP port 21){RESET}\r\n"
            f"  {FG['cyan']}Poll : {poll_hint}{RESET}\r\n"
            f"\r\n"
            f"  {FG['gry']}Fill in the details below. The hub sysop will review your{RESET}\r\n"
            f"  {FG['gry']}application and post your credentials here when approved.{RESET}\r\n"
            f"\r\n"
        )
        go = (await self.session.read_line(
            _prompt('Press Enter to continue or Q to cancel: ')
        ) or '').strip().upper()
        if go == 'Q':
            return

        # ── collect fields ────────────────────────────────────────────
        bbs_name = ''
        while not bbs_name:
            bbs_name = (await self.session.read_line(
                f"  {FG['yel']}BBS Name: {RESET}") or '').strip()[:100]
            if not bbs_name:
                await self.session.write(
                    f"  {FG['red']}BBS name is required.{RESET}\r\n")

        packet_id = ''
        while not packet_id:
            pid = (await self.session.read_line(
                f"  {FG['yel']}Desired Packet ID (2-8 chars, A-Z / 0-9): {RESET}"
            ) or '').strip().upper()
            if not pid:
                await self.session.write(
                    f"  {FG['red']}Packet ID is required.{RESET}\r\n")
                continue
            if not re.match(r'^[A-Z0-9]{2,8}$', pid):
                await self.session.write(
                    f"  {FG['red']}Use 2-8 characters: A-Z and 0-9 only.{RESET}\r\n")
                continue
            if is_hub:
                # We ARE the hub, so the local tables are authoritative --
                # check here rather than making the sysop fill out the
                # whole form first. On a peer install the local tables
                # mean nothing (the hub's are authoritative); the hub's
                # own /qwkhub/apply does this same check server-side.
                with _app().app_context():
                    taken = (QWKNode.query.filter_by(packet_id=pid).first() or
                             QWKNodeRequest.query.filter_by(
                                 packet_id=pid, status='pending').first())
                if taken:
                    await self.session.write(
                        f"  {FG['red']}That packet ID is taken — please choose another.{RESET}\r\n")
                    continue
            packet_id = pid

        sysop_in = (await self.session.read_line(
            f"  {FG['yel']}Your name [{username}]: {RESET}") or '').strip()
        sysop_name = (sysop_in or username)[:100]

        email = (await self.session.read_line(
            f"  {FG['yel']}Contact email (Enter to skip): {RESET}") or '').strip()[:200] or None

        bbs_addr = (await self.session.read_line(
            f"  {FG['yel']}BBS address (e.g. mybbs.net:23, or Enter to skip): {RESET}"
        ) or '').strip()[:200] or None

        notes = (await self.session.read_line(
            f"  {FG['yel']}Notes / BBS software (Enter to skip): {RESET}"
        ) or '').strip()[:500] or None

        # ── review & confirm ──────────────────────────────────────────
        await self.session.write(
            f"\r\n{FG['cyan']}{BOLD}  ── Application Summary ──{RESET}\r\n"
            f"  BBS Name  : {FG['wht']}{bbs_name}{RESET}\r\n"
            f"  Packet ID : {FG['grn']}{BOLD}{packet_id}{RESET}\r\n"
            f"  Sysop     : {FG['wht']}{sysop_name}{RESET}\r\n"
            f"  Email     : {FG['wht']}{email or '(not provided)'}{RESET}\r\n"
            f"  BBS Addr  : {FG['wht']}{bbs_addr or '(not provided)'}{RESET}\r\n"
            f"\r\n"
        )
        confirm = (await self.session.read_line(
            _prompt('Submit? (Y / N): ')
        ) or '').strip().upper()
        if confirm != 'Y':
            await self.session.write(
                f"  {FG['gry']}Application cancelled.{RESET}\r\n")
            await self.session.read_line(
                _prompt('Press Enter to continue...'))
            return

        if is_hub:
            # We ARE the hub -- write directly, no round trip needed.
            import secrets as _secrets
            with _app().app_context():
                req = QWKNodeRequest(
                    bbs_name=bbs_name,
                    packet_id=packet_id,
                    sysop_name=sysop_name,
                    email=email,
                    bbs_address=bbs_addr,
                    notes=notes,
                    applied_via='terminal',
                    applied_by_user_id=user_id,
                    applied_by_username=username,
                    request_token=_secrets.token_urlsafe(32),
                )
                db.session.add(req)
                db.session.commit()
                from .notify import notify_admins
                notify_admins(
                    'qwk_node_app',
                    title=f'QWK node application: {bbs_name} ({packet_id})',
                    body=f'{bbs_name} applied for packet ID {packet_id}. '
                         f'Review under Admin -> Echomail -> Hub -> Node Requests.',
                    target_url='/admin/echomail/hub/qwk/requests')

            await self.session.write(
                f"\r\n  {FG['grn']}{BOLD}Application submitted!{RESET}\r\n"
                f"  {FG['wht']}Review it under Admin -> Echomail -> Hub -> "
                f"Node Requests.{RESET}\r\n\r\n"
            )
            await self.session.read_line(_prompt('Press Enter to continue...'))
            return

        # Peer install -- actually POST to the real hub instead of
        # writing to our own local database (the original bug).
        import requests
        try:
            # Worker thread: a slow hub must not freeze other callers.
            resp = await asyncio.to_thread(
                requests.post,
                f'{registry_url}/qwkhub/apply',
                json={
                    'bbs_name': bbs_name, 'packet_id': packet_id,
                    'sysop_name': sysop_name, 'email': email,
                    'bbs_address': bbs_addr, 'notes': notes,
                    'applied_by_username': username,
                },
                timeout=15)
            body = (resp.json()
                    if resp.headers.get('content-type', '').startswith('application/json')
                    else {})
        except requests.RequestException as exc:
            await self.session.write(
                f"\r\n  {FG['red']}Could not reach the hub ({registry_url}): "
                f"{exc}{RESET}\r\n  {FG['wht']}Try again later.{RESET}\r\n\r\n")
            await self.session.read_line(_prompt('Press Enter to continue...'))
            return

        if resp.status_code != 200 or not body.get('ok'):
            err = body.get('error') or f'HTTP {resp.status_code}'
            await self.session.write(
                f"\r\n  {FG['red']}Hub rejected the application: {err}{RESET}\r\n\r\n")
            await self.session.read_line(_prompt('Press Enter to continue...'))
            return

        # Cache locally so _show_qwk_request_status can look this up on
        # a later visit -- this row mirrors the hub's answer, it is NOT
        # the authoritative copy (that lives on the hub itself).
        with _app().app_context():
            req = QWKNodeRequest(
                bbs_name=bbs_name,
                packet_id=packet_id,
                sysop_name=sysop_name,
                email=email,
                bbs_address=bbs_addr,
                notes=notes,
                applied_via='terminal_remote',
                applied_by_user_id=user_id,
                applied_by_username=username,
                request_token=body['request_token'],
            )
            db.session.add(req)
            db.session.commit()

        await self.session.write(
            f"\r\n  {FG['grn']}{BOLD}Application submitted to {registry_url}!{RESET}\r\n"
            f"  {FG['wht']}The hub sysop will review your request.{RESET}\r\n"
            f"  {FG['wht']}Return to this menu to check your status.{RESET}\r\n\r\n"
        )
        await self.session.read_line(_prompt('Press Enter to continue...'))

    async def _show_qwk_request_status(self, req_id, is_hub=True, registry_url=''):
        """Show the applicant their application status (pending/approved/denied).

        On a peer install (is_hub=False), the local row is only a cache
        of the hub's last known answer -- refresh it from the hub's
        /qwkhub/status/<token> first, so approvals/denials show up here
        without the sysop needing to do anything else.

        Takes an id, not an ORM row: every DB read/write happens inside
        one app_context block below, with all needed fields copied out
        to plain local variables before that block closes. Passing a
        SQLAlchemy row across an app_context boundary and touching its
        attributes afterward raises DetachedInstanceError the moment an
        expired attribute is accessed with no session left to refresh
        it from -- live-caught exactly this way (v1.0b2.37).
        """
        from anetbbs.models import db, QWKNodeRequest as _QNR
        from .ansi_ui import banner, prompt as _prompt, FG, RESET, BOLD, ui_width

        hub_hostname = (registry_url.split('//', 1)[-1] or 'the hub') if registry_url else 'the hub'
        if is_hub:
            from anetbbs.echomail.qwk_hub_ftp import resolve_hub_id
            with _app().app_context():
                download_hint = f'{resolve_hub_id(None)}.qwk'
        else:
            download_hint = "the hub's QWK packet"

        stale_note = ''
        with _app().app_context():
            req = _QNR.query.get(req_id)
            if req is None:
                await self.session.write(
                    f"\r\n  {FG['red']}That application no longer exists.{RESET}\r\n")
                await self.session.read_line(_prompt('\r\nPress Enter to continue...'))
                return

            if not is_hub and registry_url and req.request_token:
                import requests
                try:
                    # Worker thread: a slow hub must not freeze other callers.
                    resp = await asyncio.to_thread(
                        requests.get,
                        f'{registry_url}/qwkhub/status/{req.request_token}',
                        timeout=10)
                    body = (resp.json()
                            if resp.headers.get('content-type', '').startswith('application/json')
                            else {})
                    if resp.status_code == 200 and body.get('ok'):
                        req.status = body.get('status', req.status)
                        req.generated_password = body.get(
                            'generated_password', req.generated_password)
                        req.deny_reason = body.get('deny_reason', req.deny_reason)
                        db.session.commit()
                    else:
                        stale_note = 'showing last known status (hub returned an error)'
                except requests.RequestException:
                    stale_note = 'showing last known status (hub unreachable right now)'

            status = req.status
            packet_id = req.packet_id
            bbs_name = req.bbs_name
            date_str = fmt_eastern(req.created_at, '%Y-%m-%d', '?')
            generated_password = req.generated_password
            deny_reason = req.deny_reason

            if status == 'approved' and not req.seen_by_applicant:
                req.seen_by_applicant = True
                db.session.commit()

        _w = ui_width(self.session)
        await self.session.write('\x1b[2J\x1b[H')
        await self.session.write(banner('ANotherNetwork — Node Application Status', _w))
        if stale_note:
            await self.session.write(f"\r\n  {FG['gry']}({stale_note}){RESET}\r\n")

        if status == 'pending':
            await self.session.write(
                f"\r\n  {FG['yel']}{BOLD}Status : PENDING REVIEW{RESET}\r\n"
                f"\r\n"
                f"  {FG['wht']}Packet ID requested : {FG['grn']}{packet_id}{RESET}\r\n"
                f"  {FG['wht']}BBS Name            : {FG['wht']}{bbs_name}{RESET}\r\n"
                f"  {FG['wht']}Applied             : {FG['gry']}{date_str}{RESET}\r\n"
                f"\r\n"
                f"  {FG['gry']}Your application is under review. Check back soon.{RESET}\r\n"
            )

        elif status == 'approved':
            await self.session.write(
                f"\r\n  {FG['grn']}{BOLD}Status : APPROVED{RESET}\r\n"
                f"\r\n"
                f"  {FG['wht']}Configure your BBS with these credentials:{RESET}\r\n"
                f"\r\n"
                f"  {FG['cyan']}Packet ID : {FG['grn']}{BOLD}{packet_id}{RESET}\r\n"
                f"  {FG['cyan']}Password  : {FG['grn']}{BOLD}{generated_password or '(contact hub sysop)'}{RESET}\r\n"
                f"  {FG['cyan']}Hub FTP   : {FG['wht']}{hub_hostname}  port 21{RESET}\r\n"
                f"  {FG['cyan']}Download  : {FG['wht']}{download_hint}{RESET}\r\n"
                f"  {FG['cyan']}Upload    : {FG['wht']}{packet_id}.rep{RESET}\r\n"
                f"\r\n"
                f"  {FG['gry']}Set BOTH \"QWK Username\" and \"QWK Packet ID\" to "
                f"{packet_id} on your Echomail Network settings -- the FTP "
                f"login uses the Username field, not the Packet ID field.{RESET}\r\n"
            )

        elif status == 'denied':
            await self.session.write(
                f"\r\n  {FG['red']}{BOLD}Status : NOT APPROVED{RESET}\r\n"
                f"\r\n"
                f"  {FG['wht']}Your application for {FG['grn']}{packet_id}{FG['wht']} was not approved.{RESET}\r\n"
            )
            if deny_reason:
                await self.session.write(
                    f"  {FG['yel']}Reason : {FG['wht']}{deny_reason}{RESET}\r\n"
                )
            await self.session.write(
                f"\r\n  {FG['gry']}You may apply again with a different packet ID.{RESET}\r\n"
            )

        await self.session.read_line(_prompt('\r\nPress Enter to continue...'))

    async def read_echo_area(self, area_id, tag, jump_to_msg_id=None):
        """jump_to_msg_id: pre-select a specific message (by id) instead
        of starting at the top of the list -- used by search_messages()
        so a matching echomail hit opens with that message already
        highlighted rather than making the caller scroll to find it."""
        from anetbbs.models import EchomailMessage, EchoArea
        from .ansi_ui import banner, FG, RESET, BOLD, ui_width

        with _app().app_context():
            from ..messaging.access import echomail_privacy_clause
            _me = self.session.user or {}
            msgs = (EchomailMessage.query
                    .filter_by(area_id=area_id)
                    .filter(echomail_privacy_clause(
                        _me.get('id'), bool(_me.get('is_admin'))))
                    .order_by(EchomailMessage.created_at.desc())
                    .limit(300).all())
            m_list = [(m.id, m.subject, m.from_name, m.to_name,
                       m.created_at, m.body) for m in msgs]
            chrs_by_id = {m.id: (m.chrs or '') for m in msgs}
            aobj     = EchoArea.query.get(area_id)
            net_id   = aobj.network_id if aobj else None
            net_addr = (aobj.network.our_address or '1:1/1') if (aobj and aobj.network) else '1:1/1'
            area_requires_real_name = bool(aobj and aobj.require_real_name)

        if not m_list:
            await self.session.write('\x1b[2J\x1b[H')
            await self.session.write(banner(tag, ui_width(self.session)))
            await self.session.write(
                f"  {FG['gry']}(no messages in this area yet){RESET}\r\n")
            await self.session.read_line(f"  {FG['cyan']}Press Enter...{RESET}")
            return

        COL_FROM = 14
        # Subject col expands: fixed = indent(2)+num(5)+from(15)+date(7) = 29
        COL_SUBJ = max(36, ui_width(self.session) - 29)

        async def render_header_msgs():
            _w = ui_width(self.session)
            _cs = max(36, _w - 29)
            await self.session.write(banner(tag, _w))
            await self.session.write(
                f"  {FG['cyan']}{BOLD}"
                f"{'#':>3}  {'Subject':<{_cs}} "
                f"{'From':<{COL_FROM}} {'Date':<5}{RESET}\r\n"
                f"  {FG['gry']}{'─' * max(74, _w - 4)}{RESET}\r\n")

        def render_row_msg(idx, row, selected):
            _, subj, who, _, when, _ = row
            ts = fmt_eastern(when, '%m-%d', '  ?  ')
            s_col = FG['wht'] if not selected else ''
            # subj/who are remote-controlled (any FidoNet peer can forge
            # an inbound message's subject/from_name) -- strip before
            # they land in this lightbar row. See _strip_untrusted()'s
            # module-level docstring for the finding.
            safe_subj = _strip_untrusted_raw_cp437(subj or '(no subject)')
            safe_who = _strip_untrusted_raw_cp437(who or '?')
            return (f"  {FG['yel']}{idx+1:>3}{RESET}  "
                    f"{s_col}{safe_subj[:COL_SUBJ]:<{COL_SUBJ}}{RESET} "
                    f"{FG['grn']}{safe_who[:COL_FROM]:<{COL_FROM}}{RESET} "
                    f"{FG['cyan']}{ts:<5}{RESET}")

        def render_hint_msgs(sel, total):
            return (f"  {FG['cyan']}{sel+1}/{total}{RESET}  "
                    f"{FG['cyan']}Up/Dn PgUp/PgDn{RESET}=scroll  "
                    f"{FG['cyan']}Enter{RESET}=read  "
                    f"{FG['cyan']}Q{RESET}=back")

        last_sel = 0
        if jump_to_msg_id is not None:
            for _i, _row in enumerate(m_list):
                if _row[0] == jump_to_msg_id:
                    last_sel = _i
                    break
        while True:
            result = await self._rss_lightbar(
                m_list, render_header_msgs, render_row_msg, render_hint_msgs,
                initial_sel=last_sel)

            if result[0] == 'quit':
                return
            elif result[0] == 'enter':
                last_sel = result[1]
                _, subj, frm, to, when, body = m_list[last_sel]
                ts = fmt_eastern(when, '%Y-%m-%d %H:%M', '?')
                # Strip SAUCE record: 0x1A marks end of ANSI art content.
                body = (body or '')
                _sa = body.find('\x1a')
                if _sa >= 0:
                    body = body[:_sa]
                # Fix QWK 0xE3 separators that may have split CSI sequences.
                body_fixed = re.sub(r'\x1b\n?\[[0-9;?\n]*[@-~]',
                                    lambda m: m.group(0).replace('\n', ''),
                                    body or '')
                from .anedit import launch_aneview, launch_anedit
                view_result = await launch_aneview(
                    self.session, body_fixed,
                    subject=subj or '(no subject)',
                    from_name=frm or '?',
                    to_name=to or '?',
                    date_str=ts,
                    chrs=chrs_by_id.get(m_list[last_sel][0], ''),
                )
                if view_result in ('reply', 'new'):
                    from .access_control import resolve_post_name
                    post_name, name_error = resolve_post_name(
                        self.session.user, area_requires_real_name)
                    if name_error:
                        await self.session.write(
                            f"\r\n  {FG['red']}{name_error}{RESET}\r\n")
                        await self.session.read_line(
                            f"\r\n{FG['cyan']}Press Enter...{RESET}")
                        continue
                    if view_result == 'reply':
                        compose_to   = frm or 'All'
                        compose_subj = ('Re: ' + subj) if subj else 'Re: (no subject)'
                        # Quote the text as it reads (see the web
                        # compose route): the stored CP437 bytes would
                        # come back as Latin-1 letters in the editor.
                        from ..web.render_msg import _decode_charset
                        quote        = _decode_charset(
                            body_fixed,
                            chrs_by_id.get(m_list[last_sel][0], ''))
                    else:
                        compose_to   = 'All'
                        compose_subj = ''
                        quote        = ''
                    if not compose_subj:
                        await self.session.write('\x1b[2J\x1b[H')
                        await self.session.write(banner('Compose in ' + tag, ui_width(self.session)))
                        compose_to = (await self.session.read_line(
                            f"  {FG['cyan']}To:{RESET} ") or 'All').strip()
                        compose_subj = (await self.session.read_line(
                            f"  {FG['cyan']}Subject:{RESET} ") or '').strip()
                        if not compose_subj:
                            continue
                    username = self.session.user.get('username', 'guest')
                    body_out = await launch_anedit(
                        self.session, quote=quote,
                        subject=compose_subj, username=username,
                        tagline_picker=lambda: _maybe_prompt_tagline(self))
                    if body_out and net_id:
                        with _app().app_context():
                            from flask import current_app
                            from anetbbs.models import (
                                db as _db2, EchomailMessage as _EM,
                                EchoArea as _EA, EchomailNetwork as _ENet,
                                maybe_tag_ansi_subject as _tag_ansi)
                            _tear = current_app.config.get(
                                'ECHOMAIL_TEAR_LINE', '--- ANetBBS v1.0')
                            _origin = current_app.config.get(
                                'ECHOMAIL_ORIGIN_LINE', 'ANetBBS')
                            em = _EM(
                                area_id=area_id,
                                network_id=net_id,
                                from_name=post_name[:100],
                                from_address=net_addr,
                                to_name=compose_to[:100],
                                subject=_tag_ansi(compose_subj, body_out)[:200],
                                body=body_out,
                                tear_line=_tear,
                                origin_line=_origin,
                                chrs=_local_chrs(body_out, compose_subj,
                                                 post_name, compose_to),
                                direction='outbound',
                            )
                            _db2.session.add(em)
                            _db2.session.commit()
                            saved_id = em.id

                            # Same "local write path never queued anything"
                            # gap _compose_echomail() was fixed for
                            # (comment there has the full incident writeup)
                            # -- a reply typed here went through a
                            # completely separate code path that never got
                            # the same fix, so it never left the hub at
                            # all despite claiming to be "queued".
                            from ..echomail.tosser import toss_message
                            toss_message(saved_id)

                            from ..echomail.notify_reply import maybe_notify_recipient
                            _area_obj = _EA.query.get(area_id)
                            _network_obj = _ENet.query.get(net_id)
                            if _area_obj is not None and _network_obj is not None:
                                maybe_notify_recipient(em, _area_obj, _network_obj)

                            # Logging-audit gap (2026-10-26): this FOURTH
                            # local-compose write path (see the
                            # toss_message comment above for the full
                            # incident) never logged a UserActivity row
                            # either -- same fix as _compose_echomail()'s.
                            self.session._log_activity(
                                'echomail_reply', f'{tag}: {compose_subj[:100]}')
                        await self.session.write(
                            f"\r\n  {FG['grn']}{BOLD}[OK] Message queued for next poll.{RESET}\r\n")
                        await self.session.read_line(
                            f"\r\n{FG['cyan']}Press Enter...{RESET}")

    # ------------------------------------------------------------------
    # File library (list-only for now)
    # ------------------------------------------------------------------

    async def list_files(self):
        """Browse file areas, download via ZMODEM/YMODEM/XMODEM, upload via ZMODEM."""
        from anetbbs.models import db, User, FileUpload, FileArea, FileAreaCategory, TicFile
        from .xfer import available_protocols
        from .ansi_ui import FG, RESET, BOLD
        app = _app()

        while True:
            with app.app_context():
                actor = db.session.get(User, self.session.user.get('id'), populate_existing=True)
                if (actor is None or not actor.is_active or actor.is_locked
                        or (actor.access_flags and actor.access_flags.no_files)):
                    return
                is_sysop = bool(actor.is_admin)
                # Sysop sees ALL areas (active + inactive, public + sysop-only).
                # Regular users only see active non-sysop areas.
                user_level = int(actor.access_level)
                if is_sysop:
                    areas = (FileArea.query
                             .order_by(FileArea.sort_order, FileArea.name).all())
                else:
                    areas = (FileArea.query
                             .filter_by(is_active=True, is_sysop_only=False)
                             .filter(FileArea.min_access_level <= user_level)
                             .order_by(FileArea.sort_order, FileArea.name).all())

                cat_rows = FileAreaCategory.query.all()
                cat_names = {c.slug: c.name for c in cat_rows}
                cat_as_submenu = {c.slug: bool(c.as_submenu) for c in cat_rows}
                cat_sort_order = {c.slug: (c.sort_order or 0) for c in cat_rows}

                area_rows = []
                for a in areas:
                    # Counts come from the local listing snapshot (as on the
                    # web); no per-area NAS check on the event loop.
                    if a.storage_path:
                        from anetbbs.web.file_areas import _area_file_stats
                        # actor was reloaded fresh just above, once for
                        # the whole list (not once per area).
                        cnt, _size = _area_file_stats(a, user=actor,
                                                      actor_is_fresh=True)
                    else:
                        up_cnt = FileUpload.query.filter(
                            FileUpload.file_area_id == a.id,
                            FileUpload.is_public.isnot(False)).count()
                        tic_cnt = TicFile.query.filter_by(
                            file_area_id=a.id, status='filed').count()
                        cnt = up_cnt + tic_cnt
                    perm = (a.upload_permission or 'users').lower()
                    write_lvl = a.min_write_level if a.min_write_level is not None else a.min_access_level
                    can_upload = ((perm == 'users' or (perm == 'sysop' and is_sysop))
                                  and (is_sysop or user_level >= write_lvl))
                    inactive = not a.is_active
                    sysop_flag = a.is_sysop_only
                    # Strip FidoNet network-prefix artifacts like "0 ! " or "1 !"
                    import re as _re
                    raw_name = (a.name or a.tag or '?').strip()
                    disp_name = _re.sub(r'^\d+\s*!\s*', '', raw_name).strip() or raw_name
                    area_rows.append({
                        'id': a.id, 'name': disp_name, 'tag': a.tag or '',
                        'desc': (a.description or '').strip(),
                        'can_upload': can_upload, 'cnt': cnt,
                        'inactive': inactive, 'sysop_only': sysop_flag,
                        'storage_path': a.storage_path or '',
                        'category': a.category or 'other',
                        'sort_order': a.sort_order or 0,
                    })

                top_cnt = (FileUpload.query.filter(
                    FileUpload.file_area_id.is_(None),
                    FileUpload.is_public.isnot(False)).count() +
                    TicFile.query.filter_by(
                    file_area_id=None, status='filed').count())

                domain = app.config.get('BBS_DOMAIN', '')
                port = app.config.get('WEB_PORT', 5000)
                web_base = (f"https://{domain}" if domain
                            else f"http://localhost:{port}")
                uploads_dir = app.config.get(
                    'UPLOADS_DIR',
                    os.path.join(app.config['DATA_DIR'], 'uploads'))

            protos = available_protocols()

            # ---- Lightbar area list (matches message areas/RSS pattern --
            # a plain top-to-bottom dump used to overflow a page for any
            # sysop with more than a screenful of file areas, forcing
            # reliance on the terminal's own scrollback to see the top
            # entries) ----
            from .ansi_ui import ui_width as _ui_width, banner

            # Category grouping: an as_submenu=True category collapses to a
            # single selectable row ("-> Category (N areas)") -- entering it
            # opens a second lightbar scoped to just that category's areas,
            # same two-level drill-down shape as features/games.py's own
            # as_submenu door categories. A category NOT marked as_submenu
            # (or an area with no category) still lists its areas inline.
            #
            # Position is driven by a COMBINED, number-sorted domain (each
            # inline area's own sort_order, or each submenu category's own
            # sort_order for its one stand-in row) -- NOT by where a
            # category's first member area happens to fall in a flat walk.
            # Real bug already found and fixed for Door Games' identical
            # shape (features/games.py's top_level_order): walking areas
            # in their own sort order and planting a category's stand-in
            # wherever its first member appears makes the category's own
            # sort_order control only its NUMBER LABEL, not its actual
            # on-screen position -- confirmed live, repeatedly, as "the
            # numbering is still messed up" even after the category's own
            # number was fixed. Applying that same fix here from the start.
            _seen_submenu_slugs = set()
            _combined = []
            for row in area_rows:
                slug = row['category']
                if cat_as_submenu.get(slug):
                    if slug in _seen_submenu_slugs:
                        continue
                    _seen_submenu_slugs.add(slug)
                    cat_areas = [r for r in area_rows if r['category'] == slug]
                    _combined.append((cat_sort_order.get(slug, 0), {
                        'id': None, 'name': cat_names.get(slug, slug.capitalize()),
                        'tag': '', 'cnt': sum(r['cnt'] for r in cat_areas),
                        'inactive': False, 'sysop_only': False, 'can_upload': False,
                        'storage_path': '', 'is_cat_group': True, 'slug': slug,
                        'cat_areas': cat_areas,
                    }))
                else:
                    _combined.append((row.get('sort_order', 0), row))
            _combined.sort(key=lambda t: t[0])

            lb_rows = []
            if top_cnt or is_sysop:
                lb_rows.append({
                    'id': None, 'name': 'General / Top-level', 'tag': '',
                    'cnt': top_cnt, 'inactive': False, 'sysop_only': False,
                    'can_upload': True, 'storage_path': '', 'is_top': True,
                })
            lb_rows.extend(row for _, row in _combined)

            if not lb_rows:
                await self.session.write('\x1b[2J\x1b[H')
                await self.session.write(banner('File Library - Areas',
                                                 _ui_width(self.session)))
                await self.session.write(
                    f"  {FG['gry']}(no file areas configured){RESET}\r\n")
                await self.session.read_line(
                    f"\r\n{FG['cyan']}Press Enter to go back...{RESET}")
                return

            _w      = _ui_width(self.session)
            _name_w = max(30, _w - 26)   # leave room for #, files count, flags

            async def render_header_files():
                await self.session.write(banner('File Library - Areas', _w))
                await self.session.write(
                    f"  {FG['cyan']}{BOLD}"
                    f"{'#':>3}  {'Name':<{_name_w}} {'Files':>7}{RESET}\r\n"
                    f"  {FG['gry']}{'─' * max(50, _w - 4)}{RESET}\r\n")

            def render_row_files(idx, row, selected):
                if row.get('is_cat_group'):
                    label = f"{row['name']} -> ({len(row['cat_areas'])} areas)"
                    n_col = FG['wht'] if not selected else ''
                    return (f"  {FG['yel']}{idx+1:>3}{RESET}  "
                            f"{n_col}{label[:_name_w]:<{_name_w}}{RESET} "
                            f"{FG['grn']}{row['cnt']:>7}{RESET}")
                flags = ''
                if row.get('inactive'):
                    flags += f" {FG['red']}[inactive]{RESET}"
                if row.get('sysop_only'):
                    flags += f" {FG['mag']}[sysop]{RESET}"
                n_col = FG['wht'] if not selected else ''
                return (f"  {FG['yel']}{idx+1:>3}{RESET}  "
                        f"{n_col}{row['name'][:_name_w]:<{_name_w}}{RESET} "
                        f"{FG['grn']}{row['cnt']:>7}{RESET}{flags}")

            def render_hint_files(sel, total):
                return (f"  {FG['cyan']}{sel+1}/{total}{RESET}  "
                        f"{FG['cyan']}Up/Dn PgUp/PgDn{RESET}=scroll  "
                        f"{FG['cyan']}Enter{RESET}=open  "
                        f"{FG['cyan']}A{RESET}=all files  "
                        f"{FG['cyan']}Q{RESET}=back")

            result = await self._rss_lightbar(
                lb_rows, render_header_files, render_row_files, render_hint_files)

            if result[0] == 'quit':
                return
            elif result[0] == 'enter':
                row = lb_rows[result[1]]
                if row.get('is_cat_group'):
                    await self._file_area_category_browse(
                        row['name'], row['cat_areas'],
                        uploads_dir, web_base, protos)
                    continue
                if row.get('is_top'):
                    area_filter, area_name, area_id, can_up, stor = \
                        'top', 'General / Top-level', None, True, ''
                else:
                    area_filter, area_name, area_id, can_up, stor = \
                        'area', row['name'], row['id'], row['can_upload'], row['storage_path']
            elif result[0] == 'key' and result[1] == 'A':
                area_filter, area_name, area_id, can_up, stor = \
                    'all', 'All Files', None, False, ''
            else:
                continue

            await self._file_area_browse(
                area_id, area_name, area_filter,
                can_up, uploads_dir, web_base, protos, stor)

    async def _file_area_category_browse(self, cat_label, cat_areas,
                                         uploads_dir, web_base, protos):
        """Second-level lightbar for a single as_submenu=True file-area
        category -- same shape as list_files()'s own top-level lightbar,
        scoped to just this category's areas. 'B'/quit returns to the
        top-level area list (handled for free: this is a plain call from
        list_files()'s own while loop, so returning here just lets that
        loop redraw the top-level list again, same convention
        _file_area_browse() already uses for its own drill-down)."""
        from .ansi_ui import FG, RESET, BOLD, ui_width as _ui_width, banner

        while True:
            _w = _ui_width(self.session)
            _name_w = max(30, _w - 26)

            async def render_header_cat():
                await self.session.write(banner(f'File Library - {cat_label}', _w))
                await self.session.write(
                    f"  {FG['cyan']}{BOLD}"
                    f"{'#':>3}  {'Name':<{_name_w}} {'Files':>7}{RESET}\r\n"
                    f"  {FG['gry']}{'─' * max(50, _w - 4)}{RESET}\r\n")

            def render_row_cat(idx, row, selected):
                flags = ''
                if row.get('inactive'):
                    flags += f" {FG['red']}[inactive]{RESET}"
                if row.get('sysop_only'):
                    flags += f" {FG['mag']}[sysop]{RESET}"
                n_col = FG['wht'] if not selected else ''
                return (f"  {FG['yel']}{idx+1:>3}{RESET}  "
                        f"{n_col}{row['name'][:_name_w]:<{_name_w}}{RESET} "
                        f"{FG['grn']}{row['cnt']:>7}{RESET}{flags}")

            def render_hint_cat(sel, total):
                return (f"  {FG['cyan']}{sel+1}/{total}{RESET}  "
                        f"{FG['cyan']}Up/Dn PgUp/PgDn{RESET}=scroll  "
                        f"{FG['cyan']}Enter{RESET}=open  "
                        f"{FG['cyan']}Q{RESET}=back")

            result = await self._rss_lightbar(
                cat_areas, render_header_cat, render_row_cat, render_hint_cat)

            if result[0] == 'quit':
                return
            elif result[0] == 'enter':
                row = cat_areas[result[1]]
                await self._file_area_browse(
                    row['id'], row['name'], 'area',
                    row['can_upload'], uploads_dir, web_base, protos,
                    row['storage_path'])
            else:
                continue

    async def _file_area_browse(self, area_id, area_name, area_filter,
                                can_upload, uploads_dir, web_base, protos,
                                storage_path=''):
        """Scrollable lightbar file browser (converted from the old
        N=Next/P=Prev + type-a-number pager at Jerry's request,
        2026-09-29 -- matches the file AREA picker, which already used
        _rss_lightbar). Reads disk (storage_path) when available, falls
        back to FileUpload+TicFile DB tables otherwise.

        Enter downloads the highlighted file; V shows its extended
        description (same _view_file_desc() as before); Space toggles
        it into/out of a batch-download set (kept in `batch_set`,
        keyed by each file's own `path`, which is unique across every
        f_list-building branch below); B downloads everything currently
        marked (_batch_download() already existed -- this was never
        about building batch download, just replacing how you select
        files for it). U still uploads, same as before.
        """
        from anetbbs.models import db, FileUpload, TicFile, User, FileArea
        from .ansi_ui import FG, RESET, BOLD, ui_width, banner
        app = _app()
        batch_set = set()
        sel = 0
        search_term = None

        while True:
            _w = ui_width(self.session)
            _name_w = max(24, _w - 44)
            prescanned = None
            if area_filter == 'area' and storage_path:
                # Read the same local listing snapshot as the web file
                # pages; the NAS scan runs in the background. A first visit
                # may wait briefly for it, so stay off the event loop.
                def _scan():
                    from anetbbs.web.file_areas import terminal_area_listing
                    with app.app_context():
                        return terminal_area_listing(area_id, self.session.user)
                try:
                    prescanned = await asyncio.to_thread(_scan)
                except Exception as error:
                    from .file_ingest import UploadError
                    if not isinstance(error, UploadError):
                        raise
                    await self.session.write(
                        f"\r\n{FG['red']}{_strip_untrusted(error.message)}{RESET}\r\n")
                    await self.session.read_line('Press Enter...')
                    return
            with app.app_context():
                f_list = []
                actor = db.session.get(User, self.session.user.get('id'), populate_existing=True)
                if (actor is None or not actor.is_active or actor.is_locked
                        or (actor.access_flags and actor.access_flags.no_files)):
                    return
                if area_filter == 'area':
                    from .access_control import evaluate_access
                    current_area = db.session.get(FileArea, area_id, populate_existing=True)
                    if (current_area is None or (not current_area.is_active and not actor.is_admin)
                            or not evaluate_access(actor, current_area.min_access_level,
                                is_sysop_only=current_area.is_sysop_only, bypass_admin=True)):
                        return

                if area_filter == 'area' and storage_path and prescanned is not None:
                    # Primary path: read files from disk (matches web view)
                    area_obj = FileArea.query.get(area_id)
                    if area_obj:
                        disk_files = prescanned
                        # Who it came from, as the database fallback below
                        # shows it: the uploader, or a file echo's origin.
                        # This listing used to guess 'FidoNet' for any file
                        # with a description, so a caller's own terminal
                        # upload was credited to FidoNet.
                        names = [df['name'] for df in disk_files]
                        source = {}
                        if names:
                            for t in (TicFile.query
                                      .filter(TicFile.file_area_id == area_id,
                                              TicFile.status == 'filed',
                                              TicFile.filename.in_(names))):
                                source[t.filename] = t.origin or t.from_address or 'FidoNet'
                            for f, uname in (db.session.query(FileUpload, User.username)
                                             .outerjoin(User, User.id == FileUpload.uploader_id)
                                             .filter(FileUpload.file_area_id == area_id,
                                                     FileUpload.filename.in_(names))
                                             .order_by(FileUpload.id)):
                                source[f.filename] = uname or '?'
                        for df in disk_files:
                            full_desc = strip_ctrla(df.get('description') or '').strip()
                            f_list.append({
                                'upload_id': None,
                                'tic_id':    None,
                                'name': df['name'],
                                'size': df['size'],
                                'who':  source.get(df['name'], 'sysop'),
                                'desc': full_desc.split('\n')[0][:60],
                                'desc_full': full_desc,
                                'path': os.path.join(area_obj.storage_path, df['name']),
                                'date': df.get('mtime'),
                                'area_id_for_web': area_id,
                            })
                        # Sort newest-modified first
                        f_list.sort(
                            key=lambda x: x['date'] or datetime.min, reverse=True)
                else:
                    # Fallback: DB-based (FileUpload + TicFile)
                    uq = FileUpload.query.filter(FileUpload.is_public.isnot(False))
                    if area_filter == 'area':
                        uq = uq.filter(FileUpload.file_area_id == area_id)
                    elif area_filter == 'top':
                        uq = uq.filter(FileUpload.file_area_id.is_(None))
                    uploads = uq.order_by(FileUpload.id.desc()).all()

                    tq = TicFile.query.filter_by(status='filed')
                    if area_filter == 'area':
                        tq = tq.filter_by(file_area_id=area_id)
                    elif area_filter == 'top':
                        tq = tq.filter_by(file_area_id=None)
                    tics = tq.order_by(TicFile.received_at.desc()).all()

                    for f in uploads:
                        u = User.query.get(f.uploader_id or 0)
                        full_d = strip_ctrla(f.description or '').strip()
                        f_list.append({
                            'upload_id': f.id,
                            'tic_id':    None,
                            'name': (f.original_filename or f.filename or '?'),
                            'size': f.file_size or 0,
                            'who':  u.username if u else '?',
                            'desc': full_d.split('\n')[0][:60],
                            'desc_full': full_d,
                            'path': (f.file_path or
                                     os.path.join(uploads_dir, f.filename)),
                            'date': f.created_at,
                            'area_id_for_web': None,
                        })
                    for t in tics:
                        full_d = strip_ctrla(t.description or '').strip()
                        f_list.append({
                            'upload_id': t.file_upload_id,
                            'tic_id':    t.id,
                            'name': t.filename or '?',
                            'size': t.size_bytes or 0,
                            'who':  t.origin or t.from_address or 'FidoNet',
                            'desc': full_d.split('\n')[0][:60],
                            'desc_full': full_d,
                            'path': t.stored_path or '',
                            'date': t.received_at,
                            'area_id_for_web': None,
                        })
                    f_list.sort(
                        key=lambda x: x['date'] or datetime.min, reverse=True)

                total = len(f_list)

                # File search (Jerry, live 80x24 test 2026-09-29: "we need
                # to add a search for file areas too. search for a filename
                # and search for text in description") -- one term matched
                # against either field, same either-match convention as
                # search_messages().
                if search_term:
                    st = search_term.lower()
                    f_list = [
                        f for f in f_list
                        if st in f['name'].lower()
                        or st in (f.get('desc_full') or f.get('desc') or '').lower()
                    ]

            # An empty area still needs to offer Upload (and Back) --
            # _rss_lightbar() itself auto-quits on an empty row list, so
            # handle this case before ever calling it.
            if not f_list:
                await self.session.write('\x1b[2J\x1b[H')
                await self.session.write(banner(area_name, _w))
                if search_term:
                    await self.session.write(
                        f"  {FG['gry']}No files match \"{search_term}\".{RESET}\r\n\r\n")
                    ans = (await self.session.read_line(
                        f"  {FG['cyan']}F{RESET}=New search  "
                        f"{FG['cyan']}C{RESET}=Clear search  "
                        f"{FG['cyan']}Q{RESET}=Back: ") or '').strip().upper()
                    if ans == 'F':
                        search_term = (await self.session.read_line(
                            "  Search filename/description: ") or '').strip() or None
                        continue
                    if ans == 'C':
                        search_term = None
                        continue
                    return
                await self.session.write(
                    f"  {FG['gry']}(no files here yet){RESET}\r\n\r\n")
                if can_upload and protos:
                    ans = (await self.session.read_line(
                        f"  {FG['cyan']}U{RESET}=Upload  "
                        f"{FG['cyan']}Q{RESET}=Back: ") or '').strip().upper()
                    if ans == 'U':
                        await self._upload_terminal_file(
                            area_id, uploads_dir, protos, storage_path)
                        continue
                else:
                    await self.session.read_line(
                        f"  {FG['cyan']}Press Enter to go back...{RESET}")
                return

            async def render_header():
                await self.session.write(banner(area_name, _w))
                if search_term:
                    _n = len(f_list)
                    await self.session.write(
                        f"  {FG['gry']}Search: \"{search_term}\" "
                        f"({_n} of {total} match{'es' if _n != 1 else ''}, "
                        f"C=clear){RESET}\r\n")
                await self.session.write(
                    f"  {FG['cyan']}{BOLD}{'':4}{'Name':<{_name_w}}  "
                    f"{'Size':>10}  {'Source':<12}{RESET}\r\n"
                    f"  {FG['gry']}{'─' * max(72, _w - 4)}{RESET}\r\n")

            def render_row(idx, f, selected):
                marked = f['path'] in batch_set
                sz = (f"{f['size']:>10,}" if isinstance(f['size'], int)
                      else f"{str(f['size']):>10}")
                src = ('FTN' if f['tic_id'] else f['who'][:10])
                if selected:
                    # _rss_lightbar's reverse-video SEL wrapper doesn't
                    # render visibly on the user's real terminal client
                    # (SyncTERM), confirmed live through two prior failed
                    # fix attempts on the tagline picker (see
                    # _maybe_prompt_tagline's render_row for the full
                    # history) -- same root cause Jerry hit here ("you
                    # cannot see the words when the highlighted section
                    # is over the text"). Cancel SEL and draw a plain,
                    # single bright marker instead of depending on
                    # reverse-video working at all.
                    mark = '[x]' if marked else '[ ]'
                    text = (f"{mark} {f['name'][:_name_w]:<{_name_w}} "
                            f"{sz}  {src:<12}")
                    return f"\x1b[0m{FG['yel']}> {text}{RESET}"
                mark = f"{FG['grn']}[x]{RESET}" if marked else '[ ]'
                return (f"  {mark} "
                        f"{FG['wht']}{f['name'][:_name_w]:<{_name_w}}{RESET} "
                        f"{FG['gry']}{sz}  {src:<12}{RESET}")

            def render_hint(s, tot):
                # `tot` (== len(f_list)) already equals what a separate
                # "(N total)" would have said -- that was a literal
                # duplicate, e.g. "28/28 (28 total)". Dropping it also
                # buys back the room this hint line was overflowing 80
                # cols by (Jerry, live 80x24 test: "U=Uplo"/"ad" split
                # mid-word by the terminal's own auto-wrap).
                parts = [f"{s+1}/{tot}", "Up/Dn=Move", "Enter=DL",
                         "V=Info", "Space=Mark", "F=Search"]
                if batch_set:
                    parts.append(f"B=Batch({len(batch_set)})")
                if can_upload and protos:
                    parts.append("U=Upload")
                parts.append("Q=Back")
                # Fit explicitly to the real terminal width instead of
                # trusting its own auto-wrap, which breaks wherever it
                # lands rather than at a word boundary. Drop the least-
                # essential hints first if still too wide.
                for label in ("Up/Dn=Move", "V=Info", "Enter=DL"):
                    if len('  '.join(parts)) <= _w:
                        break
                    if label in parts:
                        parts.remove(label)
                return '  '.join(f"{FG['cyan']}{p}{RESET}" for p in parts)

            result = await self._rss_lightbar(
                f_list, render_header, render_row, render_hint,
                initial_sel=min(sel, len(f_list) - 1))

            if result[0] == 'quit':
                return
            elif result[0] == 'enter':
                sel = result[1]
                await self._download_file(f_list[sel], web_base, protos)
            else:
                key, sel = result[1], result[2]
                if key == 'V':
                    await self._view_file_desc(f_list[sel])
                elif key == ' ':
                    path = f_list[sel]['path']
                    if path in batch_set:
                        batch_set.discard(path)
                    else:
                        batch_set.add(path)
                elif key == 'B':
                    if batch_set:
                        batch = [f for f in f_list if f['path'] in batch_set]
                        await self._batch_download(batch, web_base, protos)
                        batch_set.clear()
                    else:
                        await self.session.write(
                            f"\r\n{FG['red']}No files marked -- press "
                            f"Space to mark files first.{RESET}\r\n")
                        await self.session.read_line("Press Enter...")
                elif key == 'U' and can_upload and protos:
                    await self._upload_terminal_file(
                        area_id, uploads_dir, protos, storage_path)
                elif key == 'F':
                    search_term = (await self.session.read_line(
                        "\r\n  Search filename/description "
                        "(blank=clear): ") or '').strip() or None
                    sel = 0
                elif key == 'C' and search_term:
                    search_term = None
                    sel = 0

    async def _view_file_desc(self, f):
        """Show extended description for a file, with word-wrap."""
        from .ansi_ui import FG, RESET, BOLD, ui_width
        name  = f['name']
        size  = f['size']
        desc  = f.get('desc_full') or f.get('desc') or ''
        date  = f.get('date')
        _w    = ui_width(self.session)

        await self.session.write('\x1b[2J\x1b[H')
        await self.session.write(
            f"{FG['cyan']}{BOLD}"
            f"{'─'*_w}\r\n"
            f" {name[:max(40, _w - 2)]}\r\n"
            f"{'─'*_w}{RESET}\r\n\r\n")

        sz_str = f"{size:,}" if isinstance(size, int) else str(size)
        await self.session.write(
            f"  {FG['yel']}Size:{RESET} {FG['wht']}{sz_str} bytes{RESET}\r\n")
        if date and hasattr(date, 'strftime'):
            await self.session.write(
                f"  {FG['yel']}Date:{RESET} "
                f"{FG['wht']}{fmt_eastern(date, '%Y-%m-%d')}{RESET}\r\n")

        if desc:
            await self.session.write('\r\n')
            for line in desc.split('\n'):
                # Lines with ESC sequences are ANSI art — pass through as-is
                if '\x1b' in line:
                    await self.session.write(f"  {line}\r\n")
                    continue
                line = line.rstrip()
                if not line:
                    await self.session.write('\r\n')
                    continue
                # Word-wrap plain text at 76 chars
                while len(line) > 76:
                    split = line.rfind(' ', 0, 76)
                    if split == -1:
                        split = 76
                    await self.session.write(f"  {line[:split]}\r\n")
                    line = line[split:].lstrip()
                if line:
                    await self.session.write(f"  {line}\r\n")
        else:
            await self.session.write(
                f"\r\n  {FG['gry']}(no description available){RESET}\r\n")

        await self.session.read_line(f"\r\n{FG['cyan']}Press Enter...{RESET}")

    @asynccontextmanager
    async def _file_download_snapshot(self, file):
        """Async wrapper: the snapshot (locks, checks, link/copy) runs in a
        worker thread so a large file or a held area lock never stalls
        every other session on this process's event loop."""
        private, directory, size = await asyncio.to_thread(
            self._prepare_download_snapshot, file)
        try:
            yield private, size
        finally:
            await asyncio.to_thread(_remove_download_snapshot, private, directory)

    def _prepare_download_snapshot(self, file):
        """Open a coherent private snapshot before an asynchronous transfer.

        A synchronous publication lock must not survive an ``await`` in
        the terminal's asyncio loop. Copy under that lock, then release it
        before sending; withdrawal cannot expose an uncommitted binary or
        deadlock a slow transfer. Like an already opened HTTP response,
        this admitted transfer can finish after a later withdrawal.
        """
        import shutil
        import tempfile
        from ..models import db, FileArea, FileUpload, TicFile, User
        from .access_control import evaluate_access
        from .file_ingest import (_publication_lock, _private_directory,
                                  _target_directory, private_upload_path, UploadError)
        from .file_quota import check_quota
        private = directory = None
        try:
            with _app().app_context():
                source = file.get('path') or ''
                public_dir = os.path.dirname(os.path.realpath(source))
                with _publication_lock(public_dir):
                    user = db.session.get(User, self.session.user.get('id'), populate_existing=True)
                    if (user is None or not user.is_active or user.is_locked
                            or (user.access_flags and user.access_flags.no_files)):
                        raise UploadError('File access is unavailable.', 'files.intake.forbidden', 403)
                    area_id = file.get('area_id_for_web')
                    if file.get('upload_id'):
                        record = db.session.get(FileUpload, file['upload_id'], populate_existing=True)
                        record_path = ((record.file_path or os.path.join(
                            _target_directory(None), record.filename)) if record is not None else '')
                        if (record is None or record.is_public is False
                                or os.path.realpath(record_path) != os.path.realpath(source)):
                            raise UploadError('File is no longer available.', 'files.area.missing', 404)
                        area_id = record.file_area_id
                    elif file.get('tic_id'):
                        tic = db.session.get(TicFile, file['tic_id'], populate_existing=True)
                        if tic is None or tic.status != 'filed' or tic.stored_path != source:
                            raise UploadError('File is no longer available.', 'files.area.missing', 404)
                        area_id = tic.file_area_id
                    area = db.session.get(FileArea, area_id, populate_existing=True) if area_id else None
                    if area_id and (area is None or not area.is_active or not evaluate_access(
                            user, area.min_access_level, is_sysop_only=area.is_sysop_only,
                            bypass_admin=True)):
                        raise UploadError('File access is unavailable.', 'files.intake.forbidden', 403)
                    allowed = {_target_directory(None)}
                    if area is not None and area.storage_path:
                        allowed.add(_target_directory(area))
                    if (not source or public_dir not in allowed or os.path.islink(source)
                            or private_upload_path(source, public_root=public_dir)
                            or not os.path.isfile(source)):
                        raise UploadError('File is no longer available.', 'files.area.missing', 404)
                    size = os.path.getsize(source)
                    ok, message = check_quota(user, size)
                    if not ok:
                        raise UploadError(message, 'files.intake.quota', 429)
                    directory = tempfile.mkdtemp(prefix='.download-', dir=_private_directory())
                    private = os.path.join(directory, _download_name(file.get('name')))
                    try:
                        # A hard link is a coherent snapshot of the same
                        # inode with no copy and no extra disk use.
                        os.link(source, private)
                    except OSError:
                            shutil.copyfile(source, private)
            return private, directory, size
        except BaseException:
            _remove_download_snapshot(private, directory)
            raise

    async def _batch_download(self, files, web_base, protos):
        """Prompt for protocol once, then sequentially send multiple files."""
        from .xfer import send_file
        from .ansi_ui import FG, RESET

        if not protos:
            await self.session.write(
                f"\r\n{FG['red']}No transfer protocols - cannot batch download "
                f"({_xfer_hint()}).{RESET}\r\n")
            await self.session.read_line("Press Enter...")
            return

        labels = {'zmodem': 'Z=ZMODEM', 'ymodem': 'Y=YMODEM', 'xmodem': 'X=XMODEM'}
        opts   = [labels[p] for p in protos] + ['Q=Cancel']

        names_str = ', '.join(f['name'] for f in files[:5])
        if len(files) > 5:
            names_str += f' (+{len(files)-5} more)'

        await self.session.write(
            f"\r\n{FG['cyan']}Batch download: {FG['wht']}{names_str}{RESET}\r\n")

        proto_choice = (await self.session.read_line(
            f"{FG['cyan']}Protocol [{' '.join(opts)}]:{RESET} ")
                        or '').strip().upper()

        proto_map = {'Z': 'zmodem', 'Y': 'ymodem', 'X': 'xmodem'}
        if proto_choice == 'Q' or not proto_choice:
            return
        protocol = proto_map.get(proto_choice)
        if not protocol or protocol not in protos:
            await self.session.write(f"{FG['red']}Unknown protocol.{RESET}\r\n")
            return

        from .file_quota import check_quota, consume_quota

        for idx, f in enumerate(files, 1):
            fpath = f['path']
            name  = f['name']
            size  = f['size'] if isinstance(f.get('size'), int) else 0
            if not fpath or not os.path.isfile(fpath):
                await self.session.write(
                    f"  {FG['red']}[{idx}/{len(files)}] {name}: "
                    f"file not on disk - skipped{RESET}\r\n")
                continue

            # Daily download quota (FR: Firehawke, 2026-07-24) -- checked
            # per file since usage accumulates across the batch. Once
            # exceeded, every remaining file would also fail, so stop
            # the batch here rather than check-and-skip each one. Wrapped
            # in app_context() like every other DB-touching block here.
            with _app().app_context():
                quota_ok, quota_msg = check_quota(self.session.user, size)
            if not quota_ok:
                await self.session.write(
                    f"\r\n{FG['red']}{quota_msg}{RESET}\r\n"
                    f"{FG['red']}Stopping batch -- "
                    f"{len(files) - idx + 1} file(s) not sent.{RESET}\r\n")
                break

            await self.session.write(
                f"\r\n{FG['grn']}[{idx}/{len(files)}] Sending {name} ...{RESET}\r\n"
                f"Begin your terminal's {FG['wht']}receive{RESET} now.\r\n\r\n")
            await asyncio.sleep(1)
            try:
                async with self._file_download_snapshot(f) as (snapshot, size):
                    ok = await send_file(self.session, snapshot, protocol)
            except Exception as exc:
                logger.exception('batch send_file failed for %s: %s', fpath, exc)
                ok = False

            if ok:
                await self.session.write(
                    f"\r\n{FG['grn']}[OK] {name}{RESET}\r\n")
                with _app().app_context():
                    consume_quota(self.session.user, size)
            else:
                await self.session.write(
                    f"\r\n{FG['red']}[FAILED] {name}{RESET}\r\n")

        # Drain any residual binary from the terminal
        try:
            while True:
                chunk = await asyncio.wait_for(
                    self.session.reader.read(4096), timeout=0.3)
                if not chunk:
                    break
        except (asyncio.TimeoutError, Exception):
            pass
        await self.session.read_line(f"\r\n{FG['cyan']}Batch complete. Press Enter...{RESET}")

    async def _download_file(self, f, web_base, protos):
        """Offer ZMODEM/YMODEM/XMODEM or web URL for one file."""
        from .xfer import send_file
        from .ansi_ui import FG, RESET, BOLD
        name  = f['name']
        size  = f['size']
        fpath = f['path']
        web_id = f.get('upload_id')
        web_area_id = f.get('area_id_for_web')

        # Build web URL: storage_path files served at /file-areas/<id>/<name>,
        # FileUpload records served at /files/download/<id>
        if web_area_id:
            web_url = f"{web_base}/file-areas/{web_area_id}/{name}"
        elif web_id:
            web_url = f"{web_base}/files/download/{web_id}"
        else:
            web_url = None

        sz_str = f"{size:,}" if isinstance(size, int) else str(size)
        await self.session.write(
            f"\r\n{FG['wht']}{BOLD}{name}{RESET}  "
            f"{FG['gry']}({sz_str} bytes){RESET}\r\n")

        # No lrzsz - web URL only
        if not protos:
            if web_url:
                await self.session.write(
                    f"\r\n{FG['yel']}No terminal transfer protocols. Web URL:{RESET}\r\n"
                    f"  {web_url}\r\n")
            else:
                await self.session.write(
                    f"\r\n{FG['red']}No transfer protocols "
                    f"({_xfer_hint()}) and no web URL for this file.{RESET}\r\n")
            await self.session.read_line("\r\nPress Enter...")
            return

        # File not on disk - fall back gracefully
        if not fpath or not os.path.isfile(fpath):
            if web_url:
                await self.session.write(
                    f"\r\n{FG['yel']}File not on disk. Web URL:{RESET}\r\n"
                    f"  {web_url}\r\n")
            else:
                await self.session.write(
                    f"\r\n{FG['red']}File not found on server disk.{RESET}\r\n")
            await self.session.read_line("\r\nPress Enter...")
            return

        labels = {'zmodem': 'Z=ZMODEM', 'ymodem': 'Y=YMODEM', 'xmodem': 'X=XMODEM'}
        opts = [labels[p] for p in protos]
        if web_url:
            opts.append("W=Web URL")
        opts.append("Q=Cancel")

        proto_choice = (await self.session.read_line(
            f"{FG['cyan']}Protocol [{' '.join(opts)}]:{RESET} ")
                        or '').strip().upper()

        proto_map = {'Z': 'zmodem', 'Y': 'ymodem', 'X': 'xmodem'}
        if proto_choice == 'Q' or not proto_choice:
            return
        if proto_choice == 'W' and web_url:
            await self.session.write(
                f"\r\n{FG['yel']}Web URL:{RESET}\r\n  {web_url}\r\n")
            await self.session.read_line("\r\nPress Enter...")
            return

        protocol = proto_map.get(proto_choice)
        if not protocol or protocol not in protos:
            await self.session.write(
                f"{FG['red']}Unknown protocol choice.{RESET}\r\n")
            return

        # Daily download quota (FR: Firehawke, 2026-07-24) -- see
        # features/file_quota.py. Checked here, right before the actual
        # transfer starts, not earlier -- the W=Web URL branch above
        # re-enters the web download route, which enforces its own
        # check independently, so gating it again here would be a
        # false-negative source (double-counting) rather than a gap.
        # Wrapped in app_context() like every other DB-touching block in
        # this method (no ambient context here).
        from .file_quota import check_quota, consume_quota
        quota_size = size if isinstance(size, int) else 0
        with _app().app_context():
            quota_ok, quota_msg = check_quota(self.session.user, quota_size)
        if not quota_ok:
            await self.session.write(f"\r\n{FG['red']}{quota_msg}{RESET}\r\n")
            await self.session.read_line("\r\nPress Enter...")
            return

        # Real gap found live (2026-09-29, building anetbbs-monitor's stats
        # panel): 'file_download' is listed in UserActivity's own docstring
        # as a common activity_type value but was never actually written
        # anywhere. Logged here (transfer about to start), matching the
        # web download routes' own "count before serving" convention
        # (file_areas.py's own comment: right so the count is correct
        # even if the caller aborts mid-transfer), not gated on the
        # eventual `ok` result below.
        #
        # A second real gap found live (broader logging audit, 2026-10-26):
        # this originally inserted the UserActivity row directly instead
        # of going through session._log_activity() -- which meant it
        # never got caller_log_id set, so the row was written (stats
        # counts were right) but never showed up in the admin caller-log
        # drill-down ("click a caller, see what they did"). Routing
        # through _log_activity() here gets caller_log_id/ip_address for
        # free, the same as every other terminal-side activity event.
        self.session._log_activity('file_download', f'{name} via {protocol}')

        await self.session.write(
            f"\r\n{FG['grn']}Starting {protocol.upper()} send of {name} ...{RESET}\r\n"
            f"Begin your terminal's {FG['wht']}receive{RESET} now.\r\n\r\n")
        await asyncio.sleep(1)

        try:
            async with self._file_download_snapshot(f) as (snapshot, quota_size):
                ok = await send_file(self.session, snapshot, protocol)
        except Exception as exc:
            logger.exception('send_file failed for %s: %s', fpath, exc)
            ok = False
        if ok and quota_size:
            with _app().app_context():
                consume_quota(self.session.user, quota_size)

        if ok:
            await self.session.write(
                f"\r\n\r\n{FG['grn']}[Transfer complete: {name}]{RESET}\r\n")
        else:
            await self.session.write(
                f"\r\n\r\n{FG['red']}[Transfer failed or cancelled.]{RESET}\r\n")
        # Drain any binary garbage the terminal sent during the failed
        # transfer before returning to the menu loop.
        try:
            while True:
                chunk = await asyncio.wait_for(
                    self.session.reader.read(4096), timeout=0.3)
                if not chunk:
                    break
        except (asyncio.TimeoutError, Exception):
            pass
        await self.session.read_line("Press Enter...")

    async def _upload_terminal_file(self, area_id, uploads_dir, protos,
                                    storage_path=''):
        """Receive privately, then apply the web library's ingestion policy.

        The directory arguments are retained for the terminal caller's API,
        but are not authority to publish: current area configuration and user
        permissions are reloaded before receive and again at ingestion.
        recv_file() uses its own private mkdtemp directory; no receive writes
        into an area's browsable storage_path.
        """
        app = _app()
        from anetbbs.models import db, FileArea
        from .file_ingest import UploadError, authorize_upload, submit_upload
        from .xfer import recv_file
        from werkzeug.datastructures import FileStorage
        from werkzeug.utils import secure_filename

        def selected_area():
            if area_id is None:
                return None
            area = db.session.get(FileArea, area_id)
            if area is None:
                raise UploadError('That file area no longer exists.',
                                  key='files.area_missing', status=403)
            return area

        async def show_error(error):
            message = error.message
            await self.session.write('\r\n' + _strip_untrusted(message) + '\r\n')

        # Deny before the transfer program can create any received files.
        # Check the password separately, only after the account/area gates.
        try:
            with app.app_context():
                area = selected_area()
                authorize_upload(self.session.user, area, check_password=False)
                password_needed = bool(area and area.password)
            password = None
            if password_needed:
                password = await self.session.read_line('Area password: ')
            with app.app_context():
                authorize_upload(self.session.user, selected_area(),
                                 password=password)
        except UploadError as error:
            await show_error(error)
            return

        labels = {'zmodem': 'Z=ZMODEM', 'ymodem': 'Y=YMODEM', 'xmodem': 'X=XMODEM'}
        opts = [labels[p] for p in protos] + ['Q=Cancel']
        proto_choice = (await self.session.read_line(
            f"\r\nUpload protocol [{' '.join(opts)}]: ") or '').strip().upper()
        if proto_choice == 'Q' or not proto_choice:
            return
        protocol = {'Z': 'zmodem', 'Y': 'ymodem', 'X': 'xmodem'}.get(proto_choice)
        if not protocol or protocol not in protos:
            await self.session.write('\r\nUnknown protocol.\r\n')
            return
        xmodem_name = ''
        if protocol == 'xmodem':
            # XMODEM sends no file name; ask for the one to save as.
            xmodem_name = secure_filename((await self.session.read_line(
                'File name to save as: ') or '').strip())
            if not xmodem_name:
                await self.session.write('\r\nA file name is needed for XMODEM.\r\n')
                return
        description = (await self.session.read_line(
            'Description (optional, blank to skip): ') or '').strip()
        await self.session.write(
            f"\r\nReady for {protocol.upper()} receive.\r\n"
            f"Begin your terminal's send now.\r\n\r\n")
        await asyncio.sleep(1)
        received = (await recv_file(self.session, protocol, filename=xmodem_name)
                    if xmodem_name else await recv_file(self.session, protocol))
        if not received:
            await self.session.write('\r\n[Upload failed or no file received.]\r\n')
            await self.session.read_line('Press Enter...')
            return

        saved = []
        try:
            for raw_name, temp_path in received:
                # The transfer client's filename must never become terminal chrome.
                name = secure_filename(raw_name) or 'upload.bin'
                try:
                    if os.path.islink(temp_path):
                        raise UploadError('Invalid upload file.',
                                          key='files.area.invalid_filename', status=400)
                    def ingest(temp_path=temp_path, name=name):
                        # Scan (clamscan can take tens of seconds), copy and
                        # fsync in a worker thread, never on the event loop
                        # every other session on this process shares.
                        with open(temp_path, 'rb') as source, app.app_context():
                            return submit_upload(
                                FileStorage(stream=source, filename=name),
                                self.session.user, selected_area(),
                                description=description, password=password)
                    result = await asyncio.to_thread(ingest)
                    if result.pending:
                        await self.session.write(
                            f'\r\n{name} uploaded -- pending sysop approval.\r\n')
                    else:
                        saved.append(name)
                except UploadError as error:
                    await show_error(error)
                except Exception:
                    logger.exception('Terminal file ingestion failed for %r', name)
                    await self.session.write('\r\nUpload failed; no file was published.\r\n')
        finally:
            # Each source is owned by the private receive operation. Unlink
            # only those files, then remove a receive directory only if empty.
            for _raw_name, temp_path in received:
                try:
                    os.remove(temp_path)
                except OSError:
                    pass
                try:
                    os.rmdir(os.path.dirname(temp_path))
                except OSError:
                    pass
        if saved:
            await self.session.write(f"\r\n[Uploaded: {', '.join(saved)}]\r\n")
        await self.session.read_line('Press Enter...')

    # ------------------------------------------------------------------
    # User profile
    # ------------------------------------------------------------------

    # ------------------------------------------------------------------
    # RSS News Reader
    # ------------------------------------------------------------------

    # ── RSS lightbar helper ──────────────────────────────────────────
    # Layout on a 24-row × 80-col terminal:
    #   Row 1     : blank (before banner)
    #   Rows 2-4  : banner (3 rows)
    #   Row 5     : column header
    #   Row 6     : separator
    #   Rows 7-21 : up to 15 list items (lightbar scrolls inside this window)
    #   Row 22    : separator
    #   Row 23    : status + key hints
    #   Row 24    : cursor (kept blank)
    _LB_START   = 7    # first item row
    _LB_VISIBLE = 15   # item rows
    _LB_SEP_ROW = 22
    _LB_HINT_ROW= 23

    async def _rss_lightbar(self, rows, render_header, render_row, render_hint,
                             initial_sel=0):
        """Generic arrow-key lightbar selector for RSS lists.

        render_header()          — async: writes banner + column-header lines
                                   (cursor ends at row _LB_START after call)
        render_row(idx, row, sel)— sync: returns a formatted string
        render_hint(sel, total)  — sync: returns the status+hints string
        Returns ('enter', idx) | ('key', char) | ('quit',)
        """
        from .ansi_ui import FG, ui_width

        if not rows:
            return ('quit',)

        SEL   = '\x1b[7m\x1b[1m'   # reverse + bold
        NORM  = '\x1b[0m'
        EOL   = '\x1b[K'

        def _at(r):
            return f'\x1b[{r};1H'

        def _render(idx, row, selected):
            base = render_row(idx, row, selected)
            return (f'{SEL}{base}{NORM}{EOL}' if selected
                    else f'{NORM}{base}{EOL}')

        sel    = min(initial_sel, len(rows) - 1)
        scroll = max(0, sel - self._LB_VISIBLE + 1)

        async def _draw_full():
            await self.session.write('\x1b[2J\x1b[H')
            await render_header()
            # Items
            for i in range(self._LB_VISIBLE):
                idx = scroll + i
                row_txt = (_render(idx, rows[idx], idx == sel)
                           if idx < len(rows) else EOL)
                await self.session.write(f'{_at(self._LB_START + i)}{row_txt}')
            # Separator + hint
            _sw = ui_width(self.session)
            await self.session.write(
                f'{_at(self._LB_SEP_ROW)}{FG["gry"]}{"─" * _sw}{NORM}{EOL}')
            hint = render_hint(sel, len(rows))
            await self.session.write(f'{_at(self._LB_HINT_ROW)}{hint}{EOL}')
            # Hide cursor at a safe spot
            await self.session.write('\x1b[24;1H')

        async def _draw_row(idx):
            if scroll <= idx < scroll + self._LB_VISIBLE:
                row_num = self._LB_START + (idx - scroll)
                await self.session.write(
                    f'{_at(row_num)}{_render(idx, rows[idx], idx == sel)}')

        async def _refresh_hint():
            hint = render_hint(sel, len(rows))
            await self.session.write(
                f'{_at(self._LB_HINT_ROW)}{hint}{EOL}\x1b[24;1H')

        await _draw_full()

        while True:
            key = await self.session.read_key_arrow()

            if key == 'UP':
                if sel > 0:
                    old, sel = sel, sel - 1
                    if sel < scroll:
                        scroll = sel
                        await _draw_full()
                    else:
                        await _draw_row(old)
                        await _draw_row(sel)
                        await _refresh_hint()

            elif key == 'DOWN':
                if sel < len(rows) - 1:
                    old, sel = sel, sel + 1
                    if sel >= scroll + self._LB_VISIBLE:
                        scroll = sel - self._LB_VISIBLE + 1
                        await _draw_full()
                    else:
                        await _draw_row(old)
                        await _draw_row(sel)
                        await _refresh_hint()

            elif key == 'PGUP':
                _max_scroll = max(0, len(rows) - self._LB_VISIBLE)
                if scroll > 0:
                    scroll = max(0, scroll - self._LB_VISIBLE)
                    sel = scroll
                    await _draw_full()

            elif key == 'PGDN':
                _max_scroll = max(0, len(rows) - self._LB_VISIBLE)
                if scroll < _max_scroll:
                    scroll = min(_max_scroll, scroll + self._LB_VISIBLE)
                    sel = scroll
                    await _draw_full()

            elif key == 'HOME':
                if sel != 0:
                    sel, scroll = 0, 0
                    await _draw_full()

            elif key == 'END':
                if sel != len(rows) - 1:
                    sel = len(rows) - 1
                    scroll = max(0, len(rows) - self._LB_VISIBLE)
                    await _draw_full()

            elif key == 'ENTER':
                return ('enter', sel)

            elif key in ('Q', 'ESC', 'CTRL_C'):
                return ('quit',)

            else:
                # 3rd element (current selection index) is new -- existing
                # callers only ever index result[0]/result[1], never
                # tuple-unpack a fixed count, so this is backward compatible.
                return ('key', key, sel)

    # ── Generic sysop list+action screen ─────────────────────────────
    async def _sysop_record_list(self, title, fetch_rows, render_row,
                                  render_hint_extra, actions,
                                  empty_msg='Nothing here yet.'):
        """Generic sysop list+action screen built on _rss_lightbar.

        fetch_rows()   — sync, called fresh inside its own app_context
                         every time the list is (re)drawn. Must return a
                         plain list of tuples/dicts, never live ORM rows
                         (they aren't safe to hold across an await).
        render_row(idx, row, selected) — sync, same contract as
                         _rss_lightbar.
        render_hint_extra(sel, total)  — sync, returns the hotkey legend
                         suffix, e.g. "A=approve  X=reject  Enter=edit".
        actions: dict[str, async fn(self, row) -> bool | None], keyed by
                 the same uppercase letters advertised in
                 render_hint_extra, plus the special key 'ENTER' for the
                 Enter action. A handler returning False exits the whole
                 screen; anything else (including None) re-fetches and
                 redraws the list. Row-independent actions (e.g. "N" for
                 new, which doesn't need a selected record) also fire
                 when the list is empty -- their handler is called with
                 row=None, so they must tolerate that.
        """
        from .ansi_ui import banner, FG, RESET, ui_width

        while True:
            rows = fetch_rows()
            if not rows:
                await self.session.write('\x1b[2J\x1b[H')
                await self.session.write(banner(title, ui_width(self.session)))
                await self.session.write(f"  {FG['gry']}{empty_msg}{RESET}\r\n")
                key = (await self.session.read_line(
                    f"  {FG['cyan']}Press Enter, or a hotkey: {RESET}") or '').strip().upper()
                if key and key in actions:
                    cont = await actions[key](self, None)
                    if cont is False:
                        return
                    continue
                return

            async def render_header():
                await self.session.write(banner(title, ui_width(self.session)))

            def render_hint(sel, total):
                return (f"  {FG['cyan']}{sel+1}/{total}{RESET} "
                        f"{FG['cyan']}Up/Dn{RESET}=move  "
                        + render_hint_extra(sel, total))

            result = await self._rss_lightbar(rows, render_header, render_row,
                                              render_hint)

            if result[0] == 'quit':
                return
            elif result[0] == 'enter':
                handler = actions.get('ENTER')
                if handler:
                    cont = await handler(self, rows[result[1]])
                    if cont is False:
                        return
            elif result[0] == 'key':
                k = (result[1] or '').upper()
                handler = actions.get(k)
                if handler:
                    sel_idx = result[2] if len(result) > 2 else 0
                    cont = await handler(self, rows[sel_idx])
                    if cont is False:
                        return

    # ── Generic choice picker ─────────────────────────────────────────
    async def _pick_choice(self, title, choices):
        """Generic lightbar picker over (label, value) tuples.

        Returns (True, value) if something was picked, (False, None) if
        cancelled -- the bool distinguishes "cancelled" from "picked a
        row whose value is legitimately None" (e.g. a 'Default theme'
        choice), which a bare return value can't.
        """
        from .ansi_ui import banner, FG, RESET, ui_width

        async def render_header():
            await self.session.write(banner(title, ui_width(self.session)))

        def render_row(idx, row, selected):
            return f"  {FG['grn']}{row[0]}{RESET}"

        def render_hint(sel, total):
            return (f"  {FG['cyan']}{sel+1}/{total}{RESET} "
                    f"{FG['cyan']}Enter{RESET}=pick  {FG['cyan']}Q{RESET}=cancel")

        result = await self._rss_lightbar(choices, render_header, render_row, render_hint)
        if result[0] == 'enter':
            return True, choices[result[1]][1]
        return False, None

    # ── RSS article pager ────────────────────────────────────────────
    async def _rss_pager(self, lines, header_lines, hint_str):
        """Scrollable text pager. header_lines are fixed; lines scrolls.

        header_lines : list of already-formatted strings for the fixed header
        lines        : list of body text strings (plain, pre-wrapped)
        hint_str     : key-hint footer string
        """
        from .ansi_ui import FG, ui_width

        EOL      = '\x1b[K'
        NORM     = '\x1b[0m'
        hdr_rows = len(header_lines)          # rows consumed by header
        # how many terminal rows remain for body:
        # 24 total − 1 blank − hdr_rows − 1 sep − 1 hint = 21 − hdr_rows
        body_visible = max(4, 21 - hdr_rows)
        body_start   = 2 + hdr_rows           # row 2 = first content row
        body_end_row = body_start + body_visible - 1
        sep_row      = body_end_row + 1
        hint_row     = sep_row + 1

        offset = 0   # index of first visible body line

        async def _draw():
            await self.session.write('\x1b[2J\x1b[H')
            # Fixed header
            for r, hl in enumerate(header_lines, 2):
                await self.session.write(f'\x1b[{r};1H{hl}{EOL}')
            # Body lines
            for i in range(body_visible):
                li = offset + i
                txt = lines[li] if li < len(lines) else ''
                await self.session.write(f'\x1b[{body_start + i};1H  {txt}{EOL}')
            # Separator + hint
            pct = ''
            if lines:
                pct_val = min(100, int((offset + body_visible) * 100 / len(lines)))
                pct = f'{FG["gry"]} {pct_val}%{NORM}'
            await self.session.write(
                f'\x1b[{sep_row};1H{FG["gry"]}{"─" * ui_width(self.session)}{NORM}{EOL}')
            await self.session.write(
                f'\x1b[{hint_row};1H{hint_str}{pct}{EOL}')
            await self.session.write('\x1b[24;1H')

        await _draw()

        while True:
            key = await self.session.read_key_arrow()
            max_offset = max(0, len(lines) - body_visible)

            if key == 'UP':
                if offset > 0:
                    offset -= 1
                    await _draw()
            elif key == 'DOWN':
                if offset < max_offset:
                    offset += 1
                    await _draw()
            elif key == 'PGUP':
                if offset > 0:
                    offset = max(0, offset - body_visible)
                    await _draw()
            elif key == 'PGDN':
                if offset < max_offset:
                    offset = min(max_offset, offset + body_visible)
                    await _draw()
            elif key == 'HOME':
                if offset != 0:
                    offset = 0
                    await _draw()
            elif key == 'END':
                if offset != max_offset:
                    offset = max_offset
                    await _draw()
            elif key in ('Q', 'ENTER', 'CTRL_C'):
                return

    # ── Sixel image rendering ────────────────────────────────────────
    async def _detect_sixel_support(self):
        """General-purpose sixel capability check -- usable by any
        feature, not just RSS. Cached per-session.

        Honors the user's `sixel_mode` profile preference first:
          'forced_off' -> always False, no DA1 round-trip at all.
          'forced_on'  -> always True (if img2sixel is installed --
                          still needed server-side to actually generate
                          sixel data), no DA1 round-trip. Covers
                          terminals that support sixel but don't
                          self-report it via DA1 (e.g. Windows Terminal
                          over SSH).
          'auto' (default) -> DA1 primary device attributes detection:
                          sends ESC [ 0 c and reads the response, which
                          looks like ESC [ ? 65 ; 1 ; 2 ; 4 ; 9 c -- flag
                          4 in the parameter list means sixel is
                          supported.

                          SyncTerm/CTerm is a special case: its DA1
                          reply doesn't use the '?'-prefixed flag list
                          at all. It spells "CTerm" in decimal ASCII
                          instead (CSI = 67;84;101;114;109;rev c), and
                          never reports sixel support there regardless
                          of whether it has it. Per the CTerm manual,
                          you have to detect that signature and then
                          send CTerm's own extended-DA query (CSI < 0 c)
                          to get CSI < 0 ; Ps... c back, where flag 4
                          means pixel/sixel graphics are supported. This
                          is why forcing sixel on/off always worked but
                          auto-detect never did on SyncTerm specifically
                          -- the standard DA1 parse can never see a "4"
                          in a response that's just spelling out a
                          product name.
        """
        if hasattr(self.session, '_sixel_ok'):
            return self.session._sixel_ok
        import shutil as _sh

        uid = (self.session.user or {}).get('id')
        mode = 'auto'
        if uid is not None:
            with _app().app_context():
                from ..models import User
                u = User.query.get(uid)
                if u is not None:
                    mode = u.sixel_mode or 'auto'

        if mode == 'forced_off':
            self.session._sixel_ok = False
            return False
        if mode == 'forced_on':
            self.session._sixel_ok = bool(_sh.which('img2sixel'))
            return self.session._sixel_ok

        # 'auto' -- DA1 detection.
        import re as _re
        # Cheap fast-path: if the tool isn't installed, skip the DA1 round-trip.
        if not _sh.which('img2sixel'):
            self.session._sixel_ok = False
            return False
        # Send DA1 query and read until 'c' or timeout.
        await self.session.write('\x1b[0c')
        resp = await self._read_escape_response(timeout_total=1.5)

        # SyncTerm/CTerm signature: "CSI = 67;84;101;114;109;rev c" is
        # "CTerm" spelled out in decimal ASCII, not a real flag list --
        # follow up with CTerm's own extended-DA query to get a real
        # capability list back.
        if '=67;84;101;114;109' in resp:
            await self.session.write('\x1b[<0c')
            resp = await self._read_escape_response(timeout_total=1.0)

        # Flag 4 = sixel: appears as ;4; or ;4c in the CSI response
        self.session._sixel_ok = bool(_re.search(r'[;?]4[;c]', resp))
        return self.session._sixel_ok

    async def _read_escape_response(self, terminator=b'c', timeout_total=1.5,
                                     timeout_per_read=0.3):
        """Read raw bytes from the session until `terminator` byte or timeout.
        Shared by DA1/CTDA-style device-attributes round trips."""
        import asyncio as _aio
        buf = b''
        try:
            deadline = _aio.get_event_loop().time() + timeout_total
            while _aio.get_event_loop().time() < deadline:
                remaining = deadline - _aio.get_event_loop().time()
                ch = await _aio.wait_for(
                    self.session.reader.read(1), timeout=min(timeout_per_read, remaining))
                if not ch:
                    break
                buf += ch
                if ch == terminator:
                    break
        except Exception:
            pass
        return buf.decode('latin-1', errors='replace')

    async def _rss_render_sixel(self, image_url, width_px=280):
        """Download image_url and emit sixel to terminal. Returns True if OK.

        Real SSRF-hardening gap found in a pre-release security audit:
        image_url comes from an individual RSS item, not the sysop-chosen
        feed source itself -- a subscribed feed's publisher (or anyone
        who compromises it) controls each item's content, including this
        URL. Scheme-restricted to http(s) so a malicious item can't use
        file:// to read local files off the server via urlopen.

        Follow-up found in a later security/performance audit: the
        underlying private/internal-IP SSRF surface that comment
        flagged as a "residual risk noted but not fully closed" is now
        closed too, via the same shared core.net_safety guard used by
        web_terminal.py (round 1's Critical SSRF fix) and the RSS
        feed-URL fetch (round 2, anetbbs/rss/poller.py). This one is
        reachable by ANY regular user, not just admins -- the feed
        itself may be sysop-subscribed, but its ITEMS (and therefore
        this image URL) are entirely publisher-controlled content any
        subscriber ends up rendering.
        """
        import shutil, subprocess, tempfile, os
        from urllib.parse import urlparse as _urlparse
        from ..core.net_safety import resolve_safe_destination as _resolve_safe_dest
        if not shutil.which('img2sixel'):
            return False
        parsed_img_url = _urlparse(image_url)
        if parsed_img_url.scheme not in ('http', 'https'):
            return False
        img_host = parsed_img_url.hostname
        if not img_host:
            return False
        img_port = parsed_img_url.port or (443 if parsed_img_url.scheme == 'https' else 80)
        def _make_sixel():
            # Worker thread, never the event loop every session shares:
            # the DNS lookup, the download (up to 6 s) and img2sixel (up
            # to 10 s) used to freeze every other caller per image.
            _fam, _sockaddr, _ssrf_err = _resolve_safe_dest(img_host, img_port)
            if _ssrf_err:
                return None
            tmp = None
            try:
                ext = image_url.split('?')[0].rsplit('.', 1)[-1].lower()
                if ext not in ('jpg', 'jpeg', 'png', 'gif', 'webp', 'bmp'):
                    ext = 'jpg'
                fd, tmp = tempfile.mkstemp(suffix=f'.{ext}')
                os.close(fd)
                # Audit M-3: pinned, redirect-checked fetch (urlopen followed
                # redirects and re-resolved DNS on its own).
                from ..core.net_safety import safe_http_fetch
                img_bytes, _fetch_err = safe_http_fetch(
                    image_url, timeout=6, max_bytes=1024 * 512)
                if _fetch_err or not img_bytes:
                    return None
                with open(tmp, 'wb') as f:
                    f.write(img_bytes)
                result = subprocess.run(
                    ['img2sixel', '-w', str(width_px), tmp],
                    capture_output=True, timeout=10)
                if result.returncode == 0:
                    return result.stdout
            except Exception:
                pass
            finally:
                if tmp:
                    try:
                        os.unlink(tmp)
                    except Exception:
                        pass
            return None

        try:
            sixel = await asyncio.to_thread(_make_sixel)
        except Exception:
            sixel = None
        if not sixel:
            return False
        await self.session.write(sixel.decode('latin-1', errors='replace'))
        return True

    # ── HTML → plain text for terminal ──────────────────────────────
    @staticmethod
    def _html_to_text(html):
        """Convert HTML to readable plain text (for terminal pager)."""
        from html.parser import HTMLParser

        import re as _re

        BLOCK = {'p', 'div', 'h1', 'h2', 'h3', 'h4', 'h5', 'h6',
                  'blockquote', 'li', 'tr', 'br', 'hr', 'pre', 'article',
                  'section', 'header', 'footer', 'figure', 'figcaption'}
        SKIP  = {'script', 'style', 'nav', 'head', 'noscript', 'svg',
                  'iframe', 'form', 'button', 'input'}

        class _P(HTMLParser):
            def __init__(self):
                super().__init__(convert_charrefs=True)
                self.parts = []
                self._skip = 0
            def handle_starttag(self, tag, attrs):
                if tag in SKIP:
                    self._skip += 1
                elif not self._skip and tag in BLOCK:
                    self.parts.append('\n')
            def handle_endtag(self, tag):
                if tag in SKIP:
                    self._skip = max(0, self._skip - 1)
                elif not self._skip and tag in BLOCK:
                    self.parts.append('\n')
            def handle_data(self, data):
                if not self._skip:
                    self.parts.append(data)

        p = _P()
        p.feed(html)
        text = ''.join(p.parts)
        text = _re.sub(r'\n{3,}', '\n\n', text).strip()
        return text

    # ── RSS main screens ─────────────────────────────────────────────
    async def show_rss(self):
        """RSS feed list with arrow-key lightbar."""
        from anetbbs.models import RssFeed, RssItem, RssReadStatus, db
        from .ansi_ui import banner, FG, RESET, BOLD, ui_width
        from sqlalchemy import func

        uid        = (self.session.user or {}).get('id')
        user_level = int((self.session.user or {}).get('access_level', 10))
        is_admin   = bool((self.session.user or {}).get('is_admin'))

        # Detect sixel support once per session -- honors the user's
        # sixel_mode profile preference (forced_on/forced_off/auto),
        # falling back to DA1 auto-detection for 'auto'. This used to
        # be an unconditional manual Y/N prompt shown every session,
        # which pre-populated the same _sixel_ok cache flag the DA1
        # detector checks first -- meaning the DA1 logic never actually
        # ran in practice. Now it does.
        await self._detect_sixel_support()

        last_sel = 0
        while True:
            with _app().app_context():
                rq = RssFeed.query.filter_by(is_active=True)
                if not is_admin:
                    rq = rq.filter(RssFeed.min_access_level <= user_level)
                feeds = rq.order_by(RssFeed.sort_order, RssFeed.name).all()

                # Aggregated unread counts — two queries instead of N+1
                total_by = dict(db.session.query(
                    RssItem.feed_id, func.count(RssItem.id)
                ).group_by(RssItem.feed_id).all())
                read_by = {}
                if uid:
                    read_by = dict(db.session.query(
                        RssItem.feed_id, func.count(RssReadStatus.id)
                    ).join(RssReadStatus, RssReadStatus.item_id == RssItem.id)
                     .filter(RssReadStatus.user_id == uid)
                     .group_by(RssItem.feed_id).all())

                feed_rows = []
                for f in feeds:
                    tot = total_by.get(f.id, 0)
                    unread = tot - read_by.get(f.id, 0)
                    feed_rows.append((f.id, f.name, f.category or 'general',
                                      tot, unread))

            if not feed_rows:
                await self.session.write('\x1b[2J\x1b[H')
                _w0 = ui_width(self.session)
                await self.session.write(banner('RSS Reader', _w0))
                await self.session.write(
                    f"  {FG['gry']}No feeds configured. Add one at /admin/rss/.{RESET}\r\n")
                await self.session.read_line(f"  {FG['cyan']}Press Enter...{RESET}")
                return

            # Feed name column expands with terminal width.
            # Fixed cols: indent(2)+num(3)+sp(2)+cat(12)+sp(2)+items(7)+sp(2)+unread(8) = 38
            _rss_w   = ui_width(self.session)
            COL_W    = max(32, _rss_w - 38)

            async def render_header_rss():
                _w = ui_width(self.session)
                _cw = max(32, _w - 38)
                await self.session.write(banner('RSS Reader', _w))
                await self.session.write(
                    f"  {FG['cyan']}{BOLD}"
                    f"{'#':>2}  {'Feed':<{_cw}}  {'Category':<10}  "
                    f"{'Items':>5}  {'Unread':>6}{RESET}\r\n"
                    f"  {FG['gry']}{'─' * max(72, _w - 4)}{RESET}\r\n")

            def render_row_rss(idx, row, selected):
                fid, name, cat, tot, unread = row
                u_str = (f"{FG['yel']}{BOLD}{unread:>6}{RESET}"
                         if unread else f"{FG['gry']}{'─':>6}{RESET}")
                n_col = FG['wht'] if not selected else ''
                return (f"  {FG['grn']}{idx+1:>2}{RESET}  "
                        f"{n_col}{name[:COL_W]:<{COL_W}}{RESET}  "
                        f"{FG['gry']}{cat[:10]:<10}{RESET}  "
                        f"{tot:>5}  {u_str}")

            def render_hint_rss(sel, total):
                n = f"{FG['cyan']}{sel+1}/{total}{RESET} "
                return (f"  {n}"
                        f"{FG['cyan']}Up/Dn{RESET}=move  "
                        f"{FG['cyan']}Enter{RESET}=open  "
                        f"{FG['cyan']}A{RESET}=River  "
                        f"{FG['cyan']}M{RESET}=mark all read  "
                        f"{FG['cyan']}Q{RESET}=back")

            result = await self._rss_lightbar(
                feed_rows, render_header_rss, render_row_rss, render_hint_rss,
                initial_sel=last_sel)

            if result[0] == 'quit':
                return
            elif result[0] == 'enter':
                last_sel = result[1]
                fid, fname = feed_rows[last_sel][0], feed_rows[last_sel][1]
                await self._rss_feed_items(fid, fname)
            elif result[0] == 'key':
                k = result[1]
                if k == 'A':
                    await self._rss_river()
                elif k == 'M':
                    with _app().app_context():
                        unread_ids = [
                            r[0] for r in
                            db.session.query(RssItem.id)
                            .outerjoin(RssReadStatus,
                                       (RssReadStatus.item_id == RssItem.id) &
                                       (RssReadStatus.user_id == uid))
                            .filter(RssReadStatus.id.is_(None)).all()
                        ] if uid else []
                        for iid in unread_ids:
                            db.session.add(
                                RssReadStatus(user_id=uid, item_id=iid))
                        if unread_ids:
                            db.session.commit()
                # loop to refresh counts

    async def show_guru(self):
        """Ask Anet -- the in-BBS help guru. Retrieval only (FTS5 search
        over the wiki + a fixed personality template), see
        anetbbs/guru/personality.py's DISCLOSURE -- shown here first,
        every time, so this is never mistaken for a live AI chatbot."""
        from .ansi_ui import banner, FG, RESET, BOLD, ui_width
        from anetbbs.guru import search as guru_search, personality
        from anetbbs.guru.render_plain import markdown_to_plain
        from anetbbs.models import WikiPage

        _w = ui_width(self.session)
        await self.session.write('\x1b[2J\x1b[H')
        await self.session.write(banner('Ask Anet', _w))
        for line in self._wrap_text(personality.DISCLOSURE, max(60, _w - 4)):
            await self.session.write(f"  {FG['gry']}{line}{RESET}\r\n")
        await self.session.write(f"\r\n  {personality.intro()}\r\n\r\n")

        while True:
            q = await self.session.read_line(
                f"  {FG['cyan']}Ask a question (blank to leave):{RESET} ")
            q = (q or '').strip()
            if not q:
                return

            with _app().app_context():
                results = guru_search.search(q, limit=8)

            if not results:
                await self.session.write(f"\r\n  {personality.not_found()}\r\n\r\n")
                continue

            await self.session.write(f"\r\n  {personality.found_lead_in()}\r\n\r\n")

            # Fixed cols: indent(2)+title(28)+sp(2) = 32; snippet gets the
            # rest, so results still line up cleanly on an 80-col terminal
            # and use the extra room on a 132-col widescreen session.
            _gw       = ui_width(self.session)
            _title_w  = 28
            _snippet_w = max(20, _gw - 32)

            def _truncate(s, width):
                if len(s) <= width:
                    return s
                cut = s[:width - 3].rsplit(' ', 1)[0]
                return f'{cut}...' if cut else s[:width - 3] + '...'

            async def render_header():
                await self.session.write(banner('Ask Anet - results', ui_width(self.session)))
                await self.session.write(
                    f"  {FG['cyan']}{BOLD}{'Page':<{_title_w}}{'Match':<{_snippet_w}}{RESET}\r\n")

            def render_row(idx, row, selected):
                title = _truncate(row['title'], _title_w - 2)
                snip = _truncate(row['snippet'], _snippet_w - 1)
                return f"  {title:<{_title_w}}{snip:<{_snippet_w}}"

            def render_hint(sel, total):
                return (f"  {FG['cyan']}Enter{RESET}=read  "
                        f"{FG['cyan']}Q{RESET}=new question   {sel + 1}/{total}")

            result = await self._rss_lightbar(results, render_header, render_row, render_hint)
            if result[0] == 'enter':
                page = results[result[1]]
                with _app().app_context():
                    wp = WikiPage.query.filter_by(slug=page['slug'], is_deleted=False).first()
                if wp:
                    _art_w = max(72, _w - 4)
                    body_lines = []
                    for para in markdown_to_plain(wp.body).split('\n'):
                        body_lines.extend(self._wrap_text(para, _art_w) if para.strip() else [''])
                    hdr = [f"  {FG['cyan']}{BOLD}{wp.title}{RESET}",
                           f"  {FG['gry']}{'-' * _art_w}{RESET}"]
                    hint = f"  {FG['cyan']}Up/Dn{RESET}=scroll  {FG['cyan']}Q/Enter{RESET}=back"
                    await self._rss_pager(body_lines, hdr, hint)
            await self.session.write(f"\r\n  {personality.OUTRO}\r\n")

    async def _rss_feed_items(self, feed_id, feed_name):
        """Item list for one feed — arrow-key lightbar."""
        from anetbbs.models import RssItem, RssReadStatus, db
        from .ansi_ui import banner, FG, RESET, BOLD, ui_width

        uid = (self.session.user or {}).get('id')

        last_sel = 0
        while True:
            with _app().app_context():
                q = (RssItem.query.filter_by(feed_id=feed_id)
                     .order_by(RssItem.published_at.desc().nullslast()))
                all_items = q.limit(300).all()
                if not all_items:
                    await self.session.write('\x1b[2J\x1b[H')
                    await self.session.write(banner(feed_name[:36], ui_width(self.session)))
                    await self.session.write(
                        f"  {FG['gry']}No items yet. Poller runs every ~30 min.{RESET}\r\n")
                    await self.session.read_line(f"  {FG['cyan']}Press Enter...{RESET}")
                    return
                read_ids = set()
                if uid and all_items:
                    iids = [i.id for i in all_items]
                    read_ids = set(
                        r[0] for r in db.session.query(RssReadStatus.item_id)
                        .filter(RssReadStatus.user_id == uid,
                                RssReadStatus.item_id.in_(iids)).all())
                rows = [(i.id, i.title or '(no title)',
                         i.published_at, i.id not in read_ids)
                        for i in all_items]

            _title_w = max(62, ui_width(self.session) - 14)

            async def render_header_items():
                _w = ui_width(self.session)
                _tw = max(62, _w - 14)
                await self.session.write(banner(feed_name[:36], _w))
                await self.session.write(
                    f"  {FG['cyan']}{BOLD}"
                    f"{'':>4}{'Date':>5}  {'Title':<{_tw}}{RESET}\r\n"
                    f"  {FG['gry']}{'─' * max(74, _w - 4)}{RESET}\r\n")

            def render_row_items(idx, row, selected):
                iid, title, ts, is_unread = row
                ts_s  = fmt_eastern(ts, '%m-%d', '  ?  ')
                mark  = f"{FG['yel']}*{RESET}" if is_unread else ' '
                tcol  = FG['wht'] if is_unread else FG['gry']
                n_col = f"{FG['grn']}{idx+1:>3}{RESET}"
                t_safe = BBSMenuUI._sanitize_cp437(title)
                return (f"  {n_col} {mark}{ts_s}  "
                        f"{tcol}{t_safe[:_title_w]:<{_title_w}}{RESET}")

            def render_hint_items(sel, total):
                _, _, _, is_unread = rows[sel]
                n = f"{FG['cyan']}{sel+1}/{total}{RESET} "
                new_lbl = (f" {FG['yel']}[NEW]{RESET}" if is_unread else '')
                return (f"  {n}"
                        f"{FG['cyan']}Up/Dn{RESET}=move  "
                        f"{FG['cyan']}Enter{RESET}=read{new_lbl}  "
                        f"{FG['cyan']}M{RESET}=mark feed read  "
                        f"{FG['cyan']}Q{RESET}=back")

            result = await self._rss_lightbar(
                rows, render_header_items, render_row_items, render_hint_items,
                initial_sel=last_sel)

            if result[0] == 'quit':
                return
            elif result[0] == 'enter':
                last_sel = result[1]
                await self._rss_view_item(rows[last_sel][0])
                # Refresh read state after returning
                with _app().app_context():
                    if uid:
                        iids = [r[0] for r in rows]
                        read_ids = set(
                            r[0] for r in db.session.query(RssReadStatus.item_id)
                            .filter(RssReadStatus.user_id == uid,
                                    RssReadStatus.item_id.in_(iids)).all())
                        rows = [(iid, t, ts, iid not in read_ids)
                                for iid, t, ts, _ in rows]
            elif result[0] == 'key' and result[1] == 'M':
                with _app().app_context():
                    if uid:
                        unread_ids = [r[0] for r in rows if r[3]]
                        for iid in unread_ids:
                            try:
                                db.session.add(
                                    RssReadStatus(user_id=uid, item_id=iid))
                            except Exception:
                                pass
                        if unread_ids:
                            db.session.commit()
                rows = [(iid, t, ts, False) for iid, t, ts, _ in rows]

    async def _rss_view_item(self, item_id):
        """Display a single article in a scrollable pager. Marks as read."""
        from anetbbs.models import db, RssItem, RssReadStatus
        from .ansi_ui import banner, FG, RESET, BOLD, ui_width

        uid = (self.session.user or {}).get('id')

        with _app().app_context():
            app = _app()
            item = RssItem.query.get(item_id)
            if not item:
                return
            title     = self._sanitize_cp437(item.title or '(no title)')
            link      = item.link or ''
            author    = self._sanitize_cp437(item.author or '')
            pub_str   = (fmt_eastern(item.published_at, '%Y-%m-%d %H:%M %Z', ''))
            image_url = item.image_url or ''
            feed_name = self._sanitize_cp437(item.feed.name)
            domain    = app.config.get('BBS_DOMAIN', '')
            port      = app.config.get('WEB_PORT', 5000)
            web_base  = (f"https://{domain}" if domain
                         else f"http://localhost:{port}")
            short_url = f"{web_base}/r/{item.id}" if link else ''

            # Build body text from HTML (preferred) or plain summary
            if item.content_html:
                raw_body = self._sanitize_cp437(self._html_to_text(item.content_html))
            elif item.summary:
                raw_body = self._sanitize_cp437(item.summary)
            else:
                raw_body = '(no content — open the link to read on the source site)'

            # Mark as read
            if uid and not RssReadStatus.query.filter_by(
                    user_id=uid, item_id=item.id).first():
                try:
                    db.session.add(RssReadStatus(user_id=uid, item_id=item.id))
                    db.session.commit()
                except Exception:
                    db.session.rollback()

        # Detect sixel support once per session
        sixel_ok = await self._detect_sixel_support() if image_url else False

        # Build fixed header lines for the pager
        _w = ui_width(self.session)
        _art_w = max(72, _w - 4)
        hdr = []
        hdr.append("\x1b[2J\x1b[H")  # written by pager via draw(), not here
        # We build them as plain strings; _rss_pager starts at row 2.
        hdr_lines = []
        hdr_lines.append(
            f"  {FG['gry']}{feed_name[:40]}{RESET}"
            f"{'  ' + pub_str if pub_str else ''}")
        for tl in self._wrap_text(title, _art_w):
            hdr_lines.append(f"  {FG['cyan']}{BOLD}{tl}{RESET}")
        if author:
            hdr_lines.append(f"  {FG['gry']}by {author}{RESET}")
        if short_url:
            hdr_lines.append(f"  {FG['gry']}web:{RESET} {short_url}")
        hdr_lines.append(f"  {FG['gry']}{'─' * _art_w}{RESET}")

        # If sixel capable, show image in its own "pane" first
        if sixel_ok and image_url:
            await self.session.write('\x1b[2J\x1b[H')
            await self.session.write(banner(feed_name[:36], _w))
            for hl in hdr_lines[:-1]:   # all but the separator
                await self.session.write(hl + '\r\n')
            await self.session.write(f"  {FG['gry']}(loading image…){RESET}\r\n")
            shown = await self._rss_render_sixel(image_url, width_px=300)
            if not shown:
                await self.session.write(f"\r\n  {FG['gry']}(image unavailable){RESET}\r\n")
            await self.session.read_line(
                f"\r\n  {FG['cyan']}Press Enter for article…{RESET}")

        # Word-wrap body into lines
        body_lines = []
        for para in raw_body.split('\n'):
            if not para.strip():
                body_lines.append('')
            else:
                body_lines.extend(self._wrap_text(para, _art_w))

        hint_str = (f"  {FG['cyan']}Up/Dn PgUp/PgDn{RESET}=scroll  "
                    f"{FG['cyan']}Home/End{RESET}=jump  "
                    f"{FG['cyan']}Q/Enter{RESET}=back")

        # Build the pager header (banner + article header)
        async def _show_pager():
            # The pager renders a banner itself as its first header rows.
            # We inline the banner into hdr_lines by prepending it.
            from .ansi_ui import ui_width as _uw
            _pw = _uw(self.session)
            full_hdr = []
            # banner outputs rows 2-4; row 1 is blank (before banner \r\n)
            # We pass the banner rows as the first header lines.
            full_hdr.append(f"  {FG['gry']}{feed_name[:40]}{RESET}"
                             f"{'  ' + pub_str if pub_str else ''}")
            for tl in self._wrap_text(title, max(72, _pw - 4)):
                full_hdr.append(f"  {FG['cyan']}{BOLD}{tl}{RESET}")
            if author:
                full_hdr.append(f"  {FG['gry']}by {author}{RESET}")
            if short_url:
                full_hdr.append(f"  {FG['gry']}web:{RESET} {short_url}")
            full_hdr.append(f"  {FG['gry']}{'─' * max(72, _pw - 4)}{RESET}")
            await self._rss_pager(body_lines, full_hdr, hint_str)

        await _show_pager()

    @staticmethod
    def _wrap_text(text, width):
        """Simple word-wrap. Preserves paragraph breaks."""
        out = []
        for para in text.split('\n'):
            if not para.strip():
                out.append('')
                continue
            words = para.split()
            line = ''
            for w in words:
                if line and len(line) + 1 + len(w) > width:
                    out.append(line)
                    line = w
                else:
                    line = (line + ' ' + w) if line else w
            if line:
                out.append(line)
        return out

    _URL_RE = re.compile(r'https?://[^\s<>"\'\x1b]+')

    @classmethod
    def _linkify_url_line(cls, line):
        """Wrap https:// URLs in OSC 8 terminal hyperlink escapes so
        supporting clients (Windows Terminal, iTerm2, kitty, gnome-terminal,
        etc.) make them clickable. Clients that don't understand OSC 8
        (most classic BBS terminals — SyncTERM, mTelnet, etc.) simply
        ignore the unrecognised escape sequence; the URL text itself
        still displays normally either way, so this never hides anything
        on an unsupporting terminal."""
        def sub(m):
            url = m.group(0)
            # Strip trailing punctuation that's almost always sentence
            # punctuation, not part of the URL (e.g. "see https://x.com.")
            trail = ''
            while url and url[-1] in '.,;:!?)]}\'"':
                trail = url[-1] + trail
                url = url[:-1]
            if not url:
                return m.group(0)
            return f'\x1b]8;;{url}\x1b\\{url}\x1b]8;;\x1b\\{trail}'
        return cls._URL_RE.sub(sub, line)

    # Keeps '\n' (used to preserve paragraph breaks in multi-line RSS/
    # ebook body text run through _sanitize_cp437 below) -- unlike
    # module-level _CONTROL_RE, which strips the full C0 range and is
    # only ever used on already-single-line fields.
    _CP437_CONTROL_RE = re.compile(r'[\x00-\x09\x0b-\x1f\x7f]')

    @staticmethod
    def _sanitize_cp437(text):
        """Replace common Unicode chars with CP437-safe equivalents.

        Real vulnerability found in a security audit, same shape as
        module-level _strip_untrusted()'s own finding (see its
        docstring): every one of this method's 16 call sites feeds it
        genuinely remote/attacker-controlled text -- an RSS item's
        title/author/feed-name/body (any subscribed feed's publisher
        controls their own item content, per _rss_render_sixel()'s own
        comment on that same trust boundary a few methods up) and an
        ebook source's title/author/chapter titles. Because Python's
        'cp437' codec maps the C0 control range (including ESC, 0x1B)
        byte-for-byte rather than rejecting it, every character in a
        raw ANSI/CSI escape sequence individually passes this
        function's own per-character `c.encode('cp437')` check and
        sailed through completely unfiltered -- a malicious RSS
        item's title could repaint the lightbar the instant a
        subscriber opened the feed list, no need to even open the
        item. Strips well-formed CSI/OSC sequences plus the C0 control
        range as a safety net (matching _strip_untrusted() exactly),
        EXCEPT '\\n' -- several call sites here (RSS/ebook body text)
        are genuinely multi-line and stripping '\\n' would collapse
        paragraph structure, not just close a security gap."""
        text = _INJECTED_ANSI_RE.sub('', text or '')
        text = BBSMenuUI._CP437_CONTROL_RE.sub('', text)
        _sub = {
            '–': '-', '—': '-', '―': '-',
            '‘': "'", '’': "'", '‚': "'",
            '“': '"', '”': '"', '„': '"',
            '…': '...',
            '•': '*', '‣': '>', '⁃': '-',
            ' ': ' ', '­': '', '​': '', '‌': '',
            '·': '.', '∙': '.',
            '©': '(c)', '®': '(R)', '™': '(tm)',
            '×': 'x', '÷': '/',
            '←': '<-', '→': '->', '↑': '^', '↓': 'v',
            '≤': '<=', '≥': '>=', '≠': '!=',
            '«': '<<', '»': '>>',
        }
        out = []
        for ch in text:
            repl = _sub.get(ch, ch)
            for c in repl:
                try:
                    c.encode('cp437')
                    out.append(c)
                except (UnicodeEncodeError, LookupError):
                    out.append('?')
        return ''.join(out)

    async def _rss_river(self):
        """Combined all-feeds river — arrow-key lightbar."""
        from anetbbs.models import RssItem, RssFeed, RssReadStatus, db
        from .ansi_ui import banner, FG, RESET, BOLD, ui_width

        uid        = (self.session.user or {}).get('id')
        user_level = int((self.session.user or {}).get('access_level', 10))
        is_admin   = bool((self.session.user or {}).get('is_admin'))

        last_sel = 0
        while True:
            with _app().app_context():
                q = (RssItem.query.join(RssFeed)
                     .filter(RssFeed.is_active.is_(True))
                     .filter(RssFeed.min_access_level <= user_level
                             if not is_admin else True)
                     .order_by(RssItem.published_at.desc().nullslast()))
                all_items = q.limit(300).all()
                if not all_items:
                    await self.session.write('\x1b[2J\x1b[H')
                    await self.session.write(banner('RSS River', ui_width(self.session)))
                    await self.session.write(
                        f"  {FG['gry']}No items across any feed yet.{RESET}\r\n")
                    await self.session.read_line(f"  {FG['cyan']}Press Enter...{RESET}")
                    return
                read_ids = set()
                if uid and all_items:
                    iids = [i.id for i in all_items]
                    read_ids = set(
                        r[0] for r in db.session.query(RssReadStatus.item_id)
                        .filter(RssReadStatus.user_id == uid,
                                RssReadStatus.item_id.in_(iids)).all())
                rows = [(i.id, i.title or '(no title)',
                         i.feed.name, i.published_at,
                         i.id not in read_ids)
                        for i in all_items]

            async def render_header_river():
                _w = ui_width(self.session)
                _title_w = max(46, _w - 30)
                await self.session.write(banner('RSS River — All Feeds', _w))
                await self.session.write(
                    f"  {FG['cyan']}{BOLD}"
                    f"{'':>4}{'Date':>5}  {'Feed':<14}  {'Title':<{_title_w}}{RESET}\r\n"
                    f"  {FG['gry']}{'─' * max(74, _w - 4)}{RESET}\r\n")

            def render_row_river(idx, row, selected):
                iid, title, feed_name, ts, is_unread = row
                ts_s  = fmt_eastern(ts, '%m-%d', '  ?  ')
                mark  = f"{FG['yel']}*{RESET}" if is_unread else ' '
                tcol  = FG['wht'] if is_unread else FG['gry']
                n_col = f"{FG['grn']}{idx+1:>3}{RESET}"
                t_safe = BBSMenuUI._sanitize_cp437(title)
                return (f"  {n_col} {mark}{ts_s}  "
                        f"{FG['cyan']}{feed_name[:14]:<14}{RESET}  "
                        f"{tcol}{t_safe[:46]:<46}{RESET}")

            def render_hint_river(sel, total):
                _, _, _, _, is_unread = rows[sel]
                n = f"{FG['cyan']}{sel+1}/{total}{RESET} "
                new_lbl = (f" {FG['yel']}[NEW]{RESET}" if is_unread else '')
                return (f"  {n}"
                        f"{FG['cyan']}Up/Dn{RESET}=move  "
                        f"{FG['cyan']}Enter{RESET}=read{new_lbl}  "
                        f"{FG['cyan']}M{RESET}=mark all read  "
                        f"{FG['cyan']}Q{RESET}=back")

            result = await self._rss_lightbar(
                rows, render_header_river, render_row_river, render_hint_river,
                initial_sel=last_sel)

            if result[0] == 'quit':
                return
            elif result[0] == 'enter':
                last_sel = result[1]
                await self._rss_view_item(rows[last_sel][0])
                # Refresh read state
                with _app().app_context():
                    if uid:
                        iids = [r[0] for r in rows]
                        read_ids = set(
                            r[0] for r in db.session.query(RssReadStatus.item_id)
                            .filter(RssReadStatus.user_id == uid,
                                    RssReadStatus.item_id.in_(iids)).all())
                        rows = [(iid, t, fn, ts, iid not in read_ids)
                                for iid, t, fn, ts, _ in rows]
            elif result[0] == 'key' and result[1] == 'M':
                with _app().app_context():
                    if uid:
                        unread_ids = [r[0] for r in rows if r[4]]
                        for iid in unread_ids:
                            try:
                                db.session.add(
                                    RssReadStatus(user_id=uid, item_id=iid))
                            except Exception:
                                pass
                        if unread_ids:
                            db.session.commit()
                rows = [(iid, t, fn, ts, False) for iid, t, fn, ts, _ in rows]

    # ── Ebook Reader (terminal) ──────────────────────────────────────
    # Reuses the web version's backend (anetbbs/web/ebooks.py: Gutendex
    # search, curl-based fetch, chapter splitting, EbookCache/Bookmark/
    # ReadingHistory models) -- only the UI layer here is new. Not a
    # door/game-session -- just a standalone menu feature, same as RSS.
    async def show_ebooks(self):
        """Ebook reader top menu."""
        from .ansi_ui import banner, FG, RESET, ui_width
        while True:
            _w = ui_width(self.session)
            menu = (
                '\x1b[2J\x1b[H' + banner('Ebook Reader', _w) +
                f"\r\n  {FG['cyan']}C{RESET}. Classics\r\n"
                f"  {FG['cyan']}S{RESET}. Search\r\n"
                f"  {FG['cyan']}H{RESET}. Continue Reading\r\n"
                f"  {FG['cyan']}B{RESET}. Bookmarks\r\n"
                f"  {FG['cyan']}Q{RESET}. Back\r\n\r\n"
                "Choice: "
            )
            # Single-key hotkey, no Enter -- matches the main menu's own
            # convention. Using read_line() here was a real bug: the main
            # menu's read_key() only consumes the single hotkey byte, so
            # any Enter a telnet client sends alongside it is left
            # sitting in the buffer -- a read_line() call right after
            # would consume that leftover byte as an instant blank
            # submit and return immediately without ever showing this
            # menu to the user.
            choice = (await self.session.read_key(menu) or '').strip().upper()
            if choice == 'Q':
                return
            elif choice == 'C':
                await self._ebook_classics()
            elif choice == 'S':
                await self._ebook_search()
            elif choice == 'H':
                await self._ebook_history()
            elif choice == 'B':
                await self._ebook_bookmarks()
            # empty/unrecognized choice just redraws (matches read_key's
            # own "bare Enter = redraw" convention)

    async def _ebook_pick_from_list(self, title, rows, empty_msg):
        """Generic title/author lightbar picker. rows: list of dicts with
        at least source_id/title/author. Returns the picked dict or None.
        """
        from .ansi_ui import banner, FG, RESET, BOLD, ui_width

        if not rows:
            await self.session.write('\x1b[2J\x1b[H')
            await self.session.write(banner(title, ui_width(self.session)))
            await self.session.write(f"  {FG['gry']}{empty_msg}{RESET}\r\n")
            await self.session.read_line(f"  {FG['cyan']}Press Enter...{RESET}")
            return None

        async def render_header():
            _w = ui_width(self.session)
            _tw = max(30, _w - 34)
            await self.session.write(banner(title, _w))
            await self.session.write(
                f"  {FG['cyan']}{BOLD}{'#':>2}  {'Title':<{_tw}}  {'Author':<24}{RESET}\r\n"
                f"  {FG['gry']}{'─' * max(72, _w - 4)}{RESET}\r\n")

        def render_row(idx, row, selected):
            _tw = max(30, ui_width(self.session) - 34)
            t = BBSMenuUI._sanitize_cp437(row['title'])[:_tw]
            a = BBSMenuUI._sanitize_cp437(row.get('author') or '')[:24]
            return (f"  {FG['grn']}{idx+1:>2}{RESET}  "
                    f"{t:<{_tw}}  {a:<24}")

        def render_hint(sel, total):
            return (f"  {FG['cyan']}{sel+1}/{total}{RESET} "
                    f"{FG['cyan']}Up/Dn{RESET}=move  {FG['cyan']}Enter{RESET}=open  "
                    f"{FG['cyan']}Q{RESET}=back")

        result = await self._rss_lightbar(rows, render_header, render_row, render_hint)
        if result[0] == 'enter':
            return rows[result[1]]
        return None

    async def _ebook_classics(self):
        from anetbbs.web.ebooks import get_classics_list
        await self.session.write('\x1b[2J\x1b[H\r\n  Loading classics...\r\n')
        try:
            rows = get_classics_list()      # built-in list, no network
        except Exception:
            rows = []
        picked = await self._ebook_pick_from_list(
            'Ebook Classics', rows,
            'Could not load classics - check your connection.')
        if picked:
            await self._ebook_open_and_read(
                picked['source_id'], picked['title'], picked['author'])

    async def _ebook_search(self):
        from anetbbs.web.ebooks import search_books
        query = (await self.session.read_line(
            '\r\n  Search Project Gutenberg (title/author): ') or '').strip()
        if not query:
            return
        await self.session.write('\r\n  Searching...\r\n')
        try:
            # Off the event loop: a slow Gutendex must not freeze every
            # other caller on this process while one caller searches.
            rows = await _run_ebook_work(search_books, query)
        except Exception:
            rows = []
        picked = await self._ebook_pick_from_list(
            f'Search: {query[:30]}', rows, 'No books found.')
        if picked:
            await self._ebook_open_and_read(
                picked['source_id'], picked['title'], picked['author'])

    async def _ebook_history(self):
        from anetbbs.models import EbookReadingHistory
        uid = (self.session.user or {}).get('id')
        with _app().app_context():
            entries = (EbookReadingHistory.query.filter_by(user_id=uid)
                       .order_by(EbookReadingHistory.last_read_at.desc())
                       .limit(30).all())
            rows = [{'source_id': e.source_id, 'title': e.title,
                     'author': e.author, 'position': e.last_position}
                    for e in entries]
        picked = await self._ebook_pick_from_list(
            'Continue Reading', rows,
            "You haven't started reading anything yet.")
        if picked:
            await self._ebook_open_and_read(
                picked['source_id'], picked['title'], picked['author'],
                picked.get('position'))

    async def _ebook_bookmarks(self):
        from anetbbs.models import EbookBookmark, db
        from .ansi_ui import banner, FG, RESET, BOLD, ui_width

        uid = (self.session.user or {}).get('id')
        last_sel = 0
        while True:
            with _app().app_context():
                entries = (EbookBookmark.query.filter_by(user_id=uid)
                           .order_by(EbookBookmark.created_at.desc()).all())
                rows = [{'id': b.id, 'source_id': b.source_id, 'title': b.title,
                         'author': b.author, 'name': b.name, 'position': b.position}
                        for b in entries]

            if not rows:
                await self.session.write('\x1b[2J\x1b[H')
                await self.session.write(banner('Bookmarks', ui_width(self.session)))
                await self.session.write(f"  {FG['gry']}No bookmarks yet.{RESET}\r\n")
                await self.session.read_line(f"  {FG['cyan']}Press Enter...{RESET}")
                return

            async def render_header():
                _w = ui_width(self.session)
                await self.session.write(banner('Bookmarks', _w))
                await self.session.write(
                    f"  {FG['cyan']}{BOLD}{'#':>2}  {'Name':<24}  {'Book':<40}{RESET}\r\n"
                    f"  {FG['gry']}{'─' * max(72, _w - 4)}{RESET}\r\n")

            def render_row(idx, row, selected):
                n = BBSMenuUI._sanitize_cp437(row['name'] or '')[:24]
                t = BBSMenuUI._sanitize_cp437(row['title'])[:40]
                return (f"  {FG['grn']}{idx+1:>2}{RESET}  "
                        f"{n:<24}  {t:<40}")

            def render_hint(sel, total):
                return (f"  {FG['cyan']}{sel+1}/{total}{RESET} "
                        f"{FG['cyan']}Up/Dn{RESET}=move  {FG['cyan']}Enter{RESET}=open  "
                        f"{FG['cyan']}D{RESET}=delete  {FG['cyan']}Q{RESET}=back")

            result = await self._rss_lightbar(
                rows, render_header, render_row, render_hint, initial_sel=last_sel)
            if result[0] == 'quit':
                return
            elif result[0] == 'enter':
                last_sel = result[1]
                row = rows[last_sel]
                await self._ebook_open_and_read(
                    row['source_id'], row['title'], row['author'], row['position'])
            elif result[0] == 'key' and result[1] == 'D':
                row = rows[last_sel]
                with _app().app_context():
                    bm = EbookBookmark.query.get(row['id'])
                    if bm:
                        db.session.delete(bm)
                        db.session.commit()

    async def _ebook_pick_chapter(self, chapters):
        from .ansi_ui import banner, FG, RESET, ui_width

        async def render_header():
            await self.session.write(banner('Chapters', ui_width(self.session)))

        def render_row(idx, row, selected):
            t = BBSMenuUI._sanitize_cp437(row['title'])[:70]
            return f"  {FG['grn']}{idx+1:>3}{RESET}  {t}"

        def render_hint(sel, total):
            return (f"  {FG['cyan']}{sel+1}/{total}{RESET}  "
                    f"{FG['cyan']}Enter{RESET}=go  {FG['cyan']}Q{RESET}=cancel")

        result = await self._rss_lightbar(chapters, render_header, render_row, render_hint)
        if result[0] == 'enter':
            return result[1]
        return None

    def _ebook_save_history(self, uid, source_id, title, author, position):
        from anetbbs.models import EbookReadingHistory, db
        if not uid:
            return
        with _app().app_context():
            entry = EbookReadingHistory.query.filter_by(
                user_id=uid, source='gutenberg', source_id=str(source_id)).first()
            if entry is None:
                entry = EbookReadingHistory(
                    user_id=uid, source='gutenberg', source_id=str(source_id))
                db.session.add(entry)
            entry.title = (title or '')[:300]
            entry.author = (author or '')[:300]
            entry.last_position = position
            entry.last_read_at = datetime.utcnow()
            db.session.commit()

    async def _ebook_add_bookmark(self, uid, source_id, title, author, position, chapter_title):
        from anetbbs.models import EbookBookmark, db
        name = (await self.session.read_line(
            f"\r\n  Bookmark name [{chapter_title[:40]}]: ") or '').strip()
        if not name:
            name = chapter_title[:100]
        with _app().app_context():
            db.session.add(EbookBookmark(
                user_id=uid, source='gutenberg', source_id=str(source_id),
                title=(title or '')[:300], author=(author or '')[:300],
                name=name[:100], position=position, created_at=datetime.utcnow()))
            db.session.commit()
        await self.session.write("  Bookmark added.\r\n")

    async def _ebook_download(self, title, content):
        import tempfile
        from .xfer import send_file, available_protocols

        protocols = available_protocols()
        if not protocols:
            await self.session.write(
                "\r\n  No file-transfer protocol available on this server "
                f"({_xfer_hint()}).\r\n")
            await self.session.read_line("  Press Enter...")
            return
        safe_title = BBSMenuUI._sanitize_cp437(
            re.sub(r'[^A-Za-z0-9 _-]', '', title or 'book')).strip() or 'book'
        fd, path = tempfile.mkstemp(
            suffix='.txt', prefix=safe_title.replace(' ', '_') + '_')
        try:
            with open(fd, 'w', encoding='utf-8') as f:
                f.write(content)
            await self.session.write(
                f"\r\n  Starting {protocols[0]} download: {safe_title}.txt\r\n")
            await send_file(self.session, path, protocol=protocols[0])
        finally:
            try:
                os.remove(path)
            except OSError:
                pass

    async def _ebook_open_and_read(self, source_id, title=None, author=None,
                                    resume_offset=None):
        """Fetch (or pull from cache) and enter the chapter-by-chapter
        reading loop for one book."""
        import json as _json
        from anetbbs.web.ebooks import _fetch_and_cache_book
        from .ansi_ui import FG, RESET, ui_width

        await self.session.write(
            f"\r\n  Fetching \"{title or source_id}\"... "
            f"(larger books can take a few seconds on first read)\r\n")
        app = _app()

        def _load():
            # Runs in a worker thread, never on the event loop every
            # other session on this process shares: the fetch can wait
            # on Gutendex and Gutenberg for tens of seconds. Returns
            # plain values, so nothing ORM-bound leaves the thread.
            with app.app_context():
                book = _fetch_and_cache_book(str(source_id), title, author)
                if book is None:
                    return None
                return (book.title, book.author, book.content,
                        book.chapters_json)

        try:
            loaded = await _run_ebook_work(_load)
            if loaded is None:
                await self.session.write(
                    f"  {FG['red']}No readable text format for this book.{RESET}\r\n")
                await self.session.read_line("  Press Enter...")
                return
            raw_title, raw_author, raw_content, raw_chapters = loaded
            # Gutenberg text is full Unicode (smart quotes, em-dashes,
            # etc.) -- sanitize for CP437 terminals the same way the
            # RSS reader does for feed content, or these show up as
            # mangled '?' characters on a real terminal. Title/author
            # are small and safe to sanitize outright; the full book
            # `content` is NOT sanitized here -- chapters[i]
            # ['start_offset'] was computed against the original
            # unsanitized text, and several substitutions change
            # length (e.g. '…' -> '...'), which would silently shift
            # every offset after the first such character and throw
            # off chapter boundaries. Sanitize per-paragraph instead,
            # at display time, after slicing by the real offsets.
            book_title = BBSMenuUI._sanitize_cp437(raw_title or '')
            book_author = BBSMenuUI._sanitize_cp437(raw_author or '')
            content = raw_content or ''
            chapters = _json.loads(raw_chapters or '[]')
            for _ch in chapters:
                _ch['title'] = BBSMenuUI._sanitize_cp437(_ch.get('title') or '')
        except Exception as exc:
            await self.session.write(f"  {FG['red']}Could not fetch book: {exc}{RESET}\r\n")
            await self.session.read_line("  Press Enter...")
            return

        chapter_idx = 0
        if resume_offset:
            for i in range(len(chapters) - 1, -1, -1):
                if chapters[i]['start_offset'] <= resume_offset:
                    chapter_idx = i
                    break

        uid = (self.session.user or {}).get('id')

        while True:
            bounds_start = chapters[chapter_idx]['start_offset']
            bounds_end = (chapters[chapter_idx + 1]['start_offset']
                          if chapter_idx + 1 < len(chapters) else len(content))
            chapter_text = content[bounds_start:bounds_end]

            _w = max(60, ui_width(self.session) - 4)
            body_lines = []
            for para in chapter_text.split('\n\n'):
                para = BBSMenuUI._sanitize_cp437(para.strip())
                if not para:
                    continue
                body_lines.extend(self._wrap_text(para, _w))
                body_lines.append('')

            hdr = [
                f"  {FG['cyan']}{book_title[:60]}{RESET} - {FG['gry']}{(book_author or '')[:40]}{RESET}",
                f"  {chapters[chapter_idx]['title'][:70]}",
                f"  {FG['gry']}{'─' * _w}{RESET}",
            ]
            hint = (f"  {FG['cyan']}Up/Dn PgUp/PgDn{RESET}=scroll  "
                    f"{FG['cyan']}Q/Enter{RESET}=menu")

            self._ebook_save_history(uid, source_id, book_title, book_author, bounds_start)

            await self._rss_pager(body_lines, hdr, hint)

            action_menu = (
                f"\r\n  {FG['cyan']}N{RESET}ext chapter  {FG['cyan']}P{RESET}rev chapter  "
                f"{FG['cyan']}C{RESET}hapters  {FG['cyan']}K{RESET}=bookmark here  "
                f"{FG['cyan']}D{RESET}ownload  {FG['cyan']}Q{RESET}uit to menu\r\n"
                "Choice: "
            )
            act = (await self.session.read_key(action_menu) or '').strip().upper()
            if act == 'Q':
                return
            elif act == 'N':
                if chapter_idx < len(chapters) - 1:
                    chapter_idx += 1
            elif act == 'P':
                if chapter_idx > 0:
                    chapter_idx -= 1
            elif act == 'C':
                picked_idx = await self._ebook_pick_chapter(chapters)
                if picked_idx is not None:
                    chapter_idx = picked_idx
            elif act == 'K':
                await self._ebook_add_bookmark(
                    uid, source_id, book_title, book_author, bounds_start,
                    chapters[chapter_idx]['title'])
            elif act == 'D':
                await self._ebook_download(book_title, content)
            # any other/empty input just redraws the same chapter

    async def show_profile(self):
        from anetbbs.models import User
        while True:
            with _app().app_context():
                u = User.query.get(self.session.user['id'])
                if not u:
                    await self.session.write("\r\nProfile not found.\r\n")
                    await self.session.read_line("\r\nPress Enter...")
                    return

            from .ansi_ui import banner, footer, FG, RESET, ui_width
            _w = ui_width(self.session)
            await self.session.write('\x1b[2J\x1b[H')
            await self.session.write(banner('Your Profile', _w))
            for label, value in [
                ('Username', u.username),
                ('Display name', u.display_name or '-'),
                ('Email', u.email or '-'),
                ('Joined', fmt_eastern(u.created_at, '%Y-%m-%d', '?')),
                ('Last login', fmt_eastern(u.last_login, '%Y-%m-%d %H:%M', 'never')),
                ('Login count', str(u.login_count or 0)),
                ('Admin', 'yes' if u.is_admin else 'no'),
                ('Location', u.location or '-'),
                ('Bio', (u.bio or '-')[:max(60, _w - 20)]),
            ]:
                await self.session.write(
                    f"  {FG['cyan']}{label:<14}{RESET} "
                    f"{FG['gry']}:{RESET} "
                    f"{FG['grn']}{value}{RESET}\r\n")
            await self.session.write('\r\n' + footer(_w) + '\r\n')
            choice = (await self.session.read_line(
                f"\r\n{FG['cyan']}E{RESET}=Edit Profile  "
                f"{FG['cyan']}W{RESET}=Change Password  "
                f"{FG['cyan']}Q{RESET}=Back  > ") or '').strip().upper()
            if choice == 'Q' or not choice:
                return
            elif choice == 'E':
                await self.edit_profile()
            elif choice == 'W':
                await self.change_password()


# ---------------------------------------------------------------------------
# Phase 3: Compose / Post / Reply / Edit
# ---------------------------------------------------------------------------

class _ComposeMixin:
    """Shared helpers for multi-line input (subject + body) used by post/PM/echomail compose."""

    async def _read_body(self, prompt='Enter message. End with a single "." on its own line, or /A to abort:'):
        """Read a multi-line body. Lines starting with '/' are commands:
              /S   save and return text
              /A   abort and return None
              .    (line of just a dot) save and return text
        Returns the text on save, None on abort.
        """
        await self.session.write("\r\n" + prompt + "\r\n")
        lines = []
        while True:
            line = await self.session.read_line('')
            if line is None:
                return None
            stripped = line.strip()
            if stripped in ('.',) or stripped.upper() == '/S':
                return '\n'.join(lines)
            if stripped.upper() == '/A':
                return None
            lines.append(line)


# Re-open BBSMenuUI to append more methods; Python lets us assign new methods
# to the class. (Or we could subclass; this is shorter.)

async def _maybe_prompt_tagline(ui):
    """Let the user browse the shared tagline pool in a scrollable
    lightbar and pick one (or skip). Returns the picked tagline text, or
    None if skipped/pool empty.

    Passed into launch_anedit() as a `tagline_picker` callback, called
    ONCE at actual send time (Ctrl+W/`/send`), not before the user has
    even started typing -- reported live twice: first "it never asked
    me if I wanted to add a tagline" (fixed by adding this prompt at
    all), then "it should not ask you about a tag line until you send,
    when you send it should bring up the tagline" (fixed by moving the
    call from before launch_anedit() to inside ANEdit's own send
    handling).
    """
    language = (getattr(ui.session, 'user', None) or {}).get('language') or 'en'
    with _app().app_context():
        from anetbbs.models import get_active_tagline_choices
        from .i18n import get_translations
        taglines = get_active_tagline_choices(language)
        labels = get_translations(language, ('terminal.taglines.picker.title',
                                             'terminal.taglines.picker.hint'))
    from .tagline_catalogue import terminal_preview
    if not taglines:
        return None

    from .ansi_ui import banner, FG, RESET, ui_width

    async def render_header():
        title = labels.get('terminal.taglines.picker.title', 'Pick a Tagline')
        await ui.session.write(banner(terminal_preview(title, ui.session), ui_width(ui.session)))

    def render_row(idx, row, selected):
        # _rss_lightbar's SEL wrapper (reverse+bold) rendered the
        # selected row completely invisible on the user's actual
        # terminal (SyncTERM) -- confirmed live via screenshot on TWO
        # separate attempts: first with an explicit color on the text
        # (bold-white competing with the reverse highlight), then with
        # NO color at all (matching every other lightbar row's
        # convention, which relies purely on reverse-video against
        # default colors). Both were still invisible, meaning
        # reverse+bold itself -- not what render_row() does with
        # color -- is the actual problem in this client. Rather than
        # keep guessing at SGR interactions blind, this sidesteps
        # reverse-video entirely for the selected row: explicitly
        # cancel SEL's escape codes (\x1b[0m) and draw a plain,
        # unambiguous marker + bright color instead. Guaranteed visible
        # on any ANSI terminal, since it doesn't depend on how a given
        # client's reverse-video implementation interacts with bold.
        #
        # Truncated to the terminal width minus a small margin -- a
        # tagline can be up to 200 chars (model column limit); an
        # untruncated row longer than the terminal width auto-wraps
        # onto the next line under this lightbar's absolute cursor
        # positioning, corrupting subsequent rows on redraw (the exact
        # bug class found live in the compose-echomail area picker's
        # column-width math).
        _w = ui_width(ui.session)
        text = terminal_preview(row[1], ui.session)[:max(20, _w - 4)]
        if selected:
            return f"\x1b[0m{FG['yel']}> {text}{RESET}"
        return f"  {FG['wht']}{text}{RESET}"

    def render_hint(sel, total):
        hint = labels.get('terminal.taglines.picker.hint',
                          'Up/Dn PgUp/PgDn=scroll  Enter=use this one  Q=no tagline')
        return (f"  {FG['cyan']}{sel+1}/{total}{RESET}  "
                f"{FG['cyan']}{terminal_preview(hint, ui.session)}{RESET}")

    result = await ui._rss_lightbar(taglines, render_header, render_row, render_hint)
    if result[0] == 'enter':
        return taglines[result[1]][1]
    return None


async def _post_compose(self, board_id, board_name, parent_id=None):
    from anetbbs.models import db, Post, Board
    from .ansi_ui import banner, FG, RESET, BOLD, ui_width
    from .anedit import launch_anedit

    # Access control: web/boards.py's new_post() enforces Board.
    # min_write_level and reply_post() enforces Post.is_locked -- this
    # terminal composer (the single choke point for both the 'N' new-
    # thread and 'R'/'N' reply-from-ANView callers, see list_threads_v2/
    # read_thread_v2 below) checked neither, so any authenticated user
    # could post/reply here regardless of a board's configured posting
    # level or a moderator having locked the thread.
    user = self.session.user or {}
    is_admin = bool(user.get('is_admin'))
    with _app().app_context():
        board = Board.query.get(board_id)
        if board is None:
            return
        if not is_admin:
            write_lvl = (board.min_write_level
                        if board.min_write_level is not None
                        else board.min_access_level)
            if int(user.get('access_level', 0) or 0) < write_lvl:
                await self.session.write(
                    f"\r\n  {FG['red']}You don't have permission to post here.{RESET}\r\n")
                await self.session.read_line("  Press Enter...")
                return
        if parent_id and not is_admin:
            root = Post.query.get(parent_id)
            if root is not None and root.is_locked:
                await self.session.write(
                    f"\r\n  {FG['red']}This thread is locked.{RESET}\r\n")
                await self.session.read_line("  Press Enter...")
                return

    # Gather quote text when replying
    quote = ""
    subject_default = ""
    if parent_id:
        with _app().app_context():
            parent = Post.query.get(parent_id)
            if parent:
                quote = parent.content or ""
                subject_default = parent.subject or ""
                if not subject_default.lower().startswith('re:'):
                    subject_default = f"Re: {subject_default}"

    _w = ui_width(self.session)
    await self.session.write('\x1b[2J\x1b[H')
    if parent_id:
        await self.session.write(banner(f'Reply — {board_name}', _w))
    else:
        await self.session.write(banner(f'New Thread — {board_name}', _w))

    prompt_subj = (f"  {FG['cyan']}Subject{RESET}"
                   + (f" [{subject_default[:40]}]" if subject_default else "")
                   + f"{FG['cyan']}:{RESET} ")
    subject = (await self.session.read_line(prompt_subj) or '').strip()
    if not subject and subject_default:
        subject = subject_default
    if not subject:
        await self.session.write(f"  {FG['gry']}Cancelled (empty subject).{RESET}\r\n")
        await self.session.read_line("  Press Enter...")
        return

    username = self.session.user.get('username', 'guest')
    body = await launch_anedit(self.session, quote=quote,
                               subject=subject, username=username,
                               tagline_picker=lambda: _maybe_prompt_tagline(self))
    if body is None:
        await self.session.write(f"\r\n  {FG['gry']}Aborted.{RESET}\r\n")
        await self.session.read_line("  Press Enter...")
        return

    with _app().app_context():
        # Sysop-configured word-filter blocklist -- web/boards.py's
        # new_post()/reply_post() already run subject/content through
        # this before saving; neither terminal composer (this one or
        # PETSCII's _board_post) did, so a blocklisted word/phrase was
        # fully enforced on web but freely postable from telnet/SSH/
        # rlogin/PETSCII. Must run INSIDE the app context -- apply()
        # queries the WordFilter table.
        try:
            from .word_filter import apply as _wf_apply
            subject = _wf_apply(subject)
            body = _wf_apply(body)
        except Exception:
            pass

        p = Post(board_id=board_id, author_id=self.session.user['id'],
                 parent_id=parent_id, subject=subject[:200], content=body)
        db.session.add(p)
        db.session.commit()
        try:
            from .webhooks import fire
            fire('post', {'user': username, 'board_id': board_id,
                          'subject': p.subject, 'content': body})
        except Exception:
            pass
    await self.session.write(
        f"\r\n  {FG['grn']}{BOLD}[OK]{RESET} Posted (#{p.id}).\r\n")
    await self.session.read_line("\r\n  Press Enter...")
BBSMenuUI._post_compose = _post_compose


async def _send_pm(self):
    from anetbbs.models import db, User, PrivateMessage
    from .ansi_ui import banner, FG, RESET, BOLD, ui_width
    _w = ui_width(self.session)
    await self.session.write('\x1b[2J\x1b[H')
    await self.session.write(banner('Send Private Message', _w))
    to_username = (await self.session.read_line(
        f"  {FG['cyan']}To (username):{RESET} ") or '').strip()
    if not to_username:
        return
    with _app().app_context():
        recipient = User.query.filter(
            db.func.lower(User.username) == to_username.lower()).first()
        if not recipient:
            await self.session.write(f"\r\nNo such user '{to_username}'.\r\n")
            await self.session.read_line("Press Enter...")
            return
        recipient_id = recipient.id
    subject = (await self.session.read_line(f"  {FG['cyan']}Subject:{RESET} ") or '').strip()
    if not subject:
        return
    from .anedit import launch_anedit
    username = self.session.user.get('username', 'guest')
    body = await launch_anedit(self.session, subject=subject, username=username,
                               tagline_picker=lambda: _maybe_prompt_tagline(self))
    if body is None:
        await self.session.write(f"\r\n  {FG['gry']}Aborted.{RESET}\r\n")
        await self.session.read_line("  Press Enter...")
        return
    with _app().app_context():
        pm = PrivateMessage(sender_id=self.session.user['id'], recipient_id=recipient_id,
                            subject=subject[:200], body=body)
        db.session.add(pm)
        db.session.commit()
    # Logging-audit gap (2026-10-26): terminal PM send never wrote a
    # UserActivity row -- never logs the message body, same privacy
    # stance as every other activity_type's `details` in this codebase.
    self.session._log_activity('pm_sent', f'To {to_username}: {subject[:100]}')
    await self.session.write(f"\r\n  {FG['grn']}{BOLD}[OK]{RESET} Sent to {to_username}.\r\n")
    await self.session.read_line("  Press Enter...")
BBSMenuUI.send_pm = _send_pm


async def _send_internet_mail(self, to_address=None, subject=None, quote_body=None):
    """Compose + send Internet Mail. `to_address`/`subject`/
    `quote_body` are pre-filled by list_mail_inbox()'s Reply ('R')
    action; left None for a fresh Compose from the menu, same shape as
    _send_pm() above but to a free-text external address instead of a
    BBS username lookup."""
    from anetbbs.models import User
    from anetbbs.mail.outbound import send_internet_mail as _send
    from anetbbs.mail.policy import is_plausible_email
    from .ansi_ui import banner, FG, RESET, BOLD, ui_width
    _w = ui_width(self.session)
    await self.session.write('\x1b[2J\x1b[H')
    await self.session.write(banner('Send Internet Mail', _w))
    if not to_address:
        to_address = (await self.session.read_line(
            f"  {FG['cyan']}To (email address):{RESET} ") or '').strip()
    if not to_address or not is_plausible_email(to_address):
        await self.session.write(f"\r\nInvalid address '{to_address}'.\r\n")
        await self.session.read_line("Press Enter...")
        return
    if not subject:
        subject = (await self.session.read_line(f"  {FG['cyan']}Subject:{RESET} ") or '').strip()
    if not subject:
        return
    from .anedit import launch_anedit
    username = self.session.user.get('username', 'guest')
    body = await launch_anedit(self.session, quote=quote_body or '', subject=subject,
                               username=username,
                               tagline_picker=lambda: _maybe_prompt_tagline(self))
    if body is None:
        await self.session.write(f"\r\n  {FG['gry']}Aborted.{RESET}\r\n")
        await self.session.read_line("  Press Enter...")
        return
    with _app().app_context():
        user = User.query.get(self.session.user['id'])
        ok, err = _send(user, to_address, subject[:200], body, received_via='ansi')
    if ok:
        # Recipient only, no subject (audit F-20).
        self.session._log_activity('internet_mail_sent', f'To {to_address}')
        await self.session.write(f"\r\n  {FG['grn']}{BOLD}[OK]{RESET} Accepted by relay for {to_address}.\r\n")
    else:
        await self.session.write(f"\r\n  {FG['red']}Send failed: {err}{RESET}\r\n")
    await self.session.read_line("  Press Enter...")
BBSMenuUI.send_internet_mail = _send_internet_mail


async def _compose_echomail(self):
    """Compose an echomail — network-first, then area, then message."""
    from anetbbs.models import (db, EchoArea, EchomailMessage,
                                EchomailNetwork, maybe_tag_ansi_subject)
    from .ansi_ui import banner, footer, prompt as _prompt, FG, RESET, BOLD, ui_width


    user_level = int((self.session.user or {}).get('access_level', 10))
    is_admin   = bool((self.session.user or {}).get('is_admin'))
    username   = (self.session.user or {}).get('username', 'guest')

    # ── Step 1: choose network ────────────────────────────────────────
    with _app().app_context():
        nets = EchomailNetwork.query.filter_by(is_active=True)\
            .order_by(EchomailNetwork.name).all()
        net_rows = []
        for net in nets:
            q = EchoArea.query.filter_by(
                network_id=net.id, is_active=True, is_subscribed=True)
            if not is_admin:
                q = q.filter(EchoArea.is_sysop_only == False,
                             EchoArea.min_access_level <= user_level)
            cnt = q.count()
            if cnt:
                net_rows.append((net.id, net.name, net.network_type, cnt))

    if not net_rows:
        _w0 = ui_width(self.session)
        await self.session.write('\x1b[2J\x1b[H')
        await self.session.write(banner('Compose Echomail', _w0))
        await self.session.write(
            f"  {FG['gry']}No echomail areas configured.{RESET}\r\n")
        await self.session.write('\r\n' + footer(_w0) + '\r\n')
        await self.session.read_line(f"  {FG['cyan']}Press Enter...{RESET}")
        return

    selected_area = None
    while selected_area is None:
        # Network chooser
        _w = ui_width(self.session)
        _net_w = max(30, _w - 22)
        await self.session.write('\x1b[2J\x1b[H')
        await self.session.write(banner('Compose Echomail — Choose Network', _w))
        await self.session.write(
            f"  {FG['cyan']}{BOLD}{'#':>2}  {'Network':<{_net_w}} {'Type':<6} {'Areas':>5}{RESET}\r\n"
            f"  {FG['gry']}{'─' * max(50, _w - 4)}{RESET}\r\n")
        for i, (_, name, ntype, cnt) in enumerate(net_rows, 1):
            type_col = FG['cyan'] if ntype == 'binkp' else FG['yel']
            await self.session.write(
                f"  {FG['yel']}{BOLD}{i:2d}{RESET}  "
                f"{FG['wht']}{name[:_net_w]:<{_net_w}}{RESET}  "
                f"{type_col}{ntype[:5]:<5}{RESET}  "
                f"{FG['grn']}{cnt:5d}{RESET}\r\n")
        await self.session.write('\r\n' + footer(_w) + '\r\n')
        net_choice = (await self.session.read_line(
            _prompt('Choose network (number / Q): ')) or '').strip().upper()
        if net_choice == 'Q' or not net_choice:
            return
        try:
            nidx = int(net_choice) - 1
            if not (0 <= nidx < len(net_rows)):
                continue
        except ValueError:
            continue

        net_id, net_name, _, _ = net_rows[nidx]

        # ── Step 2: choose area within network ────────────────────────
        # Scrollable lightbar instead of the old numbered-list-with-
        # "-- more (Enter / Q) --" paging -- matches the read-side area
        # picker (_list_network_areas), which already uses _rss_lightbar
        # with category shown as a column rather than separator rows.
        with _app().app_context():
            q = EchoArea.query.filter_by(
                network_id=net_id, is_active=True, is_subscribed=True)
            if not is_admin:
                q = q.filter(EchoArea.is_sysop_only == False,
                             EchoArea.min_access_level <= user_level)
            areas = q.order_by(EchoArea.category, EchoArea.order,
                               EchoArea.name).all()
            a_list = []
            for area in areas:
                cat = area.category or 'General'
                a_list.append((area.id, area.tag, area.name,
                               area.network_id,
                               area.network.our_address or '1:1/1', cat))

        if not a_list:
            await self.session.write('\x1b[2J\x1b[H')
            await self.session.write(banner(f'Compose — {net_name}', ui_width(self.session)))
            await self.session.write(
                f"  {FG['gry']}No areas in this network.{RESET}\r\n")
            await self.session.read_line(f"  {FG['cyan']}Press Enter...{RESET}")
            continue

        COL_TAG = 18

        async def render_header_carea():
            _w = ui_width(self.session)
            # Visible-char overhead per row: "  "(2) + idx(3) + "  "(2) +
            # tag(COL_TAG=18) + " "(1) + name(_nw) + " "(1) + cat(10)
            # = 37 + _nw. Previously subtracted 28 (wrong -- 9 short of
            # the real overhead), so on wide terminals (132-col SyncTERM,
            # confirmed live via screenshot) each row overflowed the
            # terminal width and auto-wrapped onto the next line,
            # corrupting subsequent rows once a partial-redraw (after
            # scrolling) didn't fully overwrite the wrapped-in fragments.
            _nw = max(24, _w - 38)
            await self.session.write(banner(f'Compose — {net_name}', _w))
            await self.session.write(
                f"  {FG['cyan']}{BOLD}{'#':>3}  {'Tag':<{COL_TAG}} "
                f"{'Name':<{_nw}} {'Category':<10}{RESET}\r\n"
                f"  {FG['gry']}{'─' * max(70, _w - 4)}{RESET}\r\n")

        def render_row_carea(idx, row, selected):
            _, tag, name, _, _, cat = row
            _w = ui_width(self.session)
            # Visible-char overhead per row: "  "(2) + idx(3) + "  "(2) +
            # tag(COL_TAG=18) + " "(1) + name(_nw) + " "(1) + cat(10)
            # = 37 + _nw. Previously subtracted 28 (wrong -- 9 short of
            # the real overhead), so on wide terminals (132-col SyncTERM,
            # confirmed live via screenshot) each row overflowed the
            # terminal width and auto-wrapped onto the next line,
            # corrupting subsequent rows once a partial-redraw (after
            # scrolling) didn't fully overwrite the wrapped-in fragments.
            _nw = max(24, _w - 38)
            return (f"  {FG['yel']}{idx+1:>3}{RESET}  "
                    f"{FG['cyan']}{tag[:COL_TAG]:<{COL_TAG}}{RESET} "
                    f"{FG['wht']}{name[:_nw]:<{_nw}}{RESET} "
                    f"{FG['gry']}{cat[:10]:<10}{RESET}")

        def render_hint_carea(sel, total):
            return (f"  {FG['cyan']}{sel+1}/{total}{RESET}  "
                    f"{FG['cyan']}Up/Dn PgUp/PgDn{RESET}=scroll  "
                    f"{FG['cyan']}Enter{RESET}=pick  "
                    f"{FG['cyan']}Q{RESET}=back")

        result = await self._rss_lightbar(
            a_list, render_header_carea, render_row_carea, render_hint_carea)
        if result[0] == 'quit':
            continue   # back to network chooser
        elif result[0] == 'enter':
            selected_area = a_list[result[1]]

    if selected_area is None:
        return

    area_id, area_tag, area_name, network_id, our_addr, _cat = selected_area

    from .access_control import resolve_post_name
    with _app().app_context():
        _area_obj = EchoArea.query.get(area_id)
        post_name, name_error = resolve_post_name(
            self.session.user, bool(_area_obj and _area_obj.require_real_name))
    if name_error:
        _w = ui_width(self.session)
        await self.session.write('\x1b[2J\x1b[H')
        await self.session.write(banner(f'Compose — {area_tag}', _w))
        await self.session.write(f"\r\n  {FG['red']}{name_error}{RESET}\r\n")
        await self.session.read_line(f"\r\n{FG['cyan']}Press Enter...{RESET}")
        return

    # ── Step 3: compose the message ──────────────────────────────────
    await self.session.write('\x1b[2J\x1b[H')
    await self.session.write(banner(f'Compose — {area_tag}', ui_width(self.session)))
    await self.session.write(
        f"  {FG['gry']}Area: {FG['wht']}{area_name}{RESET}\r\n\r\n")

    to_name = (await self.session.read_line(
        f"  {FG['cyan']}To{RESET} (e.g. All): ") or 'All').strip()
    subject = (await self.session.read_line(
        f"  {FG['cyan']}Subject{RESET}: ") or '').strip()
    if not subject:
        await self.session.write(
            f"  {FG['gry']}No subject — cancelled.{RESET}\r\n")
        await self.session.read_line(f"\r\n{FG['cyan']}Press Enter...{RESET}")
        return

    from .anedit import launch_anedit
    body = await launch_anedit(self.session, subject=subject, username=username,
                               tagline_picker=lambda: _maybe_prompt_tagline(self))
    if body is None:
        await self.session.write(f"\r\n  {FG['gry']}Aborted.{RESET}\r\n")
        await self.session.read_line(f"\r\n{FG['cyan']}Press Enter...{RESET}")
        return

    with _app().app_context():
        from flask import current_app
        _tear = current_app.config.get('ECHOMAIL_TEAR_LINE', '--- ANetBBS v1.0')
        _origin = current_app.config.get('ECHOMAIL_ORIGIN_LINE', 'ANetBBS')
        # Sysop-configured word-filter blocklist -- web/boards.py's
        # composers already run subject/body through this; the terminal
        # echomail composer (this one) never did, matching the same gap
        # already fixed here once for board posts (see the comment on
        # the board-post composer elsewhere in this file).
        try:
            from .word_filter import apply as _wf_apply
            subject = _wf_apply(subject)
            body = _wf_apply(body)
        except Exception:
            pass
        em = EchomailMessage(
            area_id=area_id,
            network_id=network_id,
            from_name=post_name[:100],
            from_user_id=(self.session.user or {}).get('id'),
            from_address=our_addr,
            to_name=to_name[:100],
            subject=maybe_tag_ansi_subject(subject, body)[:200],
            body=body,
            tear_line=_tear,
            origin_line=_origin,
            chrs=_local_chrs(body, subject, post_name, to_name),
            direction='outbound',
        )
        db.session.add(em)
        db.session.commit()
        saved_id = em.id

        # Real gap found live: a hub with real downstream nodes (a real
        # sysop reported never receiving a single packet despite dozens
        # of real local messages existing in areas they're correctly
        # subscribed to) -- toss_message() was ONLY ever called from the
        # inbound-import paths (binkp_server.py/poller.py/qwk_hub_ftp.py/
        # web/qwk_hub.py), despite the tosser's own module docstring
        # explicitly saying it handles "locally composed" messages too.
        # None of the three local composers (this one, the web compose()
        # route, petscii_ui.py's _echo_compose) ever actually called it --
        # a message composed directly on the hub just sat there, visible
        # locally, but never queued for any downstream node at all.
        from ..echomail.tosser import toss_message
        toss_message(saved_id)

        # Real gap found live: a LOCAL user posting/replying directly in a
        # shared echo area never went through any of the three inbound-
        # network-import notify hooks (poller.py/binkp_server.py/
        # qwk_hub_ftp.py) -- those only fire when a message arrives FROM
        # an external network transfer. Two ANetBBS accounts replying to
        # each other in the same area is a fourth, previously-unhooked
        # write path into EchomailMessage.
        from ..echomail.notify_reply import maybe_notify_recipient
        from ..models import EchoArea, EchomailNetwork
        _area_obj = EchoArea.query.get(area_id)
        _network_obj = EchomailNetwork.query.get(network_id)
        if _area_obj is not None and _network_obj is not None:
            maybe_notify_recipient(em, _area_obj, _network_obj)

        # Logging-audit gap (2026-10-26): terminal echomail composition
        # never wrote a UserActivity row -- menu_engine.py's top-level
        # dispatch only logs 'menu:echo' once, when the Echomail menu
        # itself is entered, not the actual compose action inside it.
        # Matches the granularity of the web composer's equivalent fix
        # (web/echomail.py's compose() -> 'echomail_post'/'echomail_reply').
        self.session._log_activity('echomail_post',
                                   f'{_area_obj.name if _area_obj else area_id}: '
                                   f'{subject[:100]}')

    await self.session.write(
        f"\r\n  {FG['grn']}{BOLD}Message queued (#{saved_id}).{RESET}"
        f"  {FG['gry']}Goes out on next poll.{RESET}\r\n")
    await self.session.read_line(f"\r\n{FG['cyan']}Press Enter...{RESET}")

BBSMenuUI.compose_echomail = _compose_echomail


_PROFILE_TEXT_FIELDS = (
    ('display_name', 'Display name', 100),
    ('email', 'Email', 120),
    ('location', 'Location', 100),
    ('website', 'Website', 255),
    ('bio', 'Bio (one line)', 500),
    ('signature', 'Signature (one line)', 500),
    ('tagline', 'FTN tagline', 160),
    ('real_name', 'Real name (some FTN areas require it)', 100),
)
_PROFILE_SIXEL_CHOICES = (('Automatic (detect)', 'auto'),
                          ('Always on', 'forced_on'),
                          ('Always off', 'forced_off'))
_PROFILE_CODEPAGE_CHOICES = (('CP437 (DOS classic)', 'cp437'), ('UTF-8', 'utf8'))
_PROFILE_CURSOR_CHOICES = (('Default (unchanged)', 'default'),
                           ('Steady, no blink (accessibility)', 'steady'),
                           ('Spinning (Synchronet-style)', 'spinning'))
_PROFILE_ECHOMAIL_NAME_CHOICES = (('My handle (display name)', 'handle'),
                                  ('My real name', 'real_name'))
_PROFILE_MSGSCAN_CHOICES = (('Ask each login (default)', 'ask'),
                            ('Always scan automatically', 'auto'),
                            ('Never scan', 'off'))


async def _edit_profile_field(self, kind, attr, label):
    """Edit one profile field, dispatched by kind. Never touches
    password_hash -- change_password() is the separate dedicated flow."""
    from anetbbs.models import db, User, Theme
    from .ansi_ui import FG, RESET

    _maxlen = dict((a, m) for a, _l, m in _PROFILE_TEXT_FIELDS)

    if kind == 'text':
        with _app().app_context():
            u = User.query.get(self.session.user['id'])
            current = getattr(u, attr, '') or ''
        new = (await self.session.read_line(
            f"\r\n{label} [{current[:40]}]: ") or '').strip()
        if new:
            from anetbbs.messaging.recipients import identity_name_error
            with _app().app_context():
                u = User.query.get(self.session.user['id'])
                value = new[:_maxlen.get(attr, 255)]
                error = identity_name_error(u, attr, value)
                if error is None:
                    setattr(u, attr, value)
                    db.session.commit()
            if error:
                await self.session.write(f"\r\n{FG['red']}{error}{RESET}\r\n")
                await self.session.read_line("Press Enter...")

    elif kind == 'bool':
        picked, value = await self._pick_choice(label, [('Yes', True), ('No', False)])
        if picked:
            with _app().app_context():
                u = User.query.get(self.session.user['id'])
                setattr(u, attr, value)
                db.session.commit()

    elif kind == 'mail':
        from anetbbs.mail.policy import set_mail_optin
        with _app().app_context():
            u = User.query.get(self.session.user['id'])
            current_local = u.email_local_part or ''
        picked, value = await self._pick_choice(
            'Internet Mail', [('Enable', True), ('Disable', False)])
        if not picked:
            return
        new_local = current_local
        if value:
            new_local = (await self.session.read_line(
                f"\r\nMailbox name (blank = username) [{current_local}]: ")
                or '').strip() or current_local
        with _app().app_context():
            u = User.query.get(self.session.user['id'])
            ok, err = set_mail_optin(u, value, new_local)
            if ok:
                db.session.commit()
        if not ok:
            await self.session.write(f"\r\n{FG['red']}{err}{RESET}\r\n")
            await self.session.read_line("Press Enter...")

    elif kind == 'date':
        new = (await self.session.read_line(
            f"\r\n{label} (YYYY-MM-DD, blank = clear): ") or '').strip()
        with _app().app_context():
            u = User.query.get(self.session.user['id'])
            if not new:
                u.date_of_birth = None
                db.session.commit()
                return
            try:
                u.date_of_birth = datetime.strptime(new, '%Y-%m-%d').date()
                db.session.commit()
            except ValueError:
                await self.session.write(f"\r\n{FG['red']}Bad date -- use YYYY-MM-DD.{RESET}\r\n")
                await self.session.read_line("Press Enter...")

    elif kind == 'theme':
        with _app().app_context():
            themes = Theme.query.filter_by(is_active=True).order_by(Theme.name).all()
            site_default = Theme.query.filter_by(is_default=True, is_active=True).first()
            default_label = f'Site Default: {site_default.display_name}' if site_default else 'Site Default: Classic Green'
            choices = [(default_label, None)] + [
                (t.display_name, t.id) for t in themes]
        picked, value = await self._pick_choice('Pick a Theme', choices)
        if picked:
            with _app().app_context():
                u = User.query.get(self.session.user['id'])
                u.theme_id = value
                db.session.commit()

    elif kind == 'sixel':
        picked, value = await self._pick_choice('Sixel Graphics', list(_PROFILE_SIXEL_CHOICES))
        if picked:
            with _app().app_context():
                u = User.query.get(self.session.user['id'])
                u.sixel_mode = value
                db.session.commit()

    elif kind == 'codepage':
        picked, value = await self._pick_choice('Codepage', list(_PROFILE_CODEPAGE_CHOICES))
        if picked:
            with _app().app_context():
                u = User.query.get(self.session.user['id'])
                u.codepage = value
                db.session.commit()

    elif kind == 'cursor':
        picked, value = await self._pick_choice('Cursor Style', list(_PROFILE_CURSOR_CHOICES))
        if picked:
            with _app().app_context():
                u = User.query.get(self.session.user['id'])
                u.cursor_style = value
                db.session.commit()
            await self.session.write(
                f"\r\n{FG['cyan']}Takes effect next time you connect.{RESET}\r\n")
            await self.session.read_line("Press Enter...")

    elif kind == 'echomail_name':
        picked, value = await self._pick_choice(
            'Post echomail/netmail as', list(_PROFILE_ECHOMAIL_NAME_CHOICES))
        if picked:
            with _app().app_context():
                u = User.query.get(self.session.user['id'])
                u.echomail_name_pref = value
                db.session.commit()

    elif kind == 'msgscan':
        picked, value = await self._pick_choice(
            'Scan for new messages at login', list(_PROFILE_MSGSCAN_CHOICES))
        if picked:
            with _app().app_context():
                u = User.query.get(self.session.user['id'])
                u.msg_scan_pref = value
                db.session.commit()
            await self.session.write(
                f"\r\n{FG['cyan']}Takes effect next time you connect.{RESET}\r\n")
            await self.session.read_line("Press Enter...")

    elif kind == 'lang':
        # No enforced list of valid language codes exists anywhere in
        # this codebase (MenuTranslation's docstring only gives
        # illustrative examples) -- light validation only, matching the
        # field's current unenforced state on the web side too.
        new = (await self.session.read_line(
            "\r\nLanguage code (2 lowercase letters, e.g. en/es/fr): ") or '').strip().lower()
        if new:
            if len(new) == 2 and new.isalpha():
                with _app().app_context():
                    u = User.query.get(self.session.user['id'])
                    u.language = new
                    db.session.commit()
            else:
                await self.session.write(
                    f"\r\n{FG['red']}Must be exactly 2 letters (ISO-639-1).{RESET}\r\n")
                await self.session.read_line("Press Enter...")
BBSMenuUI._edit_profile_field = _edit_profile_field


async def _edit_profile(self):
    """Single summary screen (all current settings) + a lightbar picker
    for which field to change -- replaces the old blind sequential
    prompt-per-field loop. Loops back to the picker after each edit so
    multiple fields can be changed in one visit; Q/Esc exits. Password
    is never shown here (change_password() is the separate flow)."""
    from anetbbs.models import User, Theme
    from .ansi_ui import banner, ui_width

    def _fetch_rows():
        with _app().app_context():
            u = User.query.get(self.session.user['id'])
            if not u:
                return None
            site_default = Theme.query.filter_by(is_default=True, is_active=True).first()
            theme_name = f'Site Default: {site_default.display_name}' if site_default else 'Site Default: Classic Green'
            if u.theme_id:
                t = Theme.query.get(u.theme_id)
                if t:
                    theme_name = t.display_name
            rows = [('text', attr, label, getattr(u, attr, '') or '')
                    for attr, label, _maxlen in _PROFILE_TEXT_FIELDS]
            rows.append(('bool', 'show_email', 'Show email publicly',
                        'Yes' if u.show_email else 'No'))
            from anetbbs.mail.policy import can_enable_mail, mail_local_part
            from anetbbs.models import MailConfig
            mail_cfg = MailConfig.get()
            if mail_cfg.enabled and (u.email_enabled or can_enable_mail(u)):
                mail_status = (f'Enabled ({mail_local_part(u)}@{mail_cfg.domain})'
                              if u.email_enabled else 'Disabled')
                rows.append(('mail', 'email_enabled', 'Internet Mail', mail_status))
            rows.append(('date', 'date_of_birth', 'Date of birth',
                        u.date_of_birth.isoformat() if u.date_of_birth else '(not set)'))
            rows.append(('theme', 'theme_id', 'Theme', theme_name))
            rows.append(('sixel', 'sixel_mode', 'Sixel graphics',
                        dict((v, l) for l, v in _PROFILE_SIXEL_CHOICES).get(
                            u.sixel_mode or 'auto', u.sixel_mode)))
            rows.append(('codepage', 'codepage', 'Codepage',
                        dict((v, l) for l, v in _PROFILE_CODEPAGE_CHOICES).get(
                            u.codepage or 'cp437', u.codepage)))
            rows.append(('cursor', 'cursor_style', 'Cursor style',
                        dict((v, l) for l, v in _PROFILE_CURSOR_CHOICES).get(
                            u.cursor_style or 'default', u.cursor_style)))
            rows.append(('echomail_name', 'echomail_name_pref', 'Post echomail/netmail as',
                        dict((v, l) for l, v in _PROFILE_ECHOMAIL_NAME_CHOICES).get(
                            u.echomail_name_pref or 'handle', u.echomail_name_pref)))
            rows.append(('lang', 'language', 'Language code', u.language or 'en'))
            rows.append(('msgscan', 'msg_scan_pref', 'Scan for new messages at login',
                        dict((v, l) for l, v in _PROFILE_MSGSCAN_CHOICES).get(
                            u.msg_scan_pref or 'ask', u.msg_scan_pref)))
            return rows

    while True:
        rows = _fetch_rows()
        if rows is None:
            return

        async def render_header():
            await self.session.write(banner('Edit Profile', ui_width(self.session)))

        def render_row(idx, row, selected):
            from .ansi_ui import FG, RESET
            _kind, _attr, label, value = row
            return f"  {FG['cyan']}{label:<24}{RESET} {FG['grn']}{str(value)[:40]}{RESET}"

        def render_hint(sel, total):
            from .ansi_ui import FG, RESET
            return (f"  {FG['cyan']}{sel+1}/{total}{RESET} "
                    f"{FG['cyan']}Up/Dn{RESET}=move  {FG['cyan']}Enter{RESET}=edit  "
                    f"{FG['cyan']}Q{RESET}=done")

        result = await self._rss_lightbar(rows, render_header, render_row, render_hint)
        if result[0] != 'enter':
            return
        kind, attr, label, _value = rows[result[1]]
        await self._edit_profile_field(kind, attr, label)
BBSMenuUI.edit_profile = _edit_profile


async def _change_password(self):
    from anetbbs.models import db, User
    from werkzeug.security import check_password_hash
    cur = await self.session.read_password("\r\nCurrent password: ")
    new1 = await self.session.read_password("New password: ")
    new2 = await self.session.read_password("Confirm new: ")
    if not new1 or new1 != new2:
        await self.session.write("\r\nPasswords don't match (or empty). Cancelled.\r\n")
        await self.session.read_line("Press Enter...")
        return
    with _app().app_context():
        u = User.query.get(self.session.user['id'])
        if not u or not check_password_hash(u.password_hash, cur or ''):
            await self.session.write("\r\nCurrent password incorrect.\r\n")
            await self.session.read_line("Press Enter...")
            return
        u.set_password(new1)
        db.session.commit()
    await self.session.write("\r\nPassword changed.\r\n")
    await self.session.read_line("Press Enter...")
BBSMenuUI.change_password = _change_password


# Override list_threads to add 'N' for new thread + 'R' from inside read_thread
async def _list_threads_v2(self, board_id, board_name):
    """Scrollable lightbar thread list (converted from type-a-number
    selection at Jerry's request, 2026-09-29 -- matches the file-area
    browser conversion, same _rss_lightbar widget the BBS directory and
    file pickers already use)."""
    from anetbbs.models import Post, User, BoardLastRead, db
    from .ansi_ui import banner, FG, RESET, BOLD, ui_width
    sel = 0
    while True:
        with _app().app_context():
            user_id = (self.session.user or {}).get('id')
            if user_id:
                last_read = BoardLastRead.query.filter_by(
                    user_id=user_id, board_id=board_id).first()
                if last_read is None:
                    last_read = BoardLastRead(
                        user_id=user_id, board_id=board_id)
                    db.session.add(last_read)
                last_read.last_read_at = datetime.utcnow()
            # One query for the whole list. Fetching each thread's author
            # and reply count separately was 101 queries per screen, about
            # a third of the terminal server's CPU in load tests.
            from sqlalchemy.orm import aliased
            _reply = aliased(Post)
            _n_replies = (db.select(db.func.count(_reply.id))
                          .where(_reply.parent_id == Post.id)
                          .correlate(Post).scalar_subquery())
            threads = (db.session.query(Post.id, Post.subject, Post.created_at,
                                        User.username, _n_replies)
                       .outerjoin(User, User.id == Post.author_id)
                       .filter(Post.board_id == board_id, Post.parent_id.is_(None))
                       .order_by(Post.created_at.desc())
                       .limit(50).all())
            if user_id:
                db.session.commit()
            t_list = []
            for t_id, t_subject, t_created, t_author, t_replies in threads:
                # Real gap found in a follow-up audit: Post.subject is
                # local-user-authored free text with no charset
                # restriction when composed via the web UI (web/boards.py
                # only runs word_filter.apply(), not a control-character
                # sanitizer) -- same category of risk _strip_untrusted()
                # already closes for echomail/InterBBS subject fields
                # elsewhere in this file. author.username needs no
                # stripping -- usernames are already charset-restricted
                # at registration (see web/auth.py's RegisterForm).
                t_list.append((t_id, _strip_untrusted(t_subject),
                               t_author or '?', t_created, t_replies))

        _w = ui_width(self.session)
        _subj_w = max(35, _w - 40)

        if not t_list:
            await self.session.write('\x1b[2J\x1b[H')
            await self.session.write(banner(board_name, _w))
            await self.session.write(
                f"  {FG['gry']}(no threads yet){RESET}\r\n\r\n")
            ans = (await self.session.read_line(
                f"  {FG['cyan']}N{RESET}=New Thread  "
                f"{FG['cyan']}Q{RESET}=Back: ") or '').strip().upper()
            if ans == 'N':
                await self._post_compose(board_id, board_name)
                continue
            return

        async def render_header():
            await self.session.write(banner(board_name, _w))
            await self.session.write(
                f"  {FG['cyan']}{BOLD}{'Rep':<5}{'Subject':<{_subj_w}}  "
                f"{'Author':<14}{'When':<12}{RESET}\r\n"
                f"  {FG['gry']}{'─' * max(72, _w - 4)}{RESET}\r\n")

        def render_row(idx, t, selected):
            _, subj, who, when, n_replies = t
            ts = fmt_eastern(when, '%m-%d %H:%M', '?')
            rep = f"[{n_replies}]" if n_replies else "   "
            return (f"  {FG['cyan']}{rep:<5}{RESET}"
                    f"{FG['wht']}{subj[:_subj_w]:<{_subj_w}}{RESET}  "
                    f"{FG['grn']}{who[:14]:<14}{RESET}"
                    f"{FG['gry']}{ts}{RESET}")

        def render_hint(s, tot):
            return (f"  {FG['cyan']}{s+1}/{tot}{RESET} "
                    f"{FG['cyan']}Up/Dn{RESET}=Move  {FG['cyan']}Enter{RESET}=Read  "
                    f"{FG['cyan']}N{RESET}=New  {FG['cyan']}Q{RESET}=Back")

        result = await self._rss_lightbar(
            t_list, render_header, render_row, render_hint,
            initial_sel=min(sel, len(t_list) - 1))

        if result[0] == 'quit':
            return
        elif result[0] == 'enter':
            sel = result[1]
            await self.read_thread_v2(t_list[sel][0], board_id, board_name)
        else:
            key, sel = result[1], result[2]
            if key == 'N':
                await self._post_compose(board_id, board_name)
BBSMenuUI.list_threads = _list_threads_v2


async def _read_thread_v2(self, post_id, board_id, board_name):
    """Scrollable ANView reader instead of the old page-break [MORE]
    pager -- matches how echo/private messages are already read.
    Local Post.content is Unicode, whether authored through the web,
    ANEdit or PETSCII. Bypass legacy byte reinterpretation while keeping
    the shared pipe-code and ANSI/VT rendering pipeline.

    This is the function actually reachable from the menu (via
    list_threads -> _list_threads_v2 -> read_thread_v2, wired at the
    bottom of this file) -- NOT the class-body read_thread()/
    list_threads(), which are shadowed dead code.
    """
    from anetbbs.models import Post, User
    from .anedit import ANView, render_message_body_lines
    from .ansi_ui import ui_width
    with _app().app_context():
        root = Post.query.get(post_id)
        # Defense in depth: the only current caller (_list_threads_v2)
        # always supplies a post_id already scoped to board_id, so this
        # isn't reachable today -- but there's no re-check here if that
        # ever changes (a future "jump to post #"/search/notification
        # deep-link feature), unlike most other post-by-id lookups in
        # this codebase. Cheap to close now rather than rely on every
        # future caller remembering to pre-filter correctly.
        if root is not None and root.board_id != board_id:
            return
        if not root:
            return
        posts = [root] + list(root.replies.order_by(Post.created_at).all())
        rendered = []
        for p in posts:
            author = User.query.get(p.author_id)
            rendered.append({
                'subject': p.subject, 'author': author.username if author else '?',
                'when': p.created_at, 'content': p.content,
            })

    col_w = ui_width(self.session)
    lines = []
    for i, p in enumerate(rendered):
        ts = fmt_eastern(p['when'], '%Y-%m-%d %H:%M', '?')
        tag = '[OP]' if i == 0 else f'[Reply {i}]'
        lines.append(f'\x1b[36m{tag} \x1b[0m{p["subject"] or "(no subject)"}')
        lines.append(f'\x1b[36mFrom:\x1b[0m {p["author"]}    \x1b[36mDate:\x1b[0m {ts}')
        lines.append('\x1b[36m' + '─' * col_w + '\x1b[0m')
        lines.extend(render_message_body_lines(p['content'] or '', decode_cp437=False))
        lines.append('')
    subject = rendered[0]['subject'] or '(no subject)' if rendered else '(no subject)'
    viewer = ANView(self.session, lines, subject=subject)
    view_result = await viewer.run()

    # R/N inside ANView always exit with a result (same viewer class
    # echomail reading uses) -- wire them up to the real reply/new-
    # thread flow instead of silently discarding them, matching how
    # read_echo_area() already handles the exact same two outcomes.
    if view_result == 'reply':
        await self._post_compose(board_id, board_name, parent_id=post_id)
    elif view_result == 'new':
        await self._post_compose(board_id, board_name, parent_id=None)
BBSMenuUI.read_thread_v2 = _read_thread_v2


# ---------------------------------------------------------------------------
# Phase 4: Sysop tools (admin users only)
# ---------------------------------------------------------------------------

def _xfer_hint():
    from .xfer import MISSING_HINT
    return MISSING_HINT


def _session_is_ssh(session):
    """True if `session` is a real SSH connection (not telnet/rlogin/web).

    Pulled out as its own pure function -- rather than inlined at each
    call site -- specifically so it's independently unit-testable
    against a bare fake object, no full session/lightbar-UI mock
    needed. Used to gate anything sysop-sensitive that shouldn't be
    reachable over telnet's plaintext (currently just the anetbbs-cfg
    launcher; see _sysop_menu's categories list and
    _sysop_cfg_tool()). Mirrors core/session.py's own
    `type(self.writer).__name__`-based protocol detection -- `presence`
    is set from that exact logic at login and kept on the session for
    the rest of its lifetime.
    """
    return getattr(getattr(session, 'presence', None), 'protocol', None) == 'ssh'


def _anetdraw_available():
    """True if a Game row with slug 'anetdraw' exists and is active --
    normally the bundled ANetDRAW seed (web_app.py's BUNDLED_DOORS,
    which auto-detects the right binary for this machine's
    architecture and seeds the row on first boot with no sysop action
    needed), but a sysop's own manual door_native setup under the same
    slug works identically (see docs/14-door-games.md).

    Pulled out as its own pure-ish function (one query, no session
    needed) -- same reasoning as _session_is_ssh() above -- so
    _sysop_menu's "does the ANetDRAW shortcut even show up" gating is
    independently unit-testable against a real throwaway DB, without a
    full session/lightbar-UI mock.
    """
    from anetbbs.models import Game
    with _app().app_context():
        return Game.query.filter_by(slug='anetdraw', is_active=True).first() is not None


async def _sysop_menu(self):
    """Top-level sysop menu entry point.

    A sysop can drop a full replacement at
    data/mods/core/sysop_tools.py (defining an async
    show_sysop_tools_menu(session, bbs_ui)) to override the category
    picker below entirely -- same mechanism as
    data/mods/core/chat_menu.py / game_center.py, with `bbs_ui` being
    this live BBSMenuUI instance so the override can still call its
    existing sysop_users()/sysop_boards()/etc. methods rather than
    reimplementing them. See core/mods_override.py and
    docs/35-mods-directory.md.
    """
    from ..core.mods_override import call_core_override
    await call_core_override(
        'sysop_tools', 'show_sysop_tools_menu', self._stock_sysop_menu,
        self.session, self)


async def _stock_sysop_menu(self):
    """Scrollable category picker (each category is its own sub-screen
    built on _sysop_record_list) covering most of the terminal-feasible
    slice of the web admin surface. Deliberately does not attempt: the
    ANSI art editor/theme builder (rich canvas UI), file/avatar upload,
    backup restore, in-place upgrades, or the full network-join
    applicant-approval flow (multi-node-type creation + email) -- those
    stay web-only.
    """
    if not self.session.user.get('is_admin'):
        await self.session.write("\r\nSysop access required.\r\n")
        await self.session.read_line("Press Enter...")
        return
    from .ansi_ui import banner, FG, RESET, BOLD, ui_width

    categories = [
        ('U', 'Users',            self.sysop_users),
        ('B', 'Boards/Bulletins', self.sysop_boards),
        ('E', 'Echomail/Hub',     self.sysop_echomail),
        ('G', 'Games',            self.sysop_games),
        ('W', 'Wall',             self.sysop_wall),
        ('F', 'File Queue',       self.sysop_file_queue),
        ('V', 'Events',           self.sysop_events),
        ('R', 'RSS Feeds',        self.sysop_rss_admin),
        ('L', 'Login Modules',    self.sysop_login_modules),
        ('N', 'Notifications',    self.sysop_notifications),
        ('P', 'Registry/Peers',   self.sysop_registry),
        ('C', 'Caller Log',       self.sysop_callers),
        ('M', 'Node Monitor',     self.sysop_node_monitor),
        ('S', 'Server Status',    self.sysop_status),
    ]
    # Full-screen anetbbs-cfg tool: SSH only, per Jerry's explicit
    # security call (it edits user security levels, echomail/hub
    # credentials, etc. -- telnet is plaintext). Only ADDED to the menu
    # for an SSH session, not just hidden/greyed out, so there's no key
    # that could ever dispatch to it from telnet -- see
    # _sysop_cfg_tool()'s own docstring for the second, defensive check.
    # Not on Windows: curses there draws through the Windows console API,
    # which can't be carried to a remote caller, so the tool only runs in
    # a console window on the server itself (see _sysop_cfg_tool()).
    if _session_is_ssh(self.session) and os.name != 'nt':
        categories.append(('X', 'Config Tool (SSH)', self.sysop_cfg_tool))

    # ANetDRAW (github.com/anetonline/ANetDRAW) is bundled -- see
    # web_app.py's BUNDLED_DOORS and docs/14-door-games.md. Any
    # protocol -- unlike the config tool above, ANetDRAW isn't
    # security-sensitive (it's a caller-facing art tool; ANetBBS
    # admins just get a direct shortcut to it here instead of hunting
    # through the Games list).
    if _anetdraw_available():
        categories.append(('D', 'ANetDRAW', self.sysop_anetdraw))

    async def render_header():
        await self.session.write(banner('Sysop Tools', ui_width(self.session)))

    def render_row(idx, row, selected):
        hk, label, _fn = row
        return f"  {FG['yel']}{BOLD}[{hk}]{RESET} {FG['grn']}{label}{RESET}"

    def render_hint(sel, total):
        return (f"  {FG['cyan']}{sel+1}/{total}{RESET} "
                f"{FG['cyan']}Up/Dn{RESET}=move  {FG['cyan']}Enter{RESET}=open  "
                f"{FG['cyan']}Q{RESET}=exit")

    while True:
        result = await self._rss_lightbar(categories, render_header, render_row,
                                          render_hint)
        if result[0] == 'quit':
            return
        elif result[0] == 'enter':
            await categories[result[1]][2]()
        elif result[0] == 'key':
            k = (result[1] or '').upper()
            match = next((c for c in categories if c[0] == k), None)
            if match:
                await match[2]()
BBSMenuUI.sysop_menu = _sysop_menu
BBSMenuUI._stock_sysop_menu = _stock_sysop_menu


async def _sysop_cfg_tool(self):
    """Launches the standalone `anetbbs-cfg` curses config tool inside
    this session, bridged via the same PTY machinery every native door
    uses (door_runner.play_door_game_telnet) -- see the 'anetbbs-cfg'
    BUNDLED_DOORS entry in web_app.py's _create_default_data() for why
    it's registered as an ordinary (but is_active=False, hidden from
    every normal games list) Game row rather than something bespoke.

    SSH only, by explicit sysop security requirement -- this tool can
    edit user security levels, echomail/hub credentials, and other
    sensitive config, and telnet carries all of that in plaintext.
    Gated twice: _sysop_menu() above only ADDS the menu entry that
    reaches this function when the session is already SSH, and this
    function independently re-checks the same thing, so a direct call
    (a future refactor, a bug in the menu gating) still can't bypass it.
    """
    if not _session_is_ssh(self.session):
        await self.session.write(
            "\r\nThe config tool is only available over SSH (not telnet), "
            "for security.\r\n")
        await self.session.read_line("Press Enter...")
        return
    if os.name == 'nt':
        await self.session.write(
            "\r\nOn Windows the config tool runs on the server itself: open "
            "a command prompt there and run anetbbs-cfg, or use the web "
            "admin.\r\n")
        await self.session.read_line("Press Enter...")
        return

    from flask import Flask
    from anetbbs.config import get_config
    from anetbbs.models import db, Game
    from ..games.door_runner import play_door_game_telnet
    from .db_scope import transient_app_context

    app = Flask(__name__)
    app.config.from_object(get_config(os.environ.get('FLASK_ENV', 'production')))
    db.init_app(app)

    with transient_app_context(app):
        g = Game.query.filter_by(slug='anetbbs-cfg').first()
        if g is None:
            await self.session.write(
                "\r\nConfig tool isn't available on this install "
                "(anetbbs-cfg not found -- check the venv is up to date).\r\n")
            await self.session.read_line("Press Enter...")
            return

    try:
        await play_door_game_telnet(
            game=g,
            user=self.session.user,
            session=self.session,
        )
    except Exception as exc:
        logger.exception('anetbbs-cfg launch error: %s', exc)
        await self.session.write(f"\r\nError launching config tool: {exc}\r\n")
        await self.session.read_line("\r\nPress Enter...")
BBSMenuUI.sysop_cfg_tool = _sysop_cfg_tool


async def _sysop_anetdraw(self):
    """Direct Sysop Tools shortcut into ANetDRAW (a separate project,
    github.com/anetonline/ANetDRAW, but bundled -- see web_app.py's
    BUNDLED_DOORS and docs/14-door-games.md). Bridged over the same PTY
    machinery every door_native game uses (play_door_game_telnet), the
    same pattern _sysop_cfg_tool() above uses for anetbbs-cfg.

    No protocol restriction (unlike the config tool) -- ANetDRAW is a
    caller-facing art tool, not sensitive sysop config, so telnet is
    fine. _sysop_menu() only adds the hotkey that reaches this function
    when a Game row (slug='anetdraw') already exists and is active;
    this function re-checks independently so a direct call can't launch
    a door that was never actually configured.
    """
    from flask import Flask
    from anetbbs.config import get_config
    from anetbbs.models import db, Game
    from ..games.door_runner import play_door_game_telnet
    from .db_scope import transient_app_context

    app = Flask(__name__)
    app.config.from_object(get_config(os.environ.get('FLASK_ENV', 'production')))
    db.init_app(app)

    with transient_app_context(app):
        g = Game.query.filter_by(slug='anetdraw', is_active=True).first()
        if g is None:
            await self.session.write(
                "\r\nANetDRAW isn't set up on this install -- add it "
                "under Games as a door_native game with slug "
                "'anetdraw' (see docs/14-door-games.md).\r\n")
            await self.session.read_line("Press Enter...")
            return

    try:
        await play_door_game_telnet(
            game=g,
            user=self.session.user,
            session=self.session,
        )
    except Exception as exc:
        logger.exception('ANetDRAW launch error: %s', exc)
        await self.session.write(f"\r\nError launching ANetDRAW: {exc}\r\n")
        await self.session.read_line("\r\nPress Enter...")
BBSMenuUI.sysop_anetdraw = _sysop_anetdraw


async def _sysop_users(self):
    from anetbbs.models import User
    from .ansi_ui import write_menu_art, banner, footer, FG, RESET, BOLD, prompt as _p, ui_width
    while True:
        with _app().app_context():
            users = User.query.order_by(User.id).all()
            u_list = [(u.id, u.username, u.email or '-', u.is_active, u.is_admin,
                       fmt_eastern(u.last_login, '%Y-%m-%d', 'never'),
                       u.login_count or 0) for u in users]
        _w = ui_width(self.session)
        if not await write_menu_art(self.session, 'sysop_users'):
            await self.session.write('\x1b[2J\x1b[H')
            await self.session.write(banner('Manage Users', _w))
        await self.session.write(
            f"  {FG['cyan']}{BOLD}{'ID':<4}{'Username':<18}{'Active':<8}"
            f"{'Admin':<8}{'Last login':<14}Logins{RESET}\r\n"
            f"  {FG['gry']}{'─' * max(60, _w - 4)}{RESET}\r\n")
        for uid, name, _, active, admin, lastl, n in u_list:
            active_s = f"{FG['grn']}yes{RESET}" if active else f"{FG['red']} no{RESET}"
            admin_s  = f"{FG['yel']}yes{RESET}" if admin  else f"{FG['dim']} no{RESET}"
            await self.session.write(
                f"  {FG['wht']}{uid:<4}{RESET}"
                f"{FG['grn']}{name[:18]:<18}{RESET}"
                f"{active_s:<20}{admin_s:<20}"
                f"{FG['dim']}{lastl:<14}{RESET}"
                f"{FG['cyan']}{n}{RESET}\r\n")
        await self.session.write('\r\n' + footer(_w) + '\r\n')
        choice = (await self.session.read_line(_p('User ID to edit (or Q): ')) or '').strip()
        if choice.upper() == 'Q' or not choice:
            return
        try:
            uid = int(choice)
        except ValueError:
            continue
        await self._sysop_edit_user(uid)
BBSMenuUI.sysop_users = _sysop_users


async def _sysop_edit_user(self, uid):
    from anetbbs.models import db, User
    from .ansi_ui import banner, menu_item, footer, FG, RESET, prompt as _p, ui_width
    with _app().app_context():
        u = User.query.get(uid)
        if not u:
            await self.session.write(f"\r\n{FG['red']}No such user.{RESET}\r\n")
            await self.session.read_line("Press Enter...")
            return
        info = (u.username, u.email, u.is_active, u.is_admin)
    while True:
        _w = ui_width(self.session)
        await self.session.write('\x1b[2J\x1b[H')
        await self.session.write(banner(f'Edit User #{uid}', _w))
        active_s = f"{FG['grn']}yes{RESET}" if info[2] else f"{FG['red']}no{RESET}"
        admin_s  = f"{FG['yel']}yes{RESET}" if info[3] else f"{FG['dim']}no{RESET}"
        await self.session.write(
            f"  {FG['cyan']}User:{RESET}   {FG['wht']}{info[0]}{RESET}\r\n"
            f"  {FG['cyan']}Email:{RESET}  {FG['dim']}{info[1]}{RESET}\r\n"
            f"  {FG['cyan']}Active:{RESET} {active_s}    "
            f"{FG['cyan']}Admin:{RESET} {admin_s}\r\n\r\n")
        for hk, lbl in (('T', 'Toggle active'),
                        ('A', 'Toggle admin'),
                        ('P', 'Reset password'),
                        ('D', 'Delete user (PERMANENT)'),
                        ('Q', 'Back')):
            await self.session.write(menu_item(hk, lbl, _w) + '\r\n')
        await self.session.write('\r\n' + footer(_w) + '\r\n')
        choice = (await self.session.read_line(_p('Choice: ')) or '').strip().upper()
        if choice == 'Q' or not choice:
            return
        # Real gap found in a security/performance audit: web/admin.py's
        # edit_user()/delete_user()/toggle_ban() all refuse to let an
        # admin demote/deactivate/delete their OWN account (self.id ==
        # current_user.id), with the exact reasoning that a stray
        # keypress could lock the whole panel out with no other admin
        # necessarily around to undo it -- but this terminal
        # counterpart, reachable by any sysop over telnet/SSH, had none
        # of those three guards. Same self-check, same reasoning, just
        # keyed off the terminal session's own user id instead of
        # flask_login's current_user.
        is_self = (uid == (self.session.user or {}).get('id'))
        with _app().app_context():
            u = User.query.get(uid)
            if not u:
                return
            if choice == 'T':
                if is_self:
                    await self.session.write(
                        f"\r\n{FG['red']}You cannot deactivate your own account.{RESET}\r\n")
                else:
                    u.is_active = not u.is_active
                    info = (u.username, u.email, u.is_active, u.is_admin)
                    await self.session.write(
                        f"\r\n{FG['grn']}Active toggled to {u.is_active}.{RESET}\r\n")
            elif choice == 'A':
                if is_self:
                    await self.session.write(
                        f"\r\n{FG['red']}You cannot change your own admin status.{RESET}\r\n")
                else:
                    u.is_admin = not u.is_admin
                    info = (u.username, u.email, u.is_active, u.is_admin)
                    await self.session.write(
                        f"\r\n{FG['grn']}Admin toggled to {u.is_admin}.{RESET}\r\n")
            elif choice == 'P':
                new = await self.session.read_line("New password: ")
                if new:
                    u.set_password(new)
                    await self.session.write(f"\r\n{FG['grn']}Password updated.{RESET}\r\n")
            elif choice == 'D':
                if is_self:
                    await self.session.write(
                        f"\r\n{FG['red']}You cannot delete your own account.{RESET}\r\n")
                else:
                    confirm = await self.session.read_line(
                        f"\r\n{FG['red']}Type DELETE to confirm: {RESET}")
                    if confirm == 'DELETE':
                        # Unlink private messages first (kept for sysop
                        # review) so a reused id can't inherit them.
                        from anetbbs.messaging.recipients import \
                            detach_user_from_messages
                        detach_user_from_messages(db.session.connection(), u.id)
                        db.session.delete(u)
                        db.session.commit()
                        await self.session.write(f"\r\n{FG['red']}User deleted.{RESET}\r\n")
                        await self.session.read_line("Press Enter...")
                        return
            db.session.commit()
BBSMenuUI._sysop_edit_user = _sysop_edit_user


async def _sysop_boards(self):
    from anetbbs.models import db, Board
    from .ansi_ui import write_menu_art, banner, menu_item, footer, FG, RESET, prompt as _p, ui_width
    while True:
        with _app().app_context():
            boards = Board.query.order_by(Board.order, Board.name).all()
            b_list = [(b.id, b.name, b.description or '', b.is_active, b.posts.count()) for b in boards]
        _w = ui_width(self.session)
        _name_w = max(25, _w - 26)
        _desc_w = max(60, _w - 12)
        if not await write_menu_art(self.session, 'sysop_boards'):
            await self.session.write('\x1b[2J\x1b[H')
            await self.session.write(banner('Manage Boards', _w))
        for bid, name, desc, active, count in b_list:
            mark = f"{FG['grn']}*{RESET}" if active else f"{FG['red']}X{RESET}"
            await self.session.write(
                f"  [{mark}] {FG['wht']}{bid:<3}{RESET} "
                f"{FG['grn']}{name[:_name_w]:<{_name_w}}{RESET} "
                f"{FG['cyan']}({count:4d} threads){RESET}\r\n")
            if desc:
                await self.session.write(f"          {FG['dim']}{desc[:_desc_w]}{RESET}\r\n")
        await self.session.write('\r\n')
        await self.session.write(menu_item('N', 'New board', _w) + '\r\n')
        await self.session.write(menu_item('M', 'Bulletins', _w) + '\r\n')
        await self.session.write(menu_item('Q', 'Back', _w) + '\r\n')
        await self.session.write(f"  {FG['dim']}Or enter a board ID to edit{RESET}\r\n")
        await self.session.write('\r\n' + footer(_w) + '\r\n')
        choice = (await self.session.read_line(_p('Choice: ')) or '').strip()
        u = choice.upper()
        if u == 'Q' or not choice:
            return
        if u == 'M':
            await self.sysop_bulletins()
            continue
        if u == 'N':
            name = (await self.session.read_line("Board name: ") or '').strip()
            if not name:
                continue
            desc = (await self.session.read_line("Description: ") or '').strip()
            with _app().app_context():
                db.session.add(Board(name=name[:100], description=desc, is_active=True))
                db.session.commit()
            await self.session.write(f"\r\n{FG['grn']}Board created.{RESET}\r\n")
            continue
        try:
            bid = int(choice)
        except ValueError:
            continue
        with _app().app_context():
            b = Board.query.get(bid)
            if not b:
                await self.session.write(f"\r\n{FG['red']}Board not found.{RESET}\r\n")
                continue
            await self.session.write(
                f"\r\n{FG['cyan']}Editing board #{bid}: {FG['wht']}{b.name}{RESET}\r\n"
                f"  {FG['yel']}[T]{RESET} toggle active  "
                f"{FG['yel']}[R]{RESET} rename  "
                f"{FG['yel']}[X]{RESET} delete  "
                f"{FG['yel']}[Q]{RESET} back\r\n")
            sub = (await self.session.read_line(_p('Choice: ')) or '').strip().upper()
            if sub == 'T':
                b.is_active = not b.is_active
                await self.session.write(f"\r\n{FG['grn']}Active toggled.{RESET}\r\n")
            elif sub == 'R':
                new = (await self.session.read_line("New name: ") or '').strip()
                if new:
                    b.name = new[:100]
                    await self.session.write(f"\r\n{FG['grn']}Renamed.{RESET}\r\n")
            elif sub == 'X':
                confirm = await self.session.read_line(
                    f"\r\n{FG['red']}Type DELETE to confirm: {RESET}")
                if confirm == 'DELETE':
                    db.session.delete(b)
                    await self.session.write(f"\r\n{FG['red']}Deleted.{RESET}\r\n")
            db.session.commit()
BBSMenuUI.sysop_boards = _sysop_boards


async def _sysop_bulletins(self):
    from anetbbs.models import db, Message as Bulletin
    from .ansi_ui import FG, RESET

    def _fetch_rows():
        with _app().app_context():
            rows = Bulletin.query.order_by(Bulletin.created_at.desc()).limit(100).all()
            return [(b.id, b.title, b.is_pinned, b.created_at, b.expires_at) for b in rows]

    def render_row(idx, row, selected):
        bid, title, pinned, created, expires = row
        pin = f"{FG['yel']}PIN{RESET}" if pinned else '   '
        ts = fmt_eastern(created, '%Y-%m-%d', '?')
        return f"  {pin} {FG['wht']}{bid:>4}{RESET}  {ts}  {FG['grn']}{title[:50]}{RESET}"

    def render_hint_extra(sel, total):
        return (f"{FG['cyan']}P{RESET}=toggle pin  {FG['cyan']}X{RESET}=purge expired  "
                f"{FG['cyan']}D{RESET}=delete  {FG['cyan']}Q{RESET}=back")

    async def _toggle_pin(ui, row):
        bid = row[0]
        with _app().app_context():
            b = Bulletin.query.get(bid)
            if b:
                b.is_pinned = not b.is_pinned
                db.session.commit()

    async def _purge_expired(ui, row):
        with _app().app_context():
            n = Bulletin.query.filter(
                Bulletin.expires_at.isnot(None),
                Bulletin.expires_at < datetime.utcnow()).delete()
            db.session.commit()
        await ui.session.write(f"\r\n{FG['grn']}Purged {n} expired bulletin(s).{RESET}\r\n")
        await ui.session.read_line("Press Enter...")

    async def _delete(ui, row):
        bid, title = row[0], row[1]
        confirm = await ui.session.read_line(
            f"\r\n{FG['red']}Type DELETE to remove '{title[:40]}': {RESET}")
        if confirm == 'DELETE':
            with _app().app_context():
                b = Bulletin.query.get(bid)
                if b:
                    db.session.delete(b)
                    db.session.commit()

    await self._sysop_record_list(
        'Bulletins', _fetch_rows, render_row, render_hint_extra,
        actions={'P': _toggle_pin, 'X': _purge_expired, 'D': _delete},
        empty_msg='No bulletins yet.')
BBSMenuUI.sysop_bulletins = _sysop_bulletins


# ---------------------------------------------------------------------------
# Echomail/Hub — networks, areas, QWK node requests, bad areas
# ---------------------------------------------------------------------------

async def _sysop_echomail_networks(self):
    from anetbbs.models import db, EchomailNetwork
    from .ansi_ui import FG, RESET

    def _fetch_rows():
        with _app().app_context():
            nets = EchomailNetwork.query.order_by(EchomailNetwork.name).all()
            return [(n.id, n.name, n.network_type, n.is_active) for n in nets]

    def render_row(idx, row, selected):
        nid, name, ntype, active = row
        mark = f"{FG['grn']}*{RESET}" if active else f"{FG['red']}X{RESET}"
        return f"  [{mark}] {FG['wht']}{nid:>3}{RESET}  {FG['grn']}{name[:30]:<30}{RESET} {FG['dim']}{ntype}{RESET}"

    def render_hint_extra(sel, total):
        return f"{FG['cyan']}T{RESET}=toggle active  {FG['cyan']}Enter{RESET}=areas  {FG['cyan']}Q{RESET}=back"

    async def _toggle(ui, row):
        nid = row[0]
        with _app().app_context():
            n = EchomailNetwork.query.get(nid)
            if n:
                n.is_active = not n.is_active
                db.session.commit()

    async def _open_areas(ui, row):
        await ui._sysop_echomail_areas(row[0], row[1])

    await self._sysop_record_list(
        'Echomail Networks', _fetch_rows, render_row, render_hint_extra,
        actions={'T': _toggle, 'ENTER': _open_areas},
        empty_msg='No echomail networks configured.')
BBSMenuUI.sysop_echomail_networks = _sysop_echomail_networks


async def _sysop_echomail_areas(self, network_id, network_name):
    from anetbbs.models import db, EchoArea
    from .ansi_ui import FG, RESET

    def _fetch_rows():
        with _app().app_context():
            areas = (EchoArea.query.filter_by(network_id=network_id)
                     .order_by(EchoArea.tag).all())
            # Counted: EchoArea.total_messages only moves on network
            # imports, never for local posts.
            from sqlalchemy import func as _func
            from anetbbs.models import db as _cdb, EchomailMessage as _CEM
            counts = dict(
                _cdb.session.query(_CEM.area_id, _func.count(_CEM.id))
                .filter(_CEM.area_id.in_([a.id for a in areas]))
                .group_by(_CEM.area_id).all()) if areas else {}
            return [(a.id, a.tag, a.is_active, a.is_subscribed, counts.get(a.id, 0))
                    for a in areas]

    def render_row(idx, row, selected):
        aid, tag, active, subbed, total = row
        a_mark = f"{FG['grn']}*{RESET}" if active else f"{FG['red']}X{RESET}"
        s_mark = f"{FG['cyan']}S{RESET}" if subbed else f"{FG['gry']}-{RESET}"
        return (f"  [{a_mark}{s_mark}] {FG['wht']}{aid:>4}{RESET}  "
                f"{FG['grn']}{tag[:35]:<35}{RESET} {FG['dim']}{total:>6} msgs{RESET}")

    def render_hint_extra(sel, total):
        return (f"{FG['cyan']}T{RESET}=toggle active  {FG['cyan']}S{RESET}=toggle subscribed  "
                f"{FG['cyan']}Q{RESET}=back")

    async def _toggle_active(ui, row):
        aid = row[0]
        with _app().app_context():
            a = EchoArea.query.get(aid)
            if a:
                a.is_active = not a.is_active
                db.session.commit()

    async def _toggle_sub(ui, row):
        aid = row[0]
        with _app().app_context():
            a = EchoArea.query.get(aid)
            if a:
                a.is_subscribed = not a.is_subscribed
                db.session.commit()

    await self._sysop_record_list(
        f'Areas: {network_name}', _fetch_rows, render_row, render_hint_extra,
        actions={'T': _toggle_active, 'S': _toggle_sub},
        empty_msg='No areas on this network.')
BBSMenuUI._sysop_echomail_areas = _sysop_echomail_areas


async def _sysop_qwk_requests(self):
    from anetbbs.models import db, QWKNodeRequest, QWKNode
    from .ansi_ui import FG, RESET

    def _fetch_rows():
        with _app().app_context():
            reqs = (QWKNodeRequest.query.filter_by(status='pending')
                    .order_by(QWKNodeRequest.created_at.asc()).all())
            return [(r.id, r.bbs_name, r.packet_id, r.sysop_name or '',
                     r.email or '') for r in reqs]

    def render_row(idx, row, selected):
        rid, bbs, pid, sysop, email = row
        return (f"  {FG['wht']}{rid:>4}{RESET}  {FG['grn']}{bbs[:24]:<24}{RESET} "
                f"{FG['cyan']}{pid:<8}{RESET} {FG['dim']}{sysop[:20]}{RESET}")

    def render_hint_extra(sel, total):
        return f"{FG['cyan']}A{RESET}=approve  {FG['cyan']}X{RESET}=deny  {FG['cyan']}Q{RESET}=back"

    async def _approve(ui, row):
        import secrets, string
        rid = row[0]
        with _app().app_context():
            req = QWKNodeRequest.query.get(rid)
            if not req or req.status != 'pending':
                return
            pid = req.packet_id.upper()
            if QWKNode.query.filter_by(packet_id=pid).first():
                await ui.session.write(
                    f"\r\n{FG['red']}Packet ID {pid} already taken.{RESET}\r\n")
                await ui.session.read_line("Press Enter...")
                return
            alphabet = string.ascii_letters + string.digits
            password = ''.join(secrets.choice(alphabet) for _ in range(16))
            from anetbbs.models import _default_hub_identity_id
            node = QWKNode(packet_id=pid, name=req.bbs_name, sysop=req.sysop_name,
                           email=req.email, password=password, is_active=True,
                           hub_identity_id=req.hub_identity_id or _default_hub_identity_id(),
                           notes=f"Auto-created from node request #{req.id}.")
            db.session.add(node)
            db.session.flush()
            req.status = 'approved'
            req.reviewed_at = datetime.utcnow()
            req.reviewed_by = ui.session.user.get('username', 'sysop')
            req.generated_password = password
            req.node_id = node.id
            db.session.commit()
        await ui.session.write(f"\r\n{FG['grn']}Approved. QWK node {pid} created.{RESET}\r\n")
        await ui.session.read_line("Press Enter...")

    async def _deny(ui, row):
        rid, bbs = row[0], row[1]
        reason = (await ui.session.read_line(f"\r\nDeny reason for {bbs}: ") or '').strip()
        with _app().app_context():
            req = QWKNodeRequest.query.get(rid)
            if req and req.status == 'pending':
                req.status = 'denied'
                req.reviewed_at = datetime.utcnow()
                req.reviewed_by = ui.session.user.get('username', 'sysop')
                req.deny_reason = reason or None
                db.session.commit()

    await self._sysop_record_list(
        'QWK Node Requests', _fetch_rows, render_row, render_hint_extra,
        actions={'A': _approve, 'X': _deny},
        empty_msg='No pending QWK node requests.')
BBSMenuUI.sysop_qwk_requests = _sysop_qwk_requests


async def _sysop_bad_areas(self):
    from anetbbs.models import db, BadAreaLog
    from .ansi_ui import FG, RESET

    def _fetch_rows():
        with _app().app_context():
            rows = (BadAreaLog.query.order_by(BadAreaLog.count.desc())
                    .limit(100).all())
            return [(r.id, r.tag, r.network_id, r.count, r.sample_from or '')
                    for r in rows]

    def render_row(idx, row, selected):
        rid, tag, net_id, count, sample = row
        return (f"  {FG['wht']}{rid:>4}{RESET}  {FG['yel']}{tag[:30]:<30}{RESET} "
                f"{FG['cyan']}x{count:<4}{RESET} {FG['dim']}{sample[:20]}{RESET}")

    def render_hint_extra(sel, total):
        return f"{FG['cyan']}D{RESET}=dismiss  {FG['cyan']}Q{RESET}=back"

    async def _dismiss(ui, row):
        rid = row[0]
        with _app().app_context():
            r = BadAreaLog.query.get(rid)
            if r:
                db.session.delete(r)
                db.session.commit()

    await self._sysop_record_list(
        'Bad Areas (unrecognized tags)', _fetch_rows, render_row, render_hint_extra,
        actions={'D': _dismiss},
        empty_msg='No bad-area reports.')
BBSMenuUI.sysop_bad_areas = _sysop_bad_areas


async def _sysop_echomail(self):
    """Echomail/Hub sub-menu: Networks/Areas, QWK Node Requests, Bad Areas.

    Deliberately out of scope: full NetworkJoinRequest applicant approval
    (creates multiple node types + emails credentials -- web-only) and
    BinkP/QWK hub peer node CRUD (many fields, edit on web).

    Also deliberately out of scope, by the same design as the two
    items above: multi-hub-identity awareness. QWK Node Requests here
    always targets the install's DEFAULT hub identity (both this
    screen's approval and the terminal application wizard,
    _apply_qwk_node) -- a sysop running more than one hub identity
    manages the extra ones only through the web admin (Hub Management ->
    Hub Identities). See models.HubIdentity.
    """
    from .ansi_ui import banner, FG, RESET, ui_width
    # No hotkey letters shown/handled here -- _rss_lightbar reserves 'Q'
    # itself as the universal quit key, so a displayed "[Q]" hotkey would
    # be misleading (pressing Q always exits, never opens a row). Enter
    # + arrow navigation only, same convention as _ebook_pick_from_list.
    qwk_requests_label = 'QWK Node Requests'
    try:
        with _app().app_context():
            from anetbbs.models import HubIdentity
            if HubIdentity.query.count() > 1:
                qwk_requests_label = 'QWK Node Requests (default hub identity only)'
    except Exception:
        pass
    rows = [
        ('Networks / Areas', self.sysop_echomail_networks),
        (qwk_requests_label, self.sysop_qwk_requests),
        ('Bad Areas', self.sysop_bad_areas),
    ]

    async def render_header():
        await self.session.write(banner('Echomail / Hub', ui_width(self.session)))

    def render_row(idx, row, selected):
        label, _fn = row
        return f"  {FG['grn']}{idx+1}. {label}{RESET}"

    def render_hint(sel, total):
        return (f"  {FG['cyan']}{sel+1}/{total}{RESET} {FG['cyan']}Enter{RESET}=open  "
                f"{FG['cyan']}Q{RESET}=back")

    while True:
        result = await self._rss_lightbar(rows, render_header, render_row, render_hint)
        if result[0] == 'quit':
            return
        elif result[0] == 'enter':
            await rows[result[1]][1]()
BBSMenuUI.sysop_echomail = _sysop_echomail


async def _sysop_games(self):
    """Active game session list (disconnect) + TW2002 universe reset.

    Door executable-path CRUD (Game.add/edit) is left web-only -- many
    fields, low sysop-facing value from a terminal.
    """
    from anetbbs.models import db, GameSession, Game
    from .ansi_ui import FG, RESET

    def _fetch_rows():
        with _app().app_context():
            sessions = (GameSession.query.filter_by(status='active')
                       .order_by(GameSession.started_at.desc()).all())
            out = []
            for s in sessions:
                game = Game.query.get(s.game_id)
                out.append((s.id, game.name if game else '?', s.user_id,
                            s.node_number, s.started_at))
            return out

    def render_row(idx, row, selected):
        sid, gname, uid, node, started = row
        ts = fmt_eastern(started, '%H:%M', '?')
        return (f"  {FG['wht']}{sid:>4}{RESET}  {FG['grn']}{gname[:24]:<24}{RESET} "
                f"node {FG['cyan']}{node}{RESET}  since {FG['dim']}{ts}{RESET}")

    def render_hint_extra(sel, total):
        return (f"{FG['cyan']}D{RESET}=disconnect  {FG['cyan']}R{RESET}=reset TW2002 universe  "
                f"{FG['cyan']}Q{RESET}=back")

    async def _disconnect(ui, row):
        sid = row[0]
        from anetbbs.games.door_runner import terminate_session
        terminate_session(sid)
        with _app().app_context():
            gs = GameSession.query.get(sid)
            if gs:
                gs.status = 'completed'
                gs.ended_at = datetime.utcnow()
                db.session.commit()
        await ui.session.write(f"\r\n{FG['grn']}Session terminated.{RESET}\r\n")
        await ui.session.read_line("Press Enter...")

    async def _reset_tw2(ui, row):
        confirm = await ui.session.read_line(
            f"\r\n{FG['red']}Type DELETE to wipe the TW2002 universe: {RESET}")
        if confirm != 'DELETE':
            return
        from anetbbs.core.games_ops import reset_tw2_universe
        app = _app()
        with app.app_context():
            wiped = reset_tw2_universe(app)
        await ui.session.write(
            f"\r\n{FG['grn']}Universe reset -- {len(wiped)} file(s) removed.{RESET}\r\n"
            if wiped else f"\r\n{FG['dim']}Nothing to reset.{RESET}\r\n")
        await ui.session.read_line("Press Enter...")

    # TW2002 reset doesn't depend on any session being selected (or even
    # existing), so it can't be a row-relative _sysop_record_list action
    # -- that helper's empty-state path returns immediately with no
    # chance to press a hotkey when there are zero rows, which would
    # make reset unreachable on an install with nobody currently playing.
    # Offer it as its own prompt every time this screen is entered.
    resp = (await self.session.read_line(
        f"\r\n{FG['cyan']}R{RESET}=reset TW2002 universe, "
        f"{FG['cyan']}Enter{RESET}=view active sessions: ") or '').strip().upper()
    if resp == 'R':
        await _reset_tw2(self, None)
        return
    await self._sysop_record_list(
        'Active Game Sessions', _fetch_rows, render_row, render_hint_extra,
        actions={'D': _disconnect, 'R': _reset_tw2},
        empty_msg='No active game sessions.')
BBSMenuUI.sysop_games = _sysop_games


async def _sysop_wall(self):
    from anetbbs.models import db, WallPost
    from .ansi_ui import FG, RESET

    def _fetch_rows():
        with _app().app_context():
            posts = (WallPost.query.filter_by(is_deleted=False)
                    .order_by(WallPost.created_at.desc()).limit(100).all())
            return [(p.id, p.username, p.line1, p.origin_bbs) for p in posts]

    def render_row(idx, row, selected):
        pid, uname, line1, origin = row
        from ..core.text_safety import strip_untrusted_escapes as _su
        uname, origin = _su(uname) or '?', _su(origin)   # audit M-5
        tag = f" {FG['cyan']}[{origin}]{RESET}" if origin else ''
        clean = re.sub(r'\|\d{2}', '', _su(line1))
        return f"  {FG['wht']}{pid:>4}{RESET}  {FG['grn']}{uname[:15]:<15}{RESET}{tag} {clean[:40]}"

    def render_hint_extra(sel, total):
        return f"{FG['cyan']}D{RESET}=delete  {FG['cyan']}Q{RESET}=back"

    async def _delete(ui, row):
        pid = row[0]
        with _app().app_context():
            p = WallPost.query.get(pid)
            if p:
                p.is_deleted = True
                db.session.commit()

    await self._sysop_record_list(
        'Wall Moderation', _fetch_rows, render_row, render_hint_extra,
        actions={'D': _delete},
        empty_msg='No wall posts.')
BBSMenuUI.sysop_wall = _sysop_wall


async def _sysop_file_queue(self):
    from anetbbs.models import db, User, FileQueueEntry
    from .file_ingest import UploadError, approve_entry, reject_entry
    from .ansi_ui import FG, RESET

    from .file_queue_schema import queue_schema_ready
    if (_app().config.get('FILE_QUEUE_MIGRATION_FAILED', False)
            or not await asyncio.to_thread(queue_schema_ready, _app())):
        message = _app().config.get('FILE_QUEUE_MIGRATION_WARNING') or (
            'File uploads are disabled: file queue upgrade needs administrator attention.')
        await self.session.write(f"\r\n{FG['red']}{_strip_untrusted(message)}{RESET}\r\n")
        await self.session.read_line('Press Enter...')
        return

    def _fetch_rows():
        with _app().app_context():
            actor = db.session.get(User, self.session.user.get('id'), populate_existing=True)
            if actor is None or not actor.is_admin or not actor.is_active or actor.is_locked:
                return []
            rows = (FileQueueEntry.query.filter_by(status='pending')
                    .order_by(FileQueueEntry.created_at.asc()).all())
            return [(e.id, e.filename, e.file_area_id, e.size_bytes or 0,
                     e.user_id) for e in rows]

    def render_row(idx, row, selected):
        eid, fname, area_id, size, uid = row
        kb = (size or 0) // 1024
        name = _strip_untrusted(fname)
        return f"  {FG['wht']}{eid:>4}{RESET}  {FG['grn']}{name[:40]:<40}{RESET} {FG['dim']}{kb:>6} KB{RESET}"

    def render_hint_extra(sel, total):
        return f"{FG['cyan']}A{RESET}=approve  {FG['cyan']}X{RESET}=reject  {FG['cyan']}Q{RESET}=back"

    async def _approve(ui, row):
        def approve():
            # Approval re-scans and copies the file: keep it off the loop.
            with _app().app_context():
                entry = db.session.get(FileQueueEntry, row[0])
                if entry is None:
                    return False
                approve_entry(entry, ui.session.user)
                return True
        try:
            if not await asyncio.to_thread(approve):
                return
        except UploadError as error:
            message = error.message
            await ui.session.write(f"\r\n{FG['red']}{_strip_untrusted(message)}{RESET}\r\n")
        else:
            await ui.session.write(f"\r\n{FG['grn']}Approved.{RESET}\r\n")
        await ui.session.read_line('Press Enter...')

    async def _reject(ui, row):
        reason = (await ui.session.read_line('\r\nReject reason: ') or '').strip()
        def reject():
            with _app().app_context():
                entry = db.session.get(FileQueueEntry, row[0])
                if entry is None:
                    return False
                reject_entry(entry, ui.session.user, reason=reason)
                return True
        try:
            if not await asyncio.to_thread(reject):
                return
        except UploadError as error:
            message = error.message
            await ui.session.write(f"\r\n{FG['red']}{_strip_untrusted(message)}{RESET}\r\n")
            await ui.session.read_line('Press Enter...')

    await self._sysop_record_list(
        'File Upload Queue', _fetch_rows, render_row, render_hint_extra,
        actions={'A': _approve, 'X': _reject},
        empty_msg='No files pending review.')
BBSMenuUI.sysop_file_queue = _sysop_file_queue


def _schedule_to_text(sched):
    kind = (sched or {}).get('kind', 'daily')
    if kind == 'daily':
        return f"daily {sched.get('time', '03:00')}"
    if kind == 'hourly':
        return f"hourly {int(sched.get('minute', 0)):02d}"
    if kind == 'weekly':
        return f"weekly {int(sched.get('day', 6))} {sched.get('time', '04:00')}"
    if kind == 'interval':
        return f"interval {sched.get('minutes', 60)}"
    return f"unknown ({kind})"


def _parse_schedule_text(text):
    """Parse 'daily HH:MM' / 'hourly MM' / 'weekly D HH:MM' / 'interval N'.
    Returns (schedule_dict, error_or_None)."""
    parts = (text or '').strip().split()
    if not parts:
        return None, 'empty'
    kind = parts[0].lower()
    try:
        if kind == 'daily' and len(parts) == 2:
            return {'kind': 'daily', 'time': parts[1]}, None
        if kind == 'hourly' and len(parts) == 2:
            m = int(parts[1])
            return ({'kind': 'hourly', 'minute': m}, None) if 0 <= m < 60 else (None, 'minute must be 0..59')
        if kind == 'weekly' and len(parts) == 3:
            d = int(parts[1])
            return ({'kind': 'weekly', 'day': d, 'time': parts[2]}, None) if 0 <= d < 7 else (None, 'day must be 0..6 (0=Mon)')
        if kind == 'interval' and len(parts) == 2:
            n = int(parts[1])
            return ({'kind': 'interval', 'minutes': n}, None) if n >= 1 else (None, 'minutes must be >= 1')
    except ValueError:
        return None, 'bad number'
    return None, "format: 'daily HH:MM' / 'hourly MM' / 'weekly D HH:MM' / 'interval N'"


async def _sysop_events(self):
    """ScheduledEvent CRUD -- cron-style maintenance jobs (ScheduledEvent),
    not the user-facing CalendarEvent (that stays web-only)."""
    import json as _json
    from anetbbs.models import db, ScheduledEvent
    from anetbbs.events.handlers import REGISTRY, HANDLER_META
    from anetbbs.events.runner import fire
    from .ansi_ui import FG, RESET

    def _fetch_rows():
        with _app().app_context():
            evs = ScheduledEvent.query.order_by(ScheduledEvent.name).all()
            return [(e.id, e.name, e.handler_key, e.is_enabled,
                     e.last_status or '-', e.schedule_json) for e in evs]

    def render_row(idx, row, selected):
        eid, name, hkey, enabled, status, _sched = row
        mark = f"{FG['grn']}*{RESET}" if enabled else f"{FG['red']}X{RESET}"
        st_color = FG['grn'] if status == 'ok' else (FG['red'] if status == 'fail' else FG['dim'])
        label = HANDLER_META.get(hkey, (hkey, ''))[0]
        return (f"  [{mark}] {FG['wht']}{eid:>3}{RESET}  {FG['grn']}{name[:26]:<26}{RESET} "
                f"{FG['cyan']}{label[:22]:<22}{RESET} {st_color}{status}{RESET}")

    def render_hint_extra(sel, total):
        return (f"{FG['cyan']}T{RESET}=toggle  {FG['cyan']}G{RESET}=run now  "
                f"{FG['cyan']}N{RESET}=new  {FG['cyan']}X{RESET}=delete  "
                f"{FG['cyan']}Enter{RESET}=edit  {FG['cyan']}Q{RESET}=back")

    async def _toggle(ui, row):
        eid = row[0]
        with _app().app_context():
            e = ScheduledEvent.query.get(eid)
            if e:
                e.is_enabled = not e.is_enabled
                db.session.commit()

    async def _run_now(ui, row):
        eid = row[0]
        app = _app()
        with app.app_context():
            ok, out = fire(app, eid)
        await ui.session.write(
            f"\r\n{FG['grn'] if ok else FG['red']}{'OK' if ok else 'FAILED'}{RESET}: "
            f"{(out or '')[:300]}\r\n")
        await ui.session.read_line("Press Enter...")

    async def _delete(ui, row):
        eid, name = row[0], row[1]
        confirm = await ui.session.read_line(
            f"\r\n{FG['red']}Type DELETE to remove '{name[:30]}': {RESET}")
        if confirm == 'DELETE':
            with _app().app_context():
                e = ScheduledEvent.query.get(eid)
                if e:
                    db.session.delete(e)
                    db.session.commit()

    async def _pick_handler(ui):
        keys = list(HANDLER_META.keys())
        rows = [(k, HANDLER_META[k][0], HANDLER_META[k][1]) for k in keys]

        async def render_header():
            from .ansi_ui import banner, ui_width
            await ui.session.write(banner('Pick a Handler', ui_width(ui.session)))

        def render_row2(idx, row, selected):
            k, label, desc = row
            return f"  {FG['grn']}{label[:28]:<28}{RESET} {FG['dim']}{desc[:40]}{RESET}"

        def render_hint2(sel, total):
            return f"  {FG['cyan']}{sel+1}/{total}{RESET} {FG['cyan']}Enter{RESET}=pick  {FG['cyan']}Q{RESET}=cancel"

        result = await ui._rss_lightbar(rows, render_header, render_row2, render_hint2)
        if result[0] == 'enter':
            return rows[result[1]][0]
        return None

    async def _new_or_edit(ui, row):
        eid = row[0] if row else None
        with _app().app_context():
            e = ScheduledEvent.query.get(eid) if eid else None
            cur_name = e.name if e else ''
            cur_hkey = e.handler_key if e else ''
            cur_sched = _json.loads(e.schedule_json) if e else {'kind': 'daily', 'time': '03:00'}
            cur_params = e.params_json if e else '{}'

        name = (await ui.session.read_line(
            f"Name [{cur_name}]: ") or '').strip() or cur_name
        if not name:
            return
        handler_key = await _pick_handler(ui)
        if not handler_key:
            handler_key = cur_hkey
        if not handler_key or handler_key not in REGISTRY:
            await ui.session.write(f"\r\n{FG['red']}A handler is required.{RESET}\r\n")
            await ui.session.read_line("Press Enter...")
            return
        sched_text = (await ui.session.read_line(
            f"Schedule [{_schedule_to_text(cur_sched)}]: ") or '').strip()
        sched, err = _parse_schedule_text(sched_text) if sched_text else (cur_sched, None)
        if err:
            await ui.session.write(f"\r\n{FG['red']}{err}{RESET}\r\n")
            await ui.session.read_line("Press Enter...")
            return
        params_text = (await ui.session.read_line(
            f"Params JSON [{cur_params}]: ") or '').strip() or cur_params
        try:
            parsed = _json.loads(params_text or '{}')
            if not isinstance(parsed, dict):
                raise ValueError
        except (ValueError, _json.JSONDecodeError):
            await ui.session.write(f"\r\n{FG['red']}Params must be a JSON object.{RESET}\r\n")
            await ui.session.read_line("Press Enter...")
            return
        with _app().app_context():
            if eid:
                e = ScheduledEvent.query.get(eid)
            else:
                e = ScheduledEvent(is_enabled=True)
                db.session.add(e)
            e.name = name[:120]
            e.handler_key = handler_key
            e.schedule_json = _json.dumps(sched)
            e.params_json = _json.dumps(parsed)
            db.session.commit()
        await ui.session.write(f"\r\n{FG['grn']}Saved.{RESET}\r\n")
        await ui.session.read_line("Press Enter...")

    await self._sysop_record_list(
        'Scheduled Events', _fetch_rows, render_row, render_hint_extra,
        actions={'T': _toggle, 'G': _run_now, 'X': _delete,
                 'N': lambda ui, row: _new_or_edit(ui, None),
                 'ENTER': _new_or_edit},
        empty_msg='No scheduled events. Press N to create one.')
BBSMenuUI.sysop_events = _sysop_events


async def _sysop_rss_admin(self):
    from anetbbs.models import db, RssFeed
    from .ansi_ui import FG, RESET

    def _fetch_rows():
        with _app().app_context():
            feeds = RssFeed.query.order_by(RssFeed.sort_order, RssFeed.name).all()
            return [(f.id, f.name, f.url, f.category, f.is_active) for f in feeds]

    def render_row(idx, row, selected):
        fid, name, url, cat, active = row
        mark = f"{FG['grn']}*{RESET}" if active else f"{FG['red']}X{RESET}"
        return f"  [{mark}] {FG['wht']}{fid:>3}{RESET}  {FG['grn']}{name[:28]:<28}{RESET} {FG['dim']}{cat}{RESET}"

    def render_hint_extra(sel, total):
        return (f"{FG['cyan']}T{RESET}=toggle  {FG['cyan']}F{RESET}=refresh now  "
                f"{FG['cyan']}N{RESET}=new  {FG['cyan']}X{RESET}=delete  "
                f"{FG['cyan']}Enter{RESET}=edit  {FG['cyan']}Q{RESET}=back")

    async def _toggle(ui, row):
        fid = row[0]
        with _app().app_context():
            f = RssFeed.query.get(fid)
            if f:
                f.is_active = not f.is_active
                db.session.commit()

    async def _refresh(ui, row):
        fid = row[0]
        # _import_one_feed() pushes its own app_context internally --
        # don't wrap it in another one here.
        from anetbbs.rss.poller import _import_one_feed
        try:
            n = _import_one_feed(_app(), fid)
        except Exception as exc:
            await ui.session.write(f"\r\n{FG['red']}Refresh failed: {exc}{RESET}\r\n")
            await ui.session.read_line("Press Enter...")
            return
        await ui.session.write(f"\r\n{FG['grn']}{n} new item(s) fetched.{RESET}\r\n")
        await ui.session.read_line("Press Enter...")

    async def _delete(ui, row):
        fid, name = row[0], row[1]
        confirm = await ui.session.read_line(
            f"\r\n{FG['red']}Type DELETE to remove '{name[:30]}': {RESET}")
        if confirm == 'DELETE':
            with _app().app_context():
                f = RssFeed.query.get(fid)
                if f:
                    db.session.delete(f)
                    db.session.commit()

    async def _new_or_edit(ui, row):
        fid = row[0] if row else None
        with _app().app_context():
            f = RssFeed.query.get(fid) if fid else None
            cur_name, cur_url = (f.name, f.url) if f else ('', '')
            cur_cat = f.category if f else 'general'

        name = (await ui.session.read_line(f"Name [{cur_name}]: ") or '').strip() or cur_name
        url = (await ui.session.read_line(f"Feed URL [{cur_url}]: ") or '').strip() or cur_url
        if not name or not url:
            await ui.session.write(f"\r\n{FG['red']}Name and URL are required.{RESET}\r\n")
            await ui.session.read_line("Press Enter...")
            return
        cat = (await ui.session.read_line(f"Category [{cur_cat}]: ") or '').strip() or cur_cat
        with _app().app_context():
            if not fid and RssFeed.query.filter_by(url=url).first():
                await ui.session.write(f"\r\n{FG['red']}That URL is already subscribed.{RESET}\r\n")
                await ui.session.read_line("Press Enter...")
                return
            if fid:
                f = RssFeed.query.get(fid)
            else:
                f = RssFeed(url=url, is_active=True)
                db.session.add(f)
            f.name = name[:120]
            f.url = url[:500]
            f.category = cat[:60]
            db.session.commit()
            new_id = f.id
        await ui.session.write(f"\r\n{FG['grn']}Saved.{RESET}\r\n")
        try:
            from anetbbs.rss.poller import _import_one_feed
            _import_one_feed(_app(), new_id)
        except Exception:
            pass
        await ui.session.read_line("Press Enter...")

    await self._sysop_record_list(
        'RSS Feeds', _fetch_rows, render_row, render_hint_extra,
        actions={'T': _toggle, 'F': _refresh, 'X': _delete,
                 'N': lambda ui, row: _new_or_edit(ui, None),
                 'ENTER': _new_or_edit},
        empty_msg='No RSS feeds yet. Press N to add one.')
BBSMenuUI.sysop_rss_admin = _sysop_rss_admin


async def _sysop_login_modules(self):
    from anetbbs.models import db, LoginModule
    from .ansi_ui import FG, RESET

    _MODULE_TYPES = ('wall', 'ansi', 'shell', 'door_game', 'door_native', 'door_python')

    def _fetch_rows():
        with _app().app_context():
            mods = LoginModule.query.order_by(LoginModule.sort_order).all()
            return [(m.id, m.name, m.event_type, m.module_type, m.is_active)
                    for m in mods]

    def render_row(idx, row, selected):
        mid, name, ev, mtype, active = row
        mark = f"{FG['grn']}*{RESET}" if active else f"{FG['red']}X{RESET}"
        return (f"  [{mark}] {FG['wht']}{mid:>3}{RESET}  {FG['grn']}{name[:24]:<24}{RESET} "
                f"{FG['cyan']}{ev:<7}{RESET} {FG['dim']}{mtype}{RESET}")

    def render_hint_extra(sel, total):
        return (f"{FG['cyan']}T{RESET}=toggle  {FG['cyan']}N{RESET}=new  "
                f"{FG['cyan']}X{RESET}=delete  {FG['cyan']}Enter{RESET}=edit  "
                f"{FG['cyan']}Q{RESET}=back")

    async def _toggle(ui, row):
        mid = row[0]
        with _app().app_context():
            m = LoginModule.query.get(mid)
            if m:
                m.is_active = not m.is_active
                db.session.commit()

    async def _delete(ui, row):
        mid, name = row[0], row[1]
        confirm = await ui.session.read_line(
            f"\r\n{FG['red']}Type DELETE to remove '{name[:30]}': {RESET}")
        if confirm == 'DELETE':
            with _app().app_context():
                m = LoginModule.query.get(mid)
                if m:
                    db.session.delete(m)
                    db.session.commit()

    async def _new_or_edit(ui, row):
        mid = row[0] if row else None
        with _app().app_context():
            m = LoginModule.query.get(mid) if mid else None
            cur_name = m.name if m else ''
            cur_ev = m.event_type if m else 'logon'
            cur_mtype = m.module_type if m else 'wall'
            cur_params = m.params_json if m else '{}'

        name = (await ui.session.read_line(f"Name [{cur_name}]: ") or '').strip() or cur_name
        if not name:
            return
        ev = (await ui.session.read_line(
            f"Event type [logon/logoff] [{cur_ev}]: ") or '').strip().lower() or cur_ev
        if ev not in ('logon', 'logoff'):
            await ui.session.write(f"\r\n{FG['red']}Must be logon or logoff.{RESET}\r\n")
            await ui.session.read_line("Press Enter...")
            return
        mtype = (await ui.session.read_line(
            f"Module type [{'/'.join(_MODULE_TYPES)}] [{cur_mtype}]: ")
            or '').strip().lower() or cur_mtype
        if mtype not in _MODULE_TYPES:
            await ui.session.write(f"\r\n{FG['red']}Unknown module type.{RESET}\r\n")
            await ui.session.read_line("Press Enter...")
            return
        params = (await ui.session.read_line(
            f"Params JSON [{cur_params}]: ") or '').strip() or cur_params
        import json as _json
        try:
            parsed = _json.loads(params or '{}')
            if not isinstance(parsed, dict):
                raise ValueError
        except (ValueError, _json.JSONDecodeError):
            await ui.session.write(f"\r\n{FG['red']}Params must be a JSON object.{RESET}\r\n")
            await ui.session.read_line("Press Enter...")
            return
        with _app().app_context():
            if mid:
                m = LoginModule.query.get(mid)
            else:
                m = LoginModule(is_active=True)
                db.session.add(m)
            m.name = name[:100]
            m.event_type = ev
            m.module_type = mtype
            m.params_json = _json.dumps(parsed)
            db.session.commit()
        await ui.session.write(f"\r\n{FG['grn']}Saved.{RESET}\r\n")
        await ui.session.read_line("Press Enter...")

    await self._sysop_record_list(
        'Login/Logoff Modules', _fetch_rows, render_row, render_hint_extra,
        actions={'T': _toggle, 'X': _delete,
                 'N': lambda ui, row: _new_or_edit(ui, None),
                 'ENTER': _new_or_edit},
        empty_msg='No login/logoff modules yet. Press N to add one.')
BBSMenuUI.sysop_login_modules = _sysop_login_modules


_WEBHOOK_EVENTS = ('shout', 'post', 'bulletin', 'login', 'achievement',
                   'broadcast', 'sysop_page', 'echomail')


async def _sysop_webhooks(self):
    from anetbbs.models import db, Webhook
    from .ansi_ui import FG, RESET

    def _fetch_rows():
        with _app().app_context():
            hooks = Webhook.query.order_by(Webhook.name).all()
            return [(w.id, w.name, w.event, w.url, w.is_active, w.last_status)
                    for w in hooks]

    def render_row(idx, row, selected):
        wid, name, event, url, active, last_status = row
        mark = f"{FG['grn']}*{RESET}" if active else f"{FG['red']}X{RESET}"
        st = f"{FG['dim']}{last_status or '-'}{RESET}"
        return (f"  [{mark}] {FG['wht']}{wid:>3}{RESET}  {FG['grn']}{name[:20]:<20}{RESET} "
                f"{FG['cyan']}{event:<11}{RESET} {st}")

    def render_hint_extra(sel, total):
        return (f"{FG['cyan']}T{RESET}=toggle  {FG['cyan']}N{RESET}=new  "
                f"{FG['cyan']}X{RESET}=delete  {FG['cyan']}Enter{RESET}=edit  "
                f"{FG['cyan']}Q{RESET}=back")

    async def _toggle(ui, row):
        wid = row[0]
        with _app().app_context():
            w = Webhook.query.get(wid)
            if w:
                w.is_active = not w.is_active
                db.session.commit()

    async def _delete(ui, row):
        wid, name = row[0], row[1]
        confirm = await ui.session.read_line(
            f"\r\n{FG['red']}Type DELETE to remove '{name[:30]}': {RESET}")
        if confirm == 'DELETE':
            with _app().app_context():
                w = Webhook.query.get(wid)
                if w:
                    db.session.delete(w)
                    db.session.commit()

    async def _new_or_edit(ui, row):
        wid = row[0] if row else None
        with _app().app_context():
            w = Webhook.query.get(wid) if wid else None
            cur_name = w.name if w else ''
            cur_url = w.url if w else ''
            cur_event = w.event if w else 'shout'
            cur_secret = w.secret if w else ''

        name = (await ui.session.read_line(f"Name [{cur_name}]: ") or '').strip() or cur_name
        url = (await ui.session.read_line(f"POST URL [{cur_url}]: ") or '').strip() or cur_url
        if not name or not url:
            await ui.session.write(f"\r\n{FG['red']}Name and URL are required.{RESET}\r\n")
            await ui.session.read_line("Press Enter...")
            return
        event = (await ui.session.read_line(
            f"Event [{'/'.join(_WEBHOOK_EVENTS)}] [{cur_event}]: ")
            or '').strip().lower() or cur_event
        if event not in _WEBHOOK_EVENTS:
            await ui.session.write(f"\r\n{FG['red']}Unknown event type.{RESET}\r\n")
            await ui.session.read_line("Press Enter...")
            return
        secret = (await ui.session.read_line(
            "Bearer secret (blank = keep current): ") or '').strip() or cur_secret
        with _app().app_context():
            if wid:
                w = Webhook.query.get(wid)
            else:
                w = Webhook(is_active=True)
                db.session.add(w)
            w.name = name[:120]
            w.url = url[:500]
            w.event = event
            w.secret = secret[:120] if secret else None
            db.session.commit()
        await ui.session.write(f"\r\n{FG['grn']}Saved.{RESET}\r\n")
        await ui.session.read_line("Press Enter...")

    await self._sysop_record_list(
        'Webhooks', _fetch_rows, render_row, render_hint_extra,
        actions={'T': _toggle, 'X': _delete,
                 'N': lambda ui, row: _new_or_edit(ui, None),
                 'ENTER': _new_or_edit},
        empty_msg='No webhooks configured. Press N to add one.')
BBSMenuUI.sysop_webhooks = _sysop_webhooks


async def _sysop_broadcast_compose(self):
    from anetbbs.models import db, SysopBroadcast
    from .ansi_ui import banner, FG, RESET, ui_width
    _w = ui_width(self.session)
    await self.session.write('\x1b[2J\x1b[H')
    await self.session.write(banner('Sysop Broadcast', _w))
    text = (await self.session.read_line(
        f"  {FG['cyan']}One-line broadcast:{RESET} ") or '').strip()
    if not text:
        return
    ttl = (await self.session.read_line(
        f"  {FG['cyan']}Expires in N minutes (blank = never):{RESET} ") or '').strip()
    expires = None
    if ttl:
        try:
            expires = datetime.utcnow() + timedelta(minutes=int(ttl))
        except ValueError:
            pass
    with _app().app_context():
        bcast = SysopBroadcast(sender_id=self.session.user.get('id'),
                               text=text[:2000], expires_at=expires)
        db.session.add(bcast)
        db.session.commit()
        bcast_id, created = bcast.id, bcast.created_at
    # Live push to web sysop tabs, mirroring admin.py:broadcast() -- only
    # actually delivers if this process also has web_app/socketio loaded,
    # same guard sysop_paging.py uses.
    try:
        import sys as _sys
        if 'anetbbs.web_app' in _sys.modules:
            socketio = _sys.modules['anetbbs.web_app'].socketio
            socketio.emit('sysop_broadcast', {
                'id': bcast_id, 'sender': self.session.user.get('username'),
                'text': text, 'when': created.isoformat() + 'Z'}, namespace='/')
    except Exception:
        pass
    await self.session.write(f"\r\n{FG['grn']}Broadcast sent.{RESET}\r\n")
    await self.session.read_line("Press Enter...")
BBSMenuUI.sysop_broadcast_compose = _sysop_broadcast_compose


async def _sysop_motd(self):
    from anetbbs.models import db, MotdEntry
    from .ansi_ui import FG, RESET

    def _fetch_rows():
        with _app().app_context():
            rows = MotdEntry.query.order_by(MotdEntry.id).all()
            return [(m.id, m.text, m.weight, m.is_active) for m in rows]

    def render_row(idx, row, selected):
        mid, text, weight, active = row
        mark = f"{FG['grn']}*{RESET}" if active else f"{FG['red']}X{RESET}"
        clean = (text or '').replace('\n', ' ')
        return f"  [{mark}] {FG['wht']}{mid:>3}{RESET}  w{weight}  {FG['grn']}{clean[:45]}{RESET}"

    def render_hint_extra(sel, total):
        return (f"{FG['cyan']}T{RESET}=toggle  {FG['cyan']}N{RESET}=new  "
                f"{FG['cyan']}X{RESET}=delete  {FG['cyan']}Q{RESET}=back")

    async def _toggle(ui, row):
        mid = row[0]
        with _app().app_context():
            m = MotdEntry.query.get(mid)
            if m:
                m.is_active = not m.is_active
                db.session.commit()

    async def _delete(ui, row):
        mid = row[0]
        with _app().app_context():
            m = MotdEntry.query.get(mid)
            if m:
                db.session.delete(m)
                db.session.commit()

    async def _new(ui, row):
        text = (await ui.session.read_line("New MOTD text: ") or '').strip()
        if not text:
            return
        with _app().app_context():
            db.session.add(MotdEntry(text=text[:2000], weight=1, is_active=True))
            db.session.commit()

    await self._sysop_record_list(
        'Message of the Day', _fetch_rows, render_row, render_hint_extra,
        actions={'T': _toggle, 'X': _delete,
                 'N': lambda ui, row: _new(ui, None)},
        empty_msg='No MOTD entries yet. Press N to add one.')
BBSMenuUI.sysop_motd = _sysop_motd


async def _sysop_pages(self):
    from anetbbs.models import db, SysopPage
    from .ansi_ui import FG, RESET

    def _fetch_rows():
        with _app().app_context():
            rows = (SysopPage.query.order_by(SysopPage.created_at.desc())
                   .limit(100).all())
            return [(p.id, p.user_id, p.service, p.message or '', p.answered,
                     p.created_at) for p in rows]

    def render_row(idx, row, selected):
        pid, uid, service, msg, answered, created = row
        mark = f"{FG['dim']}done{RESET}" if answered else f"{FG['yel']}NEW{RESET}"
        ts = fmt_eastern(created, '%m-%d %H:%M', '?')
        clean = (msg or '').replace('\n', ' ')
        return f"  [{mark}] {FG['wht']}{pid:>4}{RESET}  {ts}  {FG['grn']}{clean[:40]}{RESET}"

    def render_hint_extra(sel, total):
        return (f"{FG['cyan']}A{RESET}=mark answered  {FG['cyan']}R{RESET}=reply  "
                f"{FG['cyan']}Q{RESET}=back")

    async def _mark_answered(ui, row):
        pid = row[0]
        with _app().app_context():
            p = SysopPage.query.get(pid)
            if p:
                p.answered = True
                p.answered_at = datetime.utcnow()
                db.session.commit()

    async def _reply(ui, row):
        pid, uid = row[0], row[1]
        if not uid:
            await ui.session.write(f"\r\n{FG['red']}No user to reply to.{RESET}\r\n")
            await ui.session.read_line("Press Enter...")
            return
        text = (await ui.session.read_line("Reply: ") or '').strip()
        if not text:
            return
        from .sysop_paging import push_message
        push_message(uid, ui.session.user.get('username') or 'sysop', text)
        with _app().app_context():
            p = SysopPage.query.get(pid)
            if p:
                p.answered = True
                p.answered_at = datetime.utcnow()
                db.session.commit()
        await ui.session.write(f"\r\n{FG['grn']}Reply queued.{RESET}\r\n")
        await ui.session.read_line("Press Enter...")

    await self._sysop_record_list(
        'Sysop Pages', _fetch_rows, render_row, render_hint_extra,
        actions={'A': _mark_answered, 'R': _reply},
        empty_msg='No sysop pages.')
BBSMenuUI.sysop_pages = _sysop_pages


async def _sysop_notifications(self):
    """Notifications sub-menu: Webhooks, Broadcast, MOTD, Sysop Pages."""
    from .ansi_ui import banner, FG, RESET, ui_width
    rows = [
        ('Webhooks',            self.sysop_webhooks),
        ('Send Broadcast',      self.sysop_broadcast_compose),
        ('Message of the Day',  self.sysop_motd),
        ('Sysop Pages',         self.sysop_pages),
    ]

    async def render_header():
        await self.session.write(banner('Notifications', ui_width(self.session)))

    def render_row(idx, row, selected):
        label, _fn = row
        return f"  {FG['grn']}{idx+1}. {label}{RESET}"

    def render_hint(sel, total):
        return (f"  {FG['cyan']}{sel+1}/{total}{RESET} {FG['cyan']}Enter{RESET}=open  "
                f"{FG['cyan']}Q{RESET}=back")

    while True:
        result = await self._rss_lightbar(rows, render_header, render_row, render_hint)
        if result[0] == 'quit':
            return
        elif result[0] == 'enter':
            await rows[result[1]][1]()
BBSMenuUI.sysop_notifications = _sysop_notifications


async def _sysop_registry(self):
    """Registry/Peers sub-menu: RegistryEntry approve/reject (hub-mode
    federation applicants) + PeerBbs probe-now."""
    from anetbbs.models import db, RegistryEntry, PeerBbs
    from .ansi_ui import banner, FG, RESET, ui_width

    async def _registry_entries(ui):
        def _fetch_rows():
            with _app().app_context():
                rows = (RegistryEntry.query
                       .order_by(RegistryEntry.is_approved.asc(),
                                RegistryEntry.registered_at.desc())
                       .limit(100).all())
                return [(r.id, r.host, r.name, r.is_verified, r.is_approved,
                         r.is_listed) for r in rows]

        def render_row(idx, row, selected):
            rid, host, name, verified, approved, listed = row
            v = f"{FG['grn']}V{RESET}" if verified else f"{FG['gry']}-{RESET}"
            a = f"{FG['grn']}A{RESET}" if approved else f"{FG['gry']}-{RESET}"
            return f"  [{v}{a}] {FG['wht']}{rid:>4}{RESET}  {FG['grn']}{host[:28]:<28}{RESET} {FG['dim']}{name[:20]}{RESET}"

        def render_hint_extra(sel, total):
            return (f"{FG['cyan']}A{RESET}=approve  {FG['cyan']}X{RESET}=reject  "
                    f"{FG['cyan']}D{RESET}=delete  {FG['cyan']}Q{RESET}=back")

        async def _approve(u, row):
            rid = row[0]
            with _app().app_context():
                r = RegistryEntry.query.get(rid)
                if r:
                    r.is_approved = True
                    r.is_listed = r.is_verified and r.is_approved and r.is_active
                    db.session.commit()

        async def _reject(u, row):
            rid = row[0]
            with _app().app_context():
                r = RegistryEntry.query.get(rid)
                if r:
                    r.is_approved = False
                    r.is_listed = False
                    db.session.commit()

        async def _delete(u, row):
            rid, host = row[0], row[1]
            confirm = await u.session.read_line(
                f"\r\n{FG['red']}Type DELETE to remove '{host}': {RESET}")
            if confirm == 'DELETE':
                with _app().app_context():
                    r = RegistryEntry.query.get(rid)
                    if r:
                        db.session.delete(r)
                        db.session.commit()

        await ui._sysop_record_list(
            'Registry Entries', _fetch_rows, render_row, render_hint_extra,
            actions={'A': _approve, 'X': _reject, 'D': _delete},
            empty_msg='No registry entries (this install may not be a hub).')

    async def _peer_probes(ui):
        def _fetch_rows():
            with _app().app_context():
                peers = PeerBbs.query.order_by(PeerBbs.name).all()
                return [(p.id, p.name, p.hostname, p.online_count, p.last_error)
                        for p in peers]

        def render_row(idx, row, selected):
            pid, name, host, online, last_err = row
            err = f" {FG['red']}!{RESET}" if last_err else ''
            return (f"  {FG['wht']}{pid:>4}{RESET}  {FG['grn']}{name[:24]:<24}{RESET} "
                    f"{FG['dim']}{host[:24]}{RESET} {FG['cyan']}{online} online{RESET}{err}")

        def render_hint_extra(sel, total):
            return f"{FG['cyan']}P{RESET}=probe now  {FG['cyan']}Q{RESET}=back"

        async def _probe(u, row):
            pid = row[0]
            from anetbbs.web.peer_health import _systat_probe
            with _app().app_context():
                p = PeerBbs.query.get(pid)
                if not p:
                    return
                ok, ms, detail = _systat_probe(p.hostname, p.finger_port or 79)
                p.last_polled_at = datetime.utcnow()
                p.last_response = detail if ok else None
                p.last_error = None if ok else detail
                db.session.commit()
            await u.session.write(
                f"\r\n{FG['grn'] if ok else FG['red']}"
                f"{'OK' if ok else 'FAILED'} ({ms:.0f}ms): {detail[:120]}{RESET}\r\n")
            await u.session.read_line("Press Enter...")

        await ui._sysop_record_list(
            'Peer BBSes', _fetch_rows, render_row, render_hint_extra,
            actions={'P': _probe},
            empty_msg='No peer BBSes configured.')

    rows = [
        ('Registry Entries (federation applicants)', _registry_entries),
        ('Peer BBSes (probe now)',                    _peer_probes),
    ]

    async def render_header():
        await self.session.write(banner('Registry / Peers', ui_width(self.session)))

    def render_row(idx, row, selected):
        label, _fn = row
        return f"  {FG['grn']}{idx+1}. {label}{RESET}"

    def render_hint(sel, total):
        return (f"  {FG['cyan']}{sel+1}/{total}{RESET} {FG['cyan']}Enter{RESET}=open  "
                f"{FG['cyan']}Q{RESET}=back")

    while True:
        result = await self._rss_lightbar(rows, render_header, render_row, render_hint)
        if result[0] == 'quit':
            return
        elif result[0] == 'enter':
            await rows[result[1]][1](self)
BBSMenuUI.sysop_registry = _sysop_registry


async def _sysop_callers(self):
    """Read-only Last-Callers view + the one simple settings toggle
    (hide_sysop). InterBBS enable/network-picker stays web-only -- it
    also creates a ScheduledEvent + echomail area as a side effect,
    more than a single terminal toggle should silently trigger."""
    from anetbbs.models import CallerLog
    from .ansi_ui import FG, RESET

    def _fetch_rows():
        with _app().app_context():
            rows = (CallerLog.query.order_by(CallerLog.started_at.desc())
                   .limit(200).all())
            return [(c.id, c.username or '?', c.service or '?',
                     c.started_at, c.origin_bbs) for c in rows]

    def render_row(idx, row, selected):
        cid, uname, service, started, origin = row
        from ..core.text_safety import strip_untrusted_escapes as _su
        uname, service, origin = _su(uname) or '?', _su(service) or '?', _su(origin)  # audit M-5
        ts = fmt_eastern(started, '%m-%d %H:%M', '?')
        tag = f" {FG['cyan']}[{origin}]{RESET}" if origin else ''
        return f"  {FG['dim']}{ts}{RESET}  {FG['grn']}{uname[:18]:<18}{RESET} {FG['gry']}{service}{RESET}{tag}"

    def render_hint_extra(sel, total):
        return f"{FG['cyan']}H{RESET}=toggle hide-sysop setting  {FG['cyan']}Q{RESET}=back"

    async def _toggle_hide_sysop(ui, row):
        import os
        from anetbbs.web.admin import _write_env_keys
        app = _app()
        with app.app_context():
            cur = bool(app.config.get('LASTCALLERS_HIDE_SYSOP', False))
            app.config['LASTCALLERS_HIDE_SYSOP'] = not cur
            env_path = os.path.abspath(os.path.join(
                os.path.dirname(os.path.dirname(os.path.abspath(__file__))),
                '..', '.env'))
            try:
                _write_env_keys(env_path, {
                    'LASTCALLERS_HIDE_SYSOP': 'true' if not cur else 'false'})
            except Exception:
                pass
        await ui.session.write(
            f"\r\n{FG['grn']}Hide-sysop is now {'ON' if not cur else 'OFF'}.{RESET}\r\n")
        await ui.session.read_line("Press Enter...")

    await self._sysop_record_list(
        'Caller Log', _fetch_rows, render_row, render_hint_extra,
        actions={'H': _toggle_hide_sysop},
        empty_msg='No caller log entries yet.')
BBSMenuUI.sysop_callers = _sysop_callers


async def _sysop_status(self):
    """Quick server-status snapshot for sysops (counts + recent activity)."""
    from anetbbs.models import (db, User, UserSession, Post, Message as Bulletin,
                                PrivateMessage, EchomailMessage, EchomailNetwork)
    from .ansi_ui import write_menu_art, banner, footer, FG, RESET, BOLD, prompt as _p, ui_width
    with _app().app_context():
        five = datetime.utcnow() - timedelta(minutes=5)
        # "Echo out (queue)" is scoped to BinkP only -- sent_at is
        # meaningless for QWK (delivery is tracked via a per-node
        # high-water mark instead, QWKNodeLastSent, and QWK never sets
        # this column), so counting QWK messages here made the number
        # climb forever regardless of whether anything was actually
        # stuck. Confirmed live, not a hypothetical.
        echo_out_queue = (EchomailMessage.query
                          .join(EchomailNetwork, EchomailMessage.network_id == EchomailNetwork.id)
                          .filter(EchomailMessage.direction == 'outbound',
                                  EchomailMessage.sent_at.is_(None),
                                  EchomailNetwork.network_type == 'binkp')
                          .count())
        stats = {
            'Users total':      User.query.count(),
            'Active (30d)':     User.query.filter(User.last_login >= datetime.utcnow() - timedelta(days=30)).count(),
            # Distinct users, not raw UserSession rows -- someone
            # connected via both web and terminal at once must still
            # count as 1 (see models.UserSession's docstring).
            'Online now':       (db.session.query(UserSession.user_id)
                                 .filter(UserSession.last_seen >= five)
                                 .distinct().count()),
            'Posts':            Post.query.count(),
            'Private msgs':     PrivateMessage.query.count(),
            'Bulletins':        Bulletin.query.count(),
            'Echo inbound':     EchomailMessage.query.filter_by(direction='inbound').count(),
            'Echo out (queue)': echo_out_queue,
            'Echo out (sent)':  EchomailMessage.query.filter(EchomailMessage.sent_at != None).count(),
        }
    _w = ui_width(self.session)
    if not await write_menu_art(self.session, 'sysop_status'):
        await self.session.write('\x1b[2J\x1b[H')
        await self.session.write(banner('Server Status', _w))
    for k, v in stats.items():
        await self.session.write(
            f"  {FG['cyan']}{k:<18}{RESET} "
            f"{FG['wht']}{BOLD}{v}{RESET}\r\n")
    await self.session.write('\r\n' + footer(_w) + '\r\n')
    await self.session.read_line(_p('Press Enter...'))
BBSMenuUI.sysop_status = _sysop_status


async def _sysop_node_monitor(self):
    """Scrollable live node monitor (Synchronet UNIX-Monitor style).

    Data source is NodeActivity, not multinode._NODES -- the latter is
    an in-process dict invisible across the telnet vs web process split,
    while NodeActivity is DB-backed and already the source the web
    NodeSpy panel (anetbbs/web/control.py:nodespy_json) uses. Kick uses
    the same DB flag NodeSpy's kick button sets (kick_requested/
    kick_reason), picked up by the existing 5s watchdog in
    core/session.py -- no session.py changes needed. Message uses
    sysop_paging.push_message directly since both ends of a "message a
    node" action are guaranteed to be terminal sessions in this same
    process (unlike a web-originated page reply, which is not).
    """
    from anetbbs.models import db, NodeActivity, UserActivity
    from .ansi_ui import FG, RESET

    def _fetch_rows():
        with _app().app_context():
            cutoff = datetime.utcnow() - timedelta(minutes=5)
            live = (NodeActivity.query
                    .filter(NodeActivity.last_seen >= cutoff)
                    .order_by(NodeActivity.slot).all())
            return [(r.slot, r.user_id, r.username or '?', r.protocol or '?',
                     r.page or '', r.action or '', r.last_seen)
                    for r in live]

    def render_row(idx, row, selected):
        slot, _uid, uname, proto, page, action, last_seen = row
        idle = datetime.utcnow() - last_seen
        secs = max(0, int(idle.total_seconds()))
        idle_s = f"{secs // 60}:{secs % 60:02d}"
        return (f"  {FG['wht']}{slot:>3}{RESET}  "
                f"{FG['grn']}{uname[:15]:<15}{RESET} "
                f"{FG['dim']}{proto[:6]:<6}{RESET} "
                f"{FG['cyan']}{page[:11]:<11}{RESET} "
                f"{FG['yel']}{action[:24]:<24}{RESET} "
                f"{FG['gry']}{idle_s:>6}{RESET}")

    def render_hint_extra(sel, total):
        return (f"{FG['cyan']}K{RESET}=kick  {FG['cyan']}M{RESET}=message  "
                f"{FG['cyan']}Q{RESET}=back")

    async def _do_kick(ui, row):
        slot, uid, uname, *_ = row
        reason = (await ui.session.read_line(
            "\r\nKick reason [Disconnected by sysop]: ") or '').strip()
        reason = (reason or 'Disconnected by sysop')[:200]
        with _app().app_context():
            live = NodeActivity.query.filter_by(slot=slot).first()
            if live:
                live.kick_requested = True
                live.kick_reason = reason
                db.session.add(UserActivity(
                    user_id=ui.session.user.get('id'),
                    activity_type='kick_node',
                    details=f'slot {slot} ({uname}): {reason}',
                    service=ui.session.user.get('service') or 'telnet'))
                db.session.commit()
                await ui.session.write(
                    f"\r\n{FG['grn']}Kick requested for {uname} "
                    f"(slot {slot}) -- disconnects within ~5s.{RESET}\r\n")
            else:
                await ui.session.write(
                    f"\r\n{FG['red']}Node no longer live.{RESET}\r\n")
        await ui.session.read_line("Press Enter...")

    async def _do_message(ui, row):
        slot, uid, uname, *_ = row
        if not uid:
            await ui.session.write(
                f"\r\n{FG['red']}Can't message an unauthenticated node.{RESET}\r\n")
            await ui.session.read_line("Press Enter...")
            return
        text = (await ui.session.read_line(
            f"\r\nMessage to {uname} (slot {slot}): ") or '').strip()
        if text:
            from .sysop_paging import push_message
            push_message(uid, ui.session.user.get('username') or 'sysop', text)
            await ui.session.write(f"\r\n{FG['grn']}Sent.{RESET}\r\n")
            await ui.session.read_line("Press Enter...")

    await self._sysop_record_list(
        'Node Monitor', _fetch_rows, render_row, render_hint_extra,
        actions={'K': _do_kick, 'M': _do_message},
        empty_msg='No live nodes right now.')
BBSMenuUI.sysop_node_monitor = _sysop_node_monitor


# ---------------------------------------------------------------------------
# Re-wire the main BBS menu to add Send PM, Compose Echomail, Edit profile,
# Change password, and Sysop menu (admin-gated).
# ---------------------------------------------------------------------------

async def _show_main_v2(self):
    while True:
        # Drain any sysop replies/Node-Monitor messages before drawing the
        # next menu -- same block as menu_engine.py:run_menu(). Installs
        # with an empty BbsMenu table fall back to this loop instead of
        # run_menu(), and without this they'd never see a pushed message.
        try:
            from .sysop_paging import pop_messages
            pending = pop_messages(self.session.user.get('id'))
            if pending:
                await self.session.write('\r\n\x1b[1;31m=== Sysop Reply ===\x1b[0m\r\n')
                for m in pending:
                    await self.session.write(
                        f'\x1b[31m[{m["sender"]}]\x1b[0m {m["text"]}\r\n')
                await self.session.write('\r\n')
        except Exception:
            pass
        is_sysop = self.session.user.get('is_admin')
        sysop_line = "║  S. Sysop tools                          ║\r\n" if is_sysop else ""
        with _app().app_context():
            from anetbbs.models import Game
            ebooks_game = Game.query.filter_by(slug='ebooks').first()
            ebooks_terminal_on = bool(
                ebooks_game and ebooks_game.is_active and ebooks_game.terminal_enabled)
        ebooks_line = "║  K. Ebook Reader                          ║\r\n" if ebooks_terminal_on else ""
        menu = (
            "\r\n"
            "╔══════════════════════════════════════════╗\r\n"
            "║              Main BBS Menu               ║\r\n"
            "╠══════════════════════════════════════════╣\r\n"
            "║  M. Message Boards                       ║\r\n"
            "║  N. New PM (send to user)                ║\r\n"
            "║  P. PM Inbox                             ║\r\n"
            "║  B. Bulletins                            ║\r\n"
            "║  E. Echomail (read)                      ║\r\n"
            "║  C. Compose Echomail                     ║\r\n"
            "║  F. File Library                         ║\r\n"
            "║  A. ANSI/File Bulletins                  ║\r\n"
            "║  R. RSS News Reader                      ║\r\n"
            f"{ebooks_line}"
            "║  U. Who's Online                         ║\r\n"
            "║  Y. Your Profile                         ║\r\n"
            "║  X. Edit Profile                         ║\r\n"
            "║  W. Change Password                      ║\r\n"
            f"{sysop_line}"
            "║  Q. Return                               ║\r\n"
            "╚══════════════════════════════════════════╝\r\n"
            "\r\n"
            "Choice: "
        )
        choice = (await self.session.read_line(menu) or '').strip().upper()
        # Real gap found in a security/performance audit, same shape as
        # a bug already found and fixed in menu_engine.py's run_menu()
        # (see its own comment on a broken `goto` target killing the
        # whole session instead of failing just that one navigation,
        # and the try/except wrapped around its own action() call right
        # above that): this hardcoded fallback menu loop -- used
        # whenever an install has no configured BbsMenu rows, per the
        # comment at the top of this function -- had NO equivalent
        # protection. Any unhandled exception from ANY of the ~15
        # dispatch targets below (a DB hiccup in list_boards(), a bad
        # RSS feed, a corrupt echomail row) propagated all the way out
        # of this loop and killed the entire session instead of just
        # failing that one menu choice. CarrierLost/CancelledError are
        # deliberately re-raised, not swallowed -- those mean the
        # connection is actually gone (or the task is being torn down),
        # and catching them here would leave the session hung waiting
        # on a dead socket instead of unwinding cleanly, same
        # distinction menu_engine.py's own handler makes.
        try:
            if choice == 'Q':
                return
            elif choice == 'M':
                await self.list_boards()
            elif choice == 'B':
                await self.list_bulletins()
            elif choice == 'P':
                await self.list_pm_inbox()
            elif choice == 'N':
                await self.send_pm()
            elif choice == 'E':
                await self.list_echo_areas()
            elif choice == 'C':
                await self.compose_echomail()
            elif choice == 'F':
                await self.list_files()
            elif choice == 'A':
                await self.list_file_bulletins()
            elif choice == 'R':
                await self.show_rss()
            elif choice == 'K' and ebooks_terminal_on:
                await self.show_ebooks()
            elif choice == 'U':
                await self.show_online()
            elif choice == 'Y':
                await self.show_profile()
            elif choice == 'X':
                await self.edit_profile()
            elif choice == 'W':
                await self.change_password()
            elif choice == 'S' and is_sysop:
                await self.sysop_menu()
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            from ..core.session import CarrierLost
            if isinstance(exc, CarrierLost):
                raise
            logger.exception('Main menu action %r failed', choice)
            try:
                await self.session.write(
                    "\r\nMenu action failed (see server log).\r\n")
            except Exception:
                pass
BBSMenuUI.show_main = _show_main_v2
