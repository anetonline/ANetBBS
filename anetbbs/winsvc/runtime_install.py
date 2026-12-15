# anetbbs/winsvc/runtime_install.py
"""Put the downloaded runtime in place (the Windows installer runs this).

Setup itself downloads Python, Node.js, DOSBox-X, SEXYZ, ClamAV and the
Visual C++ runtime, each checked against the SHA-256 the installer was built
with (tools/windows/build-windows.ps1 pins them), and unpacks Python into
<install>\\python.new. It then runs this file, standard library only and
with `python -I`, because it runs before any ANetBBS file is copied:

  python.new\\python.exe -I runtime_install.py python --install-dir D
        --requirements FILE [--log FILE] [--status FILE]
      installs the libraries into python.new, checks they load and closes
      whatever still runs from the old python\\ (the Control Center tray),
      so Setup can swap the folders.

  python\\python.exe -I runtime_install.py tools --install-dir D
        [--node ZIP] [--dosbox ZIP] [--sexyz ZIP] [--vcredist EXE]
        [--clamav ZIP] [--log FILE] [--status FILE]
      unpacks each tool given into <tool>.new and swaps it in.

  python\\python.exe -I runtime_install.py stop --install-dir D NAME...
      closes every program running from <install>\\NAME\\ (the uninstaller).

Exit codes: 0 done; 1 failed (nothing was replaced); 2 Python is ready but
an optional tool failed (the status file says which).
"""
import argparse
import os
import shutil
import subprocess
import sys
import time
import zipfile

LIBRARY_CHECK = 'import eventlet, asyncssh, flask, sqlalchemy'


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


def install_from_zip(install_dir, name, zip_path, exe, prefer=None, steps=None, unneeded=()):
    """Unpack zip_path and swap in the folder that holds exe as <install_dir>\\<name>."""
    work = _fresh(os.path.join(install_dir, name + '.unpack'))
    try:
        with zipfile.ZipFile(zip_path) as z:
            z.extractall(work)
        found = _find(work, exe, prefer)
        if not found:
            raise RuntimeError(f'{exe} not found in the download')
        new = os.path.join(install_dir, name + '.new')
        _remove(new)
        os.rename(os.path.dirname(found), new)
        if unneeded:
            prune(new, unneeded)
        swap_in(install_dir, name, steps)
    finally:
        shutil.rmtree(work, ignore_errors=True)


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
    stop_programs(install_dir, 'python', steps)
    steps.say(f'Python {sys.version.split()[0]} ready')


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
    """Each tool given; returns the list of failures (the rest still install)."""
    failed = []

    def tool(label, fn):
        try:
            steps.say(f'Installing {label}')
            fn()
            steps.say(f'{label} ready')
        except Exception as exc:   # one tool failing mustn't stop the others
            failed.append(f'{label}: {exc}')
            steps.say(f'WARNING: {label} not installed: {exc}')

    if a.node:
        tool('Node.js', lambda: install_from_zip(install_dir, 'node', a.node, 'node.exe', steps=steps))
    if a.dosbox:
        tool('DOSBox-X', lambda: install_from_zip(install_dir, 'dosbox-x', a.dosbox, 'dosbox-x.exe',
                                                  prefer='\\x64\\', steps=steps))
    if a.sexyz:
        def sexyz():
            if a.vcredist:
                install_vcredist(a.vcredist, steps)
            install_from_zip(install_dir, 'sexyz', a.sexyz, 'sexyz.exe', steps=steps)
        tool('SEXYZ', sexyz)
    if a.clamav:
        tool('ClamAV', lambda: install_from_zip(install_dir, 'clamav', a.clamav, 'clamscan.exe',
                                                steps=steps, unneeded=CLAMAV_UNNEEDED))
    return failed


def main(argv=None):
    ap = argparse.ArgumentParser(prog='runtime_install.py')
    ap.add_argument('command', choices=('python', 'tools', 'stop'))
    ap.add_argument('names', nargs='*')
    ap.add_argument('--install-dir', required=True)
    ap.add_argument('--requirements')
    for opt in ('--node', '--dosbox', '--sexyz', '--vcredist', '--clamav', '--log', '--status'):
        ap.add_argument(opt)
    a = ap.parse_args(argv)
    install_dir = os.path.abspath(a.install_dir)
    steps = Steps(a.log, a.status)

    if a.command == 'stop':
        for name in a.names:
            stop_programs(install_dir, name)
        return 0
    try:
        if a.command == 'python':
            if not a.requirements:
                ap.error('python needs --requirements')
            prepare_python(install_dir, a.requirements, steps)
            return 0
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
