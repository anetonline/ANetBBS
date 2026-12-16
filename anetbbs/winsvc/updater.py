# anetbbs/winsvc/updater.py
"""Updates for the Windows build, run from the Control Center.

The same release channel and the same checks as the Linux web upgrader
(anetbbs/web/upgrades.py + deploy/run_upgrade.sh):

* The newest stable release comes from GitHub's Releases first, then
  the registry's /api/releases/latest (anetbbs/release_source.py; a
  custom REGISTRY_URL is the only source). Its "windows" entry is the
  installer published beside the tarball.
* Only a newer stable version is offered (no downgrades or pre-releases).
* The download must match the published SHA-256.
* When deploy\\release-signers lists a key, the installer must carry an
  OpenSSH signature from it (namespace anetbbs-release), checked with
  Windows' own ssh-keygen, and not from a key in release-revoked-keys.
  Without a trusted key, an unsigned installer is accepted only from the
  configured registry's own host, as on Linux.

The verified file is held open without write or delete sharing from the
moment it is hashed until Windows has started it, so another program
can't swap it in between. A running program's file can't be changed
either, so it stays as checked for the whole install.
"""
import hashlib
import json
import os
import re
import subprocess
import tempfile
import urllib.request
from pathlib import Path
from urllib.parse import urlsplit

from . import programs as P
from ..release_source import (DEFAULT_GITHUB_REPO, DEFAULT_HUB, SourceProblem,
                              github_payload, sources)

DEFAULT_REGISTRY = DEFAULT_HUB
NAMESPACE = 'anetbbs-release'
MAX_INSTALLER = 512 * 1024 * 1024
_STABLE = re.compile(r'^v?(\d+)\.(\d+)\.(\d+)$')
_NAME = re.compile(r'^ANetBBS-v\d+\.\d+\.\d+-win64-setup\.exe$')
_NO_WINDOW = getattr(subprocess, 'CREATE_NO_WINDOW', 0)


class UpdateError(Exception):
    pass


def _stable(v):
    m = _STABLE.match(str(v or '').strip())
    return tuple(int(x) for x in m.groups()) if m else None


def installed_version(install_dir=None):
    root = Path(install_dir or P.INSTALL_DIR)
    return (root / 'VERSION').read_text(encoding='utf-8').strip()


def _url_ok(url, host_must_be=None):
    """https, or http only to this machine; optionally only from one host."""
    if not isinstance(url, str) or '@' in url:
        return False
    u = urlsplit(url)
    if u.scheme == 'http':
        if u.hostname not in ('127.0.0.1', 'localhost', '::1'):
            return False
    elif u.scheme != 'https':
        return False
    if host_must_be is not None and (u.netloc or '').lower() != host_must_be.lower():
        return False
    return True


class _SafeRedirects(urllib.request.HTTPRedirectHandler):
    """Follow a redirect (GitHub's downloads always redirect) only to
    https, or http on this machine, like the first address."""

    def redirect_request(self, req, fp, code, msg, headers, newurl):
        if not _url_ok(newurl):
            raise UpdateError(f'refusing a redirect to {newurl}')
        return super().redirect_request(req, fp, code, msg, headers, newurl)


_OPENER = urllib.request.build_opener(_SafeRedirects)


def _get(url, limit, timeout=30):
    if not _url_ok(url):
        raise UpdateError(f'refusing to download {url}')
    req = urllib.request.Request(url, headers={'User-Agent': 'ANetBBS/windows-updater'})
    with _OPENER.open(req, timeout=timeout) as r:  # nosec B310 -- scheme checked by _url_ok, redirects too
        data = r.read(limit + 1)
    if len(data) > limit:
        raise UpdateError(f'{url} is larger than expected')
    return data


def _latest(registry, github_repo, fetch):
    """(release, source label) from the first source that answers well."""
    errors = []
    for src in sources(registry, github_repo):
        try:
            data = json.loads(fetch(src['url'], 1024 * 1024))
            if src['kind'] == 'github':
                data = github_payload(data, lambda u: fetch(u, 4096).decode('ascii', 'replace'))
            elif not isinstance(data, dict):
                raise SourceProblem('not a JSON object')
            return data, src['label']
        except (OSError, ValueError, UpdateError) as exc:   # SourceProblem is a ValueError
            errors.append(f"{src['label']}: {exc}")
    raise UpdateError('could not reach the update server (' + '; '.join(errors) + ')')


def check(registry_url=None, install_dir=None, fetch=_get, github_repo=DEFAULT_GITHUB_REPO):
    """What's available: {'current', 'latest', 'newer', 'installer' or None,
    'registry', 'source'}."""
    registry = (registry_url or DEFAULT_REGISTRY).rstrip('/')
    if not _url_ok(registry):
        raise UpdateError('the update server address must start with https://')
    current = installed_version(install_dir)
    data, source = _latest(registry, github_repo, fetch)
    latest = str(data.get('version') or '')
    newer = bool(_stable(latest) and _stable(current) and _stable(latest) > _stable(current))
    # Only a newer stable release's installer matters (and gets checked).
    win = data.get('windows') if newer and isinstance(data.get('windows'), dict) else None
    if win is not None:
        problem = None
        if not _NAME.match(str(win.get('name') or '')) or not str(win['name']).startswith(f'ANetBBS-v{latest.lstrip("v")}-'):
            problem = 'unexpected installer name'
        elif not re.fullmatch(r'[0-9a-fA-F]{64}', str(win.get('sha256') or '')):
            problem = 'missing checksum'
        elif not _url_ok(win.get('url')) or not str(win['url']).endswith('.exe'):
            problem = 'bad download address'
        elif win.get('sig_url') and (not _url_ok(win['sig_url']) or not str(win['sig_url']).endswith('.exe.sig')):
            problem = 'bad signature address'
        elif not isinstance(win.get('size'), int) or not 0 < win['size'] <= MAX_INSTALLER:
            problem = 'bad size'
        if problem:
            raise UpdateError(f'the update server described the Windows installer badly ({problem})')
    # 'registry' stays the BBS update server even when GitHub answered:
    # it is the only host an unsigned installer may come from.
    return {'current': current, 'latest': latest, 'newer': newer, 'installer': win,
            'registry': registry, 'source': source}


def _signers(install_dir):
    root = Path(install_dir or P.INSTALL_DIR) / 'deploy'
    signers = root / 'release-signers'
    keys = [ln for ln in signers.read_text(encoding='utf-8').splitlines()
            if ln.strip() and not ln.lstrip().startswith('#')] if signers.is_file() else []
    revoked = root / 'release-revoked-keys'
    return (signers if keys else None), (revoked if revoked.is_file() else None)


def ssh_keygen():
    root = os.environ.get('SystemRoot', r'C:\Windows')
    for cand in (os.path.join(root, 'System32', 'OpenSSH', 'ssh-keygen.exe'),
                 os.path.join(root, 'Sysnative', 'OpenSSH', 'ssh-keygen.exe')):
        if os.path.isfile(cand):
            return cand
    return None


def verify_signature(data, sig, signers, revoked=None, keygen=None):
    keygen = keygen or ssh_keygen()
    if not keygen:
        raise UpdateError("Windows' OpenSSH client (ssh-keygen) is needed to check the release "
                          'signature: add it under Settings > Apps > Optional features')
    with tempfile.TemporaryDirectory() as tmp:
        sig_path = os.path.join(tmp, 'release.sig')
        data_path = os.path.join(tmp, 'release.bin')
        with open(sig_path, 'wb') as f:
            f.write(sig)
        with open(data_path, 'wb') as f:
            f.write(data)
        cmd = [keygen, '-Y', 'verify', '-f', str(signers), '-I', NAMESPACE, '-n', NAMESPACE,
               '-s', sig_path]
        if revoked:
            cmd += ['-r', str(revoked)]
        # Only the exit code matters. No pipes: on Windows, subprocess pumps
        # pipes with helper threads, which is needless here.
        with open(data_path, 'rb') as stdin:
            returncode = subprocess.run(cmd, stdin=stdin, stdout=subprocess.DEVNULL,
                                        stderr=subprocess.DEVNULL, creationflags=_NO_WINDOW,
                                        timeout=60, check=False).returncode
    if returncode != 0:
        raise UpdateError('the release signature did NOT verify (unknown or revoked key, or a '
                          'changed file): not installing it')


class _LockedFile:
    """Read a file through a handle that shares only reading, so nothing
    can change, replace or delete it while the handle is open."""

    def __init__(self, path):
        self.path = str(path)
        self.handle = None
        if os.name == 'nt':
            import ctypes
            from ctypes import wintypes as W
            k32 = ctypes.WinDLL('kernel32', use_last_error=True)
            k32.CreateFileW.restype = W.HANDLE
            k32.CreateFileW.argtypes = (W.LPCWSTR, W.DWORD, W.DWORD, W.LPVOID, W.DWORD, W.DWORD, W.HANDLE)
            GENERIC_READ, FILE_SHARE_READ, OPEN_EXISTING = 0x80000000, 0x1, 3
            h = k32.CreateFileW(self.path, GENERIC_READ, FILE_SHARE_READ, None, OPEN_EXISTING, 0x80, None)
            if h in (None, W.HANDLE(-1).value):
                raise UpdateError(f'could not open the download ({ctypes.get_last_error()})')
            self.handle = h
            self._k32 = k32
            import msvcrt
            fd = msvcrt.open_osfhandle(h, os.O_RDONLY | os.O_BINARY)
            self.f = open(fd, 'rb')
        else:
            self.f = open(self.path, 'rb')

    def read_all(self):
        self.f.seek(0)
        return self.f.read(MAX_INSTALLER + 1)

    def close(self):
        self.f.close()


def download_and_verify(info, install_dir=None, dest_dir=None, fetch=_get, keygen=None):
    """Download the installer, check it, and return it held open (_LockedFile)."""
    win = info.get('installer')
    if not info.get('newer') or not win:
        raise UpdateError('there is no newer Windows release to install')
    signers, revoked = _signers(install_dir)
    if signers is None:
        reg_host = urlsplit(info['registry']).netloc
        if not _url_ok(win['url'], host_must_be=reg_host):
            raise UpdateError('this unsigned installer is not on the update server itself: not installing it')
    elif not win.get('sig_url'):
        raise UpdateError('the update server offers no signature for this installer, and this BBS '
                          'only installs signed releases: download it by hand from the release page')
    dest = Path(dest_dir or (Path(os.environ.get('LOCALAPPDATA') or tempfile.gettempdir()) / 'ANetBBS' / 'updates'))
    dest.mkdir(parents=True, exist_ok=True)
    path = dest / win['name']
    data = fetch(win['url'], MAX_INSTALLER, timeout=600)
    with open(path, 'wb') as f:
        f.write(data)
    locked = _LockedFile(path)
    try:
        body = locked.read_all()   # re-read through the locked handle: this is what runs
        if len(body) != win['size']:
            raise UpdateError('the download is the wrong size')
        if hashlib.sha256(body).hexdigest() != win['sha256'].lower():
            raise UpdateError('the download does not match its published checksum: not installing it')
        if signers is not None:
            sig = fetch(win['sig_url'], 65536, timeout=60)
            verify_signature(body, sig, signers, revoked, keygen=keygen)
    except BaseException:
        locked.close()
        raise
    return locked


def launch_installer(locked):
    """Start the checked installer elevated (Windows asks for consent);
    the installer stops the service, upgrades, starts it again and
    reopens the tray. Returns False if the sysop declined."""
    import ctypes
    from ctypes import wintypes as W

    class SHELLEXECUTEINFOW(ctypes.Structure):
        _fields_ = [('cbSize', W.DWORD), ('fMask', ctypes.c_ulong), ('hwnd', W.HWND),
                    ('lpVerb', W.LPCWSTR), ('lpFile', W.LPCWSTR), ('lpParameters', W.LPCWSTR),
                    ('lpDirectory', W.LPCWSTR), ('nShow', ctypes.c_int), ('hInstApp', W.HINSTANCE),
                    ('lpIDList', W.LPVOID), ('lpClass', W.LPCWSTR), ('hkeyClass', W.HKEY),
                    ('dwHotKey', W.DWORD), ('hIcon', W.HANDLE), ('hProcess', W.HANDLE)]
    info = SHELLEXECUTEINFOW()
    info.cbSize = ctypes.sizeof(info)
    info.fMask = 0x40  # SEE_MASK_NOCLOSEPROCESS
    info.lpVerb = 'runas'
    info.lpFile = locked.path
    info.lpParameters = '/SILENT /SUPPRESSMSGBOXES /NORESTART /RELAUNCHTRAY=1'
    info.nShow = 1
    try:
        ok = ctypes.windll.shell32.ShellExecuteExW(ctypes.byref(info))
    finally:
        # The installer is running now (or was declined); its own file
        # can't be changed while it runs, so the lock is no longer needed.
        locked.close()
    if info.hProcess:
        ctypes.windll.kernel32.CloseHandle(info.hProcess)
    return bool(ok)
