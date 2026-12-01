"""Real terminal picker/editor paths with synthetic SQLite and byte capture.

No listener, terminal hardware, external mail or create_app() background service
is started. PETSCII cases verify its ASCII preview, not a C64 or its wire codec.
"""
import asyncio
import unittest
from unittest.mock import patch

from flask import Flask, has_app_context

from anetbbs.features.anedit import ANEdit
from anetbbs.features.bbs_ui import BBSMenuUI, _maybe_prompt_tagline
from anetbbs.features.i18n import seed_default_translations
from anetbbs.features.tagline_catalogue import SPANISH_TAGLINES, terminal_preview
from anetbbs.models import Tagline, db


STOCK = 'A 56k modem is a terrible thing to waste.'
OTHER_STOCK = 'Carrier detected. Reality optional.'
CUSTOM = 'ZZZ Coletilla propia: ¡pingüino y café!'
MODES = (
    ('ansi', 'utf-8'),
    ('ansi', 'cp437'),
    ('ascii', 'ascii'),
    ('petscii', 'cp437'),
)


class PickerSession:
    """Ordinary account; fail if a UI await retains an application context."""
    def __init__(self, *, language='es', mode='ansi', encoding='utf-8', keys=('ENTER',)):
        self.user = {'id': 42, 'username': 'ordinary_tagline_user',
                     'is_admin': False, 'access_level': 10, 'language': language}
        self.term_mode = mode
        self.encoding = encoding
        self.window_size = (80, 24)
        self._keys = list(keys)
        self.written = []
        self.await_count = 0

    async def _checkpoint(self):
        if has_app_context():
            raise AssertionError('Terminal UI must not retain an app/DB context')
        self.await_count += 1
        await asyncio.sleep(0)
        if has_app_context():
            raise AssertionError('Application context leaked across terminal I/O')

    async def write(self, text):
        await self._checkpoint()
        self.written.append(text)

    async def read_key_arrow(self):
        await self._checkpoint()
        return self._keys.pop(0) if self._keys else 'Q'

    async def read_line(self, prompt=''):
        await self._checkpoint()
        return ''


class CapturingWriter:
    def __init__(self):
        self.frames = []
        self.drains = 0

    def write(self, data):
        if not isinstance(data, bytes):
            raise AssertionError('BBSSession.write must pass encoded bytes to its writer')
        self.frames.append(data)

    async def drain(self):
        self.drains += 1
        await asyncio.sleep(0)


class TaglineTerminalLocalizationTests(unittest.IsolatedAsyncioTestCase):
    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        cls.app = Flask('tagline-terminal-localization')
        cls.app.config.update(TESTING=True, SQLALCHEMY_DATABASE_URI='sqlite://',
                              SQLALCHEMY_TRACK_MODIFICATIONS=False)
        db.init_app(cls.app)
        with cls.app.app_context():
            db.create_all()
            seed_default_translations()

    @classmethod
    def tearDownClass(cls):
        with cls.app.app_context():
            db.session.remove()
            db.drop_all()
            db.engine.dispose()
        super().tearDownClass()

    def setUp(self):
        with self.app.app_context():
            Tagline.query.delete()
            db.session.add_all([
                Tagline(text=STOCK, is_active=True),
                Tagline(text=OTHER_STOCK, is_active=True),
                Tagline(text=CUSTOM, is_active=True),
                Tagline(text='DISABLED_LINE', is_active=False),
            ])
            db.session.commit()
            self.original_rows = [(t.id, t.text, t.is_active)
                                  for t in Tagline.query.order_by(Tagline.id).all()]

    def assert_canonical_rows_unchanged(self):
        with self.app.app_context():
            actual = [(t.id, t.text, t.is_active)
                      for t in Tagline.query.order_by(Tagline.id).all()]
        self.assertEqual(actual, self.original_rows)

    async def pick(self, session):
        self.assertFalse(has_app_context())
        with patch('anetbbs.features.bbs_ui._app', return_value=self.app):
            result = await _maybe_prompt_tagline(BBSMenuUI(session))
        self.assertFalse(has_app_context())
        return result

    async def test_real_picker_uses_account_language_in_every_preview_mode(self):
        for language in ('es', 'en'):
            for mode, encoding in MODES:
                with self.subTest(language=language, mode=mode, encoding=encoding):
                    session = PickerSession(language=language, mode=mode, encoding=encoding)
                    expected = SPANISH_TAGLINES[STOCK] if language == 'es' else STOCK
                    selected = await self.pick(session)
                    self.assertEqual(selected, expected)
                    displayed = ''.join(session.written)
                    self.assertIn(terminal_preview(expected, session), displayed)
                    self.assertNotIn('DISABLED_LINE', displayed)
                    self.assertGreater(session.await_count, 0)
                    if language == 'es':
                        self.assertIn('COLETILLA', displayed.upper())
                        self.assertIn('Intro=elegir', displayed)
                        self.assertNotIn('Pick a Tagline', displayed)
                        self.assertNotIn(STOCK, displayed)
                    else:
                        self.assertIn('PICK A TAGLINE', displayed)
                        self.assertIn('Enter=use this one', displayed)
                    self.assert_canonical_rows_unchanged()

    async def test_custom_choice_is_returned_literally_not_the_lossy_preview(self):
        for mode, encoding in MODES:
            with self.subTest(mode=mode, encoding=encoding):
                session = PickerSession(mode=mode, encoding=encoding, keys=('END', 'ENTER'))
                selected = await self.pick(session)
                self.assertEqual(selected, CUSTOM)
                self.assertIn(terminal_preview(CUSTOM, session), ''.join(session.written))
                self.assert_canonical_rows_unchanged()

    async def test_cancel_returns_none_without_changing_pool(self):
        for language in ('es', 'en'):
            with self.subTest(language=language):
                self.assertIsNone(await self.pick(PickerSession(language=language, keys=('Q',))))
                self.assert_canonical_rows_unchanged()

    async def test_empty_pool_returns_none_without_waiting_for_ui(self):
        with self.app.app_context():
            Tagline.query.delete()
            db.session.commit()
        session = PickerSession()
        self.assertIsNone(await self.pick(session))
        self.assertEqual(session.await_count, 0)
        self.assertEqual(session.written, [])

    async def test_real_anedit_appends_spanish_only_at_send(self):
        session = PickerSession(mode='ascii', encoding='ascii')
        ui = BBSMenuUI(session)
        calls = []

        async def picker():
            calls.append(1)
            return await _maybe_prompt_tagline(ui)

        editor = ANEdit(session, ['Una idea para la comunidad.'], tagline_picker=picker)
        self.assertEqual(calls, [])
        editor.done = True
        with patch('anetbbs.features.bbs_ui._app', return_value=self.app):
            result = await editor.run()
        expected = SPANISH_TAGLINES[STOCK]
        self.assertEqual(calls, [1])
        self.assertEqual(result, 'Una idea para la comunidad.\r\n\r\n-- \r\n' + expected + '\r\n')
        self.assertIn('módem', result, 'ASCII preview must not transliterate the stored body')
        self.assertNotIn(STOCK, result)
        self.assert_canonical_rows_unchanged()

    async def test_anedit_cancelled_picker_does_not_append_a_separator(self):
        session = PickerSession(keys=('Q',))
        editor = ANEdit(session, ['Mi mensaje.'],
                        tagline_picker=lambda: _maybe_prompt_tagline(BBSMenuUI(session)))
        editor.done = True
        with patch('anetbbs.features.bbs_ui._app', return_value=self.app):
            self.assertEqual(await editor.run(), 'Mi mensaje.')
        self.assert_canonical_rows_unchanged()

    def test_ascii_and_petscii_preview_is_ascii_but_does_not_change_source(self):
        source = '¡Qué pequeño! ¿Aún...? Café, niño, pingüino.'
        for mode in ('ascii', 'petscii'):
            with self.subTest(mode=mode):
                session = PickerSession(mode=mode, encoding='ascii')
                preview = terminal_preview(source, session)
                self.assertEqual(preview, '!Que pequeno! ?Aun...? Cafe, nino, pinguino.')
                self.assertEqual(preview.encode('ascii').decode('ascii'), preview)
                self.assertEqual(source, '¡Qué pequeño! ¿Aún...? Café, niño, pingüino.')

    async def test_real_session_write_roundtrips_all_stock_spanish_utf8_and_cp437(self):
        from anetbbs.core.session import BBSSession

        self.assertEqual(len(SPANISH_TAGLINES), 215)
        for encoding in ('utf-8', 'cp437'):
            writer = CapturingWriter()
            # Use the actual write() and protected drain methods. No network
            # negotiation or session/authentication service is started here.
            session = object.__new__(BBSSession)
            session.writer = writer
            session.encoding = encoding
            session._forced_term_mode = 'ansi'
            session.window_size = (80, 24)
            session.terminal_type = 'ANSI'
            session._mccp2_compressor = None
            for source, spanish in SPANISH_TAGLINES.items():
                with self.subTest(encoding=encoding, source=source):
                    preview = terminal_preview(spanish, session)
                    self.assertEqual(preview, spanish,
                                     'stock Spanish must not gain replacement question marks')
                    expected = (spanish + '\r\n').encode(encoding, errors='strict')
                    before = len(writer.frames)
                    await session.write(preview + '\r\n')
                    self.assertEqual(len(writer.frames), before + 1)
                    self.assertEqual(writer.frames[-1], expected)
                    self.assertEqual(writer.frames[-1].decode(encoding), spanish + '\r\n')
            self.assertEqual(writer.drains, 215)


if __name__ == '__main__':
    unittest.main()
