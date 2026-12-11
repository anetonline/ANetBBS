# anetbbs/winsvc/scm.py
"""Windows Service Control Manager glue, in ctypes.

The service's program is the bundled python.exe running
deploy/winsvc_entry.py, which calls run_service() here. That keeps the
service free of pywin32's pythonservice.exe and its DLL-lookup problems
in a bundled Python.

The service runs as the virtual account "NT SERVICE\\ANetBBS" rather
than LocalSystem: a BBS faces the internet, and a flaw in any program
it runs should not hand over the whole PC. install() grants that account
change rights on the install folder only.
"""
import logging
import logging.handlers
import os
import subprocess
import sys
import threading
import time

from . import programs as P

logger = logging.getLogger('anetbbs.winsvc')

SERVICE_WIN32_OWN_PROCESS = 0x10
SERVICE_STOPPED, SERVICE_START_PENDING, SERVICE_STOP_PENDING, SERVICE_RUNNING = 1, 2, 3, 4
SERVICE_ACCEPT_STOP, SERVICE_ACCEPT_SHUTDOWN = 0x1, 0x4
SERVICE_CONTROL_STOP, SERVICE_CONTROL_INTERROGATE, SERVICE_CONTROL_SHUTDOWN = 1, 4, 5
NO_ERROR = 0
ERROR_CALL_NOT_IMPLEMENTED = 120
ERROR_FAILED_SERVICE_CONTROLLER_CONNECT = 1063

SERVICE_ACCOUNT = 'NT SERVICE\\' + P.SERVICE_NAME
_NO_WINDOW = getattr(subprocess, 'CREATE_NO_WINDOW', 0)


def setup_logging(install_dir=None):
    log_dir = P.log_dir(install_dir)
    log_dir.mkdir(parents=True, exist_ok=True)
    h = logging.handlers.RotatingFileHandler(log_dir / 'service.log', maxBytes=5 * 1024 * 1024,
                                             backupCount=3, encoding='utf-8')
    h.setFormatter(logging.Formatter('%(asctime)s %(levelname)s %(message)s'))
    root = logging.getLogger('anetbbs.winsvc')
    root.handlers[:] = [h]
    root.setLevel(logging.INFO)
    root.propagate = False


def run_service():
    """Entry point when Windows starts the service. Blocks until it stops."""
    import ctypes
    from ctypes import wintypes
    from .supervisor import Supervisor

    setup_logging()
    advapi = ctypes.WinDLL('advapi32', use_last_error=True)

    class SERVICE_STATUS(ctypes.Structure):
        _fields_ = [('dwServiceType', wintypes.DWORD), ('dwCurrentState', wintypes.DWORD),
                    ('dwControlsAccepted', wintypes.DWORD), ('dwWin32ExitCode', wintypes.DWORD),
                    ('dwServiceSpecificExitCode', wintypes.DWORD), ('dwCheckPoint', wintypes.DWORD),
                    ('dwWaitHint', wintypes.DWORD)]

    MAIN = ctypes.WINFUNCTYPE(None, wintypes.DWORD, ctypes.POINTER(wintypes.LPWSTR))
    HANDLER = ctypes.WINFUNCTYPE(wintypes.DWORD, wintypes.DWORD, wintypes.DWORD,
                                 wintypes.LPVOID, wintypes.LPVOID)

    class TABLE_ENTRY(ctypes.Structure):
        _fields_ = [('lpServiceName', wintypes.LPWSTR), ('lpServiceProc', MAIN)]

    advapi.RegisterServiceCtrlHandlerExW.restype = wintypes.HANDLE
    advapi.RegisterServiceCtrlHandlerExW.argtypes = (wintypes.LPCWSTR, HANDLER, wintypes.LPVOID)
    advapi.SetServiceStatus.argtypes = (wintypes.HANDLE, ctypes.POINTER(SERVICE_STATUS))
    advapi.StartServiceCtrlDispatcherW.argtypes = (ctypes.POINTER(TABLE_ENTRY),)

    stop_requested = threading.Event()
    state = {'handle': None, 'checkpoint': 0}

    def report(current, wait_hint=0, exit_code=NO_ERROR):
        st = SERVICE_STATUS()
        st.dwServiceType = SERVICE_WIN32_OWN_PROCESS
        st.dwCurrentState = current
        st.dwControlsAccepted = (0 if current in (SERVICE_START_PENDING, SERVICE_STOP_PENDING)
                                 else SERVICE_ACCEPT_STOP | SERVICE_ACCEPT_SHUTDOWN)
        st.dwWin32ExitCode = exit_code
        if current in (SERVICE_RUNNING, SERVICE_STOPPED):
            st.dwCheckPoint = 0
        else:
            state['checkpoint'] += 1
            st.dwCheckPoint = state['checkpoint']
        st.dwWaitHint = wait_hint
        advapi.SetServiceStatus(state['handle'], ctypes.byref(st))

    def handler(control, event_type, event_data, context):
        if control in (SERVICE_CONTROL_STOP, SERVICE_CONTROL_SHUTDOWN):
            report(SERVICE_STOP_PENDING, wait_hint=30000)
            stop_requested.set()
            return NO_ERROR
        if control == SERVICE_CONTROL_INTERROGATE:
            return NO_ERROR
        return ERROR_CALL_NOT_IMPLEMENTED

    handler_cb = HANDLER(handler)

    def service_main(argc, argv):
        state['handle'] = advapi.RegisterServiceCtrlHandlerExW(P.SERVICE_NAME, handler_cb, None)
        if not state['handle']:
            logger.error('RegisterServiceCtrlHandlerEx failed: %d', ctypes.get_last_error())
            return
        report(SERVICE_START_PENDING, wait_hint=30000)
        sup = None
        try:
            os.chdir(P.INSTALL_DIR)
            sup = Supervisor()
            sup.start()
            report(SERVICE_RUNNING)
            stop_requested.wait()
            report(SERVICE_STOP_PENDING, wait_hint=30000)
        except Exception:
            logger.exception('Service failed')
            report(SERVICE_STOPPED, exit_code=1)
            return
        finally:
            if sup is not None:
                try:
                    sup.shutdown()
                except Exception:
                    logger.exception('Shutdown failed')
        report(SERVICE_STOPPED)

    main_cb = MAIN(service_main)
    table = (TABLE_ENTRY * 2)()
    table[0].lpServiceName = P.SERVICE_NAME
    table[0].lpServiceProc = main_cb
    if not advapi.StartServiceCtrlDispatcherW(table):
        err = ctypes.get_last_error()
        if err == ERROR_FAILED_SERVICE_CONTROLLER_CONNECT:
            raise SystemExit('This is the Windows service entry point. To run ANetBBS in this '
                             'window instead, use: python -m anetbbs.winsvc run')
        raise ctypes.WinError(err)


# ── install / remove / start / stop ────────────────────────────────────────

def _sc(*args, check=True):
    r = subprocess.run(['sc.exe'] + list(args), capture_output=True, text=True,
                       creationflags=_NO_WINDOW)
    if check and r.returncode != 0:
        raise RuntimeError(f'sc {" ".join(args)} failed: {(r.stdout + r.stderr).strip()}')
    return r


def service_command_line(python=None, install_dir=None):
    install_dir = str(install_dir or P.INSTALL_DIR)
    python = python or sys.executable
    # pythonw.exe has no console window; the service needs none either.
    pyw = os.path.join(os.path.dirname(python), 'pythonw.exe')
    if os.path.exists(pyw):
        python = pyw
    entry = os.path.join(install_dir, 'deploy', 'winsvc_entry.py')
    return f'"{python}" "{entry}"'


def is_installed():
    return _sc('query', P.SERVICE_NAME, check=False).returncode == 0


def query_state():
    """'RUNNING', 'STOPPED', 'START_PENDING', ... or None if not installed."""
    r = _sc('query', P.SERVICE_NAME, check=False)
    if r.returncode != 0:
        return None
    for line in r.stdout.splitlines():
        if 'STATE' in line and ':' in line:
            parts = line.split(':', 1)[1].split()
            if len(parts) >= 2:
                return parts[1]
    return 'UNKNOWN'


def install(python=None, install_dir=None, account=SERVICE_ACCOUNT, auto_start=True):
    install_dir = str(install_dir or P.INSTALL_DIR)
    binpath = service_command_line(python, install_dir)
    if is_installed():
        _sc('config', P.SERVICE_NAME, 'binPath=', binpath, 'obj=', account)
    else:
        _sc('create', P.SERVICE_NAME, 'binPath=', binpath, 'start=', 'auto' if auto_start else 'demand',
            'obj=', account, 'DisplayName=', P.SERVICE_DISPLAY_NAME)
    _sc('description', P.SERVICE_NAME, P.SERVICE_DESCRIPTION)
    # Restart the whole service if it dies: 5 s, 5 s, then every 30 s.
    _sc('failure', P.SERVICE_NAME, 'reset=', '86400', 'actions=',
        'restart/5000/restart/5000/restart/30000')


def grant_operators(sids):
    """Let these accounts start, stop and query the service without
    administrator rights (the sysop's tray app). Adds an allow entry per
    SID to the service's security descriptor: RP start, WP stop, DT pause,
    LC query status, LO interrogate, CR user control, RC read."""
    sids = [s for s in sids if s and s.startswith('S-1-')]
    if not sids:
        return
    sddl = _sc('sdshow', P.SERVICE_NAME).stdout.strip()
    dacl, sep, sacl = sddl.partition('S:')
    for sid in sids:
        ace = f'(A;;RPWPDTLCLOCRRC;;;{sid})'
        if ace not in dacl:
            dacl += ace
    _sc('sdset', P.SERVICE_NAME, dacl + sep + sacl)


def uninstall():
    if not is_installed():
        return
    stop()
    _sc('delete', P.SERVICE_NAME)


def _wait_for(state, timeout):
    end = time.time() + timeout
    while time.time() < end:
        if query_state() == state:
            return True
        time.sleep(0.5)
    return False


def start(timeout=60):
    if query_state() == 'RUNNING':
        return True
    _sc('start', P.SERVICE_NAME)
    return _wait_for('RUNNING', timeout)


def stop(timeout=60):
    if query_state() in (None, 'STOPPED'):
        return True
    _sc('stop', P.SERVICE_NAME, check=False)
    return _wait_for('STOPPED', timeout)
