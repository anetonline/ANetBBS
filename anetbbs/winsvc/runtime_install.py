# anetbbs/winsvc/runtime_install.py
"""Put the downloaded runtime in place (the Windows installer runs this).

Setup itself downloads Python, Node.js, DOSBox-X, SEXYZ, ClamAV and the
Visual C++ runtime, each checked against the SHA-256 the installer was built
with (tools/windows/build-windows.ps1 pins them), and unpacks Python into
<install>\\python.new. It then runs this file, standard library only and
with `python -I`, because it runs before any ANetBBS file is copied:

  python\\python.exe -I runtime_install.py check-python --install-dir D
        --requirements FILE --python-version X.Y.Z [--log FILE]
      exit 0 when the installed Python is already the one this release
      pins and its libraries satisfy this requirements.txt (as `pip install
      -r` on Linux finds them), are consistent (`pip check`) and load: an
      update then keeps python\\ as it is. Exit 3: Setup builds a new one.

  python.new\\python.exe -I runtime_install.py python --install-dir D
        --requirements FILE [--log FILE] [--status FILE]
      installs the libraries into python.new and checks they load. The BBS
      can still be running: Setup stops it only to swap the folders.

  python\\python.exe -I runtime_install.py tools --install-dir D
        [--node ZIP] [--dosbox ZIP] [--sexyz ZIP] [--vcredist EXE]
        [--clamav ZIP] [--stage] [--log FILE] [--status FILE]
      unpacks each tool given into <tool>.new and swaps it in; with
      --stage only unpacks it (the BBS can still be running).

  python\\python.exe -I runtime_install.py swap-tools --install-dir D NAME...
      swaps in each <NAME>.new that --stage left (with the BBS stopped).

  python\\python.exe -I runtime_install.py stop --install-dir D NAME...
      closes every program running from <install>\\NAME\\ (the uninstaller,
      and Setup before it swaps folders or copies files).

Each tool folder put in place records the SHA-256 of its download
(TOOL_STAMP), so an update downloads only the tools that changed.

Exit codes: 0 done; 1 failed (nothing was replaced); 2 Python is ready but
an optional tool failed (the status file says which); 3 (check-python) the
installed Python needs building.
"""
import argparse
import hashlib
import os
import shutil
import subprocess
import sys
import time
import zipfile

LIBRARY_CHECK = 'import eventlet, asyncssh, flask, sqlalchemy'
TOOL_STAMP = 'anetbbs-download.sha256'        # in node\\, dosbox-x\\, sexyz\\, clamav\\


def sha256_of(path):
    h = hashlib.sha256()
    with open(path, 'rb') as f:
        for chunk in iter(lambda: f.read(1 << 20), b''):
            h.update(chunk)
    return h.hexdigest()


class Steps:
    def __init__(self, log=None, status=None):
        self.log_path, self.status_path = log, status

    def say(self, msg):
        line = time.strftime('%Y-%m-%d %H:%M:%S ') + msg
        print(line, flush=True)
        if self.log_path:
            with open(self.log_path, 'a', encoding='utf-8') as f:
                f.write(line + '\n')
        if self.status_path:
            with open(self.status_path, 'w', encoding='utf-8') as f:
                f.write(msg)

    def run(self, argv):
        """Run argv with its output appended to the log; returns the exit code."""
        if self.log_path:
            with open(self.log_path, 'ab') as f:
                return subprocess.run(argv, stdout=f, stderr=subprocess.STDOUT,
                                      stdin=subprocess.DEVNULL, check=False).returncode
        return subprocess.run(argv, stdin=subprocess.DEVNULL, check=False).returncode


# ── closing programs that run from a folder ─────────────────────────────
def _running_from(folder):
    """(pid, path) of every process whose program file is under folder."""
    if os.name != 'nt':
        return []
    import ctypes
    from ctypes import wintypes
    k32 = ctypes.WinDLL('kernel32', use_last_error=True)

    class PROCESSENTRY32W(ctypes.Structure):
        _fields_ = [('dwSize', wintypes.DWORD), ('cntUsage', wintypes.DWORD),
                    ('th32ProcessID', wintypes.DWORD), ('th32DefaultHeapID', ctypes.c_void_p),
                    ('th32ModuleID', wintypes.DWORD), ('cntThreads', wintypes.DWORD),
                    ('th32ParentProcessID', wintypes.DWORD), ('pcPriClassBase', wintypes.LONG),
                    ('dwFlags', wintypes.DWORD), ('szExeFile', wintypes.WCHAR * 260)]

    k32.CreateToolhelp32Snapshot.restype = wintypes.HANDLE
    k32.OpenProcess.restype = wintypes.HANDLE
    prefix = os.path.normcase(os.path.abspath(folder)).rstrip('\\') + '\\'
    snap = k32.CreateToolhelp32Snapshot(0x2, 0)   # TH32CS_SNAPPROCESS
    if snap in (None, wintypes.HANDLE(-1).value):
        return []
    found = []
    try:
        entry = PROCESSENTRY32W()
        entry.dwSize = ctypes.sizeof(entry)
        ok = k32.Process32FirstW(snap, ctypes.byref(entry))
        while ok:
            pid = entry.th32ProcessID
            h = k32.OpenProcess(0x1000, False, pid)   # PROCESS_QUERY_LIMITED_INFORMATION
            if h:
                try:
                    buf = ctypes.create_unicode_buffer(32768)
                    size = wintypes.DWORD(len(buf))
                    if k32.QueryFullProcessImageNameW(h, 0, buf, ctypes.byref(size)):
                        if os.path.normcase(buf.value).startswith(prefix):
                            found.append((pid, buf.value))
                finally:
                    k32.CloseHandle(h)
            ok = k32.Process32NextW(snap, ctypes.byref(entry))
    finally:
        k32.CloseHandle(snap)
    return found


def _terminate(pid):
    import ctypes
    from ctypes import wintypes
    k32 = ctypes.WinDLL('kernel32', use_last_error=True)
    k32.OpenProcess.restype = wintypes.HANDLE
    h = k32.OpenProcess(0x0001 | 0x00100000, False, pid)   # PROCESS_TERMINATE | SYNCHRONIZE
    if not h:
        return
    try:
        k32.TerminateProcess(h, 1)
        k32.WaitForSingleObject(h, 5000)
    finally:
        k32.CloseHandle(h)


def stop_programs(install_dir, name, steps=None):
    """Close everything running from <install_dir>\\<name>\\, except this process."""
    for pid, path in _running_from(os.path.join(install_dir, name)):
        if pid == os.getpid():
            continue
        if steps:
            steps.say(f'Closing {os.path.basename(path)} (pid {pid})')
        _terminate(pid)


# ── folders ─────────────────────────────────────────────────────────────
def _remove(path):
    if os.path.isdir(path):
        shutil.rmtree(path)


def swap_in(install_dir, name, steps=None):
    """<name>.new is complete: put it in place of <name>."""
    final = os.path.join(install_dir, name)
    new, old = final + '.new', final + '.old'
    _remove(old)
    if os.path.isdir(final):
        stop_programs(install_dir, name, steps)
        os.rename(final, old)
    try:
        os.rename(new, final)
    except OSError:
        if os.path.isdir(old):
            os.rename(old, final)
        raise
    shutil.rmtree(old, ignore_errors=True)


def _fresh(path):
    _remove(path)
    os.makedirs(path)
    return path


def _find(root, filename, prefer=None):
    """Path of the first filename under root, preferring one whose path has prefer."""
    hits = []
    for dirpath, _dirs, files in os.walk(root):
        if filename in files:
            hits.append(os.path.join(dirpath, filename))
    hits.sort()
    if prefer:
        for h in hits:
            if prefer in os.path.normcase(h).replace('/', '\\'):
                return h
    return hits[0] if hits else None


# ClamAV's Windows zip is about 900 MB unpacked, mostly files for building
# against it (debug symbols, link libraries, headers) and the tools for
# writing signatures; scanning and updating need about a tenth of it.
CLAMAV_UNNEEDED = ('.pdb', '.lib', 'include', 'UserManual', 'sigtool.exe', 'clambc.exe')


def prune(folder, unneeded):
    """Delete the files and folders named, or ending with, an entry of unneeded."""
    for entry in os.listdir(folder):
        if any(entry == u or (u.startswith('.') and entry.lower().endswith(u)) for u in unneeded):
            path = os.path.join(folder, entry)
            if os.path.isdir(path):
                shutil.rmtree(path)
            else:
                os.remove(path)


def stage_from_zip(install_dir, name, zip_path, exe, prefer=None, unneeded=()):
    """Unpack zip_path into <install_dir>\\<name>.new: the folder that holds exe."""
    work = _fresh(os.path.join(install_dir, name + '.unpack'))
    new = os.path.join(install_dir, name + '.new')
    try:
        with zipfile.ZipFile(zip_path) as z:
            z.extractall(work)
        found = _find(work, exe, prefer)
        if not found:
            raise RuntimeError(f'{exe} not found in the download')
        _remove(new)
        os.rename(os.path.dirname(found), new)
        if unneeded:
            prune(new, unneeded)
        # Setup compares this with the pinned download's SHA-256 next time.
        with open(os.path.join(new, TOOL_STAMP), 'w', encoding='ascii') as f:
            f.write(sha256_of(zip_path) + '\n')
    except BaseException:
        shutil.rmtree(new, ignore_errors=True)
        raise
    finally:
        shutil.rmtree(work, ignore_errors=True)
    return new


def install_from_zip(install_dir, name, zip_path, exe, prefer=None, steps=None, unneeded=()):
    """Unpack zip_path and swap in the folder that holds exe as <install_dir>\\<name>."""
    stage_from_zip(install_dir, name, zip_path, exe, prefer, unneeded)
    swap_in(install_dir, name, steps)


TOOL_FOLDERS = ('node', 'dosbox-x', 'sexyz', 'clamav')


def swap_tools(install_dir, names, steps):
    """Swap in each <name>.new present; returns the list of failures."""
    failed = []
    for name in names:
        if name not in TOOL_FOLDERS:
            failed.append(f'{name}: not a tool folder')
            continue
        if not os.path.isdir(os.path.join(install_dir, name + '.new')):
            continue
        try:
            swap_in(install_dir, name, steps)
            steps.say(f'{name} put in place')
        except Exception as exc:
            failed.append(f'{name}: {exc}')
            steps.say(f'WARNING: {name} not put in place: {exc}')
    return failed


# ── the two stages ──────────────────────────────────────────────────────
def prepare_python(install_dir, requirements, steps):
    """Runs on python.new itself: libraries, the .pth, a load check."""
    py = sys.executable
    pip = [py, '-m', 'pip', 'install', '--disable-pip-version-check',
           '--no-warn-script-location', '--no-cache-dir', '--prefer-binary']
    steps.say('Installing the Python libraries ANetBBS uses (this takes a few minutes)')
    if steps.run(pip + ['--upgrade', 'pip', 'setuptools', 'wheel']):
        raise RuntimeError('updating pip failed')
    if steps.run(pip + ['-r', requirements]):
        raise RuntimeError('installing the libraries failed')
    # `python -m anetbbs...` from anywhere: site-packages\..\..\.. is the install folder.
    site = os.path.join(os.path.dirname(py), 'Lib', 'site-packages')
    with open(os.path.join(site, 'anetbbs-install.pth'), 'w', encoding='ascii') as f:
        f.write('..\\..\\..\n')
    if steps.run([py, '-c', LIBRARY_CHECK + "; print('libraries ok')"]):
        raise RuntimeError('the new Python cannot load its libraries')
    steps.say(f'Python {_python_version()} ready')


def _python_version():
    return '.'.join(str(n) for n in sys.version_info[:3])


def unmet_requirements(requirements):
    """The lines of requirements.txt the running Python's installed
    libraries don't satisfy (missing, too old, or not checkable)."""
    from importlib import metadata
    from pip._vendor.packaging.requirements import InvalidRequirement, Requirement
    unmet = []
    with open(requirements, encoding='utf-8') as f:
        for line in f:
            line = line.split('#', 1)[0].strip()
            if not line:
                continue
            if line.startswith('-'):          # an option (-r, --hash...): can't vouch for it
                unmet.append(line)
                continue
            try:
                req = Requirement(line)
            except InvalidRequirement:
                unmet.append(line)
                continue
            if req.marker is not None and not req.marker.evaluate():
                continue                       # not for this platform
            try:
                have = metadata.version(req.name)
            except metadata.PackageNotFoundError:
                unmet.append(f'{line} (not installed)')
                continue
            if req.specifier and not req.specifier.contains(have, prereleases=True):
                unmet.append(f'{line} (installed {have})')
    return unmet


def python_is_current(requirements, python_version, steps):
    """Runs on the installed python\\: is it the pinned Python, with
    libraries that satisfy requirements.txt, agree with each other and load?"""
    if _python_version() != python_version:
        steps.say(f'Python {python_version} replaces the installed {_python_version()}')
        return False
    unmet = unmet_requirements(requirements)
    if unmet:
        steps.say('The libraries need installing: ' + '; '.join(unmet[:5]) +
                  (f' and {len(unmet) - 5} more' if len(unmet) > 5 else ''))
        return False
    py = sys.executable
    if steps.run([py, '-m', 'pip', 'check', '--disable-pip-version-check']):
        steps.say('pip check found a problem with the installed libraries: installing them again')
        return False
    if steps.run([py, '-c', LIBRARY_CHECK]):
        steps.say('The installed libraries do not load: installing them again')
        return False
    steps.say(f'Python {python_version} and its libraries are up to date: keeping them')
    return True


def install_vcredist(exe, steps):
    if os.path.exists(os.path.join(os.environ.get('SystemRoot', r'C:\Windows'),
                                   'SysWOW64', 'vcruntime140.dll')):
        return
    steps.say('Installing the Microsoft Visual C++ runtime (x86) that SEXYZ needs')
    code = steps.run([exe, '/install', '/quiet', '/norestart'])
    # 1638: a newer version is already installed; 3010: needs a restart.
    if code not in (0, 1638, 3010):
        raise RuntimeError(f'the Visual C++ runtime installer failed (exit {code})')


def install_tools(install_dir, a, steps):
    """Each tool given; returns the list of failures (the rest still install).
    With a.stage each is only unpacked into <tool>.new, for swap-tools."""
    failed = []
    stage = getattr(a, 'stage', False)

    def put(name, zip_path, exe, prefer=None, unneeded=()):
        if stage:
            stage_from_zip(install_dir, name, zip_path, exe, prefer, unneeded)
        else:
            install_from_zip(install_dir, name, zip_path, exe, prefer, steps, unneeded)

    def tool(label, fn):
        try:
            steps.say(f'Installing {label}')
            fn()
            steps.say(f'{label} ready')
        except Exception as exc:   # one tool failing mustn't stop the others
            failed.append(f'{label}: {exc}')
            steps.say(f'WARNING: {label} not installed: {exc}')

    if a.node:
        tool('Node.js', lambda: put('node', a.node, 'node.exe'))
    if a.dosbox:
        tool('DOSBox-X', lambda: put('dosbox-x', a.dosbox, 'dosbox-x.exe', prefer='\\x64\\'))
    if a.sexyz:
        def sexyz():
            if a.vcredist:
                install_vcredist(a.vcredist, steps)
            put('sexyz', a.sexyz, 'sexyz.exe')
        tool('SEXYZ', sexyz)
    if a.clamav:
        tool('ClamAV', lambda: put('clamav', a.clamav, 'clamscan.exe', unneeded=CLAMAV_UNNEEDED))
    return failed


def main(argv=None):
    ap = argparse.ArgumentParser(prog='runtime_install.py')
    ap.add_argument('command', choices=('python', 'check-python', 'tools', 'swap-tools', 'stop'))
    ap.add_argument('names', nargs='*')
    ap.add_argument('--install-dir', required=True)
    ap.add_argument('--requirements')
    for opt in ('--node', '--dosbox', '--sexyz', '--vcredist', '--clamav', '--log', '--status',
                '--python-version'):
        ap.add_argument(opt)
    ap.add_argument('--stage', action='store_true')
    a = ap.parse_args(argv)
    install_dir = os.path.abspath(a.install_dir)
    steps = Steps(a.log, a.status)

    if a.command == 'stop':
        for name in a.names:
            stop_programs(install_dir, name)
        return 0
    if a.command == 'check-python':
        if not (a.requirements and a.python_version):
            ap.error('check-python needs --requirements and --python-version')
        try:
            return 0 if python_is_current(a.requirements, a.python_version, steps) else 3
        except Exception as exc:   # anything odd: build it, as before
            steps.say(f'Checking the installed Python failed ({exc}): installing it')
            return 3
    try:
        if a.command == 'python':
            if not a.requirements:
                ap.error('python needs --requirements')
            prepare_python(install_dir, a.requirements, steps)
            return 0
        if a.command == 'swap-tools':
            failed = swap_tools(install_dir, a.names, steps)
        else:
            failed = install_tools(install_dir, a, steps)
    except Exception as exc:
        steps.say(f'ERROR: {exc}')
        return 1
    if failed:
        steps.say('Not installed: ' + '; '.join(failed) +
                  '. The BBS runs without them; run Setup again later to retry.')
        return 2
    steps.say('Done')
    return 0


if __name__ == '__main__':
    sys.exit(main())
