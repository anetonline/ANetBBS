# anetbbs/features/multinode.py
"""
Multinode chat — concurrent telnet/SSH/rlogin terminal sessions can
broadcast lines to each other in real time, like Synchronet's
multinode chat / Mystic's interbbs chat.

`_NODES` holds this process's own sessions. Node numbers and messages
for callers in other terminal processes go through the database
(features/node_registry.py), so node chat, whispers and /list work
across every process. Web users don't appear here — they have IRC /
MRC / shoutbox.
"""
import asyncio
import logging
from datetime import datetime
from ..core.tz import fmt_eastern

logger = logging.getLogger(__name__)


# Slot index -> NodeEntry. Slot 1..BBS_NODES.
_NODES = {}

# Real gap found in a security/performance audit: NodeEntry.queue below
# used to be `asyncio.Queue()` with no maxsize -- i.e. genuinely
# unbounded. broadcast()/whisper()/kick_node() all already wrap their
# put_nowait() in `except asyncio.QueueFull: pass`, which only makes
# sense against a BOUNDED queue -- that handling was dead code, since an
# unbounded queue's put_nowait() can never raise QueueFull. Per this
# module's own docstring ("broadcasts queue silently and the user sees
# them when they enter chat"), a node that's connected but not currently
# in chat (self.listening == False) can sit for the rest of its session
# never draining this queue -- any other logged-in user (no special
# privilege needed, just an account) chatting a lot during that window
# grows this one node's queue without limit, tying memory growth to how
# long the idle session stays connected. Capped so the already-written
# QueueFull handling actually does something: oldest-first delivery
# still works up to the cap, and a flood just drops the overflow instead
# of growing forever.
_MAX_QUEUED_MESSAGES = 500


class NodeEntry:
    """One active terminal session: which user, which slot, message queue."""

    def __init__(self, slot, user, protocol, peer, session=None):
        self.slot = slot
        self.user = user
        self.username = (user or {}).get('username') or '?'
        self.protocol = protocol
        self.peer = peer
        self.connected_at = datetime.utcnow()
        self.queue = asyncio.Queue(maxsize=_MAX_QUEUED_MESSAGES)
        # Per-session "in chat" flag — when True we forward broadcasts
        # straight to this user's terminal. Otherwise, broadcasts queue
        # silently and the user sees them when they enter chat.
        self.listening = False
        # Optional reference to the owning BBSSession so admin can
        # kick the user via writer.close(). Stored as a weak-ish ref
        # — multinode doesn't manage the session's lifetime, just
        # has a handle so it can disconnect on demand.
        self.session = session
        # Set by :func:`kick_node` so the session can show a goodbye
        # message before its writer closes (the close itself triggers
        # the disconnect; this just lets us print "you've been kicked"
        # first).
        self.kick_reason = None
        # The NodeActivity row that holds this node number, when the
        # number was claimed through the database (node_registry).
        self.node_activity_id = None


def acquire_slot(user, protocol, peer, max_nodes, session=None):
    """Claim the lowest free node number 1..max_nodes, across every
    terminal process, and register a NodeEntry for it here.

    Returns the NodeEntry on success, or None if all slots are taken.
    If the database can't be used, numbers are handed out from this
    process alone, as before.

    Pass `session` (the BBSSession) so the sysop's NodeSpy kick action
    has a handle to disconnect this user.
    """
    from . import node_registry
    try:
        claimed = node_registry.claim_slot(max_nodes, user, protocol, peer)
    except Exception as exc:
        logger.warning('node number from the database failed (%s); '
                       'using this process only', exc)
        claimed = False
    if claimed is None:
        return None
    if claimed:
        slot, row_id = claimed
        entry = NodeEntry(slot, user, protocol, peer, session=session)
        entry.node_activity_id = row_id
        _NODES[slot] = entry
        node_registry.start_poller()
        return entry
    for slot in range(1, max_nodes + 1):
        if slot not in _NODES:
            entry = NodeEntry(slot, user, protocol, peer, session=session)
            _NODES[slot] = entry
            return entry
    return None


def release_slot(entry):
    if entry is None:
        return
    _NODES.pop(entry.slot, None)


class _NodeInfo:
    __slots__ = ('slot', 'username', 'protocol', 'connected_at')

    def __init__(self, slot, username, protocol, connected_at):
        self.slot = slot
        self.username = username or '?'
        self.protocol = protocol or ''
        self.connected_at = connected_at or datetime.utcnow()


def list_nodes():
    """Every live node, in this process and the others, ordered by slot.
    Items have .slot, .username, .protocol and .connected_at."""
    from . import node_registry
    try:
        rows = node_registry.live_nodes()
    except Exception:
        rows = None
    if rows is None:
        return [_NODES[s] for s in sorted(_NODES.keys())]
    seen = {r[0] for r in rows}
    out = [_NodeInfo(*r) for r in rows]
    out += [_NODES[s] for s in _NODES if s not in seen]  # local, no row
    return sorted(out, key=lambda n: n.slot)


def local_user_ids():
    """User ids with a session in this process."""
    return {e.user.get('id') for e in list(_NODES.values())
            if e.user and e.user.get('id') is not None}


def deliver_local(kind, sender, text, sender_slot=None, target_slot=None,
                  when=None):
    """Queue a message for this process's own callers: one node
    (target_slot), or every node (sender excluded for chat lines)."""
    payload = {
        'kind': kind,
        'from': sender,
        'text': text or '',
        'when': (when or datetime.utcnow()).isoformat(),
    }
    if target_slot is not None:
        targets = [_NODES[target_slot]] if target_slot in _NODES else []
    else:
        targets = []
        for slot, entry in list(_NODES.items()):
            if kind == 'msg':
                if sender_slot is not None:
                    if slot == sender_slot:
                        continue
                elif entry.username == sender:
                    continue
            targets.append(entry)
    for entry in targets:
        try:
            entry.queue.put_nowait(payload)
        except asyncio.QueueFull:
            pass
    return len(targets)


def _post(kind, text, sender, sender_slot=None, target_slot=None):
    """Pass a message on to the other terminal processes. Best-effort."""
    from . import node_registry
    try:
        node_registry.post(kind, text, sender=sender, sender_slot=sender_slot,
                           target_slot=target_slot)
    except Exception as exc:
        logger.debug('node message not shared with other processes: %s', exc)


def broadcast(sender_username, text, kind='msg', sender_slot=None):
    """Send a chat line to every node except the sender. Best-effort —
    put_nowait() never blocks, but each node's queue is bounded
    (_MAX_QUEUED_MESSAGES) so a flood to an idle/non-listening node
    silently drops the overflow instead of growing without limit.

    Pass `sender_slot` (the sending NodeEntry's own slot number) for
    'msg' broadcasts whenever it's available. Without it, self-
    exclusion falls back to matching by username -- which silently
    drops the message for EVERY node sharing that username, not just
    the sender, whenever the same account is logged in on more than
    one node at once (e.g. testing with the same login on two
    terminals). `sender_slot` identifies the one specific node that
    sent it instead.
    """
    # kind: 'msg' / 'join' / 'part' / 'sysop'
    deliver_local(kind, sender_username, text, sender_slot=sender_slot)
    _post(kind, text, sender_username, sender_slot=sender_slot)

    try:
        from .bbs_ui import _app
        from .webhooks import fire
        with _app().app_context():
            fire('broadcast', {'user': sender_username, 'text': text or '', 'kind': kind})
    except Exception:
        pass


def whisper(target_slot, sender_username, text):
    """Direct private message to a single node, in this process or
    another. Returns True when the node is online."""
    entry = _NODES.get(target_slot)
    if entry is not None:
        try:
            entry.queue.put_nowait({
                'kind': 'whisper',
                'from': sender_username,
                'text': text or '',
                'when': datetime.utcnow().isoformat(),
            })
            return True
        except asyncio.QueueFull:
            return False
    from . import node_registry
    try:
        if not node_registry.slot_is_live(target_slot):
            return False
        node_registry.post('whisper', text, sender=sender_username,
                           target_slot=target_slot)
        return True
    except Exception:
        return False


async def run_chat_session(session):
    """Interactive multinode chat loop for one terminal session.

    Real-time broadcast to every other node's NodeEntry.queue via
    `broadcast()`, plus /list and /w <slot> <msg>. Shared by both the
    main-menu 'multinode' action and ChatManager's "Local Chat" menu
    option -- those used to be two separate code paths, one fully
    working and one a stub that only ever echoed back to the sender
    (never actually broadcast anywhere), which is why "Local Chat"
    looked like you could only talk to yourself.
    """
    entry = getattr(session, '_node_entry', None)
    if entry is None:
        await session.write("\r\nNo multinode slot - chat unavailable.\r\n")
        return
    entry.listening = True

    async def pump():
        """Forward incoming queue messages to the user's terminal."""
        try:
            while entry.listening:
                msg = await entry.queue.get()
                k = msg.get('kind', 'msg')
                fr = msg.get('from', '?')
                tx = msg.get('text', '')
                if k == 'whisper':
                    line = f'\r\n\x1b[1;35m[whisper from {fr}]\x1b[0m {tx}\r\n'
                elif k == 'join':
                    line = f'\r\n\x1b[1;32m*** {fr} {tx}\x1b[0m\r\n'
                elif k == 'part':
                    line = f'\r\n\x1b[1;33m*** {fr} {tx}\x1b[0m\r\n'
                elif k == 'sysop':
                    line = f'\r\n\x1b[1;31m[sysop] {tx}\x1b[0m\r\n'
                else:
                    line = f'\r\n\x1b[1;36m<{fr}>\x1b[0m {tx}\r\n'
                try:
                    await session.write(line)
                except Exception:
                    return
        except asyncio.CancelledError:
            return

    pump_task = asyncio.create_task(pump())
    await session.write(
        "\r\n\x1b[1;36m=== Local Chat ===\x1b[0m\r\n"
        "Commands: /list  /w <slot> <msg>  /q to quit\r\n\r\n")
    try:
        while True:
            line = await session.read_line('chat> ')
            if line is None:
                break
            line = line.strip()
            if not line:
                continue
            if line == '/q' or line.lower() == '/quit':
                break
            if line == '/list':
                nodes = list_nodes()
                if not nodes:
                    await session.write("\r\n(no other nodes online)\r\n")
                else:
                    await session.write("\r\n")
                    for n in nodes:
                        await session.write(
                            f'  Node {n.slot}: {n.username} '
                            f'({n.protocol}) since '
                            f"{fmt_eastern(n.connected_at, '%H:%M')}\r\n")
                continue
            if line.startswith('/w '):
                parts = line[3:].split(None, 1)
                if len(parts) == 2 and parts[0].isdigit():
                    target = int(parts[0])
                    text = parts[1]
                    if whisper(target, session.user.get('username', '?'), text):
                        await session.write(
                            f"\x1b[2m(whispered to node {target})\x1b[0m\r\n")
                    else:
                        await session.write(
                            f"\r\nNode {target} not online.\r\n")
                else:
                    await session.write("Usage: /w <slot> <message>\r\n")
                continue
            broadcast(session.user.get('username', '?'), line, kind='msg',
                      sender_slot=entry.slot)
    finally:
        entry.listening = False
        pump_task.cancel()
        try:
            await pump_task
        except (asyncio.CancelledError, Exception):
            pass


def kick_node(target_slot, sender_username='SYSOP', reason=''):
    """Forcibly disconnect the terminal session at ``target_slot``.

    Best-effort: writes a goodbye message to the user's terminal first
    (so they see why they were kicked) then closes the underlying
    transport, which causes the session's reader to EOF and the session
    to clean up naturally.

    Returns True if the slot was occupied (kick attempted), False if
    nothing was at that slot. Idempotent — calling twice on an already
    kicked slot is a no-op.

    Note: must be called from a thread/coroutine that has access to
    the asyncio loop the session's writer lives on. In practice this
    means calling from a Flask route handler in the same gunicorn
    worker that runs the BBS terminal listener — which is true for
    the bundled deployment (one anetbbs process serves
    telnet+ssh+rlogin+web).
    """
    entry = _NODES.get(target_slot)
    if not entry:
        return False
    entry.kick_reason = reason or 'Disconnected by sysop'

    # Push a 'kick' payload onto the queue — sessions that are listening
    # in chat see this and can react. Best-effort.
    try:
        entry.queue.put_nowait({
            'kind': 'kick',
            'from': sender_username,
            'text': entry.kick_reason,
            'when': datetime.utcnow().isoformat(),
        })
    except asyncio.QueueFull:
        pass

    # Forcibly close the underlying transport. This is what actually
    # disconnects the user — the session's `await reader.read(...)`
    # in its main loop returns EOF, the menu engine drops out, and
    # session cleanup releases the slot.
    sess = entry.session
    if sess is not None:
        # Try to write a goodbye line first. Wrap in try/except so a
        # broken writer doesn't prevent the close.
        msg = (f"\r\n\r\n\x1b[1;31m*** Disconnected by sysop: "
               f"{entry.kick_reason} ***\x1b[0m\r\n")
        try:
            w = getattr(sess, 'writer', None)
            if w is not None:
                # writer.write is sync; drain is async. Skip drain to
                # avoid needing a coroutine context. The kernel buffer
                # carries it for the few ms before close.
                try:
                    w.write(msg.encode('utf-8', errors='replace'))
                except Exception:  # pylint: disable=broad-except
                    pass
                try:
                    w.close()
                except Exception:  # pylint: disable=broad-except
                    pass
        except Exception as exc:  # pylint: disable=broad-except
            logger.warning('kick_node: writer close failed for slot %d: %s',
                           target_slot, exc)
    return True
