"""The Windows updater refuses anything it can't verify: an older or
pre-release version, a bad checksum, a missing or wrong signature, or an
unsigned file from a host other than the update server. Signature checks
use the real ssh-keygen, so those tests need it on PATH (Linux CI has it)."""
import hashlib
import json
import os
import shutil
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from anetbbs.winsvc import updater as U

REG = 'https://registry.example'
EXE = b'MZ' + b'installer-bytes' * 100


def _release(version='v9.9.9', data=EXE, sig=True, url=None, name=None):
    name = name or f'ANetBBS-{version}-win64-setup.exe'
    return {
        'version': version, 'name': f'ANetBBS-{version}.tar.gz', 'url': f'{REG}/downloads/x.tar.gz',
        'sha256': 'a' * 64, 'size': 10,
        'windows': {'name': name, 'url': url or f'{REG}/downloads/{name}',
                    'sha256': hashlib.sha256(data).hexdigest(), 'size': len(data),
                    'sig_url': f'{REG}/downloads/{name}.sig' if sig else None},
    }


class UpdaterTests(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp())
        self.install = self.tmp / 'install'
        (self.install / 'deploy').mkdir(parents=True)
        (self.install / 'VERSION').write_text('v1.2.3\n', encoding='utf-8')
        self.served = {}

    def tearDown(self):
        shutil.rmtree(self.tmp, ignore_errors=True)

    def fetch(self, url, limit, timeout=30):
        if url not in self.served:
            raise OSError(f'404 {url}')
        return self.served[url]

    def _check(self, release):
        self.served[f'{REG}/api/releases/latest'] = json.dumps(release).encode()
        return U.check(REG, self.install, fetch=self.fetch)

    def test_offers_only_newer_stable_releases(self):
        self.assertTrue(self._check(_release('v9.9.9'))['newer'])
        self.assertFalse(self._check(_release('v1.2.3'))['newer'])
        self.assertFalse(self._check(_release('v1.0.0'))['newer'])
        self.assertFalse(self._check(_release('v9.9b1.1', name='ANetBBS-v9.9.9-win64-setup.exe'))['newer'])

    def test_rejects_a_badly_described_installer(self):
        for bad in (_release(name='ANetBBS-v1.0.0-win64-setup.exe'),       # other version
                    _release(url='ftp://registry.example/x.exe'),
                    _release(url='http://evil.example/ANetBBS-v9.9.9-win64-setup.exe')):
            with self.assertRaises(U.UpdateError):
                self._check(bad)
        with self.assertRaises(U.UpdateError):
            U.check('http://registry.example', self.install, fetch=self.fetch)

    def _unsigned_ready(self, release):
        info = self._check(release)
        self.served[release['windows']['url']] = EXE
        return info

    def test_unsigned_only_from_the_update_server_without_a_trusted_key(self):
        info = self._unsigned_ready(_release(sig=False))
        locked = U.download_and_verify(info, self.install, self.tmp / 'dl', fetch=self.fetch)
        locked.close()
        other = _release(sig=False, url='https://mirror.example/ANetBBS-v9.9.9-win64-setup.exe')
        info = self._unsigned_ready(other)
        with self.assertRaisesRegex(U.UpdateError, 'not on the update server'):
            U.download_and_verify(info, self.install, self.tmp / 'dl', fetch=self.fetch)

    def test_checksum_mismatch_refused(self):
        info = self._unsigned_ready(_release(sig=False))
        self.served[info['installer']['url']] = EXE[:-1] + b'X'
        with self.assertRaisesRegex(U.UpdateError, 'checksum'):
            U.download_and_verify(info, self.install, self.tmp / 'dl', fetch=self.fetch)

    @unittest.skipUnless(shutil.which('ssh-keygen'), 'needs ssh-keygen')
    def test_signature_required_and_checked_when_a_key_is_trusted(self):
        key = self.tmp / 'k'
        other = self.tmp / 'o'
        for k in (key, other):
            subprocess.run(['ssh-keygen', '-q', '-t', 'ed25519', '-N', '', '-f', str(k)], check=True)
        pub = (self.tmp / 'k.pub').read_text().strip()
        (self.install / 'deploy' / 'release-signers').write_text(f'anetbbs-release {pub}\n')

        def sign(keyfile, data):
            f = self.tmp / 'blob'
            f.write_bytes(data)
            (self.tmp / 'blob.sig').unlink(missing_ok=True)
            subprocess.run(['ssh-keygen', '-q', '-Y', 'sign', '-f', str(keyfile), '-n', 'anetbbs-release',
                            str(f)], check=True, capture_output=True)
            return (self.tmp / 'blob.sig').read_bytes()

        keygen = shutil.which('ssh-keygen')
        # No signature offered: refused.
        info = self._unsigned_ready(_release(sig=False))
        with self.assertRaisesRegex(U.UpdateError, 'only installs signed'):
            U.download_and_verify(info, self.install, self.tmp / 'dl', fetch=self.fetch, keygen=keygen)
        # Signed by an untrusted key: refused.
        rel = _release()
        info = self._unsigned_ready(rel)
        self.served[rel['windows']['sig_url']] = sign(other, EXE)
        with self.assertRaisesRegex(U.UpdateError, 'did NOT verify'):
            U.download_and_verify(info, self.install, self.tmp / 'dl', fetch=self.fetch, keygen=keygen)
        # Signed by the trusted key: accepted, even from a mirror.
        rel = _release(url='https://mirror.example/ANetBBS-v9.9.9-win64-setup.exe')
        rel['windows']['sig_url'] = 'https://mirror.example/ANetBBS-v9.9.9-win64-setup.exe.sig'
        info = self._unsigned_ready(rel)
        self.served[rel['windows']['sig_url']] = sign(key, EXE)
        locked = U.download_and_verify(info, self.install, self.tmp / 'dl', fetch=self.fetch, keygen=keygen)
        self.assertEqual(locked.read_all(), EXE)
        locked.close()
        # Trusted key, then revoked: refused.
        (self.install / 'deploy' / 'release-revoked-keys').write_text(pub + '\n')
        info = self._unsigned_ready(rel)
        with self.assertRaisesRegex(U.UpdateError, 'did NOT verify'):
            U.download_and_verify(info, self.install, self.tmp / 'dl', fetch=self.fetch, keygen=keygen)

    def test_nothing_newer_nothing_installed(self):
        info = self._check(_release('v1.2.3'))
        with self.assertRaisesRegex(U.UpdateError, 'no newer'):
            U.download_and_verify(info, self.install, self.tmp / 'dl', fetch=self.fetch)


class ReleaseFeedWindowsEntryTests(unittest.TestCase):
    """The registry's /api/releases/latest names the installer beside the tarball."""

    def test_windows_entry(self):
        import anetbbs.config as cfg_mod
        orig = cfg_mod.TestingConfig.SQLALCHEMY_DATABASE_URI
        tmp = tempfile.mkdtemp()
        try:
            cfg_mod.TestingConfig.SQLALCHEMY_DATABASE_URI = f'sqlite:///{os.path.join(tmp, "t.db")}'
            os.environ['FLASK_ENV'] = 'testing'
            from anetbbs.web_app import create_app
            rel = os.path.join(tmp, 'releases')
            os.mkdir(rel)
            Path(rel, 'ANetBBS-v9.9.9.tar.gz').write_bytes(b'tarball')
            app = create_app('testing')
            app.config['DOWNLOADS_DIR'] = rel
            c = app.test_client()
            self.assertIsNone(c.get('/api/releases/latest').get_json()['windows'])
            Path(rel, 'ANetBBS-v9.9.9-win64-setup.exe').write_bytes(EXE)
            Path(rel, 'ANetBBS-v9.9.9-win64-setup.exe.sig').write_bytes(b'sig')
            win = c.get('/api/releases/latest').get_json()['windows']
            self.assertEqual(win['name'], 'ANetBBS-v9.9.9-win64-setup.exe')
            self.assertEqual(win['sha256'], hashlib.sha256(EXE).hexdigest())
            self.assertEqual(win['size'], len(EXE))
            self.assertTrue(win['url'].endswith('/downloads/ANetBBS-v9.9.9-win64-setup.exe'))
            self.assertTrue(win['sig_url'].endswith('.exe.sig'))
            self.assertEqual(c.get('/downloads/ANetBBS-v9.9.9-win64-setup.exe').data, EXE)
            from anetbbs.models import db
            with app.app_context():
                db.session.remove()
                db.engine.dispose()
        finally:
            cfg_mod.TestingConfig.SQLALCHEMY_DATABASE_URI = orig
            shutil.rmtree(tmp, ignore_errors=True)


if __name__ == '__main__':
    unittest.main()
