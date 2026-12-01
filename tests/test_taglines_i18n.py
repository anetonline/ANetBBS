"""Stock tagline localization without changing stored source or old messages.

All fixtures, accounts and messages are synthetic. HTTP cases authenticate a
normal verified account and submit the real forms with CSRF enabled. No mail,
federation, terminal listener or external service is started in testing mode.
"""
from html.parser import HTMLParser
import os
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

import anetbbs.config as cfg_mod


class _Forms(HTMLParser):
    def __init__(self, html):
        super().__init__(convert_charrefs=True)
        self.forms = {}
        self.options = {}
        self._form = None
        self._select = None
        self._option = None
        self.feed(html)

    def handle_starttag(self, tag, attrs):
        attrs = dict(attrs)
        if tag == 'form':
            self._form = self.forms.setdefault(attrs.get('action'), {})
        elif tag == 'input' and self._form is not None:
            self._form[attrs.get('name')] = attrs.get('value', '')
        elif tag == 'select':
            self._select = attrs.get('name')
        elif tag == 'option' and self._select is not None:
            self._option = [attrs.get('value', ''), '']

    def handle_data(self, text):
        if self._option is not None:
            self._option[1] += text

    def handle_endtag(self, tag):
        if tag == 'form':
            self._form = None
        elif tag == 'option' and self._option is not None:
            self.options.setdefault(self._select, []).append(tuple(self._option))
            self._option = None
        elif tag == 'select':
            self._select = None


class _PostBody(HTMLParser):
    def __init__(self, html):
        super().__init__(convert_charrefs=True)
        self.text = ''
        self._depth = 0
        self.feed(html)

    def handle_starttag(self, tag, attrs):
        if tag == 'br' and self._depth:
            self.text += '\n'
        if tag == 'div':
            if self._depth:
                self._depth += 1
            elif dict(attrs).get('id') == 'postBodyPlain':
                self._depth = 1

    def handle_endtag(self, tag):
        if tag == 'div' and self._depth:
            self._depth -= 1

    def handle_data(self, text):
        if self._depth:
            self.text += text


class StockTaglineCatalogueTests(unittest.TestCase):
    def test_every_stock_phrase_has_a_bounded_spanish_translation(self):
        from anetbbs.features.tagline_catalogue import (
            SPANISH_TAGLINES, STOCK_TAGLINE_KEYS,
        )
        from anetbbs.features.i18n import DEFAULT_TRANSLATIONS
        source = Path(__file__).resolve().parents[1] / 'anetbbs/data/default_taglines.txt'
        english = [line.strip() for line in source.read_text(encoding='utf-8').splitlines()
                   if line.strip() and not line.startswith('#')]
        self.assertEqual(len(english), 215)
        self.assertEqual(len(set(english)), len(english))
        self.assertEqual(set(SPANISH_TAGLINES), set(english))
        self.assertEqual(set(STOCK_TAGLINE_KEYS), set(english))
        self.assertEqual(len(set(STOCK_TAGLINE_KEYS.values())), len(english))
        for original in english:
            with self.subTest(original=original):
                translated = SPANISH_TAGLINES[original]
                self.assertIsInstance(translated, str)
                self.assertTrue(translated.strip())
                self.assertNotEqual(translated, original)
                self.assertLessEqual(len(translated), 200)
                self.assertEqual(translated.encode('utf-8').decode('utf-8'), translated)
                # The stock catalogue must not produce replacement characters in
                # the DOS/ANSI terminal's CP437 encoding either.
                self.assertEqual(translated.encode('cp437').decode('cp437'), translated)
                self.assertEqual(
                    DEFAULT_TRANSLATIONS['es'][STOCK_TAGLINE_KEYS[original]], translated)


class TaglineLocalizationTests(unittest.TestCase):
    """The same shared catalogue is used for display and stored composition."""

    @classmethod
    def setUpClass(cls):
        cls._tmp = tempfile.TemporaryDirectory(prefix='anetbbs-taglines-i18n-')
        root = Path(cls._tmp.name)
        data = root / 'data'
        data.mkdir()
        cls._env_patch = patch.dict(os.environ, {'FLASK_ENV': 'testing'})
        cls._env_patch.start()
        cls._cfg_patch = patch.multiple(
            cfg_mod.TestingConfig,
            # These tests cover localized composition and row preservation,
            # not disk durability/migration. A dedicated SQLite memory database
            # also avoids unrelated module-global engines retaining a Windows
            # file handle after the fixture's own engine has been disposed.
            SQLALCHEMY_DATABASE_URI='sqlite:///:memory:',
            INSTALL_DIR=str(root), DATA_DIR=str(data), LOG_FILE=str(root / 'bbs.log'),
            DOWNLOADS_DIR=str(data / 'releases'),
            FILE_BULLETINS_DIR=str(data / 'bulletins'),
            ANSI_EDITOR_BROWSE_DIRS='text:' + str(data / 'text'),
            TDF_FONTS_DIR=str(data / 'tdf-fonts'), UPLOADS_DIR=str(data / 'uploads'),
            AVATARS_DIR=str(data / 'avatars'), NETWORK_JOIN_DIR=str(data / 'network_join'),
            GAMES_DATA_DIR=str(data / 'games'), ECHOMAIL_DATA_DIR=str(data / 'echomail'),
        )
        cls._cfg_patch.start()
        from anetbbs.web_app import create_app
        cls.app = create_app('testing')
        cls.app.config.update(TESTING=True, WTF_CSRF_ENABLED=True,
                              SECRET_KEY='synthetic-tagline-test-secret',
                              SESSION_COOKIE_SECURE=False,
                              FILE_UPLOADS_ENABLED=False,
                              PASSWORD_RECOVERY_ENABLED=False)

    @classmethod
    def tearDownClass(cls):
        import logging
        from anetbbs.models import db
        with cls.app.app_context():
            db.session.remove()
            db.engine.dispose()
        # _configure_logging shares the app's file handler with the root
        # logger. Release only this fixture's owned file before Windows
        # removes its temporary directory; never hide a cleanup failure.
        loggers = (cls.app.logger, logging.getLogger())
        owned = {handler for logger in loggers for handler in logger.handlers
                 if getattr(handler, 'baseFilename', None)
                 and Path(handler.baseFilename).resolve().is_relative_to(Path(cls._tmp.name).resolve())}
        for logger in loggers:
            for handler in owned:
                logger.removeHandler(handler)
        for handler in owned:
            handler.close()
        cls._cfg_patch.stop()
        cls._env_patch.stop()
        cls._tmp.cleanup()

    def setUp(self):
        from anetbbs.features import rate_limit
        from anetbbs.features.i18n import seed_default_translations
        from anetbbs.features.tagline_catalogue import SPANISH_TAGLINES
        from anetbbs.models import db, User, Board, Post, Tagline
        rate_limit._buckets.clear()
        self.stock = list(SPANISH_TAGLINES)[0]
        self.other_stock = list(SPANISH_TAGLINES)[1]
        self.disabled_stock = list(SPANISH_TAGLINES)[2]
        self.spanish = SPANISH_TAGLINES[self.stock]
        self.custom = 'Coletilla propia del SysOp: ping, café y ñ.'
        self.historic = 'Previously published body.\n\n-- \n' + self.stock + '\n'
        with self.app.app_context():
            db.session.remove()
            db.drop_all()
            db.create_all()
            seed_default_translations()
            user = User(username='normal_taglines', email='normal@example.invalid',
                        is_admin=False, is_active=True, is_locked=False,
                        is_verified=True, access_level=10, language='es')
            user.set_password('Synthetic-password-42')
            board = Board(name='Synthetic normal board', is_active=True,
                          min_access_level=10, min_write_level=10)
            rows = [Tagline(text=self.stock, is_active=True),
                    Tagline(text=self.other_stock, is_active=True),
                    Tagline(text=self.custom, is_active=True),
                    Tagline(text=self.disabled_stock, is_active=False)]
            db.session.add_all([user, board] + rows)
            db.session.flush()
            post = Post(board_id=board.id, author_id=user.id,
                        subject='Previously published', content=self.historic)
            db.session.add(post)
            db.session.commit()
            self.user_id, self.board_id, self.root_id = user.id, board.id, post.id
            self.stock_id, self.other_id, self.custom_id, self.disabled_id = [r.id for r in rows]
        self.client = self.app.test_client()

    def tearDown(self):
        from anetbbs.models import db
        with self.app.app_context():
            db.session.remove()

    def _html(self, path):
        response = self.client.get(path)
        self.assertEqual(response.status_code, 200, path)
        text = response.get_data(as_text=True)
        response.close()
        return text

    def _token(self, path, action):
        form = _Forms(self._html(path)).forms[action]
        token = form.get('csrf_token')
        self.assertTrue(token, (path, action))
        return token

    def _login(self):
        response = self.client.post('/auth/login', data={
            'username': 'normal_taglines', 'password': 'Synthetic-password-42',
            'csrf_token': self._token('/auth/login', '/auth/login'),
        })
        self.assertEqual(response.status_code, 302)
        response.close()
        from anetbbs.models import db, User
        with self.app.app_context():
            user = db.session.get(User, self.user_id)
            self.assertFalse(user.is_admin)
            self.assertEqual(user.access_level, 10)

    def _language(self, language):
        path = f'/boards/{self.board_id}/new'
        response = self.client.post('/language', data={
            'language': language, 'return_to': path,
            'csrf_token': self._token(path, '/language'),
        })
        self.assertEqual(response.status_code, 302)
        self.assertEqual(response.headers['Location'], path)
        response.close()
        from anetbbs.models import db, User
        with self.app.app_context():
            self.assertEqual(db.session.get(User, self.user_id).language, language)

    def _compose(self, *, reply=False, tagline=None, body='A synthetic message body.'):
        if reply:
            action = f'/boards/post/{self.root_id}/reply'
            get_path = f'/boards/post/{self.root_id}'
        else:
            action = get_path = f'/boards/{self.board_id}/new'
        response = self.client.post(action, data={
            'subject': 'New synthetic topic', 'content': body,
            'tagline_id': '' if tagline is None else str(tagline),
            'csrf_token': self._token(get_path, action),
        })
        self.assertEqual(response.status_code, 302, response.get_data(as_text=True))
        response.close()
        from anetbbs.models import Post
        with self.app.app_context():
            post = Post.query.filter(Post.id != self.root_id).order_by(Post.id.desc()).first()
            self.assertIsNotNone(post)
            self.assertEqual(post.author_id, self.user_id)
            self.assertEqual(post.parent_id, self.root_id if reply else None)
            return post.content

    def test_source_rows_and_default_english_are_unchanged(self):
        from anetbbs.models import db, Tagline, get_active_tagline_choices
        with self.app.app_context():
            self.assertEqual(db.session.get(Tagline, self.stock_id).text, self.stock)
            self.assertEqual(db.session.get(Tagline, self.stock_id).localized_text('en'), self.stock)
            self.assertEqual(dict(get_active_tagline_choices('en'))[self.stock_id], self.stock)
            self.assertEqual(dict(get_active_tagline_choices())[self.stock_id], self.stock)

    def test_spanish_choices_and_pure_model_lookup_agree(self):
        from anetbbs.models import db, Tagline, get_active_tagline_choices
        with self.app.app_context():
            self.assertEqual(db.session.get(Tagline, self.stock_id).localized_text('es'), self.spanish)
            self.assertEqual(dict(get_active_tagline_choices('es'))[self.stock_id], self.spanish)
            self.assertEqual(db.session.get(Tagline, self.stock_id).text, self.stock)

    def test_unknown_language_and_missing_translation_fall_back_to_english(self):
        from anetbbs.features.tagline_catalogue import STOCK_TAGLINE_KEYS
        from anetbbs.models import db, Tagline, MenuTranslation, get_active_tagline_choices
        with self.app.app_context():
            row = db.session.get(Tagline, self.stock_id)
            self.assertEqual(row.localized_text('untranslated-language'), self.stock)
            self.assertEqual(dict(get_active_tagline_choices('untranslated-language'))[row.id], self.stock)
            MenuTranslation.query.filter_by(lang='es', key=STOCK_TAGLINE_KEYS[self.stock]).delete()
            db.session.commit()
            self.assertEqual(row.localized_text('es'), self.stock)
            self.assertEqual(dict(get_active_tagline_choices('es'))[row.id], self.stock)

    def test_sysop_translation_override_survives_reseeding(self):
        from anetbbs.features.i18n import seed_default_translations
        from anetbbs.features.tagline_catalogue import STOCK_TAGLINE_KEYS
        from anetbbs.models import db, Tagline, MenuTranslation, get_active_tagline_choices
        with self.app.app_context():
            translated = MenuTranslation.query.filter_by(
                lang='es', key=STOCK_TAGLINE_KEYS[self.stock]).one()
            translated.text = 'Mi versión española elegida por el SysOp.'
            db.session.commit()
            seed_default_translations()
            self.assertEqual(db.session.get(Tagline, self.stock_id).localized_text('es'), translated.text)
            self.assertEqual(dict(get_active_tagline_choices('es'))[self.stock_id], translated.text)
            self.assertEqual(db.session.get(Tagline, self.stock_id).text, self.stock)

    def test_custom_and_sysop_edited_stock_text_are_not_translated(self):
        from anetbbs.models import db, Tagline, get_active_tagline_choices
        with self.app.app_context():
            stock = db.session.get(Tagline, self.stock_id)
            stock.text = 'My deliberately edited stock line, by the SysOp.'
            db.session.commit()
            for language in ('es', 'en', 'fr'):
                with self.subTest(language=language):
                    choices = dict(get_active_tagline_choices(language))
                    self.assertEqual(choices[self.custom_id], self.custom)
                    self.assertEqual(choices[self.stock_id], stock.text)
                    self.assertEqual(db.session.get(Tagline, self.custom_id).localized_text(language), self.custom)

    def test_duplicate_stock_rows_keep_ids_and_disabled_rows_stay_hidden(self):
        from anetbbs.models import db, Tagline, get_active_tagline_choices
        with self.app.app_context():
            duplicate = Tagline(text=self.stock, is_active=True)
            db.session.add(duplicate)
            db.session.commit()
            choices = get_active_tagline_choices('es')
            self.assertEqual(len(choices), 4)
            self.assertEqual(dict(choices)[duplicate.id], self.spanish)
            self.assertEqual(dict(choices)[self.stock_id], self.spanish)
            self.assertNotIn(self.disabled_id, dict(choices))

    def test_random_helper_uses_selected_language_and_only_active_rows(self):
        from anetbbs.models import db, Tagline, get_random_tagline
        with self.app.app_context():
            Tagline.query.filter(Tagline.id != self.stock_id).update({'is_active': False})
            db.session.commit()
            self.assertEqual(get_random_tagline('es'), self.spanish)
            self.assertEqual(get_random_tagline('en'), self.stock)
            self.assertEqual(db.session.get(Tagline, self.stock_id).text, self.stock)
            db.session.get(Tagline, self.stock_id).is_active = False
            db.session.commit()
            self.assertIsNone(get_random_tagline('es'))

    def test_normal_user_sees_spanish_picker_on_topic_and_reply_forms(self):
        self._login()
        for path in (f'/boards/{self.board_id}/new', f'/boards/post/{self.root_id}'):
            with self.subTest(path=path):
                options = dict(_Forms(self._html(path)).options['tagline_id'])
                self.assertEqual(options[str(self.stock_id)], self.spanish)
                self.assertEqual(options[str(self.custom_id)], self.custom)
                self.assertNotIn(str(self.disabled_id), options)

    def test_normal_user_can_switch_es_en_and_back_using_language_form(self):
        self._login()
        path = f'/boards/{self.board_id}/new'
        for language, expected in (('en', self.stock), ('es', self.spanish), ('en', self.stock)):
            with self.subTest(language=language):
                self._language(language)
                options = dict(_Forms(self._html(path)).options['tagline_id'])
                self.assertEqual(options[str(self.stock_id)], expected)
                self.assertEqual(options[str(self.custom_id)], self.custom)

    def test_topic_and_reply_store_the_spanish_choice(self):
        self._login()
        for reply in (False, True):
            with self.subTest(reply=reply):
                result = self._compose(reply=reply, tagline=self.stock_id)
                self.assertEqual(result, 'A synthetic message body.\n\n-- \n' + self.spanish + '\n')
                self.assertNotIn(self.stock, result)

    def test_topic_and_reply_store_english_after_language_switch(self):
        self._login()
        self._language('en')
        for reply in (False, True):
            with self.subTest(reply=reply):
                result = self._compose(reply=reply, tagline=self.stock_id)
                self.assertEqual(result, 'A synthetic message body.\n\n-- \n' + self.stock + '\n')

    def test_topic_and_reply_without_tagline_leave_body_unchanged(self):
        self._login()
        for language in ('es', 'en'):
            self._language(language)
            for reply in (False, True):
                with self.subTest(language=language, reply=reply):
                    self.assertEqual(self._compose(reply=reply), 'A synthetic message body.')

    def test_custom_choice_is_stored_verbatim_in_both_languages(self):
        self._login()
        for language in ('es', 'en'):
            self._language(language)
            for reply in (False, True):
                with self.subTest(language=language, reply=reply):
                    self.assertEqual(
                        self._compose(reply=reply, tagline=self.custom_id),
                        'A synthetic message body.\n\n-- \n' + self.custom + '\n')

    def test_sysop_override_shown_in_picker_is_the_text_that_gets_stored(self):
        from anetbbs.features.tagline_catalogue import STOCK_TAGLINE_KEYS
        from anetbbs.models import db, MenuTranslation
        override = 'La traducción personalizada manda.'
        with self.app.app_context():
            MenuTranslation.query.filter_by(lang='es', key=STOCK_TAGLINE_KEYS[self.stock]).one().text = override
            db.session.commit()
        self._login()
        options = dict(_Forms(self._html(f'/boards/{self.board_id}/new')).options['tagline_id'])
        self.assertEqual(options[str(self.stock_id)], override)
        self.assertEqual(self._compose(tagline=self.stock_id), 'A synthetic message body.\n\n-- \n' + override + '\n')

    def test_disabled_or_missing_choice_is_not_appended(self):
        self._login()
        for tagline in (self.disabled_id, 999999):
            for reply in (False, True):
                with self.subTest(tagline=tagline, reply=reply):
                    self.assertEqual(self._compose(reply=reply, tagline=tagline), 'A synthetic message body.')

    def test_csrf_is_required_for_topic_reply_and_language_change(self):
        self._login()
        from anetbbs.models import Post, User, db
        with self.app.app_context():
            original_count = Post.query.count()
        for path in (f'/boards/{self.board_id}/new', f'/boards/post/{self.root_id}/reply', '/language'):
            with self.subTest(path=path):
                response = self.client.post(path, data={
                    'subject': 'Must not land', 'content': 'This request lacks its real CSRF token.',
                    'tagline_id': str(self.stock_id), 'language': 'en',
                })
                self.assertEqual(response.status_code, 400)
                response.close()
        with self.app.app_context():
            self.assertEqual(Post.query.count(), original_count)
            self.assertEqual(db.session.get(User, self.user_id).language, 'es')

    def test_old_published_text_is_neither_translated_nor_rewritten(self):
        self._login()
        from anetbbs.models import db, Post
        for language in ('es', 'en', 'es'):
            with self.subTest(language=language):
                self._language(language)
                html = self._html(f'/boards/post/{self.root_id}')
                self.assertEqual(_PostBody(html).text, self.historic)
                with self.app.app_context():
                    self.assertEqual(db.session.get(Post, self.root_id).content, self.historic)


if __name__ == '__main__':
    unittest.main()
