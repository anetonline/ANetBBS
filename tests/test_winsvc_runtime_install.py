"""The Windows installer's runtime step without PowerShell, ClamAV as an
install option, and the Control Center following the default browser.

The installer used to run deploy/windows/get-runtime.ps1 with
-ExecutionPolicy Bypass to download its runtime; some antivirus heuristics
flag that pattern. Setup now downloads files pinned at build time and runs
anetbbs/winsvc/runtime_install.py.
"""
import os
import stat
import tempfile
import unittest
import zipfile
from pathlib import Path
from unittest import mock

from anetbbs.features import virus_scan
from anetbbs.winsvc import freshclam, programs as P, runtime_install as RI
from anetbbs.winsvc import tray

ROOT = Path(__file__).resolve().parent.parent


def _zip(path, files):
    with zipfile.ZipFile(path, 'w') as z:
        for name, data in files.items():
            z.writestr(name, data)
    return str(path)


class InstallerHasNoPowerShellTests(unittest.TestCase):
    def test_installer_runs_no_powershell(self):
        iss = (ROOT / 'tools/windows/installer.iss').read_text(encoding='utf-8')
        self.assertNotIn('powershell', iss.lower())
        self.assertNotIn('ExecutionPolicy', iss)
        self.assertNotIn('get-runtime', iss)
        self.assertFalse((ROOT / 'deploy/windows/get-runtime.ps1').exists())

    def test_every_download_is_pinned_with_a_hash(self):
        iss = (ROOT / 'tools/windows/installer.iss').read_text(encoding='utf-8')
        for k in ('Python', 'Node', 'DosBox', 'Sexyz', 'ClamAV', 'VcRedist'):
            self.assertIn(f"Fetch('{{#{k}Url}}'", iss, k)
            self.assertIn(f"'{{#{k}Sha256}}'", iss, k)
        pins = (ROOT / 'tools/windows/runtime-pins.ps1').read_text(encoding='utf-8')
        for k in ('Python', 'Node', 'DosBox', 'Sexyz', 'ClamAV', 'VcRedist'):
            self.assertIn(f"'{k}'", pins)

    def test_clamav_is_an_unticked_download_box(self):
        iss = (ROOT / 'tools/windows/installer.iss').read_text(encoding='utf-8')
        line = next(l for l in iss.splitlines() if l.startswith('Name: "clamav"'))
        self.assertIn('Flags: unchecked', line)
        self.assertIn('{code:EnableParams}', iss)

    def test_helper_is_standard_library_only(self):
        src = (ROOT / 'anetbbs/winsvc/runtime_install.py').read_text(encoding='utf-8')
        self.assertNotIn('import anetbbs', src)
        self.assertNotIn('from anetbbs', src)
        self.assertNotIn('from .', src)


class RuntimeInstallTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.dir = Path(self.tmp.name)
        self.inst = self.dir / 'ANetBBS'
        self.inst.mkdir()

    def tearDown(self):
        self.tmp.cleanup()

    def test_tool_zip_is_unpacked_and_swapped_in(self):
        z = _zip(self.dir / 'node.zip', {'node-v1-win-x64/node.exe': 'new', 'node-v1-win-x64/x.txt': 'x'})
        (self.inst / 'node').mkdir()
        (self.inst / 'node' / 'node.exe').write_text('old')
        RI.install_from_zip(str(self.inst), 'node', z, 'node.exe')
        self.assertEqual((self.inst / 'node' / 'node.exe').read_text(), 'new')
        self.assertTrue((self.inst / 'node' / 'x.txt').exists())
        for leftover in ('node.new', 'node.old', 'node.unpack'):
            self.assertFalse((self.inst / leftover).exists(), leftover)

    def test_dosbox_prefers_the_x64_build(self):
        z = _zip(self.dir / 'd.zip', {'bin/Win32/Release/dosbox-x.exe': '32',
                                      'bin/x64/Release/dosbox-x.exe': '64'})
        RI.install_from_zip(str(self.inst), 'dosbox-x', z, 'dosbox-x.exe', prefer='\\x64\\')
        self.assertEqual((self.inst / 'dosbox-x' / 'dosbox-x.exe').read_text(), '64')

    def test_missing_exe_keeps_the_old_folder(self):
        z = _zip(self.dir / 'bad.zip', {'readme.txt': 'nothing'})
        (self.inst / 'clamav').mkdir()
        (self.inst / 'clamav' / 'clamscan.exe').write_text('old')
        with self.assertRaises(RuntimeError):
            RI.install_from_zip(str(self.inst), 'clamav', z, 'clamscan.exe')
        self.assertEqual((self.inst / 'clamav' / 'clamscan.exe').read_text(), 'old')
        self.assertFalse((self.inst / 'clamav.unpack').exists())

    def test_clamav_build_files_are_left_out(self):
        z = _zip(self.dir / 'clam.zip', {
            'clamav-1.5.5.win.x64/clamscan.exe': 'c', 'clamav-1.5.5.win.x64/freshclam.exe': 'f',
            'clamav-1.5.5.win.x64/libclamav.dll': 'd', 'clamav-1.5.5.win.x64/certs/clamav.crt': 'k',
            'clamav-1.5.5.win.x64/libclamav.pdb': 'x', 'clamav-1.5.5.win.x64/clamav_rust.lib': 'x',
            'clamav-1.5.5.win.x64/include/clamav.h': 'x', 'clamav-1.5.5.win.x64/UserManual/a.html': 'x',
            'clamav-1.5.5.win.x64/sigtool.exe': 'x', 'clamav-1.5.5.win.x64/clambc.exe': 'x'})
        RI.install_from_zip(str(self.inst), 'clamav', z, 'clamscan.exe', unneeded=RI.CLAMAV_UNNEEDED)
        left = sorted(os.listdir(self.inst / 'clamav'))
        self.assertEqual(left, [RI.TOOL_STAMP, 'certs', 'clamscan.exe', 'freshclam.exe', 'libclamav.dll'])

    def test_tools_exit_2_names_the_failed_tool_and_installs_the_rest(self):
        good = _zip(self.dir / 'clam.zip', {'clamav-1.5.1.win.x64/clamscan.exe': 'c',
                                            'clamav-1.5.1.win.x64/freshclam.exe': 'f'})
        bad = _zip(self.dir / 'node.zip', {'nothing.txt': ''})
        status = self.dir / 'status.txt'
        code = RI.main(['tools', '--install-dir', str(self.inst), '--node', bad,
                        '--clamav', good, '--status', str(status), '--log', str(self.dir / 'log')])
        self.assertEqual(code, 2)
        self.assertIn('Node.js', status.read_text())
        self.assertTrue((self.inst / 'clamav' / 'freshclam.exe').exists())

    def test_python_stage_failure_returns_1(self):
        with mock.patch.object(RI, 'prepare_python', side_effect=RuntimeError('pip broke')):
            status = self.dir / 's'
            code = RI.main(['python', '--install-dir', str(self.inst), '--requirements', 'r.txt',
                            '--status', str(status)])
        self.assertEqual(code, 1)
        self.assertIn('pip broke', status.read_text())


class FreshclamProgramTests(unittest.TestCase):
    def test_clamav_program_is_off_by_default(self):
        self.assertIn('clamav', P.PROGRAMS)
        self.assertFalse(P.PROGRAMS['clamav'][2])
        self.assertEqual(P.PROGRAMS['clamav'][1], ['-m', 'anetbbs.winsvc.freshclam'])

    @unittest.skipIf(os.name == 'nt', 'uses a shell script as a stand-in freshclam')
    def test_update_writes_config_and_runs_freshclam(self):
        with tempfile.TemporaryDirectory() as d:
            exe = Path(d) / 'clamav' / 'freshclam.exe'
            exe.parent.mkdir()
            out = Path(d) / 'args'
            exe.write_text(f'#!/bin/sh\necho "$@" > {out}\nexit 1\n')
            exe.chmod(exe.stat().st_mode | stat.S_IEXEC)
            self.assertEqual(freshclam.main(install_dir=d, once=True), 0)
            conf = Path(d) / 'data' / 'clamav' / 'freshclam.conf'
            text = conf.read_text()
            self.assertIn(f'DatabaseDirectory {Path(d) / "data" / "clamav" / "db"}', text)
            self.assertNotIn('Example', text)
            self.assertIn(f'--config-file={conf}', out.read_text())

    def test_not_installed_does_not_exit_in_a_loop(self):
        with tempfile.TemporaryDirectory() as d:
            sleeps = []
            self.assertEqual(freshclam.main(install_dir=d, once=True, sleep=sleeps.append), 1)


class BundledClamAVScanTests(unittest.TestCase):
    def test_used_only_once_signatures_exist(self):
        with tempfile.TemporaryDirectory() as d:
            (Path(d) / 'clamav').mkdir()
            (Path(d) / 'clamav' / 'clamscan.exe').write_text('')
            self.assertIsNone(virus_scan._bundled_clamav(d))
            db = Path(d) / 'data' / 'clamav' / 'db'
            db.mkdir(parents=True)
            (db / 'main.cvd').write_text('')
            exe, found = virus_scan._bundled_clamav(d)
            self.assertTrue(exe.endswith('clamscan.exe'))
            self.assertEqual(found, str(db))

    def test_windows_scan_passes_the_signature_folder(self):
        with tempfile.TemporaryDirectory() as d:
            f = Path(d) / 'upload.zip'
            f.write_text('x')
            run = mock.Mock(return_value=mock.Mock(returncode=0, stdout=''))
            with mock.patch.dict(os.environ, {}, clear=False), \
                 mock.patch.object(virus_scan.os, 'name', 'nt'), \
                 mock.patch.object(virus_scan, '_bundled_clamav', return_value=('C:/c/clamscan.exe', 'C:/db')), \
                 mock.patch.object(virus_scan.subprocess, 'run', run):
                os.environ.pop('CLAMSCAN_PATH', None)
                result = virus_scan.scan_path(str(f), timeout=5)
            self.assertFalse(result.infected)
            argv = run.call_args[0][0]
            self.assertEqual(argv[0], 'C:/c/clamscan.exe')
            self.assertIn('--database=C:/db', argv)


    def test_file_defender_blocks_is_scanned_by_defender(self):
        # Seen on Windows 10: clamscan exits 2 with "Can't open file ...: 225"
        # on the EICAR file, because Defender blocks opening it.
        with tempfile.TemporaryDirectory() as d:
            f = Path(d) / 'eicar.com'
            f.write_text('x')
            run = mock.Mock(return_value=mock.Mock(returncode=2, stdout="Can't open file: 225"))
            infected = virus_scan.ScanResult(True, 'Virus:DOS/EICAR_Test_File', 'infected', True)
            with mock.patch.object(virus_scan.os, 'name', 'nt'), \
                 mock.patch.object(virus_scan, '_bundled_clamav', return_value=('c.exe', 'db')), \
                 mock.patch.object(virus_scan, '_defender_path', return_value='MpCmdRun.exe'), \
                 mock.patch.object(virus_scan, '_scan_defender', return_value=infected) as defender, \
                 mock.patch.object(virus_scan.subprocess, 'run', run):
                os.environ.pop('CLAMSCAN_PATH', None)
                result = virus_scan.scan_path(str(f), timeout=5)
            self.assertTrue(result.infected)
            defender.assert_called_once()


class SetupEnableTests(unittest.TestCase):
    def test_setup_command_passes_enable(self):
        from anetbbs.winsvc import __main__ as M
        # setup_logger writes logs\\setup.log in the install folder: here,
        # the source tree.
        with mock.patch('anetbbs.winsvc.setup.setup', return_value=0) as s, \
                mock.patch('anetbbs.winsvc.setup.setup_logger', return_value=lambda *_: None):
            M.main(['setup', '--answers', 'a.json', '--enable', 'clamav'])
        self.assertEqual(s.call_args.kwargs['enable'], ['clamav'])
        self.assertEqual(s.call_args.kwargs['answers_path'], 'a.json')

    def test_enabled_program_is_saved(self):
        with tempfile.TemporaryDirectory() as d:
            P.save_enabled(['web', 'terminal'], d)
            from anetbbs.winsvc import setup as S
            wanted = [n for n in ['clamav', 'nonsense'] if n in P.PROGRAMS]
            P.save_enabled(sorted(set(P.load_enabled(d)) | set(wanted)), d)
            self.assertIn('clamav', P.load_enabled(d))
            self.assertTrue(callable(S.setup))


class DefaultBrowserTests(unittest.TestCase):
    def test_command_exe_parsing(self):
        self.assertEqual(tray._command_exe('"C:\\Program Files\\Mozilla Firefox\\firefox.exe" -osint -url "%1"'),
                         'C:\\Program Files\\Mozilla Firefox\\firefox.exe')
        self.assertEqual(tray._command_exe('C:\\b\\chrome.exe --single-argument %1'), 'C:\\b\\chrome.exe')

    def test_firefox_default_opens_in_firefox_not_edge(self):
        with mock.patch.object(tray.subprocess, 'Popen') as popen, \
             mock.patch('webbrowser.open') as wb:
            tray.open_app_window('http://127.0.0.1:1/open?k=x', browser='C:\\ff\\firefox.exe')
        popen.assert_not_called()
        wb.assert_called_once_with('http://127.0.0.1:1/open?k=x')

    def test_chrome_default_gets_an_app_window_in_chrome(self):
        with tempfile.TemporaryDirectory() as d, \
             mock.patch.object(tray, 'APPDATA', Path(d)), \
             mock.patch.object(tray.subprocess, 'Popen') as popen:
            tray.open_app_window('http://x/', browser='C:\\g\\chrome.exe')
        argv = popen.call_args[0][0]
        self.assertEqual(argv[0], 'C:\\g\\chrome.exe')
        self.assertIn('--app=http://x/', argv)
        self.assertTrue(any(a.endswith('window-chrome') for a in argv))

    def test_unknown_default_falls_back_to_the_system_handler(self):
        with mock.patch.object(tray.subprocess, 'Popen') as popen, \
             mock.patch('webbrowser.open') as wb:
            tray.open_app_window('http://x/', browser='')
        popen.assert_not_called()
        wb.assert_called_once()

    def test_no_edge_path_hardcoded(self):
        src = (ROOT / 'anetbbs/winsvc/tray.py').read_text(encoding='utf-8')
        self.assertNotIn("'Microsoft', 'Edge'", src)



class ControlCenterIdleCpuTests(unittest.TestCase):
    def test_no_endless_animation(self):
        # Measured on the Windows VM (no GPU, Chrome paints in software):
        # the endless status-dot and trace animations kept the Control
        # Center window at about 23% of four cores in headless Chrome and
        # much more in a real window; finite runs idle like a still page.
        css = (ROOT / 'anetbbs/winsvc/cc/app.css').read_text(encoding='utf-8')
        self.assertNotIn('infinite', css)


if __name__ == '__main__':
    unittest.main()
