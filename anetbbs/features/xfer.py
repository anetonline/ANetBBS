# anetbbs/features/xfer.py
"""
Terminal file transfer via ZMODEM, XMODEM, and YMODEM.

Linux, FreeBSD and macOS: lrzsz (apt / pkg / brew install lrzsz)
  sz / rz  — ZMODEM send / receive
  sb / rb  — YMODEM (batch) send / receive
  sx / rx  — XMODEM send / receive
  Homebrew keeps lrzsz's own l-prefixed names (lsb, lrx, ...); see _lrzsz().

Windows: lrzsz has no Windows build, so Synchronet's SEXYZ does all three
(sexyz.exe, which Setup downloads into the install folder's sexyz folder). On
Windows SEXYZ only talks to a TCP socket handle, never stdio, so it gets
one end of a 127.0.0.1 socket pair, the way Synchronet runs it
(sexyz <socket> -raw sz <file>) and the way native DOOR32 doors get their
socket here (games/win_door.py). The relay below is the same for both:
telnet escaping stays on our side, so SEXYZ runs with -raw.

ZMODEM sends use --binary to prevent newline translation of binary data.
--escape is intentionally omitted on both send AND receive: on sz it causes
sz to send ZSINIT to negotiate extended escaping, but many terminal
emulators (including SyncTERM) respond with ZRINIT instead of ZACK,
breaking the handshake. rz's --escape has the same failure mode in the
opposite direction -- it sets the ESCCTL bit in our ZRINIT, requesting the
sender escape control characters, and SyncTERM's sender (confirmed live:
every upload failed identically with "UNEXPECTED ZRPOS received instead of
ZRINIT" after repeated ZRQINIT retries) doesn't handle that request
cleanly either. XON/XOFF/DLE are still escaped by default without the
flag on both ends.

Reading from session.reader directly (not through handle_telnet_command)
preserves the raw binary stream needed for protocol transfers.
"""
import asyncio
import logging
import os
import shutil
import socket
import sys
import tempfile

logger = logging.getLogger(__name__)

# Protocol descriptors
_PROTOCOLS = {
    'zmodem': {
        'name':       'ZMODEM',
        'send_bin':   'sz',
        'recv_bin':   'rz',
        'send_flags': ['--binary'],
        'recv_flags': [],
    },
    'ymodem': {
        'name':       'YMODEM',
        'send_bin':   'sb',
        'recv_bin':   'rb',
        'send_flags': ['--escape', '--binary'],
        'recv_flags': ['--escape'],
    },
    'xmodem': {
        'name':       'XMODEM',
        'send_bin':   'sx',
        'recv_bin':   'rx',
        'send_flags': ['--binary'],
        'recv_flags': [],
    },
}


IS_WINDOWS = os.name == 'nt'

# SEXYZ commands per protocol: (send, receive, extra options for send).
# -k: YMODEM-1K, which is what lrzsz's sb sends by default.
_SEXYZ = {
    'zmodem': ('sz', 'rz', []),
    'ymodem': ('sy', 'ry', ['-k']),
    'xmodem': ('sx', 'rx', []),
}


def _peer_gone(session):
    check = getattr(session, '_peer_gone', None)
    return check is not None and check() is True


def _missing_hint(platform=None):
    """Why no protocol is offered, for callers: the install command for
    this system."""
    if IS_WINDOWS:
        return ('sexyz.exe is missing: run ANetBBS Setup again with file transfers '
                'ticked, or use the web site or FTP')
    platform = sys.platform if platform is None else platform
    if platform == 'darwin':
        return 'sysop must install lrzsz: brew install lrzsz'
    if platform.startswith('freebsd'):
        return 'sysop must install lrzsz: pkg install lrzsz'
    return 'sysop must install lrzsz: apt install lrzsz'


MISSING_HINT = _missing_hint()


def _lrzsz(name):
    """Path of an lrzsz program. Debian and Ubuntu install them as sz, sb,
    sx, rz, rb and rx. lrzsz's own install (Homebrew on macOS) keeps its
    l prefix (lsz, lsb, lsx, lrz, lrb, lrx), adding at most sz and rz.
    Each program drops a leading l and picks its protocol from the rest of
    its name (lsz.c / lrz.c), so lsb is sb."""
    return shutil.which(name) or shutil.which('l' + name)


def _sexyz_path():
    """sexyz.exe: SEXYZ_PATH, else the copy Setup downloaded, else PATH."""
    configured = os.environ.get('SEXYZ_PATH')
    if configured and os.path.isfile(configured):
        return configured
    from ..games.door_runner import _install_root_for_logs
    bundled = os.path.join(_install_root_for_logs(), 'sexyz', 'sexyz.exe')
    if os.path.isfile(bundled):
        return bundled
    return shutil.which('sexyz')


def available_protocols():
    """Return ordered list of protocol keys whose binaries are installed."""
    if IS_WINDOWS:
        return list(_SEXYZ) if _sexyz_path() else []
    return [k for k in ('zmodem', 'ymodem', 'xmodem')
            if _lrzsz(_PROTOCOLS[k]['send_bin'])
            and _lrzsz(_PROTOCOLS[k]['recv_bin'])]


def _tool_path(protocol, sending):
    if IS_WINDOWS:
        return _sexyz_path()
    cfg = _PROTOCOLS.get(protocol) or _PROTOCOLS['zmodem']
    return _lrzsz(cfg['send_bin'] if sending else cfg['recv_bin'])


class _SocketTransfer:
    """SEXYZ on its socket, shaped like an asyncio subprocess for the relay:
    stdout is what it sends, stdin what it receives."""

    def __init__(self, popen, job, reader, writer, held):
        self._popen = popen
        self._job = job
        self._held = held
        self.stdout = reader
        self.stdin = writer
        self.returncode = None

    async def wait(self):
        rc = await asyncio.get_running_loop().run_in_executor(None, self._popen.wait)
        self.returncode = rc
        if self._job is not None:
            self._job.close()
            self._job = None
        # SEXYZ exits without closing its socket, and Windows resets a
        # socket torn down with unread input, which can throw away the
        # last bytes SEXYZ wrote before the relay reads them (the caller
        # then waits for a reply that never comes; every exit showed up
        # here as WinError 64). Our copy of its end kept the connection
        # open; end it with a FIN after everything SEXYZ sent, so the
        # relay reads to a clean end of stream.
        self._end_held(shutdown_only=True)
        return rc

    def _end_held(self, shutdown_only=False):
        if self._held is None:
            return
        try:
            self._held.shutdown(socket.SHUT_WR)
        except OSError:
            pass
        if not shutdown_only:
            self._held.close()
            self._held = None

    def release(self):
        """After the relay has finished: drop our copy of SEXYZ's end."""
        self._end_held()

    def kill(self):
        try:
            self._popen.kill()
        except OSError:
            pass
        if self._job is not None:
            self._job.terminate()
        self._end_held()


# A ZMODEM ZFIN hex header (ZDLE 'B' then type 08): the sender's "no more
# files", and the receiver's reply to it.
_ZFIN_MARK = b'\x18B08'
_ZFIN_REPLY = b'**\x18B0800000000022d\r\n'
# A YMODEM end-of-batch block: block 0 (SOH 00 FF) carrying no file name,
# 128 zero bytes. How long the caller gets to ACK it before we do.
_YMODEM_END_BLOCK = b'\x01\x00\xff' + bytes(128)
_END_ACK_GRACE = 2.0


class _Spotter:
    """Notices a byte pattern in a stream, even split across reads."""

    def __init__(self, pattern):
        self._pattern = pattern
        self._tail = b''
        self.seen = False

    def feed(self, chunk):
        if not self.seen:
            data = self._tail + chunk
            self.seen = self._pattern in data
            self._tail = data[-(len(self._pattern) - 1):]


async def _launch(protocol, sending, args, cwd=None):
    """Start the transfer program. *args* are the file to send, or what
    a receive needs (a directory, or a file name for XMODEM)."""
    if IS_WINDOWS:
        from ..games import win_door
        send_cmd, recv_cmd, send_opts = _SEXYZ.get(protocol) or _SEXYZ['zmodem']
        bbs_side, door_side = win_door.make_passthru_pair()
        # Our own copy of SEXYZ's end (not inherited: Python sockets are
        # created non-inheritable), so its exit cannot reset the
        # connection; _SocketTransfer.wait() ends it cleanly instead.
        held = door_side.dup()
        try:
            cmd = ([_sexyz_path(), str(door_side.fileno()), '-raw']
                   + (send_opts + [send_cmd] if sending else [recv_cmd]) + list(args))
            popen, job = win_door.spawn_door(cmd, cwd, dict(os.environ), door_side)
        except Exception:
            bbs_side.close()
            held.close()
            raise
        finally:
            door_side.close()
        bbs_side.setblocking(False)
        reader, writer = await asyncio.open_connection(sock=bbs_side)
        return _SocketTransfer(popen, job, reader, writer, held)
    cfg = _PROTOCOLS.get(protocol) or _PROTOCOLS['zmodem']
    flags = cfg['send_flags'] if sending else cfg['recv_flags']
    return await asyncio.create_subprocess_exec(
        _tool_path(protocol, sending), *flags, *args,
        stdin=asyncio.subprocess.PIPE,
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.DEVNULL,
        cwd=cwd,
    )


# --- Telnet framing on the transfer stream -------------------------------
#
# The bridge below moves raw protocol bytes between the socket and sz/rz.
# On a telnet connection, 0xFF is IAC, and a compliant telnet client
# doubles it (0xFF -> 0xFF 0xFF) on the wire — required by RFC 854, and
# still required in BINARY mode by RFC 856 — and may interleave option
# commands. Those bytes must be collapsed/removed before they reach rz (or
# the ZMODEM stream is corrupt) and re-inserted on the way out. Without
# this, a compliant telnet client's doubled IAC reached rz as a spurious
# extra 0xFF and corrupted the transfer; only a client doing no telnet
# processing (a plain raw socket) happened to work.
#
# THIS MUST ONLY BE APPLIED TO TELNET SESSIONS. SSH and rlogin channels
# have no IAC/telnet-framing concept at all -- they're already 8-bit
# clean at the transport layer (see core/ssh_server.py's
# _SshStreamWriter, which just hands bytes straight to asyncssh).
# Applying this escaping unconditionally would "fix" telnet by breaking
# SSH/rlogin instead: literal 0xFF bytes in the file would get doubled
# on the wire, the BINARY/SGA negotiation sequence would get written
# into the SSH channel's data stream as if it were file content, and any
# byte sequence in an uploaded file that happens to resemble a telnet
# command would get silently stripped. _is_telnet_session() below gates
# every telnet-specific call so SSH/rlogin transfers pass bytes through
# completely unmodified, exactly as they did before this feature existed.
_IAC = 0xFF
_SB, _SE = 0xFA, 0xF0
_WILL, _WONT, _DO, _DONT = 0xFB, 0xFC, 0xFD, 0xFE
_OPT_BINARY, _OPT_SGA = 0x00, 0x03


def _is_telnet_session(session) -> bool:
    """True if this session's transport is telnet -- i.e. needs IAC
    framing at all. Matches the protocol-detection convention already
    used in core/session.py (checking the writer class name), since
    that's the only signal a generic BBSSession exposes about which
    transport it's actually running over."""
    wname = type(session.writer).__name__.lower()
    return 'ssh' not in wname and 'rlogin' not in wname


def _telnet_escape(data: bytes) -> bytes:
    """Double IAC so the peer reads a literal 0xFF as data, not a command."""
    return data.replace(b'\xff', b'\xff\xff')


class _TelnetUnescaper:
    """Remove telnet framing from an inbound stream so the raw protocol sees
    the original bytes: collapse doubled IAC back to 0xFF and drop option
    commands (WILL/WONT/DO/DONT and SB..SE). State is carried across reads
    because a sequence can straddle a 4 KiB chunk boundary."""

    def __init__(self):
        self._pending = b''

    def feed(self, data: bytes) -> bytes:
        buf = self._pending + data
        self._pending = b''
        out = bytearray()
        i, n = 0, len(buf)
        while i < n:
            b = buf[i]
            if b != _IAC:
                out.append(b)
                i += 1
                continue
            if i + 1 >= n:                  # IAC, next byte not here yet
                self._pending = buf[i:]
                break
            cmd = buf[i + 1]
            if cmd == _IAC:                 # doubled IAC -> literal 0xFF
                out.append(_IAC)
                i += 2
            elif cmd in (_WILL, _WONT, _DO, _DONT):
                if i + 2 >= n:              # option byte not here yet
                    self._pending = buf[i:]
                    break
                i += 3                      # drop IAC <cmd> <opt>
            elif cmd == _SB:                # drop subnegotiation to IAC SE
                j = i + 2
                while j + 1 < n and not (buf[j] == _IAC and buf[j + 1] == _SE):
                    j += 1
                if j + 1 >= n:              # SE not seen yet
                    self._pending = buf[i:]
                    break
                i = j + 2
            else:                           # 2-byte command -> drop IAC <cmd>
                i += 2
        return bytes(out)


async def _negotiate_binary(session, enable: bool):
    """Ask the client for an 8-bit-clean channel before a transfer (and
    restore NVT after). WILL/DO BINARY plus DO SGA put a compliant client
    into raw character mode; WONT/DONT BINARY reverts. Client replies are
    consumed by the _TelnetUnescaper on the read side, so they never reach
    the protocol program.

    Caller must only invoke this for telnet sessions -- see
    _is_telnet_session()."""
    if enable:
        seq = bytes([_IAC, _WILL, _OPT_BINARY,
                     _IAC, _DO, _OPT_BINARY,
                     _IAC, _DO, _OPT_SGA])
    else:
        seq = bytes([_IAC, _WONT, _OPT_BINARY,
                     _IAC, _DONT, _OPT_BINARY])
    try:
        session.writer.write(seq)
        # Routed through session._drain_protected() (timeout-wrapped),
        # not a raw session.writer.drain() -- found missing in a
        # follow-up audit across all 3 drain() call sites in this
        # file. Bounded by the existing 300s proc-wait timeout at the
        # bottom of send_file()/recv_file() either way, but a hung
        # drain() here previously stalled the transfer up to that full
        # 5 minutes instead of ending promptly.
        await session._drain_protected()
    except Exception:
        pass  # best-effort; the connection may already be gone


async def send_file(session, filepath: str, protocol: str = 'zmodem') -> bool:
    """Send *filepath* to the connected terminal user.

    Bypasses session.handle_telnet_command so raw binary bytes flow
    unmodified.  Returns True on clean exit, False on error/timeout.
    """
    cfg = _PROTOCOLS.get(protocol) or _PROTOCOLS['zmodem']
    tool = 'sexyz' if IS_WINDOWS else cfg['send_bin']
    if not _tool_path(protocol, True):
        await session.write(
            f"\r\n[{cfg['name']}] '{tool}' not found - {MISSING_HINT}.\r\n")
        return False

    try:
        proc = await _launch(protocol, True, [filepath])
    except OSError as exc:
        await session.write(f"\r\nFailed to launch {tool}: {exc}\r\n")
        return False

    # Telnet only: ask the client for 8-bit-clean mode before the
    # transfer. This is best-effort; the escape/unescape codec below is
    # what actually guarantees byte-transparency, not the client's
    # BINARY agreement. Never done for SSH/rlogin -- see the module
    # docstring above _is_telnet_session().
    is_telnet = _is_telnet_session(session)
    if is_telnet:
        await _negotiate_binary(session, True)

    transfer_done = asyncio.Event()
    # SEXYZ 3.5's YMODEM receiver -- and so, likely, SyncTERM's, which
    # shares Synchronet's transfer code -- never ACKs the sender's
    # end-of-batch block (its receive_files() only flushes, though its
    # error text says "Error sending ACK for YMODEM termination block").
    # Our SEXYZ sender then waits out 6 x 10 s for it after the caller
    # already has the whole file. When the caller stays quiet past
    # _END_ACK_GRACE, the relay gives SEXYZ that ACK itself.
    end_block = _Spotter(_YMODEM_END_BLOCK)
    caller_acked = asyncio.Event()
    nudge = None

    async def _ack_end_block():
        await asyncio.sleep(_END_ACK_GRACE)
        if not caller_acked.is_set() and proc.returncode is None:
            logger.debug("xfer send: caller did not ACK the YMODEM end block; ACKing for it")
            proc.stdin.write(bytes([0x06]))
            await proc.stdin.drain()

    async def _proc_to_session():
        """Forward sz stdout → writer, doubling IAC for a telnet peer."""
        nonlocal nudge
        watch = IS_WINDOWS and protocol == 'ymodem'
        try:
            while True:
                chunk = await proc.stdout.read(4096)
                if not chunk:
                    break
                if watch and nudge is None:
                    end_block.feed(chunk)
                # A caller who hung up: keep reading the program's output so
                # it can finish, but send nothing.
                if not _peer_gone(session):
                    session.writer.write(_telnet_escape(chunk) if is_telnet else chunk)
                await session._drain_protected()
                if watch and nudge is None and end_block.seen:
                    nudge = asyncio.ensure_future(_ack_end_block())
        except Exception as exc:
            logger.debug("xfer send proc→session: %s", exc)
        finally:
            transfer_done.set()

    async def _session_to_proc():
        """Forward raw reader → sz stdin.

        Uses asyncio.wait (not wait_for) to avoid cancelling the pending
        read on each poll timeout.  asyncio.wait_for cancels the inner
        coroutine on timeout but does not await its cleanup, which can
        leave StreamReader._waiter non-None and cause RuntimeError on the
        next read after the transfer ends.  Here one read task lives for
        its full lifetime; we cancel it explicitly in the finally block
        and await the cancellation so the StreamReader is clean before
        the caller's read_line() runs.
        """
        unesc = _TelnetUnescaper() if is_telnet else None
        read_fut = asyncio.ensure_future(session.reader.read(4096))
        try:
            while True:
                try:
                    done, _ = await asyncio.wait({read_fut}, timeout=0.5)
                except asyncio.CancelledError:
                    break

                if read_fut in done:
                    try:
                        chunk = read_fut.result()
                    except Exception as exc:
                        logger.debug("xfer send session→proc read: %s", exc)
                        break
                    if not chunk:
                        break
                    clean = unesc.feed(chunk) if unesc is not None else chunk
                    if clean and end_block.seen and 0x06 in clean:
                        caller_acked.set()
                    if clean:
                        try:
                            proc.stdin.write(clean)
                            from ..core.session import WRITE_DRAIN_TIMEOUT_SECONDS
                            await asyncio.wait_for(
                                proc.stdin.drain(),
                                timeout=WRITE_DRAIN_TIMEOUT_SECONDS)
                        except Exception as exc:
                            logger.debug("xfer send session→proc write: %s", exc)
                            break
                    if transfer_done.is_set():
                        break
                    read_fut = asyncio.ensure_future(session.reader.read(4096))
                elif transfer_done.is_set():
                    break
        except Exception:
            pass
        finally:
            if not read_fut.done():
                read_fut.cancel()
                try:
                    await read_fut
                except (asyncio.CancelledError, Exception):
                    pass

    t_out = asyncio.ensure_future(_proc_to_session())
    t_in  = asyncio.ensure_future(_session_to_proc())

    try:
        await asyncio.wait_for(proc.wait(), timeout=300)
        # The program has exited; pass on what it wrote last before the
        # pumps are cancelled.
        await asyncio.wait({t_out}, timeout=5)
    except asyncio.TimeoutError:
        proc.kill()
        await session.write("\r\n[Transfer timed out - cancelled.]\r\n")
        t_out.cancel(); t_in.cancel()
        return False
    finally:
        if nudge is not None:
            nudge.cancel()
        t_out.cancel(); t_in.cancel()
        try:
            proc.stdin.close()
        except Exception:
            pass
        await asyncio.gather(t_out, t_in, return_exceptions=True)
        if hasattr(proc, 'release'):
            proc.release()
        # Deliberately NOT renegotiating BINARY back off here. The
        # transfer's own reader (with the unescaper that consumes the
        # client's telnet-negotiation replies) has already been
        # cancelled by this point -- a "turn it back off" write would
        # provoke a WONT/DONT reply from the client that nothing is
        # listening for anymore, and it would sit in the socket buffer
        # until the *next* normal read (e.g. a "Press Enter..." prompt)
        # picked it up raw. Live-caught: this made the session
        # disconnect (straight to the goodbye screen) the instant a
        # transfer finished. Leaving BINARY mode on for the rest of the
        # connection is standard, harmless practice -- it only
        # suppresses NVT ASCII translation and doesn't affect normal
        # text/ANSI output.

    return proc.returncode == 0


async def recv_file(session, protocol: str = 'zmodem', filename: str = '') -> list:
    """Receive file(s) from the terminal user.

    Runs rz/rb/rx (sexyz on Windows) in a temp directory.  Returns a list
    of (original_filename, temp_filepath) tuples.  The *caller* must move
    the file to its final location and clean up the temp directory.

    XMODEM carries no file name, and rx needs one to write to: *filename*
    (default upload.bin). Without it rx stopped with a usage error, so an
    XMODEM upload never worked.

    Returns an empty list on failure.
    """
    cfg = _PROTOCOLS.get(protocol) or _PROTOCOLS['zmodem']
    tool = 'sexyz' if IS_WINDOWS else cfg['recv_bin']
    if not _tool_path(protocol, False):
        await session.write(
            f"\r\n[{cfg['name']}] '{tool}' not found - {MISSING_HINT}.\r\n")
        return []

    tmpdir = tempfile.mkdtemp(prefix='anetbbs_upload_')
    if protocol == 'xmodem':
        target = os.path.basename((filename or '').replace('\\', '/')) or 'upload.bin'
        if target in ('.', '..'):
            target = 'upload.bin'
        args = [os.path.join(tmpdir, target) if IS_WINDOWS else target]
    else:
        # lrzsz receives into its working directory; sexyz takes the path,
        # with a trailing separator: sexyz 3.5 appends the incoming name
        # to it as-is, so 'dir' + 'file.zip' became 'dirfile.zip' beside
        # the directory (seen on Windows; the transfer still reported OK).
        args = [os.path.join(tmpdir, '')] if IS_WINDOWS else []

    try:
        proc = await _launch(protocol, False, args, cwd=tmpdir)
    except OSError as exc:
        await session.write(f"\r\nFailed to launch {tool}: {exc}\r\n")
        shutil.rmtree(tmpdir, ignore_errors=True)
        return []

    # Telnet only -- see send_file() above and the module docstring
    # above _is_telnet_session() for why this must not run for SSH/rlogin.
    is_telnet = _is_telnet_session(session)
    if is_telnet:
        await _negotiate_binary(session, True)

    transfer_done = asyncio.Event()
    caller_zfin, our_zfin = _Spotter(_ZFIN_MARK), _Spotter(_ZFIN_MARK)

    async def _proc_to_session():
        try:
            while True:
                chunk = await proc.stdout.read(4096)
                if not chunk:
                    break
                our_zfin.feed(chunk)
                # A caller who hung up: keep reading the program's output so
                # it can finish, but send nothing.
                if not _peer_gone(session):
                    session.writer.write(_telnet_escape(chunk) if is_telnet else chunk)
                await session._drain_protected()
        except Exception as exc:
            logger.debug("xfer recv proc→session: %s", exc)
        finally:
            transfer_done.set()

    async def _session_to_proc():
        unesc = _TelnetUnescaper() if is_telnet else None
        read_fut = asyncio.ensure_future(session.reader.read(4096))
        try:
            while True:
                try:
                    done, _ = await asyncio.wait({read_fut}, timeout=0.5)
                except asyncio.CancelledError:
                    break

                if read_fut in done:
                    try:
                        chunk = read_fut.result()
                    except Exception as exc:
                        logger.debug("xfer recv session→proc read: %s", exc)
                        break
                    if not chunk:
                        break
                    clean = unesc.feed(chunk) if unesc is not None else chunk
                    if clean:
                        caller_zfin.feed(clean)
                        try:
                            proc.stdin.write(clean)
                            from ..core.session import WRITE_DRAIN_TIMEOUT_SECONDS
                            await asyncio.wait_for(
                                proc.stdin.drain(),
                                timeout=WRITE_DRAIN_TIMEOUT_SECONDS)
                        except Exception as exc:
                            logger.debug("xfer recv session→proc write: %s", exc)
                            break
                    if transfer_done.is_set():
                        break
                    read_fut = asyncio.ensure_future(session.reader.read(4096))
                elif transfer_done.is_set():
                    break
        except Exception:
            pass
        finally:
            if not read_fut.done():
                read_fut.cancel()
                try:
                    await read_fut
                except (asyncio.CancelledError, Exception):
                    pass

    t_out = asyncio.ensure_future(_proc_to_session())
    t_in  = asyncio.ensure_future(_session_to_proc())

    try:
        await asyncio.wait_for(proc.wait(), timeout=300)
        # The program has exited; pass on what it wrote last before the
        # pumps are cancelled.
        await asyncio.wait({t_out}, timeout=5)
        # SEXYZ 3.5 can finish a receive without its last reply reaching
        # the caller, whose program then waits for it although the file
        # is already saved: lrzsz's sb waited over three minutes, a SEXYZ
        # caller a minute or more. Send the reply it meant to send.
        if IS_WINDOWS and proc.returncode == 0:
            final = b''
            if protocol == 'ymodem':
                # Never sent: the ACK for the end-of-batch block (its
                # receive_files() means to: "Error sending ACK for YMODEM
                # termination block").
                final = bytes([0x06])
            elif protocol == 'zmodem' and caller_zfin.seen and not our_zfin.seen:
                # Sometimes lost (about one upload in five in a loop): the
                # ZFIN its zmodem_recv_init() sends to answer the caller's.
                final = _ZFIN_REPLY
            if final:
                session.writer.write(final)
                await session._drain_protected()
    except asyncio.TimeoutError:
        proc.kill()
        await session.write("\r\n[Transfer timed out - cancelled.]\r\n")
        t_out.cancel(); t_in.cancel()
        shutil.rmtree(tmpdir, ignore_errors=True)
        return []
    finally:
        t_out.cancel(); t_in.cancel()
        try:
            proc.stdin.close()
        except Exception:
            pass
        await asyncio.gather(t_out, t_in, return_exceptions=True)
        if hasattr(proc, 'release'):
            proc.release()
        # Deliberately NOT renegotiating BINARY back off here. The
        # transfer's own reader (with the unescaper that consumes the
        # client's telnet-negotiation replies) has already been
        # cancelled by this point -- a "turn it back off" write would
        # provoke a WONT/DONT reply from the client that nothing is
        # listening for anymore, and it would sit in the socket buffer
        # until the *next* normal read (e.g. a "Press Enter..." prompt)
        # picked it up raw. Live-caught: this made the session
        # disconnect (straight to the goodbye screen) the instant a
        # transfer finished. Leaving BINARY mode on for the rest of the
        # connection is standard, harmless practice -- it only
        # suppresses NVT ASCII translation and doesn't affect normal
        # text/ANSI output.

    if proc.returncode != 0:
        shutil.rmtree(tmpdir, ignore_errors=True)
        return []

    received = []
    for fname in sorted(os.listdir(tmpdir)):
        fpath = os.path.join(tmpdir, fname)
        if os.path.isfile(fpath):
            received.append((fname, fpath))

    if not received:
        shutil.rmtree(tmpdir, ignore_errors=True)

    return received  # caller cleans up: shutil.rmtree(os.path.dirname(received[0][1]))
