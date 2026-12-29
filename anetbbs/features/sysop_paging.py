# anetbbs/features/sysop_paging.py
"""
Sysop paging — telnet/SSH/rlogin user requests sysop attention.

Records a SysopPage row and emits a socketio toast to all sysop browser
tabs. Used from the BBSSession menu (e.g. as a 'page' menu action)."""
import logging
from datetime import datetime

from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker

from .. import models

logger = logging.getLogger(__name__)


def _engine():
    """Lazy engine — uses the same DB the Flask app uses."""
    import os
    uri = os.environ.get('DATABASE_URL')
    if not uri:
        try:
            from anetbbs.config import get_config
            cfg = get_config(os.environ.get('FLASK_ENV', 'production'))
            uri = cfg.SQLALCHEMY_DATABASE_URI
        except Exception:
            uri = 'sqlite:///data/anetbbs.db'
    return create_engine(uri, future=True)


def _rate_limited(user_id: int) -> bool:
    """True if this user has already paged the sysop too many times
    recently -- caller should refuse to record another page.

    Anti-abuse gap found in a security/performance audit: page_sysop()
    had NO rate limit of its own, and its only caller (menu_engine.py's
    _act_page) has none either -- any logged-in user could spam the
    "page the sysop" menu action with a scripted client, each call
    writing a SysopPage row, firing a webhook POST in a background
    thread (webhooks.py), and pushing a live socketio toast to every
    connected sysop browser tab. Uses the same sliding-window bucket
    primitive (features/rate_limit.py's _check()) called directly
    instead of through its Flask-route decorator -- this function runs
    from a plain terminal session with no Flask request context, same
    reasoning as core/user_manager.py's own direct _check() call for
    the terminal login path."""
    # Shared by every process: a user's sessions may be in different
    # terminal workers.
    from .rate_limit import shared_check
    return not shared_check(f'sysop_page:{user_id}', limit=3, window=300)


def page_sysop(user_id: int, message: str, service: str = 'telnet') -> int:
    """Record a sysop page and push a toast to web sysop tabs.

    Returns the new SysopPage row id, or 0 on failure (including being
    rate-limited -- see _rate_limited())."""
    if user_id is not None and _rate_limited(user_id):
        logger.warning('sysop page rate-limited for user_id=%s', user_id)
        return 0
    eng = _engine()
    Session = sessionmaker(bind=eng, future=True, expire_on_commit=False)
    page_id = 0
    try:
        with Session() as s:
            row = models.SysopPage(
                user_id=user_id, service=service,
                message=(message or '')[:2000],
                created_at=datetime.utcnow(),
            )
            s.add(row)
            s.commit()
            page_id = row.id
    except Exception:
        logger.exception('Failed to record sysop page')
        return 0

    # Best-effort webhook fire. _app() is a lightweight transient
    # Flask+SQLAlchemy context (anetbbs/features/bbs_ui.py) -- not the
    # full anetbbs.web_app module, so it doesn't carry the
    # eventlet.monkey_patch() risk the socketio block below is guarding
    # against; safe to call unconditionally from a terminal process
    # (core/session.py already does this same thing for CallerLog).
    try:
        from .bbs_ui import _app
        from .webhooks import fire
        with _app().app_context():
            user = models.User.query.get(user_id)
            fire('sysop_page', {'user': user.username if user else str(user_id),
                                'service': service, 'text': message or ''})
    except Exception:
        pass

    # Best-effort push via socketio so any sysop with a web tab open gets
    # a toast. We *only* try this when Flask-SocketIO is already loaded
    # in the current process — never import web_app from a BBS terminal
    # process, because eventlet.monkey_patch() at its top will corrupt
    # threading.Condition and break SQLAlchemy's connection pool.
    try:
        import sys as _sys
        if 'anetbbs.web_app' in _sys.modules:
            socketio = _sys.modules['anetbbs.web_app'].socketio
            socketio.emit('sysop_page', {
                'id': page_id,
                'user_id': user_id,
                'service': service,
                'message': message or '(no message)',
            }, namespace='/')
    except Exception:
        pass
    return page_id


# -----------------------------------------------------------------
# Messages for a user's next telnet/SSH/rlogin menu: sysop page replies
# (sent from the web admin, a different process from the callers'
# sessions) and node messages. Stored as NodeMessage rows (kind 'page')
# so any process can send them; each terminal process's poller
# (features/node_registry.py) moves its own callers' messages into the
# local inbox below, which the menu loop reads.
# -----------------------------------------------------------------

import collections
import logging
import threading

_log = logging.getLogger(__name__)
_inbox_lock = threading.Lock()
_inbox = collections.defaultdict(collections.deque)


def deliver_local(user_id, sender, text):
    with _inbox_lock:
        _inbox[user_id].append({'sender': sender, 'text': text})


def push_message(user_id: int, sender: str, text: str) -> None:
    """Leave a message for a user — shown on their next menu, in
    whichever terminal process their session runs (or when they next
    log in, if they're offline)."""
    if user_id is None:
        return
    from . import node_registry
    try:
        node_registry.post('page', text, sender=sender, target_user_id=user_id)
    except Exception as exc:
        _log.warning('page message kept in this process only: %s', exc)
        deliver_local(user_id, sender, text)


def _fetch_pending(user_id):
    """Without a running poller (no terminal loop in this process):
    collect the user's waiting messages from the database directly."""
    from datetime import datetime
    from ..models import NodeMessage, db
    from . import node_registry
    with node_registry._app().app_context():
        rows = (NodeMessage.query
                .filter(NodeMessage.kind == 'page',
                        NodeMessage.delivered_at.is_(None),
                        NodeMessage.target_user_id == user_id)
                .order_by(NodeMessage.id).all())
        if rows:
            now = datetime.utcnow()
            for r in rows:
                r.delivered_at = now
            db.session.commit()
        return [(r.sender, r.text) for r in rows]


def pop_messages(user_id: int):
    """Return + clear pending messages for `user_id`."""
    from . import node_registry
    if user_id is not None and not node_registry.poller_running():
        try:
            for sender, text in _fetch_pending(user_id):
                deliver_local(user_id, sender, text)
        except Exception as exc:
            _log.debug('page messages not read: %s', exc)
    with _inbox_lock:
        d = _inbox.get(user_id)
        if not d:
            return []
        out = list(d)
        d.clear()
        return out
