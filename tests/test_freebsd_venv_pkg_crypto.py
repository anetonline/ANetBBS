"""update-freebsd.sh lets an existing venv use pkg's cryptography and
bcrypt (deploy/freebsd/venv_pkg_crypto.py), so raising a minimum version
doesn't make pip build them with Rust on a 1 GB board."""
import importlib.util
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
_spec = importlib.util.spec_from_file_location(
    'venv_pkg_crypto', ROOT / 'deploy/freebsd/venv_pkg_crypto.py')
mod = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(mod)


class VenvPkgCryptoTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.tmp = Path(tmp.name)

    def _site(self, folder, **versions):
        d = self.tmp / folder
        d.mkdir()
        for name, v in versions.items():
            info = d / f'{name}-{v}.dist-info'
            info.mkdir()
            (info / 'METADATA').write_text(f'Metadata-Version: 2.1\nName: {name}\nVersion: {v}\n')
        return [str(d)]

    def _outdated(self, own, system):
        req = self.tmp / 'requirements.txt'
        req.write_text('# cryptography note\ncryptography>=50.0  # CVE\nbcrypt>=4.0.0\n')
        return mod.outdated(str(req), self._site('own', **own), self._site('sys', **system))

    def test_too_old_copy_gives_way_to_pkgs(self):
        self.assertEqual(self._outdated({'cryptography': '48.0.1', 'bcrypt': '5.0.0'},
                                        {'cryptography': '50.0.1', 'bcrypt': '5.1.0'}),
                         ['cryptography'])

    def test_good_copy_is_kept(self):
        self.assertEqual(self._outdated({'cryptography': '51.0.1', 'bcrypt': '5.1.0'},
                                        {'cryptography': '50.0.1', 'bcrypt': '5.1.0'}), [])

    def test_kept_when_pkgs_is_too_old_or_missing(self):
        self.assertEqual(self._outdated({'cryptography': '48.0.1', 'bcrypt': '3.0'},
                                        {'cryptography': '49.0'}), [])

    def test_setting_switched_on_once(self):
        cfg = self.tmp / 'pyvenv.cfg'
        cfg.write_text('home = /usr/local/bin\ninclude-system-site-packages = false\nversion = 3.12.16\n')
        self.assertTrue(mod.enable_system_site(str(cfg)))
        self.assertEqual(cfg.read_text(), 'home = /usr/local/bin\n'
                         'include-system-site-packages = true\nversion = 3.12.16\n')
        self.assertFalse(mod.enable_system_site(str(cfg)))

    def test_real_requirements_name_both(self):
        self.assertEqual(
            mod.outdated(str(ROOT / 'requirements.txt'),
                         self._site('own', cryptography='1.0', bcrypt='1.0'),
                         self._site('sys', cryptography='999.0', bcrypt='999.0')),
            ['cryptography', 'bcrypt'])


if __name__ == '__main__':
    unittest.main()
