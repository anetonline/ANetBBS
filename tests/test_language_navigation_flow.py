"""HTTP acceptance for the navigation language menu using real CSRF.

Synthetic existing normal accounts, SQLite in memory and owned temporary
runtime paths only. Testing mode prevents background listeners and pollers.
Account preference continues to win over an anonymous visitor's preference.
"""
from html.parser import HTMLParser
import logging
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch
from urllib.parse import urlencode

import anetbbs.config as cfg_mod


class _Page(HTMLParser):
    def __init__(self, html):
        super().__init__(convert_charrefs=True)
        self.language = None
        self.forms = {}
        self._form = None
        self.feed(html)

    def handle_starttag(self, tag, attrs):
        attrs = dict(attrs)
        if tag == 'html':
            self.language = attrs.get('lang')
        elif tag == 'form':
            self._form = self.forms.setdefault(
                attrs.get('action'), {'inputs': {}, 'buttons': []})
        elif tag == 'input' and self._form is not None:
            self._form['inputs'][attrs.get('name')] = attrs.get('value', '')
        elif tag == 'button' and self._form is not None:
            self._form['buttons'].append(attrs)

    def handle_endtag(self, tag):
        if tag == 'form':
            self._form = None

    @property
    def selected_language(self):
        return [button.get('value') for button in self.forms['/language']['buttons']
                if button.get('name') == 'language'
                and button.get('aria-current') == 'true']


_MISSING = object()


class LanguageNavigationFlowTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls._tmp = tempfile.TemporaryDirectory(prefix='anetbbs-language-navigation-')
        root = Path(cls._tmp.name)
        data = root / 'data'
        data.mkdir()
        cls._config = patch.multiple(
            cfg_mod.TestingConfig,
            SQLALCHEMY_DATABASE_URI='sqlite:///:memory:',
            INSTALL_DIR=str(root), DATA_DIR=str(data), LOG_FILE=str(root / 'bbs.log'),
            DOWNLOADS_DIR=str(data / 'releases'),
            FILE_BULLETINS_DIR=str(data / 'bulletins'),
            ANSI_EDITOR_BROWSE_DIRS='text:' + str(data / 'text'),
            TDF_FONTS_DIR=str(data / 'tdf-fonts'), UPLOADS_DIR=str(data / 'uploads'),
            AVATARS_DIR=str(data / 'avatars'), NETWORK_JOIN_DIR=str(data / 'network_join'),
            GAMES_DATA_DIR=str(data / 'games'), ECHOMAIL_DATA_DIR=str(data / 'echomail'),
        )
        cls._config.start()
        from anetbbs.web_app import create_app
        cls.app = create_app('testing')
        cls.app.config.update(TESTING=True, WTF_CSRF_ENABLED=True,
                              SECRET_KEY='synthetic-language-navigation-secret',
                              SESSION_COOKIE_SECURE=False,
                              FILE_UPLOADS_ENABLED=False,
                              PASSWORD_RECOVERY_ENABLED=False)

    @classmethod
    def tearDownClass(cls):
        from anetbbs.models import db
        with cls.app.app_context():
            db.session.remove()
            db.engine.dispose()
        # The app shares its file handler with the root logger. Close only
        # handlers that belong to this temporary runtime before cleanup.
        loggers = (cls.app.logger, logging.getLogger())
        owned = {handler for logger in loggers for handler in logger.handlers
                 if getattr(handler, 'baseFilename', None)
                 and Path(handler.baseFilename).resolve().is_relative_to(Path(cls._tmp.name).resolve())}
        for logger in loggers:
            for handler in owned:
                logger.removeHandler(handler)
        for handler in owned:
            handler.close()
        cls._config.stop()
        cls._tmp.cleanup()

    def setUp(self):
        from anetbbs.features import rate_limit
        from anetbbs.models import db, User, Board, Post
        rate_limit._buckets.clear()
        with self.app.app_context():
            db.session.remove()
            db.drop_all()
            db.create_all()
            self.ids = {}
            for language in ('es', 'en'):
                user = User(username='normal_' + language,
                            email=language + '@example.invalid',
                            is_admin=False, is_active=True, is_locked=False,
                            is_verified=True, access_level=10, language=language)
                user.set_password('Synthetic-password-42')
                db.session.add(user)
                db.session.flush()
                self.ids[language] = user.id
            board = Board(name='Synthetic language navigation', is_active=True,
                          min_access_level=10, min_write_level=10)
            db.session.add(board)
            db.session.flush()
            post = Post(board_id=board.id, author_id=self.ids['es'],
                        subject='Synthetic destination', content='An existing synthetic topic.')
            db.session.add(post)
            db.session.commit()
            self.post_path = f'/boards/post/{post.id}'
        self.target = self.post_path + '?from=irc&view=compact'
        self.client = self.app.test_client()

    def tearDown(self):
        from anetbbs.models import db
        with self.app.app_context():
            db.session.remove()

    def _page(self, path, *, status=200, client=None):
        response = (client or self.client).get(path)
        try:
            self.assertEqual(response.status_code, status, path)
            return _Page(response.get_data(as_text=True))
        finally:
            response.close()

    def _csrf(self, path='/?from=language-menu', action='/language', *, client=None):
        form = self._page(path, client=client).forms[action]
        token = form['inputs'].get('csrf_token')
        self.assertTrue(token, (path, action))
        return token

    def _set_language(self, language, *, target='/?from=language-menu', token=_MISSING):
        data = {'return_to': target}
        if language is not _MISSING:
            data['language'] = language
        if token is _MISSING:
            data['csrf_token'] = self._csrf()
        elif token is not None:
            data['csrf_token'] = token
        return self.client.post('/language', data=data)

    def _login(self, language='es', *, target=None, expected=None, client=None):
        client = client or self.client
        target = self.target if target is None else target
        path = '/auth/login?' + urlencode({'next': target})
        form = self._page(path, client=client).forms['/auth/login']['inputs']
        self.assertTrue(form.get('csrf_token'))
        self.assertEqual(form.get('next'), target)
        data = {key: value for key, value in form.items() if key in ('csrf_token', 'next')}
        data.update(username='normal_' + language, password='Synthetic-password-42')
        response = client.post('/auth/login', data=data)
        try:
            self.assertEqual(response.status_code, 302)
            self.assertEqual(response.headers['Location'], target if expected is None else expected)
        finally:
            response.close()

    def _account_language(self, language):
        from anetbbs.models import db, User
        with self.app.app_context():
            user = db.session.get(User, self.ids[language])
            self.assertFalse(user.is_admin)
            self.assertEqual(user.access_level, 10)
            return user.language

    def test_anonymous_es_en_menu_keeps_internal_path_and_query(self):
        login = '/auth/login?' + urlencode({'next': self.target})
        for language in ('es', 'en', 'es'):
            with self.subTest(language=language):
                page = self._page(login)
                menu = page.forms['/language']['inputs']
                self.assertEqual(menu['return_to'], login)
                response = self.client.post('/language', data={
                    'language': language, 'return_to': menu['return_to'],
                    'csrf_token': menu['csrf_token'],
                })
                try:
                    self.assertEqual(response.status_code, 302)
                    self.assertEqual(response.headers['Location'], login)
                finally:
                    response.close()
                page = self._page(login)
                self.assertEqual(page.language, language)
                self.assertEqual(page.selected_language, [language])
                self.assertEqual(page.forms['/auth/login']['inputs']['next'], self.target)

    def test_anonymous_language_change_does_not_grant_board_access(self):
        page = self._page(self.target, status=403)
        form = page.forms['/language']['inputs']
        self.assertEqual(form['return_to'], self.target)
        response = self.client.post('/language', data={
            'language': 'es', 'return_to': form['return_to'], 'csrf_token': form['csrf_token'],
        })
        try:
            self.assertEqual(response.status_code, 302)
            self.assertEqual(response.headers['Location'], self.target)
        finally:
            response.close()
        self.assertEqual(self._page(self.target, status=403).language, 'es')
        with self.client.session_transaction() as session:
            self.assertNotIn('_user_id', session)

    def test_account_preference_wins_over_anonymous_selection_at_login(self):
        for anonymous_language, account_language in (('es', 'en'), ('en', 'es')):
            with self.subTest(anonymous=anonymous_language, account=account_language):
                self.client = self.app.test_client()
                response = self._set_language(anonymous_language)
                self.assertEqual(response.status_code, 302)
                response.close()
                self.assertEqual(self._page('/').language, anonymous_language)
                self._login(account_language)
                self.assertEqual(self._page(self.target).language, account_language)
                self.assertEqual(self._account_language(account_language), account_language)

    def test_language_menu_then_normal_login_reaches_original_destination(self):
        login = '/auth/login?' + urlencode({'next': self.target})
        page = self._page(login)
        menu = page.forms['/language']['inputs']
        response = self.client.post('/language', data={
            'language': 'es', 'return_to': menu['return_to'], 'csrf_token': menu['csrf_token'],
        })
        self.assertEqual(response.status_code, 302)
        response.close()
        self._login('es')
        self.assertEqual(self._page(self.target).language, 'es')
        response = self.client.get('/admin/')
        self.assertEqual(response.status_code, 403)
        response.close()

    def test_authenticated_changes_keep_identity_and_persist_account(self):
        self._login('en')
        with self.client.session_transaction() as session:
            original_user = session['_user_id']
            original_permanent = session.permanent
        for language in ('es', 'en', 'es'):
            with self.subTest(language=language):
                response = self._set_language(language, target=self.target)
                try:
                    self.assertEqual(response.status_code, 302)
                    self.assertEqual(response.headers['Location'], self.target)
                finally:
                    response.close()
                self.assertEqual(self._account_language('en'), language)
                self.assertEqual(self._page(self.target).selected_language, [language])
                with self.client.session_transaction() as session:
                    self.assertEqual(session['_user_id'], original_user)
                    self.assertEqual(session.permanent, original_permanent)
        # A new browser starts without preference/session cookies and reads
        # the changed account preference after authenticating the same user.
        fresh = self.app.test_client()
        self.assertEqual(self._page('/', client=fresh).language, 'en')
        self._login('en', client=fresh)
        self.assertEqual(self._page(self.target, client=fresh).language, 'es')

    def test_anonymous_preference_cookie_persists_without_authentication(self):
        response = self._set_language('es')
        try:
            cookie_headers = response.headers.getlist('Set-Cookie')
            language_cookie = next(value for value in cookie_headers
                                   if value.startswith('anetbbs_language='))
            self.assertIn('HttpOnly', language_cookie)
            self.assertIn('SameSite=Lax', language_cookie)
            self.assertIn('Max-Age=', language_cookie)
        finally:
            response.close()
        fresh = self.app.test_client()
        fresh.set_cookie('anetbbs_language', 'es')
        self.assertEqual(self._page('/', client=fresh).selected_language, ['es'])
        self._page(self.target, client=fresh, status=403)
        with fresh.session_transaction() as session:
            self.assertNotIn('_user_id', session)

    def test_language_route_rejects_external_or_malformed_return_targets(self):
        unsafe = ('https://evil.example/steal', '//evil.example/steal',
                  '/\\evil.example/steal', '\\evil.example', 'relative/path',
                  '/a\\b', '/ok\r\nLocation: https://evil.example/',
                  '/ok\x00bad', 'http://[malformed', 'javascript:alert(1)', '')
        for target in unsafe:
            with self.subTest(target=target):
                response = self._set_language('es', target=target)
                try:
                    self.assertEqual(response.status_code, 302)
                    self.assertEqual(response.headers['Location'], '/')
                finally:
                    response.close()

    def test_normal_login_rejects_external_next_targets(self):
        # Existing login redirect contract only; malformed control-character
        # and retry behavior predate this navigation-menu change.
        for target in ('https://evil.example/', '//evil.example/',
                       '/\\evil.example/', 'relative/path', 'javascript:alert(1)'):
            with self.subTest(target=target):
                self.client = self.app.test_client()
                self._login('es', target=target, expected='/')
                self.assertEqual(self._page('/').selected_language, ['es'])

    def test_missing_or_unrecognized_language_is_rejected_without_account_change(self):
        self._login('es')
        for language in (_MISSING, '', 'ES', 'de', '../../es'):
            with self.subTest(language=repr(language)):
                response = self._set_language(language)
                self.assertEqual(response.status_code, 400)
                response.close()
                self.assertEqual(self._account_language('es'), 'es')
                self.assertEqual(self._page(self.target).language, 'es')

    def test_existing_nonstandard_language_can_be_retained_not_newly_selected(self):
        self._login('es')
        from anetbbs.models import db, User
        with self.app.app_context():
            db.session.get(User, self.ids['es']).language = 'fr'
            db.session.commit()
        response = self._set_language('fr', target=self.target)
        self.assertEqual(response.status_code, 302)
        response.close()
        self.assertEqual(self._account_language('es'), 'fr')
        response = self._set_language('de', target=self.target)
        self.assertEqual(response.status_code, 400)
        response.close()
        self.assertEqual(self._account_language('es'), 'fr')

    def test_language_change_requires_real_csrf_and_preserves_account_on_failure(self):
        self._login('es')
        for token in (None, 'not-a-valid-csrf-token'):
            with self.subTest(token=token):
                response = self._set_language('en', token=token)
                self.assertEqual(response.status_code, 400)
                response.close()
                self.assertEqual(self._account_language('es'), 'es')
                self.assertEqual(self._page(self.target).selected_language, ['es'])

    def test_language_change_requires_post(self):
        response = self.client.get('/language?language=es&return_to=/')
        self.assertEqual(response.status_code, 405)
        response.close()
        self.assertEqual(self._page('/').selected_language, ['en'])


if __name__ == '__main__':
    unittest.main()
