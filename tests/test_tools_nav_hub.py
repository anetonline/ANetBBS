"""Regression tests for the Tools navbar reorganization: a real
screenshot showed the "Tools" dropdown had grown to 24 flat items
("it was sooooo long it was crazy... it is kinda long now too"),
mirroring a complaint the Admin dropdown already had (see
ADMIN_HUB_SECTIONS / admin.hub() in anetbbs/web/admin.py). Applied the
identical fix: category landing pages instead of one flat list.

anetbbs/web/main.py's TOOLS_HUB_SECTIONS / tools_hub() replaces the
old flat dropdown with 5 category links (Community, Network Directory,
Content, My Stuff, Info & Help), each rendering a card grid at
/tools/<section>. Per-item auth gating from the old dropdown (17 of
24 items were only shown to logged-in users) is preserved via each
tool tuple's trailing auth_required flag, filtered in the route.
"""
import os
import sys
import unittest
from pathlib import Path
from unittest.mock import patch

from bs4 import BeautifulSoup

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

import anetbbs.config as cfg_mod


class ToolsNavHubTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        db_uri = patch.object(cfg_mod.TestingConfig, 'SQLALCHEMY_DATABASE_URI', 'sqlite:///:memory:')
        env = patch.dict(os.environ, FLASK_ENV='testing')
        db_uri.start()
        cls.addClassCleanup(db_uri.stop)
        env.start()
        cls.addClassCleanup(env.stop)

        from anetbbs.web_app import create_app
        from anetbbs.models import db, User
        cls.app = create_app('testing')
        cls.app.config['TESTING'] = True
        cls.app.config['WTF_CSRF_ENABLED'] = False
        with cls.app.app_context():
            db.create_all()
            user = User(username='tester', email='tester@example.com',
                       password_hash='x', access_level=100)
            db.session.add(user)
            db.session.commit()
            cls.user_id = user.id

    @classmethod
    def tearDownClass(cls):
        from anetbbs.models import db

        with cls.app.app_context():
            db.session.remove()
            db.engine.dispose()

    def _client_as(self, user_id=None):
        client = self.app.test_client()
        if user_id is not None:
            with client.session_transaction() as sess:
                sess['_user_id'] = str(user_id)
                sess['_fresh'] = True
        return client

    def test_all_five_sections_load_for_guest(self):
        client = self._client_as()
        for section in ('community', 'directory', 'content', 'personal', 'info'):
            resp = client.get(f'/tools/{section}')
            self.assertEqual(resp.status_code, 200, section)

    def test_all_five_sections_load_for_authenticated_user(self):
        client = self._client_as(self.user_id)
        for section in ('community', 'directory', 'content', 'personal', 'info'):
            resp = client.get(f'/tools/{section}')
            self.assertEqual(resp.status_code, 200, section)

    def test_unknown_section_404s(self):
        client = self._client_as()
        resp = client.get('/tools/bogus')
        self.assertEqual(resp.status_code, 404)

    def test_guest_only_sees_the_seven_previously_guest_visible_tools(self):
        """Old dropdown: 7 items lived outside the
        `{% if current_user.is_authenticated %}` block (Nodelist,
        Statistics, Tour, Documentation, Wiki, Ask Anet, About) -- the
        rest (17) were auth-only. Same split must hold post-reorg."""
        client = self._client_as()
        counts = {}
        for section in ('community', 'directory', 'content', 'personal', 'info'):
            resp = client.get(f'/tools/{section}')
            counts[section] = resp.get_data(as_text=True).count('card-title')
        self.assertEqual(counts['community'], 0)
        self.assertEqual(counts['content'], 0)
        self.assertEqual(counts['personal'], 0)
        self.assertEqual(counts['directory'], 2)   # Nodelist, Statistics
        self.assertEqual(counts['info'], 5)        # Tour, Docs, Wiki, Ask Anet, About
        self.assertIn('Log in to see tools here',
                      client.get('/tools/community').get_data(as_text=True))

    def test_authenticated_user_sees_all_25_tools_across_sections(self):
        client = self._client_as(self.user_id)
        total = 0
        for section in ('community', 'directory', 'content', 'personal', 'info'):
            resp = client.get(f'/tools/{section}')
            total += resp.get_data(as_text=True).count('card-title')
        # 24 without network join (REGISTRY_MODE_ENABLED off by default
        # in tests) -- Join Our Network only appears when the hub's
        # network-join form is actually turned on, bringing it to 25.
        self.assertEqual(total, 24)

    def test_bbs_history_card_resolves_its_slug_kwarg(self):
        """BBS History is the one tool needing a url_for() kwarg
        (site_pages.view, slug='history') -- the old flat-tuple hub.html
        pattern (borrowed from admin/hub.html) doesn't support kwargs at
        all, so this exercises the extended (endpoint, ..., kwargs)
        tuple shape that main.py's TOOLS_HUB_SECTIONS uses instead."""
        client = self._client_as(self.user_id)
        resp = client.get('/tools/content')
        self.assertEqual(resp.status_code, 200)
        self.assertIn('/page/history', resp.get_data(as_text=True))

    def test_section_titles_cards_and_destinations_in_both_languages(self):
        sections = (
            ('community', '/who/',
             ('Community', "Who's Online", 'See who is connected right now'),
             ('Comunidad', 'Quién está en línea', 'Consulta quién está conectado ahora')),
            ('directory', '/bbses/',
             ('Network Directory', 'BBS Directory', 'Browse federated/peer BBSes'),
             ('Directorio de la red', 'Directorio de BBS', 'Explora las BBS federadas y asociadas')),
            ('content', '/page/history',
             ('Content', 'BBS History', 'The story of this BBS'),
             ('Contenido', 'Historia de la BBS', 'Conoce la historia de esta BBS')),
            ('personal', '/terminal/',
             ('My Stuff', 'Web Terminal', 'Classic ANSI menus in your browser'),
             ('Mis cosas', 'Terminal web', 'Menús clásicos ANSI en el navegador')),
            ('info', '/tour',
             ('Info & Help', 'Tour', 'A brief walkthrough of the BBS'),
             ('Información y ayuda', 'Visita guiada', 'Recorre las funciones principales de la BBS')),
        )
        client = self._client_as(self.user_id)
        destinations = {}
        with patch.dict(self.app.config, WEB_TERMINAL_MODE='local'):
            for language in ('en', 'es'):
                self.assertEqual(client.post('/language', data={'language': language}).status_code, 302)
                destinations[language] = {}
                for section, href, english, spanish in sections:
                    title, card_title, description = english if language == 'en' else spanish
                    with self.subTest(section=section, language=language):
                        response = client.get(f'/tools/{section}')
                        self.assertEqual(response.status_code, 200)
                        page = BeautifulSoup(response.get_data(as_text=True), 'html.parser')
                        self.assertEqual(page.select_one('.bbs-header h1').get_text(' ', strip=True), title)
                        self.assertTrue(page.title.get_text(strip=True).startswith(f'{title} - '))
                        card = page.select_one(f'a[href="{href}"] .card')
                        self.assertIsNotNone(card)
                        self.assertEqual(card.select_one('.card-title').get_text(' ', strip=True), card_title)
                        self.assertEqual(card.select_one('.card-text').get_text(' ', strip=True), description)
                        destinations[language][section] = [
                            h.find_parent('a')['href'] for h in page.select('.card-title')
                        ]
        self.assertEqual(destinations['en'], destinations['es'])

    def test_all_tool_cards_have_spanish_text(self):
        from anetbbs.features.i18n import DEFAULT_TRANSLATIONS
        from anetbbs.web.main import TOOLS_HUB_SECTIONS

        for section in TOOLS_HUB_SECTIONS.values():
            for endpoint, *_ in section['tools']:
                for field in ('title', 'description'):
                    self.assertTrue(DEFAULT_TRANSLATIONS['es'][f'tools.entry.{endpoint}.{field}'])

    def test_spanish_keeps_login_and_feature_gates(self):
        guest = self._client_as()
        self.assertEqual(guest.post('/language', data={'language': 'es'}).status_code, 302)
        body = guest.get('/tools/community').get_data(as_text=True)
        self.assertIn('Inicia sesión para ver estas herramientas.', body)
        self.assertNotIn('card-title', body)

        client = self._client_as(self.user_id)
        self.assertEqual(client.post('/language', data={'language': 'es'}).status_code, 302)
        with patch.dict(self.app.config, WEB_TERMINAL_MODE='off'):
            personal = BeautifulSoup(client.get('/tools/personal').get_data(as_text=True), 'html.parser')
            cards = [h.get_text(' ', strip=True) for h in personal.select('.card-title')]
            self.assertNotIn('Terminal web', cards)
            self.assertIn('Postales', cards)

    def test_seeding_restores_missing_headings_but_keeps_custom_text(self):
        from anetbbs.features.i18n import seed_default_translations
        from anetbbs.models import MenuTranslation, db

        def heading(section):
            return MenuTranslation.query.filter_by(lang='es', key=f'tools.section.{section}').one()

        with self.app.app_context():
            original_directory = heading('directory').text
            original_personal = heading('personal').text
            db.session.delete(heading('directory'))
            heading('personal').text = 'Herramientas de nuestra BBS'
            db.session.commit()
        try:
            with self.app.app_context():
                seed_default_translations()
                self.assertEqual(heading('directory').text, 'Directorio de la red')
                self.assertEqual(heading('personal').text, 'Herramientas de nuestra BBS')
            client = self._client_as(self.user_id)
            self.assertEqual(client.post('/language', data={'language': 'es'}).status_code, 302)
            page = BeautifulSoup(client.get('/tools/personal').get_data(as_text=True), 'html.parser')
            self.assertEqual(page.select_one('h1').get_text(' ', strip=True), 'Herramientas de nuestra BBS')
        finally:
            with self.app.app_context():
                heading('directory').text = original_directory
                heading('personal').text = original_personal
                db.session.commit()

    def test_navbar_renders_five_category_links_not_the_old_flat_list(self):
        client = self._client_as(self.user_id)
        resp = client.get('/')
        self.assertEqual(resp.status_code, 200)
        body = resp.get_data(as_text=True)
        for section in ('community', 'directory', 'content', 'personal', 'info'):
            self.assertIn(f'/tools/{section}', body)


if __name__ == '__main__':
    unittest.main()
