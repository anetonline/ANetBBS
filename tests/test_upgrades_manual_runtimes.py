"""Where the web panel can't run an upgrade itself (Windows, where the
installer needs an administrator's approval on the desktop, and
single-container Docker), the Upgrades page shows what to do instead of
an install button that could only fail. It used to offer "Download &
install ... Runs update.sh" on Windows."""
import sys
import unittest
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

import anetbbs.core  # noqa: F401,E402 -- circular-import workaround, as in the other upgrade tests
from anetbbs.web import upgrades  # noqa: E402
from flask import Flask  # noqa: E402
from flask_login import LoginManager, UserMixin, login_user  # noqa: E402
from jinja2 import DictLoader, Environment  # noqa: E402

TEMPLATE = Path(__file__).resolve().parents[1] / 'anetbbs/templates/admin/upgrades.html'


class _Admin(UserMixin):
    id = 'admin'
    is_admin = True


class ManualRuntimeTests(unittest.TestCase):
    def _post(self):
        app = Flask(__name__)
        app.secret_key = 'test'
        LoginManager().init_app(app)
        ctx = app.test_request_context('/admin/upgrades/install', method='POST',
                                       data={'version': 'v9.9.9'})
        ctx.push()
        self.addCleanup(ctx.pop)
        login_user(_Admin())
        with patch.object(upgrades, '_require_admin'), \
                patch.object(upgrades, '_fetch_upstream') as fetch:
            resp, status = upgrades.install()
            fetch.assert_not_called()            # refused before downloading anything
        return resp.get_json(), status

    def test_install_refused_with_instructions(self):
        for runtime, words in (('windows', 'Control Center'), ('docker-single', 'recreate')):
            with patch.object(upgrades, '_RUNTIME', runtime):
                body, status = self._post()
            self.assertEqual(status, 501)
            self.assertIn(words, body['error'])

    def _render(self, manual):
        env = Environment(loader=DictLoader({
            'upgrades.html': TEMPLATE.read_text(),
            'base.html': '{% block content %}{% endblock %}{% block scripts %}{% endblock %}'}))
        env.filters['eastern'] = lambda v, *a: str(v)
        env.filters['filesizeformat'] = str
        return env.get_template('upgrades.html').render(
            current='v1.0.0', same=False, newer=True, upstream={'version': 'v9.9.9', 'size': 1024, 'sha256': 'a' * 64, 'url': 'https://example.com/x.tar.gz', 'published_at': '2026-12-17', 'notes': ''},
            upstream_url='https://example.com', upstream_error=None, rollback_candidates=[],
            manual_update=manual, updater='update.sh',
            url_for=lambda e, **k: '/' + e, csrf_token=lambda: 't')

    def test_page_shows_instructions_not_the_button(self):
        html = self._render(upgrades.MANUAL_UPDATE['windows'])
        self.assertNotIn('id="upg-install-btn"', html)
        self.assertIn('Check for updates', html)
        self.assertIn('id="upg-install-btn"', self._render(None))   # Linux and FreeBSD keep it


if __name__ == '__main__':
    unittest.main()
