# anetbbs/features/virus_scan.py
"""
Optional ClamAV virus scan for uploads.

Set CLAMSCAN_PATH (default 'clamscan' on PATH) to enable. On Windows,
when CLAMSCAN_PATH is not set, the ClamAV Setup installed (<install>/clamav,
signatures in data/clamav/db, kept current by anetbbs/winsvc/freshclam.py)
is used once its signatures have downloaded; otherwise Microsoft Defender's
command-line scanner (MpCmdRun.exe, part of Windows). If the binary
is missing or the scan fails for transient reasons, files pass through
(better to allow than to silently swallow uploads on a misconfig).

Usage:
    from anetbbs.features.virus_scan import scan_path
    result = scan_path('/path/to/file')
    if result.infected:
        os.remove(...)
        return f'Rejected: {result.signature}'
"""
import logging
import os
import subprocess
from collections import namedtuple


logger = logging.getLogger(__name__)

ScanResult = namedtuple(
    'ScanResult',
    ['infected', 'signature', 'message', 'scanner_available'])


def _defender_path():
    """MpCmdRun.exe: the current platform copy, else the one Windows ships."""
    import glob
    base = os.path.join(os.environ.get('ProgramData', r'C:\ProgramData'),
                        'Microsoft', 'Windows Defender', 'Platform')
    found = glob.glob(os.path.join(base, 'CurrentVersion', 'MpCmdRun.exe')) \
        or sorted(glob.glob(os.path.join(base, '*', 'MpCmdRun.exe')))
    if found:
        return found[-1]
    fallback = os.path.join(os.environ.get('ProgramFiles', r'C:\Program Files'),
                            'Windows Defender', 'MpCmdRun.exe')
    return fallback if os.path.isfile(fallback) else None


def _bundled_clamav(root=None):
    """(clamscan.exe, signature folder) of the ClamAV Windows Setup installed,
    once freshclam has downloaded its main signatures; else None."""
    # os.path, not pathlib: tests fake Windows by setting os.name.
    root = str(root) if root else os.path.dirname(os.path.dirname(os.path.dirname(
        os.path.abspath(__file__))))
    exe = os.path.join(root, 'clamav', 'clamscan.exe')
    db = os.path.join(root, 'data', 'clamav', 'db')
    if os.path.isfile(exe) and any(os.path.isfile(os.path.join(db, f'main.{ext}'))
                                   for ext in ('cvd', 'cld')):
        return exe, db
    return None


def _scan_defender(scanner, filepath, timeout):
    # -DisableRemediation: report only; ANetBBS rejects or quarantines the
    # file itself, the same as with clamscan. Exit 0 = clean, 2 = threat.
    try:
        proc = subprocess.run(
            [scanner, '-Scan', '-ScanType', '3', '-File', os.path.abspath(filepath),
             '-DisableRemediation'],
            capture_output=True, text=True, timeout=timeout, check=False,
            encoding='utf-8', errors='replace')
    except subprocess.TimeoutExpired:
        logger.warning('Defender scan timed out on %s', filepath)
        return ScanResult(False, '', 'scan timed out', True)
    except OSError as exc:
        logger.warning('Defender scan failed: %s', exc)
        return ScanResult(False, '', f'scanner error: {exc}', True)
    if proc.returncode == 0:
        return ScanResult(False, '', 'clean', True)
    if proc.returncode == 2:
        sig = ''
        for line in (proc.stdout or '').splitlines():
            key, sep, value = line.partition(':')
            if sep and key.strip() == 'Threat':
                sig = value.strip()
                break
        return ScanResult(True, sig, f'infected: {sig}', True)
    return ScanResult(False, '', f'Defender returned {proc.returncode}', True)


def scan_path(filepath, timeout=None):
    """Scan a file with the system clamscan (or whatever CLAMSCAN_PATH points to).

    timeout defaults to the sysop-configurable CLAMSCAN_TIMEOUT setting
    (Admin -> Settings, env var CLAMSCAN_TIMEOUT, default 60s) when
    called from inside a Flask app context; falls back to a plain 60 if
    called from somewhere without one (e.g. a standalone script).

    Returns a ScanResult with:
        infected           = True if a signature was matched
        signature          = name of the matched signature (or '')
        message            = human-readable status text
        scanner_available  = False if clamscan isn't installed
    """
    if timeout is None:
        try:
            from flask import current_app
            timeout = current_app.config.get('CLAMSCAN_TIMEOUT', 60)
        except Exception:
            timeout = 60

    if not os.path.isfile(filepath):
        return ScanResult(False, '', 'file not found', True)
    scanner = os.environ.get('CLAMSCAN_PATH')
    extra = []
    if not scanner and os.name == 'nt':
        bundled = _bundled_clamav()
        if bundled:
            scanner, db = bundled
            extra = [f'--database={db}']
        else:
            defender = _defender_path()
            if defender:
                return _scan_defender(defender, filepath, timeout)
    scanner = scanner or 'clamscan'

    try:
        proc = subprocess.run(
            [scanner, '--no-summary', '--infected', '--stdout'] + extra + [filepath],
            capture_output=True, text=True, timeout=timeout, check=False)
    except FileNotFoundError:
        # ClamAV not installed — skip silently. Sysop can enable later.
        return ScanResult(False, '', 'scanner not installed',
                          scanner_available=False)
    except subprocess.TimeoutExpired:
        logger.warning('clamscan timed out on %s', filepath)
        return ScanResult(False, '', 'scan timed out', True)
    except OSError as exc:
        logger.warning('clamscan failed: %s', exc)
        return ScanResult(False, '', f'scanner error: {exc}', True)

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
        return ScanResult(True, sig, f'infected: {sig}', True)
    if extra and os.name == 'nt':
        # The bundled ClamAV couldn't scan it. Defender blocks every program
        # from opening a file it holds infected (Windows error 225), so
        # clamscan fails on exactly the uploads that matter: let Defender,
        # which can scan them, decide.
        defender = _defender_path()
        if defender:
            return _scan_defender(defender, filepath, timeout)
    return ScanResult(False, '',
                      f'clamscan returned {proc.returncode}', True)
