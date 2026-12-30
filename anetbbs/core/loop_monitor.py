"""Warn when the terminal server's event loop is blocked.

Every telnet, SSH, rlogin and PETSCII caller shares one asyncio loop.
Anything that blocks it (a slow database call, a blocking network call,
a CPU-heavy loop) freezes every caller at once, and several past live
incidents were exactly that. A loop with more work queued than one CPU
core can do shows up the same way: then the code named is just what
happened to be running. This monitor makes such stalls visible:

- the loop stamps a heartbeat every 100 ms;
- a daemon thread notices when the stamp is older than the threshold,
  and grabs the loop thread's current stack at that moment;
- when the stall ends it logs one warning with how long it lasted and
  the ANetBBS code that was running.

Warnings are rate-limited (one a minute, with a count of the others).
Set LOOP_STALL_WARN_MS to change the threshold (default 500, 0 turns
the monitor off).
"""
import logging
import os
import sys
import threading
import time
import traceback

logger = logging.getLogger(__name__)

DEFAULT_THRESHOLD_MS = 500
# The anetbbs package folder. A substring test on "/anetbbs/" is not
# enough: installs often live in a folder of that name, venv included.
_PKG_DIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__))) + os.sep


def threshold_from_env():
    raw = os.environ.get('LOOP_STALL_WARN_MS', '').strip()
    try:
        ms = int(raw) if raw else DEFAULT_THRESHOLD_MS
    except ValueError:
        ms = DEFAULT_THRESHOLD_MS
    return max(0, ms) / 1000.0


def _real_threading():
    """The OS-thread threading module, even after eventlet.monkey_patch().

    anetbbs.web_app monkey-patches threading when imported. A green
    "thread" cannot run while the loop is blocked, and its ident is not a
    key of sys._current_frames(), so the monitor needs the real module.
    """
    patcher = sys.modules.get('eventlet.patcher')
    if patcher is not None and patcher.is_monkey_patched('thread'):
        return patcher.original('threading')
    return threading


def _where(frame, limit=4):
    """The innermost ANetBBS frames of a stack, innermost last."""
    if frame is None:
        return '(unknown)'
    # lookup_lines=False: only file names and line numbers are used, and
    # reading the source lines would keep every file of the stack (the
    # whole menu module) in linecache for the life of the process.
    stack = traceback.StackSummary.extract(traceback.walk_stack(frame),
                                           lookup_lines=False)
    stack.reverse()                     # outermost first, like extract_stack
    ours = [f for f in stack if os.path.abspath(f.filename).startswith(_PKG_DIR)
            and 'loop_monitor' not in f.filename]
    picked = ours[-limit:] or stack[-limit:]
    parts = []
    for f in picked:
        path = os.path.abspath(f.filename)
        short = ('anetbbs' + os.sep + path[len(_PKG_DIR):]
                 if path.startswith(_PKG_DIR) else os.path.basename(path))
        parts.append(f'{short}:{f.lineno} {f.name}')
    return ' > '.join(parts)


class LoopStallMonitor:
    TICK = 0.1
    LOG_EVERY = 60.0

    def __init__(self, loop, threshold=None, log=None, clock=time.monotonic):
        self.loop = loop
        self.threshold = threshold_from_env() if threshold is None else threshold
        self.log = log or logger.warning
        self.clock = clock
        self._beat = clock()
        self._thread_id = None
        self._threading = _real_threading()
        self._stop = self._threading.Event()
        self._stall_start = None
        self._stall_where = None
        self._last_log = None
        self._suppressed = 0
        self.stalls = 0

    def start(self):
        if self.threshold <= 0:
            return False
        self.loop.call_soon_threadsafe(self._first_tick)
        self._threading.Thread(target=self._watch, name='loop-stall-monitor',
                               daemon=True).start()
        return True

    def stop(self):
        self._stop.set()

    def _first_tick(self):
        self._thread_id = self._threading.get_ident()
        self._tick()

    def _tick(self):
        self._beat = self.clock()
        if not self._stop.is_set():
            self.loop.call_later(self.TICK, self._tick)

    def _watch(self):
        while not self._stop.wait(self.TICK / 2):
            self.check()

    def check(self):
        """One look at the heartbeat (the watcher thread calls this)."""
        now = self.clock()
        beat = self._beat
        if self._stall_start is None:
            if now - beat > self.threshold:
                self._stall_start = beat
                frame = sys._current_frames().get(self._thread_id)
                self._stall_where = _where(frame)
        elif beat > self._stall_start:
            self._report(beat - self._stall_start, now)
            self._stall_start = None
            self._stall_where = None

    def _report(self, seconds, now):
        self.stalls += 1
        if self._last_log is not None and now - self._last_log < self.LOG_EVERY:
            self._suppressed += 1
            return
        extra = (f' ({self._suppressed} more stalls in the last minute)'
                 if self._suppressed else '')
        self.log('Event loop unresponsive for %.2fs (every caller waited that '
                 'long). Running when it started: %s%s',
                 seconds, self._stall_where, extra)
        self._last_log = now
        self._suppressed = 0
