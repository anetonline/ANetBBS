"""Windows updates download and rebuild only what changed, keep the BBS on
the air while a new Python is built, and leave no stale Control Center
window behind; the tray reads the firewall one call at a time.

Before: every update downloaded Python, reinstalled all its libraries
with the BBS stopped (about 4 of its 6 minutes), the Control Center
window from before the update stayed open showing "Installing", and the
tray started a new PowerShell firewall read every 5 seconds while
earlier ones (8 s or more each) were still running.
"""
import re
import sys
import tempfile
import threading
import time
import unittest
import zipfile
from pathlib import Path
from unittest import mock

from anetbbs.winsvc import runtime_install as RI
from anetbbs.winsvc import tray

ROOT = Path(__file__).resolve().parent.parent
ISS = ROOT / 'tools/windows/installer.iss'
VER = '.'.join(str(n) for n in sys.version_info[:3])


def _section(text, start, end):
    a = text.index(start)
    return text[a:text.index(end, a + len(start))]


class _Steps:
    def __init__(self, run_code=0):
        self.said, self.ran, self.run_code = [], [], run_code

    def say(self, msg):
        self.said.append(msg)

    def run(self, argv):
        self.ran.append(argv)
        return self.run_code


class CheckPythonTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.dir = Path(self.tmp.name)

    def tearDown(self):
        self.tmp.cleanup()

    def _req(self, text):
        p = self.dir / 'requirements.txt'
        p.write_text(text, encoding='utf-8')
        return str(p)

    def test_satisfied_requirements_keep_the_installed_python(self):
        req = self._req('# comment\npip>=1.0\n\nsetuptools ; python_version < "3"\n')
        steps = _Steps()
        self.assertTrue(RI.python_is_current(req, VER, steps))
        self.assertEqual([a[1:4] for a in steps.ran], [['-m', 'pip', 'check'], ['-c', RI.LIBRARY_CHECK]])

    def test_another_python_version_is_rebuilt(self):
        steps = _Steps()
        self.assertFalse(RI.python_is_current(self._req('pip>=1.0\n'), '3.0.1', steps))
        self.assertEqual(steps.ran, [])

    def test_missing_or_too_old_library_is_rebuilt(self):
        self.assertEqual(RI.unmet_requirements(self._req('pip>=1.0\nno-such-lib-xyz>=1\n')),
                         ['no-such-lib-xyz>=1 (not installed)'])
        self.assertEqual(len(RI.unmet_requirements(self._req('pip>=999\n'))), 1)
        self.assertFalse(RI.python_is_current(self._req('pip>=999\n'), VER, _Steps()))

    def test_options_and_bad_lines_are_not_vouched_for(self):
        self.assertEqual(len(RI.unmet_requirements(self._req('-r other.txt\n!!bad\n'))), 2)

    def test_pip_check_or_import_failure_is_rebuilt(self):
        self.assertFalse(RI.python_is_current(self._req('pip>=1.0\n'), VER, _Steps(run_code=1)))

    def test_command_exit_codes(self):
        req = self._req('pip>=1.0\n')
        with mock.patch.object(RI.Steps, 'run', return_value=0):
            self.assertEqual(RI.main(['check-python', '--install-dir', str(self.dir), '--requirements', req,
                                      '--python-version', VER]), 0)
            self.assertEqual(RI.main(['check-python', '--install-dir', str(self.dir), '--requirements', req,
                                      '--python-version', '3.0.1']), 3)
        with mock.patch.object(RI, 'unmet_requirements', side_effect=ImportError('no pip')):
            self.assertEqual(RI.main(['check-python', '--install-dir', str(self.dir), '--requirements', req,
                                      '--python-version', VER]), 3)

    def test_building_python_no_longer_closes_the_running_bbs(self):
        # Setup builds python.new while the BBS runs; it stops programs
        # itself, only when it swaps the folders.
        steps = _Steps()
        site = self.dir / 'Lib' / 'site-packages'
        site.mkdir(parents=True)
        with mock.patch.object(RI.sys, 'executable', str(self.dir / 'python.exe')), \
                mock.patch.object(RI, 'stop_programs') as stop:
            RI.prepare_python(str(self.dir), self._req('pip>=1.0\n'), steps)
        stop.assert_not_called()


class ToolStampTests(unittest.TestCase):
    def test_installed_tool_records_its_download_sha256(self):
        with tempfile.TemporaryDirectory() as t:
            d = Path(t)
            z = d / 'node.zip'
            with zipfile.ZipFile(z, 'w') as f:
                f.writestr('node-v1/node.exe', 'x')
            (d / 'inst').mkdir()
            RI.install_from_zip(str(d / 'inst'), 'node', str(z), 'node.exe')
            self.assertEqual((d / 'inst' / 'node' / RI.TOOL_STAMP).read_text().strip(),
                             RI.sha256_of(str(z)))


class StagedToolTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.dir = Path(self.tmp.name)
        self.inst = self.dir / 'inst'
        self.inst.mkdir()
        (self.inst / 'node').mkdir()
        (self.inst / 'node' / 'node.exe').write_text('old')
        self.zip = self.dir / 'node.zip'
        with zipfile.ZipFile(self.zip, 'w') as f:
            f.writestr('node-v2/node.exe', 'new')

    def tearDown(self):
        self.tmp.cleanup()

    def test_stage_leaves_the_running_tool_alone_until_the_swap(self):
        code = RI.main(['tools', '--stage', '--install-dir', str(self.inst), '--node', str(self.zip),
                        '--log', str(self.dir / 'log')])
        self.assertEqual(code, 0)
        self.assertEqual((self.inst / 'node' / 'node.exe').read_text(), 'old')
        self.assertEqual((self.inst / 'node.new' / 'node.exe').read_text(), 'new')
        self.assertTrue((self.inst / 'node.new' / RI.TOOL_STAMP).exists())
        code = RI.main(['swap-tools', 'node', 'dosbox-x', 'sexyz', 'clamav',
                        '--install-dir', str(self.inst), '--log', str(self.dir / 'log')])
        self.assertEqual(code, 0)
        self.assertEqual((self.inst / 'node' / 'node.exe').read_text(), 'new')
        for left in ('node.new', 'node.old', 'node.unpack'):
            self.assertFalse((self.inst / left).exists(), left)

    def test_failed_stage_leaves_no_half_folder(self):
        bad = self.dir / 'bad.zip'
        with zipfile.ZipFile(bad, 'w') as f:
            f.writestr('readme.txt', '')
        code = RI.main(['tools', '--stage', '--install-dir', str(self.inst), '--node', str(bad),
                        '--status', str(self.dir / 's'), '--log', str(self.dir / 'log')])
        self.assertEqual(code, 2)
        self.assertFalse((self.inst / 'node.new').exists())
        self.assertEqual((self.inst / 'node' / 'node.exe').read_text(), 'old')

    def test_swap_tools_only_swaps_tool_folders(self):
        (self.inst / 'python.new').mkdir()
        code = RI.main(['swap-tools', 'python', '--install-dir', str(self.inst),
                        '--status', str(self.dir / 's'), '--log', str(self.dir / 'log')])
        self.assertEqual(code, 2)
        self.assertTrue((self.inst / 'python.new').exists())


class InstallerOrderTests(unittest.TestCase):
    iss = ISS.read_text(encoding='utf-8')
    prepare = _section(iss, 'function Prepare: String;', '\nend;\n\nfunction PrepareToInstall')

    def test_python_is_checked_before_it_is_downloaded(self):
        p = self.prepare
        self.assertIn('KeepPython := PythonCurrent(Dir, LogFile);', p)
        self.assertLess(p.index('PythonCurrent('), p.index("Fetch('{#PythonUrl}'"))
        self.assertRegex(p, r"if not KeepPython then\s+if not Fetch\('\{#PythonUrl\}'")
        self.assertIn('check-python', self.iss)
        self.assertIn('--python-version {#PythonVersion}', self.iss)

    def test_bbs_stops_only_after_downloads_and_the_new_python_are_ready(self):
        p = self.prepare
        stop = p.index("'stop ANetBBS'")
        for before in ("Fetch('{#PythonUrl}'", 'FetchTools(', 'BuildPython(', "'tools --stage' + Params"):
            self.assertLess(p.index(before), stop, before)
        for after in ('StopPrograms(Dir)', 'RunBackup(Dir)', 'SwapPython(Dir)', "'swap-tools node dosbox-x sexyz clamav'"):
            self.assertGreater(p.index(after), stop, after)
        # Backup before anything is swapped.
        self.assertLess(p.index('RunBackup(Dir)'), p.index('SwapPython(Dir)'))
        # A failed download or build exits before the service is stopped.
        fail = p.index("'Setup could not download or install")
        self.assertLess(fail, stop)
        self.assertNotIn('python.new', _section(self.iss, 'function BuildPython', '\nend;\n').split(
            "RenameFile(Dir + '\\python.unpack\\tools'")[0].replace("RemoveDir(Dir + '\\python.new')", ''))

    def test_swap_failure_starts_the_bbs_again(self):
        p = self.prepare
        swap = p.index('Result := SwapPython(Dir);')
        self.assertIn('StartService;', p[swap:swap + 200])

    def test_tools_download_only_when_needed(self):
        fetch = _section(self.iss, 'procedure FetchTools(', '\nend;\n')
        for task, folder, k in (('nodejs', 'node', 'Node'), ('dosboxx', 'dosbox-x', 'DosBox'),
                                ('sexyz', 'sexyz', 'Sexyz'), ('clamav', 'clamav', 'ClamAV')):
            self.assertIn(f"ToolNeeded(Dir, '{task}', '{folder}', '{{#{k}Sha256}}')", fetch)
        self.assertNotIn('WizardIsTaskSelected', fetch)
        self.assertIn("'\\anetbbs-download.sha256'", self.iss)
        self.assertEqual(RI.TOOL_STAMP, 'anetbbs-download.sha256')
        needed = _section(self.iss, 'function ToolNeeded(', '\nend;\n')
        self.assertIn("IsUpgrade and DirExists(Dir + '\\' + Folder)", needed)

    def test_programs_stopped_before_files_are_replaced(self):
        stop = _section(self.iss, 'procedure StopPrograms(', '\nend;\n')
        self.assertIn('stop --install-dir', stop)
        self.assertIn('python node dosbox-x sexyz clamav', stop)

    def test_installed_extras_show_ticked_and_kept_up_to_date(self):
        mark = _section(self.iss, 'procedure MarkInstalled(', '\nend;\n')
        self.assertIn('WizardSelectTasks(TaskName);', mark)
        self.assertNotIn("WizardSelectTasks('!'", mark)
        self.assertIn('ItemEnabled[I] := False', mark)

    def test_an_update_does_not_switch_clamav_back_on(self):
        enable = _section(self.iss, 'function EnableParams(', '\nend;\n')
        self.assertIn('(not ClamAVBefore)', enable)
        self.assertLess(self.prepare.index("ClamAVBefore := FileExists(Dir + '\\clamav\\clamscan.exe');"),
                        self.prepare.index('FetchTools('))

    def test_update_reopens_the_control_center_window(self):
        line = next(ln for ln in self.iss.splitlines() if 'Check: RelaunchTray' in ln)
        self.assertNotIn('--minimized', line)
        self.assertIn('runasoriginaluser', line)
        p2i = _section(self.iss, 'function PrepareToInstall(', '\nend;\n')
        self.assertIn('ExecAsOriginalUser', p2i)
        self.assertIn("(Result <> '') and RelaunchTray", p2i)


class FirewallReadTests(unittest.TestCase):
    WANTED = {'reach': 'lan', 'rules': [['ANetBBS Web', 'TCP', '5000']]}
    HAVE = {'ANetBBS Web': ('TCP', '5000', 'localsubnet', True)}

    def test_one_read_at_a_time(self):
        b = tray.Backend()
        started, release, calls = threading.Event(), threading.Event(), []

        def slow_read():
            calls.append(1)
            started.set()
            release.wait(5)
            return self.HAVE
        with mock.patch.object(tray.Backend, 'read_firewall_rules', side_effect=slow_read):
            t = threading.Thread(target=b.firewall_check, args=(self.WANTED,))
            t.start()
            self.assertTrue(started.wait(5))
            for _ in range(5):          # the timer and the window keep asking
                self.assertIsNone(b.firewall_check(self.WANTED))
            release.set()
            t.join(5)
            self.assertEqual(len(calls), 1)
            self.assertTrue(b.firewall_check(self.WANTED)['ok'])   # cached now
            self.assertEqual(len(calls), 1)

    def test_a_failed_read_is_not_retried_on_every_call(self):
        b = tray.Backend()
        with mock.patch.object(tray.Backend, 'read_firewall_rules', return_value=None) as read:
            for _ in range(10):
                self.assertIsNone(b.firewall_check(self.WANTED))
            self.assertEqual(read.call_count, 1)
            b._fw_cache = (time.time() - b.FW_RETRY_SECONDS - 1, None)
            b.firewall_check(self.WANTED)
            self.assertEqual(read.call_count, 2)

    def test_good_result_is_kept_for_the_check_interval(self):
        b = tray.Backend()
        with mock.patch.object(tray.Backend, 'read_firewall_rules', return_value=self.HAVE) as read:
            for _ in range(5):
                self.assertTrue(b.firewall_check(self.WANTED)['ok'])
            self.assertEqual(read.call_count, 1)
            b._fw_cache = (time.time() - b.FW_CHECK_SECONDS - 1, self.HAVE)
            b.firewall_check(self.WANTED)
            self.assertEqual(read.call_count, 2)

    def test_update_firewall_button_forces_a_fresh_read(self):
        # /api/firewall resets the cache to (0.0, None).
        src = (ROOT / 'anetbbs/winsvc/tray.py').read_text(encoding='utf-8')
        self.assertIn('server.backend._fw_cache = (0.0, None)', src)
        b = tray.Backend()
        b._fw_cache = (0.0, None)
        with mock.patch.object(tray.Backend, 'read_firewall_rules', return_value=self.HAVE) as read:
            b.firewall_check(self.WANTED)
        self.assertEqual(read.call_count, 1)

    def test_tray_timer_does_not_stack_refreshes(self):
        src = (ROOT / 'anetbbs/winsvc/tray.py').read_text(encoding='utf-8')
        body = _section(src, '    def _refresh_async(self):', '\n    def _refresh(self, st):')
        self.assertIn('self._refreshing.acquire(blocking=False)', body)
        self.assertIn('self._refreshing.release()', body)


class StaleWindowTests(unittest.TestCase):
    def setUp(self):
        self.p = mock.patch.object(tray, 'APPDATA', Path(r'C:\Users\Sys Op\AppData\Local\ANetBBS'))
        self.p.start()

    def tearDown(self):
        self.p.stop()

    def _cmd(self, exe, profile, extra=''):
        path = str(tray.APPDATA / profile)
        return f'"C:\\Program Files\\x\\{exe}" "--app=http://127.0.0.1:1/open?k=x" "--user-data-dir={path}"{extra}'

    def test_window_browser_main_process_matches(self):
        self.assertTrue(tray.is_window_browser('chrome.exe', self._cmd('chrome.exe', 'window-chrome')))
        self.assertTrue(tray.is_window_browser('msedge.exe', self._cmd('msedge.exe', 'window')))
        self.assertTrue(tray.is_window_browser('Chrome.EXE', self._cmd('chrome.exe', 'window-chrome').lower()))

    def test_unquoted_profile_matches(self):
        path = str(Path(r'C:\Users\sysop\AppData\Local\ANetBBS') / 'window-brave')
        with mock.patch.object(tray, 'APPDATA', Path(r'C:\Users\sysop\AppData\Local\ANetBBS')):
            self.assertTrue(tray.is_window_browser('brave.exe', f'brave.exe --user-data-dir={path} --app=x'))

    def test_helpers_other_profiles_and_other_browsers_do_not(self):
        self.assertFalse(tray.is_window_browser(
            'chrome.exe', self._cmd('chrome.exe', 'window-chrome', ' --type=renderer')))
        self.assertFalse(tray.is_window_browser('chrome.exe', '"chrome.exe" --profile-directory=Default'))
        # Edge's profile "window" is a prefix of Chrome's "window-chrome".
        self.assertFalse(tray.is_window_browser('msedge.exe', self._cmd('msedge.exe', 'window-chrome')))
        self.assertFalse(tray.is_window_browser('firefox.exe', self._cmd('firefox.exe', 'window-firefox')))
        self.assertFalse(tray.is_window_browser('chrome.exe', self._cmd('chrome.exe', 'window-edge')))

    def test_off_windows_nothing_is_closed(self):
        with mock.patch.object(tray.os, 'name', 'posix'):
            self.assertEqual(tray.close_stale_windows(), 0)

    def test_tray_closes_stale_windows_before_opening_its_own(self):
        src = (ROOT / 'anetbbs/winsvc/tray.py').read_text(encoding='utf-8')
        main = src[src.index('def main(argv=None):'):]
        self.assertLess(main.index('close_stale_windows()'), main.index('open_app_window(server.open_url())'))
        self.assertLess(main.index('_other_instance()'), main.index('close_stale_windows()'))


class WindowSaysWhatHappensTests(unittest.TestCase):
    js = (ROOT / 'anetbbs/winsvc/cc/app.js').read_text(encoding='utf-8')
    html = (ROOT / 'anetbbs/winsvc/cc/index.html').read_text(encoding='utf-8')

    def test_update_shows_a_message_instead_of_a_frozen_page(self):
        self.assertIn('id="gone"', self.html)
        install = _section(self.js, "$('upd-install').addEventListener", '\n});\n')
        self.assertIn('updating = true;', install)
        self.assertIn("showGone('Updating ANetBBS'", install)

    def test_lost_tray_shows_a_message(self):
        refresh = _section(self.js, 'async function refresh()', '\n}\n')
        self.assertRegex(refresh, r'failures >= 2')
        self.assertIn("showGone('The Control Center has closed'", refresh)
        self.assertTrue(re.search(r"\$\('gone-close'\)\.addEventListener\('click'[^}]*window\.close\(\)", self.js))




class SetupStepLogTests(unittest.TestCase):
    def test_setup_steps_are_logged_with_their_durations(self):
        from anetbbs.winsvc import setup as S
        with tempfile.TemporaryDirectory() as t:
            log = S.setup_logger(t)
            log('Folder permissions set')
            lines = (Path(t) / 'logs' / 'setup.log').read_text(encoding='utf-8').splitlines()
        self.assertEqual(len(lines), 2)
        self.assertRegex(lines[0], r'^\d{4}-\d\d-\d\d \d\d:\d\d:\d\d Setup step started \(\d+\.\d s\)$')
        self.assertRegex(lines[1], r'Folder permissions set \(\d+\.\d s\)$')

    def test_installer_setup_command_uses_the_file_log(self):
        src = (ROOT / 'anetbbs/winsvc/__main__.py').read_text(encoding='utf-8')
        self.assertIn('log=setup_logger()', src)



class _NtOs:
    """os as setup.py sees it on Windows; pathlib still uses the real one."""
    name = 'nt'

    def __getattr__(self, attr):
        import os
        return getattr(os, attr)


class SetupOrderTests(unittest.TestCase):
    """Upgrade: back on the air before the slow steps. First install: the
    folder is locked down before the BBS first runs."""

    def _run(self, first):
        import importlib
        from anetbbs.winsvc import setup as S
        sup = importlib.import_module('anetbbs.winsvc.supervisor')
        scm = importlib.import_module('anetbbs.winsvc.scm')
        calls = []
        rec = lambda name, ret=None: (lambda *a, **k: (calls.append(name), ret)[1])  # noqa: E731
        with tempfile.TemporaryDirectory() as t:
            if not first:
                (Path(t) / '.env').write_text('BBS_NAME=x\n', encoding='utf-8')
            with mock.patch.object(S, 'os', _NtOs()), \
                    mock.patch.object(S, 'install_launchers', rec('launchers', True)), \
                    mock.patch.object(S, 'create_sysop', rec('sysop', 'Skipped')), \
                    mock.patch.object(S, 'secure_acls', rec('permissions')), \
                    mock.patch.object(S, 'apply_firewall', rec('firewall')), \
                    mock.patch.object(S, 'write_mrc_config_if_missing', rec('mrc', False)), \
                    mock.patch.object(S, 'env_text', lambda *a: 'BBS_NAME=x\n'), \
                    mock.patch.object(sup, '_current_user_sid', rec('sid', None)), \
                    mock.patch.object(scm, 'stop', rec('stop')), \
                    mock.patch.object(scm, 'install', rec('register')), \
                    mock.patch.object(scm, 'grant_operators', rec('grant')), \
                    mock.patch.object(scm, 'start', rec('start', True)):
                code = S.setup(t, None, service=True, log=lambda *_: None)
        self.assertEqual(code, 0)
        return [c for c in calls if c not in ('mrc', 'sid', 'grant')]

    def test_upgrade_starts_the_bbs_before_the_slow_steps(self):
        self.assertEqual(self._run(first=False),
                         ['sysop', 'stop', 'register', 'start', 'launchers', 'permissions', 'firewall'])

    def test_first_install_locks_the_folder_before_the_bbs_runs(self):
        self.assertEqual(self._run(first=True),
                         ['launchers', 'sysop', 'stop', 'register', 'permissions', 'firewall', 'start'])


if __name__ == '__main__':
    unittest.main()
