"""Updates come from GitHub's Releases first, with the default hub as the
fallback; a custom REGISTRY_URL is the only source. Both updaters (Linux
web upgrader, Windows Control Center) share anetbbs/release_source.py.
The trust rules don't change: checksums always, signatures where a key
is trusted, and unsigned files only from the BBS update server."""
import hashlib
import json
import shutil
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from anetbbs import release_source as R

GH_API = 'https://api.github.com/repos/anetonline/ANetBBS/releases/latest'
HUB_API = 'https://bbs.a-net.fyi/api/releases/latest'
DL = 'https://github.com/anetonline/ANetBBS/releases/download/v9.9.9/'
EXE = b'MZ' + b'installer-bytes' * 100


def _asset(name, size=10, digest='sha256:' + 'b' * 64):
    a = {'name': name, 'size': size, 'browser_download_url': DL + name}
    if digest is not None:
        a['digest'] = digest
    return a


def _gh_release(tag='v9.9.9', exe=EXE, **extra):
    """The fields GitHub's releases API returns that the updaters read."""
    assets = [_asset(f'ANetBBS-{tag}.tar.gz', 12091414),
              _asset(f'ANetBBS-{tag}.tar.gz.sha256', 87),
              _asset(f'ANetBBS-{tag}.tar.gz.sig', 300)]
    if exe is not None:
        assets += [_asset(f'ANetBBS-{tag}-win64-setup.exe', len(exe),
                          'sha256:' + hashlib.sha256(exe).hexdigest()),
                   _asset(f'ANetBBS-{tag}-win64-setup.exe.sig', 300)]
    rel = {'tag_name': tag, 'draft': False, 'prerelease': False,
           'published_at': '2026-12-24T12:00:00Z', 'assets': assets}
    rel.update(extra)
    return rel


def _hub_release(tag='v9.9.8'):
    base = 'https://bbs.a-net.fyi/downloads/'
    return {'version': tag, 'name': f'ANetBBS-{tag}.tar.gz',
            'url': base + f'ANetBBS-{tag}.tar.gz', 'sha256': 'c' * 64, 'size': 10,
            'sig_url': base + f'ANetBBS-{tag}.tar.gz.sig',
            'published_at': '2026-12-20T12:00:00Z', 'docker_tag': tag,
            'windows': {'name': f'ANetBBS-{tag}-win64-setup.exe',
                        'url': base + f'ANetBBS-{tag}-win64-setup.exe',
                        'sha256': hashlib.sha256(EXE).hexdigest(), 'size': len(EXE),
                        'sig_url': base + f'ANetBBS-{tag}-win64-setup.exe.sig'}}


class SourceOrderTests(unittest.TestCase):
    def kinds(self, reg, repo):
        return [(s['kind'], s['url']) for s in R.sources(reg, repo)]

    def test_default_hub_github_first_then_hub(self):
        want = [('github', GH_API), ('registry', HUB_API)]
        self.assertEqual(self.kinds('https://bbs.a-net.fyi', 'anetonline/ANetBBS'), want)
        self.assertEqual(self.kinds('https://bbs.a-net.fyi/', 'anetonline/ANetBBS'), want)
        self.assertEqual([k for k, _ in self.kinds('HTTPS://BBS.A-NET.FYI', 'anetonline/ANetBBS')],
                         ['github', 'registry'])

    def test_custom_registry_is_the_only_source(self):
        self.assertEqual(self.kinds('https://my.bbs.example/', 'anetonline/ANetBBS'),
                         [('registry', 'https://my.bbs.example/api/releases/latest')])

    def test_blank_repo_turns_github_off_and_blank_registry_leaves_github(self):
        self.assertEqual(self.kinds('https://bbs.a-net.fyi', ''), [('registry', HUB_API)])
        self.assertEqual(self.kinds('', 'anetonline/ANetBBS'), [('github', GH_API)])
        self.assertEqual(self.kinds('', ''), [])

    def test_malformed_repo_is_not_put_into_an_api_url(self):
        for bad in ('anetonline', 'a/b/c', '../x/y', 'a/b?x=1', 'a b/c'):
            self.assertEqual(self.kinds('https://bbs.a-net.fyi', bad), [('registry', HUB_API)], bad)


class GithubPayloadTests(unittest.TestCase):
    def test_maps_assets_to_the_registry_shape(self):
        p = R.github_payload(_gh_release())
        self.assertEqual(p['version'], 'v9.9.9')
        self.assertEqual(p['docker_tag'], 'v9.9.9')
        self.assertEqual(p['url'], DL + 'ANetBBS-v9.9.9.tar.gz')
        self.assertEqual(p['sig_url'], DL + 'ANetBBS-v9.9.9.tar.gz.sig')
        self.assertEqual(p['sha256'], 'b' * 64)
        self.assertEqual(p['size'], 12091414)
        self.assertEqual(p['published_at'], '2026-12-24T12:00:00Z')
        w = p['windows']
        self.assertEqual(w['name'], 'ANetBBS-v9.9.9-win64-setup.exe')
        self.assertEqual(w['sha256'], hashlib.sha256(EXE).hexdigest())
        self.assertEqual(w['sig_url'], DL + 'ANetBBS-v9.9.9-win64-setup.exe.sig')

    def test_linux_upgrader_accepts_the_mapped_payload(self):
        from anetbbs.web import upgrades as u
        p = R.github_payload(_gh_release())
        self.assertIsNone(u._release_metadata_problem(p))
        self.assertTrue(u._transport_ok(p['url'], '.tar.gz'))
        self.assertTrue(u._valid_sig_url(p['sig_url']))

    def test_sha256_file_used_when_github_has_no_digest(self):
        rel = _gh_release()
        rel['assets'][0].pop('digest')
        seen = []

        def text(url):
            seen.append(url)
            return 'D' * 64 + '  ANetBBS-v9.9.9.tar.gz\n'
        self.assertEqual(R.github_payload(rel, text)['sha256'], 'd' * 64)
        self.assertEqual(seen, [DL + 'ANetBBS-v9.9.9.tar.gz.sha256'])
        with self.assertRaises(R.SourceProblem):          # no digest, no reader
            R.github_payload(rel)
        with self.assertRaises(R.SourceProblem):          # unreadable .sha256
            R.github_payload(rel, lambda url: 'not-a-checksum')

    def test_refuses_what_cannot_be_offered(self):
        bad = [_gh_release(draft=True), _gh_release(prerelease=True),
               _gh_release(tag='v9.9b1.1'), _gh_release(tag='latest'), [],
               dict(_gh_release(), assets=None)]
        no_tar = _gh_release()
        no_tar['assets'] = no_tar['assets'][1:]
        http_tar = _gh_release()
        http_tar['assets'][0]['browser_download_url'] = 'http://github.com/x/ANetBBS-v9.9.9.tar.gz'
        zero = _gh_release()
        zero['assets'][0]['size'] = 0
        for rel in bad + [no_tar, http_tar, zero]:
            with self.assertRaises(R.SourceProblem):
                R.github_payload(rel)

    def test_release_without_installer_has_no_windows_entry(self):
        self.assertIsNone(R.github_payload(_gh_release(exe=None))['windows'])


class _Resp:
    def __init__(self, status, body=None, url=''):
        self.status_code = status
        self._body = body
        self.url = url
        self.text = body if isinstance(body, str) else ''

    def json(self):
        if isinstance(self._body, (dict, list)):
            return self._body
        raise ValueError('no JSON')


class LinuxFetchTests(unittest.TestCase):
    CFG = {'REGISTRY_URL': 'https://bbs.a-net.fyi', 'UPDATE_GITHUB_REPO': 'anetonline/ANetBBS'}

    def setUp(self):
        from anetbbs.web import upgrades as u
        self.u = u
        u._upstream_cache.update({'ts': 0.0, 'url': '', 'data': None, 'error': None})
        self.calls = []
        self.served = {}

    def get(self, url, **kw):
        self.calls.append(url)
        resp = self.served.get(url)
        if isinstance(resp, Exception):
            raise resp
        return resp or _Resp(404)

    def fetch(self, cfg=None, force=True):
        with mock.patch.object(self.u.requests, 'get', side_effect=self.get):
            return self.u._fetch_upstream(cfg or self.CFG, force=force)

    def test_github_answers_first(self):
        self.served[GH_API] = _Resp(200, _gh_release())
        data, err = self.fetch()
        self.assertIsNone(err)
        self.assertEqual(data['version'], 'v9.9.9')
        self.assertEqual(data['source'], 'GitHub (anetonline/ANetBBS)')
        self.assertEqual(self.calls, [GH_API])

    def test_falls_back_to_the_hub_when_github_is_down_or_limited(self):
        import requests
        for gh in (requests.ConnectionError('down'), _Resp(403), _Resp(200, {'tag_name': 'x'})):
            self.setUp()
            self.served[GH_API] = gh
            self.served[HUB_API] = _Resp(200, _hub_release())
            data, err = self.fetch()
            self.assertIsNone(err, gh)
            self.assertEqual(data['version'], 'v9.9.8')
            self.assertEqual(data['source'], 'https://bbs.a-net.fyi')
            self.assertEqual(self.calls, [GH_API, HUB_API])

    def test_both_down_names_both(self):
        import requests
        self.served[GH_API] = requests.ConnectionError('down')
        self.served[HUB_API] = _Resp(502)
        data, err = self.fetch()
        self.assertIsNone(data)
        self.assertIn('GitHub (anetonline/ANetBBS)', err)
        self.assertIn('https://bbs.a-net.fyi: returned 502', err)

    def test_custom_registry_never_asks_github(self):
        cfg = {'REGISTRY_URL': 'https://my.bbs.example', 'UPDATE_GITHUB_REPO': 'anetonline/ANetBBS'}
        self.served['https://my.bbs.example/api/releases/latest'] = _Resp(200, _hub_release())
        data, err = self.fetch(cfg)
        self.assertIsNone(err)
        self.assertEqual(self.calls, ['https://my.bbs.example/api/releases/latest'])

    def test_github_answer_cached_longer_unless_forced(self):
        self.served[GH_API] = _Resp(200, _gh_release())
        self.fetch()
        with mock.patch.object(self.u.time, 'time', return_value=self.u._upstream_cache['ts'] + 120):
            self.fetch(force=False)
        self.assertEqual(self.calls, [GH_API])           # 2 min: still cached
        self.fetch(force=True)
        self.assertEqual(self.calls, [GH_API, GH_API])

    def test_page_names_the_source(self):
        self.assertEqual(self.u._upstream_url(self.CFG),
                         'GitHub (anetonline/ANetBBS), then https://bbs.a-net.fyi')

    def test_testing_config_never_asks_github(self):
        from anetbbs.config import Config, TestingConfig
        self.assertEqual(Config.UPDATE_GITHUB_REPO, 'anetonline/ANetBBS')
        self.assertEqual(TestingConfig.UPDATE_GITHUB_REPO, '')


class WindowsCheckTests(unittest.TestCase):
    def setUp(self):
        from anetbbs.winsvc import updater as U
        self.U = U
        self.tmp = Path(tempfile.mkdtemp())
        self.install = self.tmp / 'install'
        (self.install / 'deploy').mkdir(parents=True)
        (self.install / 'VERSION').write_text('v1.2.3\n', encoding='utf-8')
        self.served = {}
        self.calls = []

    def tearDown(self):
        shutil.rmtree(self.tmp, ignore_errors=True)

    def fetch(self, url, limit, timeout=30):
        self.calls.append(url)
        if url not in self.served:
            raise OSError(f'404 {url}')
        return self.served[url]

    def test_github_first(self):
        self.served[GH_API] = json.dumps(_gh_release()).encode()
        info = self.U.check(None, self.install, fetch=self.fetch)
        self.assertEqual(info['latest'], 'v9.9.9')
        self.assertTrue(info['newer'])
        self.assertEqual(info['installer']['url'], DL + 'ANetBBS-v9.9.9-win64-setup.exe')
        self.assertEqual(info['source'], 'GitHub (anetonline/ANetBBS)')
        self.assertEqual(info['registry'], 'https://bbs.a-net.fyi')
        self.assertEqual(self.calls, [GH_API])

    def test_hub_when_github_fails(self):
        self.served[GH_API] = b'{"message": "API rate limit exceeded"}'
        self.served[HUB_API] = json.dumps(_hub_release()).encode()
        info = self.U.check(None, self.install, fetch=self.fetch)
        self.assertEqual(info['latest'], 'v9.9.8')
        self.assertEqual(info['source'], 'https://bbs.a-net.fyi')
        self.assertEqual(self.calls, [GH_API, HUB_API])

    def test_both_failing_is_an_update_error(self):
        with self.assertRaises(self.U.UpdateError) as cm:
            self.U.check(None, self.install, fetch=self.fetch)
        self.assertIn('GitHub', str(cm.exception))

    def test_custom_registry_and_blank_repo_never_ask_github(self):
        self.served['https://my.bbs.example/api/releases/latest'] = json.dumps(_hub_release()).encode()
        self.U.check('https://my.bbs.example', self.install, fetch=self.fetch)
        self.served[HUB_API] = json.dumps(_hub_release()).encode()
        self.U.check(None, self.install, fetch=self.fetch, github_repo='')
        self.assertNotIn(GH_API, self.calls)

    def test_unsigned_installer_from_github_refused_without_a_trusted_key(self):
        rel = _gh_release()
        rel['assets'] = [a for a in rel['assets'] if not a['name'].endswith('.exe.sig')]
        self.served[GH_API] = json.dumps(rel).encode()
        info = self.U.check(None, self.install, fetch=self.fetch)
        self.assertIsNone(info['installer']['sig_url'])
        with self.assertRaises(self.U.UpdateError) as cm:
            self.U.download_and_verify(info, self.install, self.tmp / 'dl', fetch=self.fetch)
        self.assertIn('not on the update server', str(cm.exception))

    @unittest.skipUnless(shutil.which('ssh-keygen'), 'needs ssh-keygen')
    def test_signed_installer_from_github_installs_and_a_bad_signature_does_not(self):
        import subprocess
        key = self.tmp / 'key'
        subprocess.run(['ssh-keygen', '-q', '-t', 'ed25519', '-N', '', '-f', str(key)], check=True)
        pub = (self.tmp / 'key.pub').read_text().split()
        (self.install / 'deploy' / 'release-signers').write_text(
            f'{self.U.NAMESPACE} namespaces="{self.U.NAMESPACE}" {pub[0]} {pub[1]}\n')
        exe = self.tmp / 'x.exe'
        exe.write_bytes(EXE)
        subprocess.run(['ssh-keygen', '-q', '-Y', 'sign', '-f', str(key), '-n', self.U.NAMESPACE,
                        str(exe)], check=True)
        name = 'ANetBBS-v9.9.9-win64-setup.exe'
        self.served[GH_API] = json.dumps(_gh_release()).encode()
        self.served[DL + name] = EXE
        self.served[DL + name + '.sig'] = (self.tmp / 'x.exe.sig').read_bytes()
        info = self.U.check(None, self.install, fetch=self.fetch)
        locked = self.U.download_and_verify(info, self.install, self.tmp / 'dl', fetch=self.fetch,
                                            keygen=shutil.which('ssh-keygen'))
        locked.close()
        self.served[DL + name + '.sig'] = b'-----BEGIN SSH SIGNATURE-----\nAAAA\n-----END SSH SIGNATURE-----\n'
        with self.assertRaises(self.U.UpdateError):
            self.U.download_and_verify(info, self.install, self.tmp / 'dl2', fetch=self.fetch,
                                       keygen=shutil.which('ssh-keygen'))

    def test_redirects_only_to_https(self):
        import urllib.request
        handler = self.U._SafeRedirects()
        req = urllib.request.Request(DL + 'x.exe')
        with self.assertRaises(self.U.UpdateError):
            handler.redirect_request(req, None, 302, 'Found', {}, 'http://evil.example/x.exe')
        ok = handler.redirect_request(req, None, 302, 'Found', {},
                                      'https://release-assets.githubusercontent.com/x')
        self.assertEqual(ok.full_url, 'https://release-assets.githubusercontent.com/x')
        with self.assertRaises(self.U.UpdateError):
            self.U._get('http://evil.example/x', 10)

    def test_board_info_blank_repo_stays_blank(self):
        from anetbbs.winsvc import tray
        t = tray.Backend.__new__(tray.Backend)
        t.last = {'board': {'update_github_repo': ''}}
        self.assertEqual(t._github_repo(), '')
        t.last = {'board': {}}
        self.assertEqual(t._github_repo(), 'anetonline/ANetBBS')


if __name__ == '__main__':
    unittest.main()
