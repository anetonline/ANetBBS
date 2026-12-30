"""Node numbers and node-to-node messages shared by every terminal process.

The telnet/SSH/rlogin/PETSCII server used to keep its node list, node
chat and "message on your next menu" inbox in one process's memory.
That breaks as soon as a second process is involved: the web admin's
page replies are written by the web service (a different process), and
terminal workers (TERMINAL_WORKERS) split callers over several
processes. Both now go through the database:

* A node number is claimed by inserting the caller's NodeActivity row;
  the unique index ux_node_activity_slot makes two processes unable to
  claim the same number. A row whose session stopped updating it
  (crashed process) is taken over once it is STALE_SECONDS old; live
  sessions refresh last_seen every 5 seconds (BBSSession's kick
  watchdog).
* Messages are NodeMessage rows. Each terminal process runs one poller
  (start_poller) that reads new rows once a second and hands them to
  its own callers. Messages between callers of the same process are
  delivered at once by the caller and skipped by the poller (origin).
  With terminal workers, posting a message also wakes the other
  processes' pollers over the supervisor's sockets (set_notifier), so
  it arrives at once; the poll each second is the fallback, and what
  picks up messages from the web service.
"""
import asyncio
import logging
import os
import socket
import uuid
from datetime import datetime, timedelta

logger = logging.getLogger(__name__)

STALE_SECONDS = 60
POLL_SECONDS = 1.0
WAKE_GAP = 0.05         # at most one woken poll per this many seconds
CHAT_KEEP = timedelta(hours=1)
PAGE_KEEP = timedelta(days=30)
PRUNE_EVERY = 600  # seconds

# Identifies this process in NodeMessage.origin.
def _new_origin():
    return f'{socket.gethostname()[:20]}:{os.getpid()}:{uuid.uuid4().hex[:8]}'


ORIGIN = _new_origin()


def _after_fork_in_child():
    # A worker forked from a preloaded process (terminal_forkserver.py)
    # must not share its parent's ORIGIN: the poller skips rows with its
    # own ORIGIN, so workers sharing one would never see each other's
    # node chat.
    global ORIGIN
    ORIGIN = _new_origin()


if hasattr(os, 'register_at_fork'):
    os.register_at_fork(after_in_child=_after_fork_in_child)

_index_checked = False


def _app():
    from .bbs_ui import _app as app
    return app()


def ensure_slot_index(session=None):
    """Create ux_node_activity_slot on a database made before it existed.
    Rows that stopped updating are removed first; if live duplicates are
    left the index is skipped (logged) and retried by the next process."""
    global _index_checked
    if _index_checked:
        return
    from ..models import NodeActivity, db
    from sqlalchemy import text
    s = session or db.session
    try:
        cutoff = datetime.utcnow() - timedelta(seconds=STALE_SECONDS)
        s.query(NodeActivity).filter(NodeActivity.last_seen < cutoff).delete(
            synchronize_session=False)
        s.commit()
        s.execute(text('CREATE UNIQUE INDEX IF NOT EXISTS ux_node_activity_slot '
                       'ON node_activity (slot)'))
        s.commit()
        _index_checked = True
    except Exception as exc:
        s.rollback()
        logger.warning('node numbers: unique index not created yet: %s', exc)


def claim_slot(max_nodes, user, protocol, peer):
    """Insert this caller's NodeActivity row at the lowest free node
    number. Returns (slot, row id), or None when every node is in use.
    Raises on database errors (the caller falls back)."""
    from ..models import NodeActivity, db
    from sqlalchemy.exc import IntegrityError
    with _app().app_context():
        ensure_slot_index()
        for _attempt in range(3):
            cutoff = datetime.utcnow() - timedelta(seconds=STALE_SECONDS)
            rows = (db.session.query(NodeActivity.id, NodeActivity.slot,
                                     NodeActivity.last_seen)
                    .filter(NodeActivity.slot >= 1,
                            NodeActivity.slot <= max_nodes).all())
            live = {r.slot for r in rows if r.last_seen >= cutoff}
            stale = [r.id for r in rows if r.last_seen < cutoff]
            if stale:
                (db.session.query(NodeActivity)
                 .filter(NodeActivity.id.in_(stale),
                         NodeActivity.last_seen < cutoff)
                 .delete(synchronize_session=False))
                db.session.commit()
            free = [n for n in range(1, max_nodes + 1) if n not in live]
            if not free:
                return None
            for slot in free:
                row = NodeActivity(
                    slot=slot,
                    user_id=(user or {}).get('id'),
                    username=(user or {}).get('username', '?'),
                    protocol=protocol, peer=(peer or '')[:80],
                    page='login', action='entered BBS')
                db.session.add(row)
                try:
                    db.session.commit()
                    return slot, row.id
                except IntegrityError:
                    db.session.rollback()   # another process took it
        return None


def live_nodes():
    """Every live node in every process, ordered by node number:
    list of (slot, username, protocol, started_at)."""
    from ..models import NodeActivity, db
    with _app().app_context():
        cutoff = datetime.utcnow() - timedelta(seconds=STALE_SECONDS)
        return [(r.slot, r.username, r.protocol, r.started_at) for r in (
            db.session.query(NodeActivity.slot, NodeActivity.username,
                             NodeActivity.protocol, NodeActivity.started_at)
            .filter(NodeActivity.last_seen >= cutoff)
            .order_by(NodeActivity.slot).all())]


def slot_is_live(slot):
    from ..models import NodeActivity, db
    with _app().app_context():
        cutoff = datetime.utcnow() - timedelta(seconds=STALE_SECONDS)
        return db.session.query(NodeActivity.id).filter(
            NodeActivity.slot == slot,
            NodeActivity.last_seen >= cutoff).first() is not None


def post(kind, text, sender=None, sender_slot=None, target_slot=None,
         target_user_id=None, delivered=False):
    """Write one NodeMessage. Works in any process with the database
    (the web service included)."""
    from ..models import NodeMessage, db
    from flask import has_app_context
    from sqlalchemy.orm import Session

    def write():
        # Its own session: never commits whatever the caller has pending.
        with Session(db.engine) as s:
            s.add(NodeMessage(
                kind=kind, text=text or '', sender=(sender or '')[:80],
                sender_slot=sender_slot, target_slot=target_slot,
                target_user_id=target_user_id, origin=ORIGIN,
                delivered_at=datetime.utcnow() if delivered else None))
            s.commit()
    if has_app_context():
        write()
    else:
        with _app().app_context():
            write()
    if _notify is not None:
        try:
            _notify()
        except Exception as exc:
            logger.debug('other terminal processes not woken: %s', exc)


class _Poller:
    """One per terminal process: hands NodeMessage rows to local callers."""

    def __init__(self):
        self.task = None
        self.woken = None
        self.last_id = None
        self.last_prune = 0.0

    def running(self):
        return self.task is not None and not self.task.done()

    def start(self):
        if self.running():
            return
        try:
            loop = asyncio.get_running_loop()
        except RuntimeError:
            return
        self.woken = asyncio.Event()
        self.task = loop.create_task(self._run())

    async def _run(self):
        loop = asyncio.get_running_loop()
        while True:
            last = loop.time()
            try:
                self.poll_once()
            except Exception as exc:
                logger.debug('node message poll failed: %s', exc)
            try:
                await asyncio.wait_for(self.woken.wait(), POLL_SECONDS)
            except asyncio.TimeoutError:
                continue
            # Messages that arrive close together share one poll.
            await asyncio.sleep(max(0.0, last + WAKE_GAP - loop.time()))
            self.woken.clear()

    def poll_once(self):
        from ..models import NodeMessage, db
        from . import multinode, sysop_paging
        with _app().app_context():
            if self.last_id is None:
                # Start from now: don't replay old chat at startup.
                self.last_id = db.session.query(
                    db.func.coalesce(db.func.max(NodeMessage.id), 0)).scalar()
            rows = (NodeMessage.query
                    .filter(NodeMessage.id > self.last_id,
                            NodeMessage.kind != 'page')
                    .order_by(NodeMessage.id).limit(500).all())
            for r in rows:
                self.last_id = max(self.last_id, r.id)
                if r.origin == ORIGIN:
                    continue
                multinode.deliver_local(r.kind, r.sender, r.text,
                                        r.sender_slot, r.target_slot,
                                        r.created_at)
            users = multinode.local_user_ids()
            if users:
                pages = (NodeMessage.query
                         .filter(NodeMessage.kind == 'page',
                                 NodeMessage.delivered_at.is_(None),
                                 NodeMessage.target_user_id.in_(users))
                         .order_by(NodeMessage.id).limit(200).all())
                if pages:
                    now = datetime.utcnow()
                    for p in pages:
                        p.delivered_at = now
                    db.session.commit()
                    for p in pages:
                        sysop_paging.deliver_local(p.target_user_id,
                                                   p.sender, p.text)
            self._prune(db, NodeMessage)

    def _prune(self, db, NodeMessage):
        import time
        now = time.monotonic()
        if now - self.last_prune < PRUNE_EVERY:
            return
        self.last_prune = now
        t = datetime.utcnow()
        NodeMessage.query.filter(NodeMessage.kind != 'page',
                                 NodeMessage.created_at < t - CHAT_KEEP).delete(
            synchronize_session=False)
        NodeMessage.query.filter(NodeMessage.kind == 'page',
                                 NodeMessage.created_at < t - PAGE_KEEP).delete(
            synchronize_session=False)
        db.session.commit()


_poller = _Poller()
_notify = None


def start_poller():
    _poller.start()


def set_notifier(func):
    """func() tells the other terminal processes there is a new message."""
    global _notify
    _notify = func


def wake():
    """Another process posted a message: read it now. Call on the loop."""
    if _poller.running():
        _poller.woken.set()


def poller_running():
    return _poller.running()
