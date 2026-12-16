"""The Downloads page can also list a GitHub repository's recent releases
(DOWNLOADS_GITHUB_REPO, blank by default), linking to GitHub's own
downloads. Off by default; asked at most once an hour; only https links
to github.com are shown; a GitHub outage leaves the local list working."""
import os
import shutil
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

import anetbbs.config as cfg_mod


def _rel(tag, **extra):
    r = {'tag_name': tag, 'name': f'ANetBBS {tag}', 'draft': False, 'prerelease': False,
         'published_at': '2026-12-16T14:07:33Z',
         'html_url': f'https://github.com/anetonline/ANetBBS/releases/tag/{tag}',
         'assets': [{'name': f'ANetBBS-{tag}.tar.gz', 'size': 12091414,
                     'browser_download_url':
                         f'https://github.com/anetonline/ANetBBS/releases/download/{tag}/ANetBBS-{tag}.tar.gz'}]}
    r.update(extra)
    return r


class _Resp:
    def __init__(self, status, body=None):
        self.status_code, self._body = status, body

    def json(self):
        return self._body


class DownloadsGithubTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls._dbdir = tempfile.mkdtemp(prefix='anetbbs_dl_gh_')
        cls._orig_db_uri = cfg_mod.TestingConfig.SQLALCHEMY_DATABASE_URI
        cfg_mod.TestingConfig.SQLALCHEMY_DATABASE_URI = f'sqlite:///{cls._dbdir}/t.db'
        os.environ['FLASK_ENV'] = 'testing'
        from anetbbs.web_app import create_app
        cls.app = create_app('testing')
        cls.app.config['TESTING'] = True

    @classmethod
    def tearDownClass(cls):
        cfg_mod.TestingConfig.SQLALCHEMY_DATABASE_URI = cls._orig_db_uri
        shutil.rmtree(cls._dbdir, ignore_errors=True)

    def setUp(self):
        from anetbbs.web import downloads as d
        self.d = d
        self.tmp = tempfile.mkdtemp(prefix='anetbbs_dl_gh_files_')
        self.addCleanup(shutil.rmtree, self.tmp, True)
        self.app.config.update(DOWNLOADS_DIR=self.tmp, DOWNLOADS_ENABLED=True,
                               DOWNLOADS_REQUIRE_LOGIN=False, DOWNLOADS_GITHUB_REPO='')
        with d._github_lock:
            d._github_cache.update({'ts': 0.0, 'repo': '', 'releases': [], 'ok': False})
        with d._cache_lock:
            d._cache.update({'ts': 0, 'dir': '', 'entries': []})

    def page(self, responses):
        with mock.patch.object(self.d.requests, 'get', side_effect=responses) as get:
            html = self.app.test_client().get('/downloads/').get_data(as_text=True)
        return html, get

    def test_off_by_default_never_asks_github(self):
        self.assertEqual(cfg_mod.Config.DOWNLOADS_GITHUB_REPO, '')
        html, get = self.page([])
        get.assert_not_called()
        self.assertNotIn('Releases on GitHub', html)

    def test_lists_stable_releases_with_links(self):
        self.app.config['DOWNLOADS_GITHUB_REPO'] = 'anetonline/ANetBBS'
        html, get = self.page([_Resp(200, [_rel('v1.2.2', draft=True), _rel('v1.2.2b1', prerelease=True),
                                           _rel('v1.2.1'), _rel('v1.2.0')])])
        self.assertIn('Releases on GitHub', html)
        self.assertIn('ANetBBS v1.2.1', html)
        self.assertIn('ANetBBS v1.2.0', html)
        # Draft and pre-release are left out (not the BBS's own version in the footer).
        self.assertNotIn('ANetBBS v1.2.2', html)
        self.assertNotIn('ANetBBS-v1.2.2', html)
        self.assertNotIn('v1.2.2b1', html)
        self.assertIn('href="https://github.com/anetonline/ANetBBS/releases/download/v1.2.1/'
                      'ANetBBS-v1.2.1.tar.gz"', html)
        self.assertIn('11.5 MB', html)
        self.assertIn('/repos/anetonline/ANetBBS/releases', get.call_args.args[0])

    def test_only_github_https_links(self):
        self.app.config['DOWNLOADS_GITHUB_REPO'] = 'anetonline/ANetBBS'
        bad_asset = _rel('v1.2.1')
        bad_asset['assets'][0]['browser_download_url'] = 'javascript:alert(1)'
        bad_page = _rel('v1.2.0', html_url='https://evil.example/x')
        html, _ = self.page([_Resp(200, [bad_asset, bad_page])])
        self.assertNotIn('javascript:', html)
        self.assertNotIn('evil.example', html)
        self.assertIn('ANetBBS v1.2.1', html)          # the release, without the bad link

    def test_asked_once_an_hour(self):
        self.app.config['DOWNLOADS_GITHUB_REPO'] = 'anetonline/ANetBBS'
        _, get1 = self.page([_Resp(200, [_rel('v1.2.1')])])
        html, get2 = self.page([])
        get2.assert_not_called()
        self.assertIn('ANetBBS v1.2.1', html)

    def test_github_down_keeps_the_local_list(self):
        import requests
        self.app.config['DOWNLOADS_GITHUB_REPO'] = 'anetonline/ANetBBS'
        Path(self.tmp, 'ANetBBS-v1.2.1.tar.gz').write_bytes(b'x')
        html, _ = self.page([requests.ConnectionError('down')])
        self.assertIn('ANetBBS-v1.2.1.tar.gz', html)
        self.assertNotIn('Releases on GitHub', html)

    def test_malformed_repo_is_ignored(self):
        self.app.config['DOWNLOADS_GITHUB_REPO'] = '../../x/y'
        _, get = self.page([])
        get.assert_not_called()


if __name__ == '__main__':
    unittest.main()
