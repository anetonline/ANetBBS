# anetbbs/features/virus_scan.py
"""
ClamAV scan results and the publication policy for uploads.

CLAMSCAN_PATH defaults to 'clamscan' on PATH. A missing, disabled or
failed scanner produces an unchecked result, never a clean result.
Callers decide whether to reject or retain that upload privately. The
publication helper requires a completed clean scan. Library publication
always uses that strict policy, including direct SysOp uploads.

Usage:
    from anetbbs.features.virus_scan import scan_path
    result = scan_path('/path/to/file')
    if not scan_result_allows_publish(result):
        # Reject, or retain privately for a later successful scan.
        ...
"""
import logging
import os
import subprocess
import sys
from collections import namedtuple


logger = logging.getLogger(__name__)

class ScanResult(namedtuple(
        'ScanResult',
        ['infected', 'signature', 'message', 'scanner_available'])):
    """Keep the original four-field API while distinguishing unchecked files.

    ``infected=False`` alone is not evidence of a clean scan. Only the
    successful scanner exit path returns the canonical ``clean`` message.
    The derived properties also preserve four-argument construction,
    unpacking and ``_replace`` for existing callers.
    """
    __slots__ = ()

    @property
    def status(self):
        if self.infected:
            return 'infected'
        if self.scanner_available and self.message == 'clean':
            return 'clean'
        return 'unchecked'

    @property
    def clean(self):
        return self.status == 'clean'

    @property
    def checked(self):
        return self.status in ('clean', 'infected')


def scan_result_allows_publish(result, *, require_clean=True):
    """Whether *result* satisfies an explicit upload publication policy.

    The default is fail-closed: missing/error/timeout/disabled scans and
    malformed results cannot authorize publication. ``require_clean=False``
    retains an explicit compatibility API for older callers, but library
    publication never selects it. A positive infection is rejected under
    either policy.
    """
    if result is None or getattr(result, 'infected', True):
        return False
    if require_clean:
        return (getattr(result, 'status', None) == 'clean'
                and getattr(result, 'scanner_available', False) is True)
    return True


def scan_path(filepath, timeout=None, *, enabled=True):
    """Scan a file with the system clamscan (or whatever CLAMSCAN_PATH points to).

    timeout defaults to the sysop-configurable CLAMSCAN_TIMEOUT setting
    (Admin -> Settings, env var CLAMSCAN_TIMEOUT, default 60s) when
    called from inside a Flask app context; falls back to a plain 60 if
    called from somewhere without one (e.g. a standalone script).

    Returns a ScanResult with:
        infected           = True if a signature was matched
        signature          = name of the matched signature (or '')
        message            = human-readable status text
        scanner_available  = False if scanning is disabled or unavailable

    The ``status`` property is clean, infected or unchecked. A disabled
    scanner, a missing file, timeout, OS error or non-success scanner exit
    is unchecked. This function does not publish, remove or rename files.
    """
    if timeout is None:
        try:
            from flask import current_app
            timeout = current_app.config.get('CLAMSCAN_TIMEOUT', 60)
        except Exception:
            timeout = 60

    scanner = os.environ.get('CLAMSCAN_PATH', 'clamscan').strip()
    if not enabled or not scanner:
        return ScanResult(False, '', 'scan disabled', False)
    if not os.path.isfile(filepath):
        return ScanResult(False, '', 'file not found', True)

    # Eventlet's subprocess.run can raise the original stdlib timeout
    # class even though monkey_patch replaced the module's exported class.
    timeout_errors = (subprocess.TimeoutExpired,)
    patcher = sys.modules.get('eventlet.patcher')
    if patcher is not None:
        timeout_errors += (patcher.original('subprocess').TimeoutExpired,)
    try:
        proc = subprocess.run(
            [scanner, '--no-summary', '--infected', '--stdout',
             '--alert-exceeds-max=yes', '--alert-encrypted=yes', filepath],
            capture_output=True, text=True, timeout=timeout, check=False)
    except FileNotFoundError:
        return ScanResult(False, '', 'scanner not installed',
                          scanner_available=False)
    except timeout_errors:
        logger.warning('clamscan timed out on %s', filepath)
        return ScanResult(False, '', 'scan timed out', True)
    except OSError as exc:
        logger.warning('clamscan failed: %s', exc)
        return ScanResult(False, '', f'scanner error: {exc}', True)
    except Exception as exc:
        # Invalid scanner configuration and unexpected subprocess failures
        # must not be confused with successful analysis by upload callers.
        logger.warning('clamscan failed (%s)', type(exc).__name__)
        return ScanResult(False, '', 'scanner error', True)

    # clamscan exit codes: 0 = clean, 1 = infected, 2 = error.
    if proc.returncode == 0:
        return ScanResult(False, '', 'clean', True)
    if proc.returncode == 1:
        # stdout has lines like "/path: SignatureName FOUND"
        sig = ''
        for line in (proc.stdout or '').splitlines():
            if 'FOUND' in line:
                # "/path: SigName FOUND"
                parts = line.rsplit(':', 1)
                if len(parts) == 2:
                    sig = parts[1].strip().rsplit(' FOUND', 1)[0].strip()
                break
        if sig.startswith(('Heuristics.Limits.Exceeded', 'Heuristics.Encrypted')):
            return ScanResult(False, sig, 'scan incomplete: ' + sig, True)
        return ScanResult(True, sig, f'infected: {sig}', True)
    return ScanResult(False, '',
                      f'clamscan returned {proc.returncode}', True)
