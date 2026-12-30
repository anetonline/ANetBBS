"""Logging that never stops the event loop.

A logging call writes to the systemd journal (stdout or stderr is a pipe
to journald) and to bbs.log, synchronously, in whatever thread logged.
When the disk stalls (seen live during a VM snapshot backup's filesystem
freeze, about 45 s), journald stops reading, the pipe fills, and the
next log line blocks the whole asyncio loop: every caller freezes, and
the MRC bridge drops WebSockets whose heartbeat went unanswered.

Here the loop only puts the record on a bounded queue; a background
thread does the writing, and it is the only thing that waits. If the
queue fills during a long stall, further lines are dropped and counted,
and the count is logged once writing catches up.

Standard library only (the MRC bridge uses it too).
"""
import atexit
import logging
import logging.handlers
import queue
import sys

DEFAULT_QUEUE_SIZE = 10000

# What install() set up, so pause_for_fork() / resume_after_fork() can
# take the writer thread down and bring it back with the same handlers.
_state = {}


class _QueueHandler(logging.handlers.QueueHandler):
    """Never blocks: a full queue drops the record and counts it."""

    def __init__(self, q):
        super().__init__(q)
        self.dropped = 0

    def enqueue(self, record):
        if self.dropped:
            note = logging.LogRecord(
                'anetbbs.log_queue', logging.WARNING, __file__, 0,
                '%d log lines were dropped while log output was blocked',
                (self.dropped,), None)
            try:
                self.queue.put_nowait(self.prepare(note))
                self.dropped = 0
            except queue.Full:
                pass
        try:
            self.queue.put_nowait(record)
        except queue.Full:
            self.dropped += 1


def install(handlers, level=logging.INFO, fmt=None, maxsize=DEFAULT_QUEUE_SIZE):
    """Route the root logger through a queue to `handlers`, which are
    written from a background thread. Like logging.basicConfig(), does
    nothing (and returns None) if the root logger already has handlers.
    Returns the started QueueListener."""
    root = logging.getLogger()
    if root.handlers:
        return None
    formatter = logging.Formatter(fmt) if fmt else None
    for h in handlers:
        if formatter is not None:
            h.setFormatter(formatter)
    root.setLevel(level)
    _state.update(handlers=list(handlers), maxsize=maxsize)
    return _start()


def _start():
    root = logging.getLogger()
    q = queue.Queue(_state['maxsize'])
    listener = logging.handlers.QueueListener(q, *_state['handlers'],
                                              respect_handler_level=True)
    listener.start()
    qh = _QueueHandler(q)
    root.addHandler(qh)
    _state.update(listener=listener, queue_handler=qh)
    atexit.register(_stop, listener)    # write out what is still queued
    return listener


def pause_for_fork():
    """Stop the writer thread so this process can fork safely (a forked
    child gets no threads, so a queue nobody writes out would only
    grow). Until resume_after_fork(), log lines are written directly by
    whoever logs. True if install() had set up the queue here."""
    listener = _state.get('listener')
    if listener is None:
        return False
    root = logging.getLogger()
    root.removeHandler(_state['queue_handler'])
    _stop(listener)
    _state['listener'] = _state['queue_handler'] = None
    for h in _state['handlers']:
        root.addHandler(h)
    return True


def resume_after_fork():
    """Undo pause_for_fork(), in the parent and in each forked child."""
    if 'handlers' not in _state or _state.get('listener') is not None:
        return None
    root = logging.getLogger()
    for h in _state['handlers']:
        root.removeHandler(h)
    return _start()


def flush_and_stop():
    """Write out what is queued and stop the writer thread. For a forked
    child about to leave with os._exit(), which skips atexit."""
    listener = _state.get('listener')
    if listener is not None:
        _stop(listener)


STOP_WAIT_SECONDS = 5


def _stop(listener, wait=STOP_WAIT_SECONDS):
    """At exit: let the writer thread write out what is queued, but never
    wait more than `wait` seconds. QueueListener.stop() waits forever, and
    that hung for good in a process that had also imported anetbbs.web_app
    (eventlet's monkey_patch() swaps threading out from under the already
    running writer thread): update.sh's and install.sh's import check never
    exited, and the upgrade stopped there with the BBS's services down."""
    thread = getattr(listener, '_thread', None)
    if thread is None:      # stopped already
        return
    listener._thread = None
    try:
        listener.enqueue_sentinel()
    except Exception:
        return
    patcher = sys.modules.get('eventlet.patcher')
    if patcher is not None and patcher.is_monkey_patched('thread'):
        return      # the writer thread can't be waited for any more
    thread.join(wait)
