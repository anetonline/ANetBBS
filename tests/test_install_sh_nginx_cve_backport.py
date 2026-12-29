"""install.sh: the CVE-2026-42945 check trusts a distro backport.

The check compared only the upstream version, so Debian's patched
1.26.3-3+deb13u12 (whose changelog lists the fix) was told to "patch
nginx NOW". Now a version in the range is cleared when the package's
own changelog names the CVE. The test runs install.sh's own helper and
check block (cut from the file) with a fake nginx and fake changelogs.
"""
import gzip
import os
import shutil
import subprocess
import tempfile
import unittest
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parent.parent
_BASH = shutil.which('bash') or '/bin/bash'


def _block():
    text = (REPO_ROOT / 'install.sh').read_text()
    start = text.index('# nginx_pkg_has_fix CVE-ID')
    end = text.index('# Record the installed release (root-owned)')
    return text[start:end]


@unittest.skipUnless(shutil.which('zcat'), 'needs zcat')
class NginxCveBackportTests(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, self.tmp)
        self.bin = self.tmp / 'bin'
        self.bin.mkdir()
        self.doc = self.tmp / 'doc'
        self.doc.mkdir()

    def _nginx(self, version):
        p = self.bin / 'nginx'
        p.write_text(f'#!/bin/sh\necho "nginx version: nginx/{version}" >&2\n')
        p.chmod(0o755)

    def _changelog(self, pkg, text):
        d = self.doc / pkg
        d.mkdir()
        with gzip.open(d / 'changelog.Debian.gz', 'wt') as f:
            f.write(text)

    def _run(self):
        script = ('ok() { echo "OK: $*"; }\nbad() { echo "BAD: $*"; }\n'
                  'declare -A STATUS\nENABLE_NGINX=y\n' + _block()
                  + 'echo "STATUS=${STATUS[nginx_cve]:-}"\n')
        env = dict(os.environ, PATH=f'{self.bin}:/usr/bin:/bin',
                   NGINX_DOC_ROOT=str(self.doc))
        return subprocess.run([_BASH, '-c', script], capture_output=True,
                              text=True, timeout=30, env=env).stdout

    def test_debian_backport_is_not_reported_vulnerable(self):
        self._nginx('1.26.3')
        self._changelog('nginx', 'nginx (1.26.3-3+deb13u12) trixie-security\n'
                        '  * backport ... (CVE-2026-42945), ...\n')
        out = self._run()
        self.assertNotIn('BAD:', out)
        self.assertIn("carries the distro's fix", out)
        self.assertIn('STATUS=backport', out)

    def test_in_range_without_the_fix_is_still_reported(self):
        self._nginx('1.26.3')
        self._changelog('nginx', 'nginx (1.26.3-3) trixie\n  * (CVE-2025-00001)\n')
        out = self._run()
        self.assertIn('BAD: nginx 1.26.3 is in the CVE-2026-42945 range', out)
        self.assertIn('STATUS=fail', out)

    def test_no_package_changelog_is_still_reported(self):
        self._nginx('1.24.0')
        out = self._run()
        self.assertIn('STATUS=fail', out)

    def test_fixed_upstream_version_is_ok(self):
        self._nginx('1.30.1')
        out = self._run()
        self.assertIn('outside the CVE-2026-42945 range', out)
        self.assertIn('STATUS=ok', out)

    def test_fix_in_a_split_package_changelog(self):
        # Ubuntu/Debian split nginx into nginx-common, nginx-core, ...
        self._nginx('1.24.0')
        self._changelog('nginx-common', '  * d/p/CVE-2026-42945.patch add\n')
        out = self._run()
        self.assertIn('STATUS=backport', out)
        self.assertIn('nginx-common package changelog', out)


if __name__ == '__main__':
    unittest.main()
