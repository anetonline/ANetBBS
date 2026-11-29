"""Account mail uses the recipient's language, DB overrides and safe HTML.

Only a temporary translation table and a mocked delivery boundary are used.
No SMTP connection, account mutation or source-tree runtime data is involved.
"""
from types import SimpleNamespace
from unittest.mock import Mock

from bs4 import BeautifulSoup
from flask import Flask, session
from flask_login import LoginManager
import pytest
from sqlalchemy import event

from anetbbs import mailer
from anetbbs.features.i18n import seed_default_translations, translate
from anetbbs.models import MenuTranslation, db


@pytest.fixture
def mail_app(tmp_path):
    app = Flask(__name__)
    app.config.update(
        SECRET_KEY='account-mail-tests',
        BBS_NAME='Example BBS',
        SQLALCHEMY_DATABASE_URI=f'sqlite:///{tmp_path / "mail.sqlite"}',
        SQLALCHEMY_TRACK_MODIFICATIONS=False,
    )
    db.init_app(app)
    LoginManager(app).user_loader(lambda _uid: None)
    with app.app_context():
        MenuTranslation.__table__.create(db.engine)
        seed_default_translations()
        yield app
        db.session.remove()
        db.engine.dispose()


@pytest.fixture
def delivery(monkeypatch):
    send = Mock(return_value=(True, ''))
    monkeypatch.setattr(mailer, 'send_email', send)
    return send


SENDERS = [
    (mailer.send_verification_email, 'verify', 'Verify your email',
     'Confirma tu correo electrónico', '24 hours', '24 horas'),
    (mailer.send_password_reset_email, 'reset', 'Password reset',
     'Restablece tu contraseña', '2 hours', '2 horas'),
]
LINK = 'https://bbs.example.test/auth/link?token=opaque&next=%2F'


@pytest.mark.parametrize('sender,kind,english,spanish,en_expiry,es_expiry', SENDERS)
@pytest.mark.parametrize('language', ['es', 'en', None, 'unavailable-language'])
def test_recipient_language_without_request(
        mail_app, delivery, sender, kind, english, spanish, en_expiry, es_expiry,
        language):
    user = SimpleNamespace(username='Ana', email='ana@example.test', language=language)
    assert sender(user, LINK) == (True, '')
    address, subject, plain, html = delivery.call_args.args
    assert address == user.email
    assert subject == f'{spanish if language == "es" else english} — Example BBS'
    assert (es_expiry if language == 'es' else en_expiry) in plain
    assert ('Hola, Ana:' if language == 'es' else 'Hi Ana,') in plain
    assert LINK in plain
    page = BeautifulSoup(html, 'html.parser')
    assert page.a['href'] == LINK
    assert page.a.get_text() == LINK
    assert (es_expiry if language == 'es' else en_expiry) in page.get_text()


@pytest.mark.parametrize('visitor,recipient,expected', [
    ('en', 'es', 'Confirma tu correo electrónico'),
    ('es', 'en', 'Verify your email'),
])
def test_recipient_language_overrides_request_language(
        mail_app, delivery, visitor, recipient, expected):
    user = SimpleNamespace(username='Ana', email='ana@example.test', language=recipient)
    with mail_app.test_request_context('/'):
        session['language'] = visitor
        mailer.send_verification_email(user, LINK)
        assert delivery.call_args.args[1].startswith(expected)
        assert session['language'] == visitor


def test_legacy_user_without_language_falls_back_to_english(mail_app, delivery):
    user = SimpleNamespace(username='Ana', email='ana@example.test')
    mailer.send_verification_email(user, LINK)
    assert delivery.call_args.args[1] == 'Verify your email — Example BBS'


def test_missing_key_and_malformed_override_fall_back_independently(mail_app, delivery):
    MenuTranslation.query.filter_by(lang='es', key='mail.verify.subject').delete()
    MenuTranslation.query.filter_by(lang='es', key='mail.verify.intro').one().text = (
        'Broken placeholder {missing}')
    db.session.commit()
    user = SimpleNamespace(username='Ana', email='ana@example.test', language='es')
    mailer.send_verification_email(user, LINK)
    _, subject, plain, _ = delivery.call_args.args
    assert subject == 'Verify your email — Example BBS'
    assert 'Thanks for registering at Example BBS!' in plain
    assert 'Hola, Ana:' in plain
    assert '{missing}' not in plain


def test_custom_language_works_without_a_bundled_catalogue(mail_app, delivery):
    db.session.add(MenuTranslation(lang='de', key='mail.reset.subject',
                                   text='Passwort zurücksetzen — {bbs}'))
    db.session.commit()
    user = SimpleNamespace(username='Ana', email='ana@example.test', language='de')
    mailer.send_password_reset_email(user, LINK)
    _, subject, plain, _ = delivery.call_args.args
    assert subject == 'Passwort zurücksetzen — Example BBS'
    assert 'Click the link below to set a new password:' in plain


@pytest.mark.parametrize('sender,kind', [(row[0], row[1]) for row in SENDERS])
def test_plaintext_values_are_preserved_and_html_is_escaped(
        mail_app, delivery, sender, kind):
    mail_app.config['BBS_NAME'] = '<img src=x onerror=alert(1)> & "BBS"'
    user = SimpleNamespace(username='<script>alert(1)</script> & Ana',
                           email='ana@example.test', language='es')
    link = 'https://bbs.example.test/auth/link?token=a&x=" onclick="alert(1)'
    MenuTranslation.query.filter_by(lang='es', key=f'mail.{kind}.action').one().text = (
        '<b>Custom action</b>')
    db.session.commit()
    sender(user, link)
    _, subject, plain, html = delivery.call_args.args
    assert user.username in plain and mail_app.config['BBS_NAME'] in plain
    assert mail_app.config['BBS_NAME'] in subject and link in plain
    page = BeautifulSoup(html, 'html.parser')
    assert page.find(['script', 'img', 'b']) is None
    assert user.username in page.get_text()
    assert '<b>Custom action</b>' in page.get_text()
    assert page.a['href'] == link
    assert page.a.get('onclick') is None


def test_reseeding_preserves_sysop_override_and_other_languages(mail_app, delivery):
    row = MenuTranslation.query.filter_by(lang='es', key='mail.greeting').one()
    row.text = 'Bienvenido a nuestra comunidad, {name}.'
    db.session.add(MenuTranslation(lang='de', key='mail.greeting', text='Hallo {name}!'))
    db.session.commit()
    count = MenuTranslation.query.count()
    seed_default_translations()
    seed_default_translations()
    assert MenuTranslation.query.count() == count
    assert MenuTranslation.query.filter_by(lang='de', key='mail.greeting').one().text == (
        'Hallo {name}!')
    user = SimpleNamespace(username='Ana', email='ana@example.test', language='es')
    mailer.send_verification_email(user, LINK)
    assert 'Bienvenido a nuestra comunidad, Ana.' in delivery.call_args.args[2]


@pytest.mark.parametrize('language,expected_queries', [('es', 1), ('en', 0)])
def test_request_catalogue_cache_and_english_no_query(
        mail_app, delivery, language, expected_queries):
    queries = []

    def record(_conn, _cursor, statement, *_args):
        queries.append(statement)

    engine = db.engine
    event.listen(engine, 'before_cursor_execute', record)
    try:
        user = SimpleNamespace(username='Ana', email='ana@example.test', language=language)
        with mail_app.test_request_context('/'):
            mailer.send_verification_email(user, LINK)
            mailer.send_password_reset_email(user, LINK)
        assert len(queries) == expected_queries
    finally:
        event.remove(engine, 'before_cursor_execute', record)


@pytest.mark.parametrize('sender,kind', [(row[0], row[1]) for row in SENDERS])
def test_delivery_failure_is_propagated(mail_app, delivery, sender, kind):
    delivery.return_value = (False, 'relay unavailable')
    user = SimpleNamespace(username='Ana', email='ana@example.test', language='es')
    assert sender(user, LINK) == (False, 'relay unavailable')


def test_explicit_language_without_any_context_keeps_source_fallback():
    assert translate('mail.greeting', 'Hi {name},', _language='es', name='Ana') == 'Hi Ana,'
