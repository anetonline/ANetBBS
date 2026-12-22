"""docs/INSTALL-FREEBSD-MANUAL.md promises to be what install-freebsd.sh
does, as commands. Catch the two drifting apart."""
import re
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
GUIDE = ROOT / 'docs' / 'INSTALL-FREEBSD-MANUAL.md'
INSTALLER = ROOT / 'install-freebsd.sh'
COMMON = ROOT / 'deploy' / 'freebsd' / 'common.sh'


def _code(line):
    return line.strip() and not line.strip().startswith('#')


@unittest.skipUnless(GUIDE.exists() and INSTALLER.exists() and COMMON.exists(),
                     'FreeBSD files are not in this image')
class FreeBSDManualGuideTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.guide = GUIDE.read_text(encoding='utf-8')
        cls.installer = INSTALLER.read_text(encoding='utf-8')
        cls.common = COMMON.read_text(encoding='utf-8')

    def test_every_package_is_explained(self):
        names = re.search(r'^REQUIRED_PKGS="([^"]+)"', self.installer, re.M).group(1).split()
        for call in re.findall(r'\bif pkg_install ([a-z0-9 -]+);', self.installer):
            names += call.split()
        self.assertIn('nginx', names)
        table = self.guide.split('### Step 1: packages')[1].split('### Step 2')[0]
        missing = [n for n in names if f'`{n}`' not in table]
        self.assertEqual(missing, [])

    def test_every_service_is_listed(self):
        services = re.search(r'^SERVICES="([^"]+)"', self.common, re.M).group(1).split()
        self.assertEqual([s for s in services if f'`{s}`' not in self.guide], [])

    def test_every_system_path_is_listed(self):
        paths = re.findall(r'^(?:RC_DIR|SUDOERS_FILE|NEWSYSLOG_FILE|NGINX_SITE|LE_DIR|WRAPPER_DIR|TRUST_DIR)=(\S+)',
                           self.common, re.M)
        self.assertEqual(len(paths), 7)
        table = self.guide.split('**outside**')[1].split('**What runs as root')[0]
        self.assertEqual([p for p in paths if p not in table], [])

    def test_nginx_site_matches_the_installer(self):
        theirs = self.installer.split('<<NGINXEOF\n')[1].split('\nNGINXEOF')[0]
        for shell, real in ((r'\$', '$'), ('${DOMAIN}', 'bbs.example.com'), ('${WEB_PORT}', '5000'),
                            ('${MRC_BRIDGE_PORT_DEFAULT}', '5001'),
                            ('${INSTALL_DIR}', '/usr/local/anetbbs')):
            theirs = theirs.replace(shell, real)
        ours = self.guide.split('```nginx\n')[1].split('\n```')[0]
        self.assertEqual([ln for ln in ours.splitlines() if _code(ln)],
                         [ln for ln in theirs.splitlines() if _code(ln)])


    def test_docs_the_installer_and_guide_point_to_exist(self):
        named = set(re.findall(r'\]\(([\w.-]+\.md)', self.guide))
        named |= set(re.findall(r'docs/([\w.-]+\.md)', self.installer + self.common))
        self.assertEqual([n for n in sorted(named) if not (ROOT / 'docs' / n).exists()], [])


if __name__ == '__main__':
    unittest.main()
