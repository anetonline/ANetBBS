"""Door abort-key filter shared by every door input bridge.

The door bridges in door_runner.py watch the caller's keystrokes for an
escape key followed by 'q' so a user can always escape a stuck door.
That makes the BBS sit between the caller and the door, so this module
keeps the interception as small and as predictable as possible:

* Default behaviour is byte-for-byte what the bridges always did:
  ``Ctrl-]`` then ``q``/``Q`` aborts; ``Ctrl-]`` followed by anything
  else forwards BOTH bytes unchanged (a doubled ``Ctrl-]`` arrives as two
  ``Ctrl-]`` bytes -- nothing is ever collapsed or dropped).
* ``DOOR_ABORT_KEY`` can change the escape byte or turn interception off
  entirely ("none"), for doors that need a fully transparent stream.
* A lone escape byte that is not followed by another key within
  ``PENDING_FLUSH_SECONDS`` is released to the door instead of being
  held back indefinitely.
"""

import os

DEFAULT_KEY = b'\x1d'                 # Ctrl-]
ABORT_BYTES = (b'q', b'Q')
PENDING_FLUSH_SECONDS = 1.5

_NAMED = {
    'ctrl-]': b'\x1d', 'ctrl+]': b'\x1d', '^]': b'\x1d',
    'ctrl-^': b'\x1e', 'ctrl+^': b'\x1e', '^^': b'\x1e',
    'ctrl-\\': b'\x1c', 'ctrl+\\': b'\x1c', '^\\': b'\x1c',
}
_OFF = ('none', 'off', 'disabled', 'false')


def parse_abort_key(value):
    """Return the escape byte for a DOOR_ABORT_KEY value, or None for off.

    Unset or unrecognised values fall back to Ctrl-] so a typo can never
    silently remove the user's only way out of a stuck door.
    """
    if value is None:
        return DEFAULT_KEY
    text = str(value).strip().lower()
    if text in _OFF:
        return None
    if text in _NAMED:
        return _NAMED[text]
    if text.startswith('0x'):
        try:
            number = int(text, 16)
        except ValueError:
            return DEFAULT_KEY
        # Only control codes: a printable key would eat normal typing.
        # Also refused: Tab, LF, CR, Esc, Backspace (many terminals send
        # 0x08 for it) and XON/XOFF (0x11/0x13, flow control).
        if 1 <= number <= 31 and number not in (8, 9, 10, 13, 17, 19, 27):
            return bytes([number])
    return DEFAULT_KEY


def abort_key_label(key):
    """Human label for the banner, e.g. 'Ctrl+]'."""
    return 'Ctrl+' + chr(key[0] + 64) if key else ''


def configured_abort_key():
    return parse_abort_key(os.environ.get('DOOR_ABORT_KEY'))


class AbortKeyFilter:
    """Byte-at-a-time state machine.  ``feed`` returns (forward, abort)."""

    def __init__(self, key=DEFAULT_KEY):
        self.key = key
        self.pending = False

    def feed(self, ch):
        if self.key is None:                      # interception off
            return ch, False
        if self.pending:
            self.pending = False
            if ch in ABORT_BYTES:
                return b'', True
            return self.key + ch, False           # false alarm: forward both
        if ch == self.key:
            self.pending = True
            return b'', False
        return ch, False

    def flush(self):
        """Release a held escape byte (nothing followed it in time)."""
        if self.pending:
            self.pending = False
            return self.key
        return b''


async def pump_caller_input(reader, flt, forward, stop=None,
                            flush_after=PENDING_FLUSH_SECONDS,
                            on_key=None, decode=None):
    """Bridge the caller's keystrokes to a door through an AbortKeyFilter.

    ``forward`` is an async callable taking bytes; ``on_key`` (optional)
    is called for every typed byte (after ``decode``, before filtering).  ``decode``
    (optional ``bytes -> bytes``) turns the caller's wire bytes into
    what they typed (see telnet_input.py) before the abort-key filter
    sees them; bytes it consumes entirely (protocol traffic) are dropped.  Returns 'abort' (the
    abort sequence was typed), 'eof' (caller went away or the reader
    failed), 'stop' (``stop()`` became true) or 'error' (``forward``
    raised).

    The read is NEVER cancelled to implement the flush timer: one
    read task stays pending across timeouts and is awaited with
    asyncio.wait(timeout=...), which does not cancel it.  Cancelling a
    pending read can drop a byte on some Python versions
    (asyncio.wait_for race) and is poorly tolerated by the SSH and
    WebSocket reader adapters.  The read task is only cancelled when
    this coroutine itself is cancelled or finishes (teardown), exactly
    as the old inline pumps behaved.
    """
    import asyncio
    read_task = None
    try:
        while not (stop and stop()):
            if read_task is None:
                read_task = asyncio.ensure_future(reader.read(1))
            if flt.pending:
                done, _ = await asyncio.wait({read_task}, timeout=flush_after)
                if not done:
                    held = flt.flush()
                    if held:
                        try:
                            await forward(held)
                        except Exception:
                            return 'error'
                    continue
            else:
                await asyncio.wait({read_task})
            task, read_task = read_task, None
            try:
                ch = task.result()
            except Exception:
                return 'eof'
            if not ch:
                return 'eof'
            if decode is not None:
                ch = decode(ch)
                if not ch:
                    continue
            # Only bytes the caller actually typed count as activity:
            # telnet keepalives (IAC NOP) and other protocol traffic the
            # decoder consumed must not keep an idle door alive forever.
            if on_key:
                on_key()
            out, abort = flt.feed(ch)
            if abort:
                return 'abort'
            if out:
                try:
                    await forward(out)
                except Exception:
                    return 'error'
        return 'stop'
    finally:
        if read_task is not None and not read_task.done():
            read_task.cancel()
            try:
                await read_task
            except BaseException:
                pass
