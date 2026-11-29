"""Native login notices: real translations, encoding and unchanged hotkeys."""
import asyncio
from unittest.mock import AsyncMock, patch

import pytest
from sqlalchemy import event

from anetbbs.features.i18n import login_notice_translator
from anetbbs.models import PrivateMessage, InstantMessage, MenuTranslation, db
from tests import test_notification_login_popup as popup
from tests import test_msg_scan_preference as scan
from tests.test_spanish_localization import localized_app, make_user, _overrides


@pytest.mark.parametrize('language', ['en', 'es'])
@pytest.mark.parametrize('mode,encoding', [('ansi', 'utf-8'), ('ansi', 'cp437'),
                                         ('ascii', 'ascii'), ('petscii', 'ascii')])
def test_summary_preserves_counts_content_and_terminal_character_set(localized_app, make_user,
                                                                   language, mode, encoding):
    from anetbbs.core.session import BBSSession
    uid, _, _ = make_user(language, is_active=True)
    sender, _, _ = make_user('en', is_active=True)
    session = popup._FakeSession(uid)
    session.user['language'] = language
    session.term_mode = mode
    session.encoding = encoding
    with localized_app.app_context():
        db.session.add_all([
            PrivateMessage(sender_id=sender, recipient_id=uid, subject='Custom 1', body='Body'),
            PrivateMessage(sender_id=sender, recipient_id=uid, subject='Custom 2', body='Body'),
            InstantMessage(recipient_id=uid, sender_label='CustomSender', body='Custom body'),
        ])
        db.session.commit()
        result = asyncio.run(BBSSession._show_notification_summary_in_app_context(session))
    text = ''.join(session.written)
    assert result[:2] == (2, 1)
    assert '       2' in text
    assert ('TIENES NOTIFICACIONES NUEVAS' if language == 'es' else 'YOU HAVE NEW NOTIFICATIONS') in text
    assert ('mensajes privados nuevos' if language == 'es' else 'new Private Messages') in text
    assert ('mensaje instantaneo nuevo entre BBS' if language == 'es' and mode in ('ascii', 'petscii')
            else 'mensaje instantáneo nuevo entre BBS' if language == 'es'
            else 'new InterBBS IM') in text
    assert session.read_line_calls == 1
    assert '+===' not in text
    text.encode(encoding)  # No replacement characters are needed for these modes.
    assert ('▓' in text) == (mode == 'ansi')


def test_batched_sysop_lookup_is_released_before_any_terminal_wait(localized_app):
    session = popup._FakeSession(None)
    session.user['language'] = 'es'
    with _overrides(localized_app, **{'terminal.daily.notifications': 'Aviso del SysOp'}):
        with localized_app.app_context():
            engine = db.engine
            queries, checkout, checkin = [], [], []
            def query(conn, cursor, statement, parameters, context, executemany):
                if 'menu_translations' in statement:
                    queries.append(statement)
            def out(*args):
                checkout.append(1)
            def back(*args):
                checkin.append(1)
            event.listen(engine, 'before_cursor_execute', query)
            event.listen(engine, 'checkout', out)
            event.listen(engine, 'checkin', back)
            try:
                label = login_notice_translator(session)
                assert checkout == checkin == [1]
                for _ in range(20):
                    assert label('terminal.daily.notifications', 'YOU HAVE NEW NOTIFICATIONS') == 'Aviso del SysOp'
                assert len(queries) == 1
                assert checkout == checkin == [1]
            finally:
                event.remove(engine, 'before_cursor_execute', query)
                event.remove(engine, 'checkout', out)
                event.remove(engine, 'checkin', back)


def test_english_notice_lookup_is_query_free(localized_app):
    session = popup._FakeSession(None)
    session.user['language'] = 'en'
    with localized_app.app_context():
        with patch('anetbbs.features.i18n.get_translations', side_effect=AssertionError('unexpected DB query')):
            label = login_notice_translator(session)
            assert label('terminal.daily.notifications', 'YOU HAVE NEW NOTIFICATIONS') == 'YOU HAVE NEW NOTIFICATIONS'


def test_custom_language_and_missing_key_keep_source_fallback(localized_app):
    session = popup._FakeSession(None)
    session.user['language'] = 'de'
    with localized_app.app_context():
        row = MenuTranslation(lang='de', key='terminal.daily.notifications', text='Neue Nachrichten')
        db.session.add(row)
        db.session.commit()
        try:
            label = login_notice_translator(session)
            assert label('terminal.daily.notifications', 'YOU HAVE NEW NOTIFICATIONS') == 'Neue Nachrichten'
            assert label('terminal.daily.private_many', 'new Private Messages') == 'new Private Messages'
        finally:
            db.session.delete(row)
            db.session.commit()


def test_bad_placeholder_keeps_working_prompt_and_ansi_shortcuts(localized_app):
    session = popup._FakeSession(None)
    session.user['language'] = 'es'
    with _overrides(localized_app, **{'terminal.daily.scan_read': 'Error {missing}'}):
        with localized_app.app_context():
            label = login_notice_translator(session)
        text = label('terminal.daily.scan_read', 'Read now? {options} or {enter}',
                     options='\x1b[1;36m[P]\x1b[0m', enter='[Enter]')
        assert text == 'Read now? \x1b[1;36m[P]\x1b[0m or [Enter]'


@pytest.mark.parametrize('key,reader', [('p', 'list_pm_inbox'), ('i', 'list_imsg_inbox'),
                                       ('m', 'list_mail_inbox'), ('b', 'list_boards'),
                                       ('e', 'list_echo_areas')])
def test_spanish_scan_preserves_every_original_dispatch_key(localized_app, make_user, key, reader):
    from anetbbs.core.session import BBSSession
    uid, _, _ = make_user('es', is_active=True)
    session = scan._FakeSession(uid, [key], msg_scan_pref='auto')
    session.user['language'] = 'es'
    session._show_notification_summary = AsyncMock(return_value=(1, 1, 1, 1, 1, []))
    with localized_app.app_context():
        with patch('anetbbs.features.bbs_ui.BBSMenuUI.' + reader, new_callable=AsyncMock) as opened:
            asyncio.run(BBSSession._maybe_scan_new_messages(session))
            opened.assert_awaited_once()
    text = session.transcript()
    for hotkey in ('P', 'I', 'M', 'B', 'E'):
        assert '[' + hotkey + ']' in text
    assert 'Correo de Internet' in text


@pytest.mark.parametrize('mode', ['ansi', 'ascii', 'petscii'])
def test_empty_spanish_scan_keeps_the_existing_pause_policy(localized_app, make_user, mode):
    from anetbbs.core.session import BBSSession
    uid, _, _ = make_user('es', is_active=True)
    session = scan._FakeSession(uid, [''], msg_scan_pref='auto', term_mode=mode)
    session.user['language'] = 'es'
    session._show_notification_summary = AsyncMock(return_value=None)
    with localized_app.app_context():
        asyncio.run(BBSSession._maybe_scan_new_messages(session))
    assert 'No hay mensajes nuevos.' in session.transcript()
    assert session.read_line_calls == (0 if mode == 'petscii' else 1)


@pytest.mark.parametrize('kind,singular,plural', [
    ('mail', 'mensaje nuevo de correo de Internet', 'mensajes nuevos de correo de Internet'),
    ('board', 'publicación nueva en tablones', 'publicaciones nuevas en tablones'),
    ('echo', 'mensaje nuevo de echomail', 'mensajes nuevos de echomail'),
])
def test_added_count_labels_support_both_plural_forms(localized_app, kind, singular, plural):
    session = popup._FakeSession(None)
    session.user['language'] = 'es'
    with localized_app.app_context():
        label = login_notice_translator(session)
    assert label('terminal.daily.' + kind + '_one', 'missing') == singular
    assert label('terminal.daily.' + kind + '_many', 'missing') == plural
