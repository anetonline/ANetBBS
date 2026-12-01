"""Stock-side pieces of the optional ANetBBS Console add-on: the
Admin -> Add-ons registry entry and its replace-on-reinstall extraction
(anetbbs/web/addons.py), and the anetbbs-console launcher
(anetbbs/console_launcher.py). Ships in the stock release; needs neither
the add-on's own files nor Textual.

Uses a real local HTTP server serving real archive bytes, same shape as
tests/test_addons_install.py (duplicated per this repo's
self-contained-per-file-fixture convention).
"""
import http.server
import io
import json
import os
import sys
import tarfile
import tempfile
import threading
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

import anetbbs.config as cfg_mod

TOP = 'ANetBBS-Console-addon'
PREFIX = f'{TOP}/anetbbs/addons/console/'
REQUIRED = ('__init__.py', 'app.py', 'data.py', 'dialogs.py', 'config_specs.py', 'console.tcss')


def _targz(entries):
    buf = io.BytesIO()
    with tarfile.open(fileobj=buf, mode='w:gz') as t:
        for path, content in entries.items():
            info = tarfile.TarInfo(name=path)
            info.size = len(content)
            t.addfile(info, io.BytesIO(content))
    return buf.getvalue()


def _console_archive(version, vendor_files):
    entries = {PREFIX + name: f'# {version} {name}'.encode() for name in REQUIRED}
    entries[PREFIX + 'README.txt'] = f'Console {version}'.encode()
    for rel in vendor_files:
        entries[PREFIX + '_vendor/' + rel] = f'# {version}'.encode()
    return _targz(entries)


class _Handler(http.server.BaseHTTPRequestHandler):
    def log_message(self, *a, **kw):
        pass

    def do_GET(self):
        body = self.server.responses.get(self.path)
        if body is None:
            self.send_response(404)
            self.end_headers()
            return
        self.send_response(200)
        self.send_header('Content-Type', 'application/gzip')
        self.send_header('Content-Length', str(len(body)))
        self.end_headers()
        self.wfile.write(body)


class _Server:
    def __init__(self, responses):
        self.httpd = http.server.HTTPServer(('127.0.0.1', 0), _Handler)
        self.httpd.responses = responses
        self.thread = threading.Thread(target=self.httpd.serve_forever, daemon=True)
        self.thread.start()

    def url(self, path):
        return f'http://127.0.0.1:{self.httpd.server_address[1]}{path}'

    def stop(self):
        self.httpd.shutdown()
        self.httpd.server_close()


class ConsoleAddonInstallTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls._orig_db_uri = cfg_mod.TestingConfig.SQLALCHEMY_DATABASE_URI
        cls._dbdir = tempfile.TemporaryDirectory()
        cfg_mod.TestingConfig.SQLALCHEMY_DATABASE_URI = (
            'sqlite:///' + os.path.join(cls._dbdir.name, 'console_install.db'))
        os.environ['FLASK_ENV'] = 'testing'
        from anetbbs.web_app import create_app
        from anetbbs.models import db, User
        cls.app = create_app('testing')
        cls.app.config.update(TESTING=True, WTF_CSRF_ENABLED=False)
        with cls.app.app_context():
            db.create_all()
            admin = User(username='consoleadmin', email='console@example.com',
                         password_hash='x', access_level=100, is_admin=True)
            db.session.add(admin)
            db.session.commit()
            cls.admin_id = admin.id

    @classmethod
    def tearDownClass(cls):
        cfg_mod.TestingConfig.SQLALCHEMY_DATABASE_URI = cls._orig_db_uri
        from anetbbs.models import db
        with cls.app.app_context():
            db.session.remove()
            db.engine.dispose()
        cls._dbdir.cleanup()

    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.data_dir = tmp.name
        saved = {k: self.app.config.get(k) for k in ('DATA_DIR', 'CONSOLE_ADDON_URL')}
        self.addCleanup(lambda: self.app.config.update(saved))
        self.app.config['DATA_DIR'] = self.data_dir

    def _client(self):
        c = self.app.test_client()
        with c.session_transaction() as s:
            s['_user_id'] = str(self.admin_id)
            s['_fresh'] = True
        return c

    def _serve(self, **archives):
        server = _Server({f'/{k}.tar.gz': v for k, v in archives.items()})
        self.addCleanup(server.stop)
        return server

    def test_default_url_is_version_less(self):
        url = cfg_mod.Config.CONSOLE_ADDON_URL
        self.assertTrue(url.endswith('/ANetBBS-Console-addon.tar.gz'), url)

    def test_listed_on_addons_page(self):
        resp = self._client().get('/admin/addons/')
        self.assertEqual(resp.status_code, 200)
        self.assertIn(b'ANetBBS Console', resp.data)
        self.assertNotIn(b'Run anetbbs-console', resp.data)   # usage shows once installed

    def test_install_lands_in_data_dir_and_page_shows_usage(self):
        server = self._serve(v1=_console_archive('v1', ['textual/__init__.py']))
        self.app.config['CONSOLE_ADDON_URL'] = server.url('/v1.tar.gz')
        c = self._client()
        resp = c.post('/admin/addons/console/install')
        self.assertEqual(resp.status_code, 200, resp.data)
        body = json.loads(resp.data)
        self.assertEqual(body['installed'], len(REQUIRED) + 2)
        self.assertNotIn('restart_hint', body)
        root = Path(self.data_dir, 'addons', 'console')
        self.assertTrue((root / 'app.py').is_file())
        self.assertTrue((root / '_vendor' / 'textual' / '__init__.py').is_file())
        page = c.get('/admin/addons/').data
        self.assertIn(b'Run anetbbs-console', page)

    def test_reinstall_replaces_directory_instead_of_merging(self):
        """A file only the old bundled library had must not survive an
        upgrade, or Python could import it alongside the new version."""
        server = self._serve(
            v1=_console_archive('v1', ['textual/__init__.py', 'textual/removed_later.py']),
            v2=_console_archive('v2', ['textual/__init__.py']))
        c = self._client()
        self.app.config['CONSOLE_ADDON_URL'] = server.url('/v1.tar.gz')
        self.assertEqual(c.post('/admin/addons/console/install').status_code, 200)
        root = Path(self.data_dir, 'addons', 'console')
        (root / 'stray-local-file.txt').write_text('x')
        self.assertTrue((root / '_vendor' / 'textual' / 'removed_later.py').exists())

        self.app.config['CONSOLE_ADDON_URL'] = server.url('/v2.tar.gz')
        self.assertEqual(c.post('/admin/addons/console/install').status_code, 200)
        self.assertFalse((root / '_vendor' / 'textual' / 'removed_later.py').exists())
        self.assertFalse((root / 'stray-local-file.txt').exists())
        self.assertIn('v2', (root / 'app.py').read_text())
        leftovers = [p.name for p in root.parent.iterdir() if p.name != 'console']
        self.assertEqual(leftovers, [])

    def test_archive_with_no_console_files_keeps_existing_install(self):
        server = self._serve(
            good=_console_archive('v1', ['textual/__init__.py']),
            empty=_targz({f'{TOP}/something/else.py': b'x'}))
        c = self._client()
        self.app.config['CONSOLE_ADDON_URL'] = server.url('/good.tar.gz')
        self.assertEqual(c.post('/admin/addons/console/install').status_code, 200)
        self.app.config['CONSOLE_ADDON_URL'] = server.url('/empty.tar.gz')
        resp = c.post('/admin/addons/console/install')
        self.assertEqual(resp.status_code, 500)
        root = Path(self.data_dir, 'addons', 'console')
        self.assertTrue((root / 'app.py').is_file())
        self.assertEqual([p.name for p in root.parent.iterdir()], ['console'])

    def test_entries_outside_allowlist_or_escaping_are_not_written(self):
        archive = _console_archive('v1', ['textual/__init__.py'])
        with tarfile.open(fileobj=io.BytesIO(archive), mode='r:gz') as t:
            members = {m.name: t.extractfile(m).read() for m in t.getmembers() if m.isfile()}
        members[PREFIX + 'evil.py'] = b'x'
        members[PREFIX + '_vendor/../../../escape.py'] = b'x'
        server = self._serve(bad=_targz(members))
        self.app.config['CONSOLE_ADDON_URL'] = server.url('/bad.tar.gz')
        resp = self._client().post('/admin/addons/console/install')
        self.assertEqual(resp.status_code, 200)
        self.assertEqual(json.loads(resp.data)['skipped'], 2)
        root = Path(self.data_dir, 'addons', 'console')
        self.assertFalse((root / 'evil.py').exists())
        self.assertFalse(Path(self.data_dir, 'escape.py').exists())
        self.assertFalse(Path(self.data_dir, 'addons', 'escape.py').exists())


class LauncherTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.config = {'DATA_DIR': tmp.name}

    def _install(self, files=REQUIRED):
        root = Path(self.config['DATA_DIR'], 'addons', 'console')
        (root / '_vendor').mkdir(parents=True)
        for f in files:
            (root / f).write_text('')
        return root

    def test_installed_needs_every_required_file(self):
        from anetbbs import console_launcher as cl
        self.assertFalse(cl.installed(self.config))
        self._install(REQUIRED[:-1])
        self.assertFalse(cl.installed(self.config))
        (Path(self.config['DATA_DIR'], 'addons', 'console') / REQUIRED[-1]).write_text('')
        self.assertTrue(cl.installed(self.config))

    def test_required_files_match_addon_registry_allowlist(self):
        from anetbbs import console_launcher as cl
        from anetbbs.web.addons import ADDONS
        entry = next(a for a in ADDONS if a['id'] == 'console')
        for f in cl.REQUIRED_FILES:
            self.assertIn(f, entry['allowed_prefixes'])

    def test_activate_puts_data_dir_copy_first(self):
        import anetbbs.addons
        from anetbbs import console_launcher as cl
        root = self._install()
        saved_path, saved_pkg = list(sys.path), list(anetbbs.addons.__path__)
        try:
            cl.activate(self.config)
            self.assertEqual(sys.path[0], str(root / '_vendor'))
            self.assertEqual(anetbbs.addons.__path__[0], str(root.parent))
            cl.activate(self.config)                    # idempotent
            self.assertEqual(sys.path.count(str(root / '_vendor')), 1)
        finally:
            sys.path[:] = saved_path
            anetbbs.addons.__path__[:] = saved_pkg

    def test_not_installed_explains_and_exits_1(self):
        from anetbbs import console_launcher as cl
        fake_app = mock.Mock(config=self.config)
        with mock.patch('sys.stdin.isatty', return_value=True), \
                mock.patch('sys.stdout.isatty', return_value=True), \
                mock.patch('anetbbs.cfg.db_bootstrap.create_minimal_app', return_value=fake_app), \
                mock.patch('sys.stderr', new_callable=io.StringIO) as err:
            self.assertEqual(cl.main([]), 1)
        self.assertIn('Admin -> Add-ons -> ANetBBS Console', err.getvalue())
        self.assertIn('anetbbs-monitor', err.getvalue())

    def test_refuses_non_interactive(self):
        from anetbbs import console_launcher as cl
        with mock.patch('sys.stdin.isatty', return_value=False), \
                mock.patch('sys.stderr', new_callable=io.StringIO):
            self.assertEqual(cl.main([]), 2)

    def test_console_script_and_symlink_registered(self):
        root = Path(__file__).resolve().parents[1]
        self.assertIn("'anetbbs-console=anetbbs.console_launcher:main'",
                      (root / 'setup.py').read_text())
        from anetbbs.installer.symlinks import WRAPPERS
        self.assertIn('anetbbs-console', WRAPPERS)

    def test_stock_release_excludes_addon_source(self):
        text = (Path(__file__).resolve().parents[1] / 'build-release.sh').read_text()
        self.assertIn("grep -v '^anetbbs/addons/console/'", text)


if __name__ == '__main__':
    unittest.main()


def test_console_addon_has_separate_read_only_ci_coverage():
    """Checkout-only check: .dockerignore excludes .github/, so inside the
    CI image (where the main suite runs) the workflow file doesn't exist.
    Same skip as tests/test_docker_ci_test_inputs.py."""
    import pytest
    root = Path(__file__).resolve().parents[1]
    workflow_path = root / '.github' / 'workflows' / 'docker-build.yml'
    if not (workflow_path.is_file() and (root / '.dockerignore').is_file()):
        pytest.skip('workflow/.dockerignore not present (inside the CI image)')
    workflow = workflow_path.read_text()
    assert '"$PWD/anetbbs/addons/console:/app/anetbbs/addons/console:ro"' in workflow
    assert 'tests/test_console_addon_data.py' in workflow
    assert 'anetbbs/addons/console/' in (root / '.dockerignore').read_text().splitlines()
