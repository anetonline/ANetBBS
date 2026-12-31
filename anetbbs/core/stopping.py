"""Stopping the terminal service while callers are connected.

`systemctl stop` (every restart and update) must end promptly, but not
before callers' sessions have finished and doors have saved. Everything
here is bounded: one caller whose connection is stuck can't hold it up.
"""
import asyncio
import logging
import time

logger = logging.getLogger(__name__)

SESSION_GRACE = 5.0     # for sessions to end once their connection closed
ABORT_GRACE = 2.0       # ... and once it was cut
DOOR_GRACE = 18.0       # a hung-up door's 10 s to save, then TERM and KILL
# The longest all of it can take; units and the supervisor allow more.
STOP_GRACE = SESSION_GRACE + ABORT_GRACE + DOOR_GRACE


async def _until(done, seconds):
    deadline = time.monotonic() + seconds
    while not done():
        if time.monotonic() >= deadline:
            return False
        await asyncio.sleep(0.05)
    return True


def _abort(conn):
    transport = getattr(conn, 'transport', None)     # an asyncio StreamWriter
    (transport if transport is not None else conn).abort()


async def end_sessions(active):
    """Hang up on every caller in `active` (stream writers or SSH
    connections) and wait for their sessions. Each session's handler
    takes its connection out of the set when it is done."""
    if not active:
        return
    logger.info('Closing %d active connection(s)...', len(active))
    for conn in list(active):
        try:
            conn.close()
        except Exception as exc:
            logger.debug('Closing a connection: %s', exc)
    if await _until(lambda: not active, SESSION_GRACE):
        return
    # E.g. a dead line with output still waiting to be sent.
    for conn in list(active):
        try:
            _abort(conn)
        except Exception as exc:
            logger.debug('Cutting a connection: %s', exc)
    if not await _until(lambda: not active, ABORT_GRACE):
        logger.warning('%d session(s) did not end in time', len(active))


async def wait_for_doors():
    """Wait for doors that were hung up on to save and exit."""
    import sys
    runner = sys.modules.get('anetbbs.games.door_runner')
    if runner is None or not runner.doors_ending():
        return
    logger.info('Waiting for %d door(s) to save and exit...', runner.doors_ending())
    if not await _until(lambda: not runner.doors_ending(), DOOR_GRACE):
        logger.warning('%d door(s) still running', runner.doors_ending())
