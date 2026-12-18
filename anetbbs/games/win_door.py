# anetbbs/games/win_door.py
"""Running native socket doors (DOOR32) on Windows.

Windows has no pty, fork, setsid or killpg, so door_runner.py's Linux
path cannot start a door there. This module does it the way Synchronet
does on Windows (src/sbbs3/main.cpp "Passthru socket creation" and
xtrn.cpp):

* For each launch, a TCP socket pair is made on 127.0.0.1: listen on an
  ephemeral port, connect, accept. The accepted end is handed to the
  door and named in DOOR32.SYS (comm type 2, the socket handle number).
  The connected end stays here and is relayed to the caller.
* Caller input reaches the door with telnet codes already removed
  (door_input_decoder does that before send_input), and door output is
  sent to the caller as plain data; the session's own writer handles
  any telnet escaping. Synchronet relays its passthru socket the same way.
* Only the door's socket is inherited by the child (the STARTUPINFO
  handle list), so the BBS's own listening sockets never leak into a
  door that might outlive it (Synchronet GitLab #1151).
* The door runs inside a Job Object, so ending the session ends the door
  and anything it started, the job-object equivalent of killpg().
* Ending a session hangs up the door's line first and gives the door
  DOOR_EXIT_GRACE_SECONDS to save and exit before the job is ended, as
  Synchronet does on a caller hang-up (xtrn.cpp: TerminateProcess only
  once the door is still running 5 seconds after the hang-up).
"""
import logging
import os
import socket
import subprocess  # nosec B404 -- launches sysop-configured door programs
import threading
import time
from datetime import datetime

logger = logging.getLogger(__name__)

# How long a door, and anything it started (a score sync, say), may run
# after its line is hung up before the job is ended. Longer than
# Synchronet's 5 seconds so a background sync can reach its hub.
DOOR_EXIT_GRACE_SECONDS = 10.0

IS_WINDOWS = os.name == 'nt'

# Not exported by the subprocess module (winbase.h value).
CREATE_SUSPENDED = 0x00000004


def make_passthru_pair():
    """Return (bbs_side, door_side) connected TCP sockets on 127.0.0.1.

    door_side is made inheritable; its fileno() is the Windows SOCKET
    handle value a DOOR32 door expects on line 2 of DOOR32.SYS.
    """
    listener = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    try:
        listener.bind(('127.0.0.1', 0))
        listener.listen(1)
        bbs_side = socket.create_connection(listener.getsockname(), timeout=5)
        try:
            listener.settimeout(5)
            door_side, _peer = listener.accept()
        except Exception:
            bbs_side.close()
            raise
    finally:
        listener.close()
    # A connection on 127.0.0.1 could in principle come from another local
    # program racing the connect() above; check the accepted peer really is
    # our own connecting socket.
    if door_side.getpeername() != bbs_side.getsockname():
        bbs_side.close()
        door_side.close()
        raise ConnectionError('passthru socket was answered by another program')
    bbs_side.settimeout(None)
    door_side.settimeout(None)
    for s in (bbs_side, door_side):
        s.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)
    door_side.set_inheritable(True)
    return bbs_side, door_side


class _Job:
    """A Windows Job Object that kills every process in it when closed."""

    def __init__(self):
        import ctypes
        from ctypes import wintypes
        self._k32 = ctypes.WinDLL('kernel32', use_last_error=True)
        self._k32.CreateJobObjectW.restype = wintypes.HANDLE
        self._k32.CreateJobObjectW.argtypes = (wintypes.LPVOID, wintypes.LPCWSTR)
        self._k32.SetInformationJobObject.argtypes = (
            wintypes.HANDLE, ctypes.c_int, wintypes.LPVOID, wintypes.DWORD)
        self._k32.AssignProcessToJobObject.argtypes = (wintypes.HANDLE, wintypes.HANDLE)
        self._k32.TerminateJobObject.argtypes = (wintypes.HANDLE, wintypes.UINT)
        self._k32.CloseHandle.argtypes = (wintypes.HANDLE,)
        self.handle = self._k32.CreateJobObjectW(None, None)
        if not self.handle:
            raise ctypes.WinError(ctypes.get_last_error())

        class _BasicLimits(ctypes.Structure):
            _fields_ = [('PerProcessUserTimeLimit', ctypes.c_int64),
                        ('PerJobUserTimeLimit', ctypes.c_int64),
                        ('LimitFlags', wintypes.DWORD),
                        ('MinimumWorkingSetSize', ctypes.c_size_t),
                        ('MaximumWorkingSetSize', ctypes.c_size_t),
                        ('ActiveProcessLimit', wintypes.DWORD),
                        ('Affinity', ctypes.c_size_t),
                        ('PriorityClass', wintypes.DWORD),
                        ('SchedulingClass', wintypes.DWORD)]

        class _IoCounters(ctypes.Structure):
            _fields_ = [(n, ctypes.c_uint64) for n in (
                'ReadOperationCount', 'WriteOperationCount', 'OtherOperationCount',
                'ReadTransferCount', 'WriteTransferCount', 'OtherTransferCount')]

        class _ExtendedLimits(ctypes.Structure):
            _fields_ = [('BasicLimitInformation', _BasicLimits),
                        ('IoInfo', _IoCounters),
                        ('ProcessMemoryLimit', ctypes.c_size_t),
                        ('JobMemoryLimit', ctypes.c_size_t),
                        ('PeakProcessMemoryUsed', ctypes.c_size_t),
                        ('PeakJobMemoryUsed', ctypes.c_size_t)]

        JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE = 0x2000
        JobObjectExtendedLimitInformation = 9
        info = _ExtendedLimits()
        info.BasicLimitInformation.LimitFlags = JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE
        if not self._k32.SetInformationJobObject(
                self.handle, JobObjectExtendedLimitInformation,
                ctypes.byref(info), ctypes.sizeof(info)):
            err = ctypes.get_last_error()
            self.close()
            raise ctypes.WinError(err)

    def assign(self, process_handle):
        import ctypes
        if not self._k32.AssignProcessToJobObject(self.handle, int(process_handle)):
            raise ctypes.WinError(ctypes.get_last_error())

    def active_processes(self):
        """How many processes are still running in the job, or None if
        Windows can't say."""
        import ctypes
        from ctypes import wintypes
        if not self.handle:
            return 0

        class _Accounting(ctypes.Structure):
            _fields_ = [('TotalUserTime', ctypes.c_int64),
                        ('TotalKernelTime', ctypes.c_int64),
                        ('ThisPeriodTotalUserTime', ctypes.c_int64),
                        ('ThisPeriodTotalKernelTime', ctypes.c_int64),
                        ('TotalPageFaultCount', wintypes.DWORD),
                        ('TotalProcesses', wintypes.DWORD),
                        ('ActiveProcesses', wintypes.DWORD),
                        ('TotalTerminatedProcesses', wintypes.DWORD)]

        JobObjectBasicAccountingInformation = 1
        query = self._k32.QueryInformationJobObject
        query.argtypes = (wintypes.HANDLE, ctypes.c_int, wintypes.LPVOID,
                          wintypes.DWORD, wintypes.LPVOID)
        info = _Accounting()
        if not query(self.handle, JobObjectBasicAccountingInformation,
                     ctypes.byref(info), ctypes.sizeof(info), None):
            return None
        return info.ActiveProcesses

    def terminate(self):
        if self.handle:
            self._k32.TerminateJobObject(self.handle, 1)

    def close(self):
        if self.handle:
            self._k32.CloseHandle(self.handle)
            self.handle = None


def _make_blocking(handle):
    """Put a socket handle back in blocking mode at the Windows level.

    The blocking flag belongs to the socket itself, so the door inherits
    whatever we have set. In the web process eventlet makes every socket
    non-blocking, and a door's first read then fails with WSAEWOULDBLOCK
    (10035), which doors take as a dropped carrier. Synchronet likewise
    keeps the door's socket blocking (main.cpp, passthru_socket_activate).
    """
    import ctypes
    ws2 = ctypes.WinDLL('ws2_32')
    FIONBIO = 0x8004667E
    mode = ctypes.c_ulong(0)
    if ws2.ioctlsocket(ctypes.c_size_t(handle), ctypes.c_long(FIONBIO),
                       ctypes.byref(mode)) != 0:
        raise OSError(f'ioctlsocket(FIONBIO) failed: WSA error {ws2.WSAGetLastError()}')


def spawn_door(cmd, cwd, env, door_socket, log_path=None):
    """Start the door with only door_socket inherited. Returns (Popen, _Job).

    door_socket is None for a DOS door: DOSBox reaches the BBS through
    its own TCP connection, so it inherits no socket at all. log_path,
    if given, receives the program's stdout and stderr.
    """
    si = subprocess.STARTUPINFO()
    si.dwFlags |= subprocess.STARTF_USESHOWWINDOW
    si.wShowWindow = 0  # SW_HIDE: a door's console is never shown on the server
    if door_socket is not None:
        _make_blocking(door_socket.fileno())
        si.lpAttributeList = {'handle_list': [door_socket.fileno()]}
    # A door gets a console of its own (as with Synchronet's
    # CREATE_NEW_CONSOLE), hidden. OpenDoors needs a console to exist even
    # when it talks over the socket.
    flags = subprocess.CREATE_NEW_CONSOLE | CREATE_SUSPENDED
    out = open(log_path, 'wb') if log_path else subprocess.DEVNULL  # pylint: disable=consider-using-with
    try:
        proc = subprocess.Popen(  # nosec B603 -- sysop-configured door command, no shell
            cmd, cwd=cwd, env=env, close_fds=True, startupinfo=si,
            creationflags=flags, stdin=subprocess.DEVNULL,
            stdout=out, stderr=subprocess.STDOUT if log_path else subprocess.DEVNULL)
    finally:
        if log_path:
            out.close()
    job = None
    try:
        job = _Job()
        job.assign(proc._handle)  # pylint: disable=protected-access
    except Exception:
        logger.exception('Could not put door pid %d in a job object', proc.pid)
        if job is not None:
            job.close()
            job = None
    _resume(proc.pid)
    return proc, job


def _resume(pid):
    """Resume the main thread of a process started with CREATE_SUSPENDED.

    Suspending until the job is assigned means a door cannot start a
    child process that escapes the job before the job exists.
    """
    import ctypes
    from ctypes import wintypes
    k32 = ctypes.WinDLL('kernel32', use_last_error=True)
    ntdll = ctypes.WinDLL('ntdll')
    PROCESS_SUSPEND_RESUME = 0x0800
    k32.OpenProcess.restype = wintypes.HANDLE
    k32.OpenProcess.argtypes = (wintypes.DWORD, wintypes.BOOL, wintypes.DWORD)
    k32.CloseHandle.argtypes = (wintypes.HANDLE,)
    ntdll.NtResumeProcess.argtypes = (wintypes.HANDLE,)
    h = k32.OpenProcess(PROCESS_SUSPEND_RESUME, False, pid)
    if not h:
        raise ctypes.WinError(ctypes.get_last_error())
    try:
        ntdll.NtResumeProcess(h)
    finally:
        k32.CloseHandle(h)


class WinDoorSession:
    """DoorSession-shaped wrapper for a door running on Windows."""

    def __init__(self, session_id, proc, job, bbs_socket):
        self.session_id = session_id
        self.proc = proc
        self.pid = proc.pid
        self.job = job
        self.sock = bbs_socket
        self.started_at = datetime.utcnow()
        self.dos_bridge = None
        self.temp_files = []
        self._closed = False
        self._lock = threading.Lock()
        self.exited = threading.Event()

    def write(self, data):
        if isinstance(data, str):
            data = data.encode('utf-8', errors='replace')
        if not data:
            return
        if self.dos_bridge is not None:
            # Keystrokes go to DOSBox's COM1 through the bridge. Ctrl+C is
            # dropped, as on Linux, so it cannot BREAK out of the DOS program.
            data = data.replace(b'\x03', b'')
            if data:
                self.dos_bridge.write(data)
            return
        try:
            self.sock.sendall(data)
        except OSError as exc:
            logger.warning('Door socket write error (session %d): %s',
                           self.session_id, exc)

    def resize(self, rows, cols):
        # DOOR32 doors have no way to hear about a resize mid-session.
        return None

    def close(self):
        """Hang up the door's line, then end the door in the background.

        Returns at once. self.exited is set once the door's own process
        has gone; the node stays busy until then (see door_runner's
        _cleanup_session).
        """
        with self._lock:
            if self._closed:
                return
            self._closed = True
        # Carrier loss first: the door sees its socket (or, for a DOS door,
        # COM1) close and can run its own save-and-exit code.
        if self.dos_bridge is not None:
            try:
                self.dos_bridge.stop()
            except Exception:  # pylint: disable=broad-except
                logger.warning('DOS bridge stop failed (session %d)', self.session_id)
            self.dos_bridge = None
        if self.sock is not None:
            try:
                self.sock.shutdown(socket.SHUT_RDWR)
            except OSError:
                pass
            try:
                self.sock.close()
            except OSError:
                pass
        threading.Thread(target=self._finish_close, daemon=True,
                         name=f'door-exit-{self.session_id}').start()

    def _finish_close(self):
        deadline = time.monotonic() + DOOR_EXIT_GRACE_SECONDS
        try:
            try:
                self.proc.wait(timeout=DOOR_EXIT_GRACE_SECONDS)
            except subprocess.TimeoutExpired:
                pass
            else:
                self.exited.set()
            # Let anything the door started finish too, inside the same
            # grace period.
            job = self.job
            while job is not None and time.monotonic() < deadline:
                active = job.active_processes()
                if not active:
                    break
                time.sleep(0.2)
            if self.proc.poll() is None:
                logger.warning('Door session %d still running %.0fs after hang-up; ending it',
                               self.session_id, DOOR_EXIT_GRACE_SECONDS)
            if job is not None:
                job.terminate()
                job.close()
                self.job = None
            elif self.proc.poll() is None:
                self.proc.kill()
            try:
                self.proc.wait(timeout=5)
            except subprocess.TimeoutExpired:
                logger.error('Door session %d did not end after being killed',
                             self.session_id)
            for tf in self.temp_files:
                try:
                    os.unlink(tf)
                except OSError:
                    pass
            self.temp_files = []
        except Exception:  # pylint: disable=broad-except
            logger.exception('Door exit handling failed (session %d)', self.session_id)
        finally:
            self.exited.set()


def socket_reader(session_id, sock, emit_fn, on_end, done=None):
    """Relay door output to the caller until the door side closes.

    done, a threading.Event, is set once the last output has been relayed.
    """
    while True:
        try:
            data = sock.recv(4096)
        except OSError:
            break
        if not data:
            break
        try:
            emit_fn(data)
        except Exception:  # pylint: disable=broad-except
            logger.exception('Door output emit failed (session %d)', session_id)
    if done is not None:
        done.set()
    on_end()


def process_watcher(session_id, proc, sock, on_end, reader_done=None):
    """End the session when the door process exits.

    The socket alone is not enough: a child the door started (for example
    a background score sync) may still hold an inherited copy of the
    door's socket, which would keep it open after the door itself quits.
    """
    proc.wait()
    if sock is None:
        on_end()
        return
    # Give the reader a moment to relay the door's last screen before the
    # socket is shut, so a goodbye message is not cut off.
    if reader_done is not None and reader_done.wait(2.0):
        return
    try:
        sock.shutdown(socket.SHUT_RDWR)
    except OSError:
        pass
    on_end()
