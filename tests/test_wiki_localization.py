"""Wiki UI locales must preserve content, edit gates and SysOp overrides."""
import ast
import json
from pathlib import Path
from string import Formatter
from uuid import uuid4

from bs4 import BeautifulSoup
from flask import render_template
from jinja2 import nodes
import pytest

from anetbbs.models import MenuTranslation, WikiPage, WikiRevision, db
from tests.test_spanish_localization import (
    localized_app, client, make_user, _authenticate, _language, _overrides, _post,
)


@pytest.fixture
def wiki_page(localized_app, make_user):
    def create(language='en', admin=True, locked=False):
        uid, _, _ = make_user(language, is_admin=admin, is_active=True)
        slug = 'locale-' + uuid4().hex[:12]
        with localized_app.app_context():
            page = WikiPage(slug=slug, title='Custom <Title>',
                            body='Custom **body** [[Missing Target]]',
                            is_locked=locked, updated_by_id=uid)
            db.session.add(page)
            db.session.flush()
            db.session.add_all([
                WikiRevision(page_id=page.id, rev_num=1, title=page.title,
                             body='Original body', author_id=uid,
                             edit_summary='Custom summary'),
                WikiRevision(page_id=page.id, rev_num=2, title=page.title,
                             body=page.body, author_id=uid),
            ])
            db.session.commit()
        return uid, slug
    return create


@pytest.mark.parametrize('language,nav', [('en', 'All pages'), ('es', 'Todas las páginas')])
@pytest.mark.parametrize('path', ['/', '/all', '/recent', '/search?q=Custom', '/wanted', '/orphans'])
def test_read_only_views_keep_visitor_language(client, language, nav, path):
    _language(client, language)
    response = client.get('/wiki' + path)
    assert response.status_code == 200
    soup = BeautifulSoup(response.data, 'html.parser')
    assert soup.html['lang'] == language
    assert nav in soup.select_one('.wiki-nav').get_text(' ', strip=True)


@pytest.mark.parametrize('language,history', [('en', 'History'), ('es', 'Historial')])
@pytest.mark.parametrize('suffix', ['', '/history', '/rev/1', '/diff/1/2', '/edit'])
def test_page_views_keep_account_language_and_content(client, wiki_page, language, history, suffix):
    uid, slug = wiki_page(language)
    _authenticate(client, uid)
    response = client.get('/wiki/' + slug + suffix)
    assert response.status_code == 200
    soup = BeautifulSoup(response.data, 'html.parser')
    assert soup.html['lang'] == language
    assert 'Custom <Title>' in soup.get_text(' ', strip=True)
    assert soup.find('title').get_text()  # Page titles remain escaped text.
    if suffix in ('', '/history'):
        assert history in soup.get_text(' ', strip=True)
    if suffix == '':
        assert soup.select_one('.wiki-body strong').get_text() == 'body'
    if suffix == '/edit':
        assert soup.select_one('#bodyArea').get_text() == 'Custom **body** [[Missing Target]]'


@pytest.mark.parametrize('language,label', [('en', 'Create a new wiki page'), ('es', 'Crear una página en la wiki')])
def test_new_page_form_uses_account_language(client, make_user, language, label):
    uid, _, _ = make_user(language, is_active=True)
    _authenticate(client, uid)
    response = client.get('/wiki/new')
    assert response.status_code == 200
    assert label in BeautifulSoup(response.data, 'html.parser').h1.get_text()


@pytest.mark.parametrize('language,word', [('en', 'page'), ('es', 'página')])
@pytest.mark.parametrize('count', [0, 1, 2])
def test_page_count_has_language_correct_singular_and_plural(localized_app, language, word, count):
    with localized_app.test_request_context('/wiki/'):
        from flask import session
        session['language'] = language
        html = render_template('wiki/index.html', home=None, body_html='',
                               recent=[], total=count, nav=[])
    text = BeautifulSoup(html, 'html.parser').select_one('.bbs-header p').get_text(' ', strip=True)
    expected = f'{count} {word}' + ('' if count == 1 else 's')
    assert expected in text
    if count == 1:
        assert f'1 {word}s' not in text


@pytest.mark.parametrize('language,message', [
    ('en', 'at least 2 posts and an account at least 30 days old'),
    ('es', 'al menos 2 publicaciones y una cuenta con al menos 30 días de antigüedad'),
])
@pytest.mark.parametrize('operation', ['edit', 'revert/1'])
def test_edit_and_revert_keep_reputation_gate(client, localized_app, wiki_page, monkeypatch,
                                            language, message, operation):
    uid, slug = wiki_page(language, admin=False)
    _authenticate(client, uid)
    monkeypatch.setitem(localized_app.config, 'WIKI_MIN_POSTS', 2)
    monkeypatch.setitem(localized_app.config, 'WIKI_MIN_DAYS', 30)
    response = _post(client, '/wiki/' + slug + '/' + operation,
                     {'title': 'Vandalized', 'body': 'bad'}, follow_redirects=True)
    assert message in BeautifulSoup(response.data, 'html.parser').get_text(' ', strip=True)
    with localized_app.app_context():
        assert WikiPage.query.filter_by(slug=slug).one().body == 'Custom **body** [[Missing Target]]'


@pytest.mark.parametrize('language', ['en', 'es'])
@pytest.mark.parametrize('operation', ['lock', 'delete', 'restore', 'rename'])
def test_translated_admin_actions_still_require_admin(client, wiki_page, language, operation):
    uid, slug = wiki_page(language, admin=False)
    _authenticate(client, uid)
    response = _post(client, '/wiki/' + slug + '/' + operation, {'new_slug': 'not-allowed'})
    assert response.status_code == 403


def test_locked_page_stays_locked_for_normal_user(client, localized_app, wiki_page):
    uid, slug = wiki_page('es', admin=False, locked=True)
    _authenticate(client, uid)
    response = _post(client, '/wiki/' + slug + '/edit',
                     {'title': 'Bad', 'body': 'Bad'}, follow_redirects=True)
    assert 'Solo el SysOp puede editarla' in response.get_data(as_text=True)
    with localized_app.app_context():
        assert WikiPage.query.filter_by(slug=slug).one().body == 'Custom **body** [[Missing Target]]'


def test_admin_delete_and_restore_are_translated_without_losing_content(client, localized_app, wiki_page):
    uid, slug = wiki_page('es')
    _authenticate(client, uid)
    response = _post(client, '/wiki/' + slug + '/delete', {}, follow_redirects=True)
    assert 'Se ha eliminado' in response.get_data(as_text=True)
    response = client.get('/wiki/' + slug)
    assert response.status_code == 404
    soup = BeautifulSoup(response.data, 'html.parser')
    assert 'Custom <Title>' in soup.get_text()
    assert 'Restaurar' in soup.get_text()
    response = _post(client, '/wiki/' + slug + '/restore', {}, follow_redirects=True)
    assert 'Se ha restaurado' in response.get_data(as_text=True)
    with localized_app.app_context():
        page = WikiPage.query.filter_by(slug=slug).one()
        assert not page.is_deleted
        assert page.body == 'Custom **body** [[Missing Target]]'


def test_rename_collision_has_translated_feedback(client, wiki_page):
    uid, slug = wiki_page('es')
    _, occupied = wiki_page('en')
    _authenticate(client, uid)
    response = _post(client, '/wiki/' + slug + '/rename',
                     {'new_slug': occupied}, follow_redirects=True)
    assert f'Ya existe una página en /wiki/{occupied}.' in response.get_data(as_text=True)


def test_seed_keeps_sysop_override_and_custom_language(client, localized_app, wiki_page):
    from anetbbs.features.i18n import seed_default_translations
    with _overrides(localized_app, **{'wiki.history': 'Mi historial local'}):
        with localized_app.app_context():
            seed_default_translations()
            seed_default_translations()
            assert MenuTranslation.query.filter_by(lang='es', key='wiki.history').one().text == 'Mi historial local'
        uid, slug = wiki_page('es')
        _authenticate(client, uid)
        assert 'Mi historial local' in client.get('/wiki/' + slug).get_data(as_text=True)
    uid, slug = wiki_page('de')
    with localized_app.app_context():
        row = MenuTranslation(lang='de', key='wiki.history', text='Mein Verlauf')
        db.session.add(row)
        db.session.commit()
    try:
        _authenticate(client, uid)
        html = client.get('/wiki/' + slug).get_data(as_text=True)
        assert 'Mein Verlauf' in html
        assert 'Last edited' in html  # Missing German entries retain source fallback.
    finally:
        with localized_app.app_context():
            db.session.delete(MenuTranslation.query.filter_by(lang='de', key='wiki.history').one())
            db.session.commit()


def test_quotes_and_html_in_overrides_stay_data_in_dialogs_and_javascript(client, localized_app, wiki_page):
    evil = '"\' </script><img src=x onerror=alert(1)> & \\ \u2028'
    overrides = {key: evil for key in ('wiki.confirm.delete', 'wiki.confirm.rename',
                                     'wiki.diff.pick_both', 'wiki.preview_error')}
    uid, slug = wiki_page('es')
    _authenticate(client, uid)
    with _overrides(localized_app, **overrides):
        view = BeautifulSoup(client.get('/wiki/' + slug).data, 'html.parser')
        for form in view.select('form[data-confirm-message]'):
            assert form['data-confirm-message'] == evil
            assert form['onsubmit'] == 'return confirm(this.dataset.confirmMessage);'
        for suffix in ('', '/history', '/edit'):
            soup = BeautifulSoup(client.get('/wiki/' + slug + suffix).data, 'html.parser')
            assert soup.select('img[onerror]') == []
            for script in soup.find_all('script'):
                assert '<img src=x' not in script.get_text()
        history = client.get('/wiki/' + slug + '/history').get_data(as_text=True)
        assert json.dumps(evil).replace('<', '\\u003c').replace('>', '\\u003e').replace('&', '\\u0026').replace("'", '\\u0027') in history


def test_malformed_override_falls_back_without_blocking_save(client, localized_app, wiki_page):
    uid, slug = wiki_page('es')
    _authenticate(client, uid)
    with _overrides(localized_app, **{'wiki.notice.saved': 'Roto {unknown}'}):
        response = _post(client, '/wiki/' + slug + '/edit',
                         {'title': 'Preserved title', 'body': 'Preserved body'}, follow_redirects=True)
        assert response.status_code == 200
        assert 'Saved "Preserved title".' in BeautifulSoup(response.data, 'html.parser').get_text()
        with localized_app.app_context():
            assert WikiPage.query.filter_by(slug=slug).one().body == 'Preserved body'


def test_wiki_sources_have_matching_catalogue_placeholders(localized_app):
    from anetbbs.features.i18n import DEFAULT_TRANSLATIONS
    root = Path(__file__).resolve().parents[1]
    calls = []
    for path in (root / 'anetbbs/templates/wiki').glob('*.html'):
        tree = localized_app.jinja_env.parse(path.read_text())
        for call in tree.find_all(nodes.Call):
            if isinstance(call.node, nodes.Name) and call.node.name == 't':
                calls.append((call.args[0].value, call.args[1].value))
    tree = ast.parse((root / 'anetbbs/web/wiki.py').read_text())
    for call in ast.walk(tree):
        if isinstance(call, ast.Call) and isinstance(call.func, ast.Name) and call.func.id == 'translate':
            calls.append((ast.literal_eval(call.args[0]), ast.literal_eval(call.args[1])))
    def fields(text):
        return {name for _, name, _, _ in Formatter().parse(text) if name is not None}
    assert len(calls) > 100
    for key, source in calls:
        assert key in DEFAULT_TRANSLATIONS['es'], key
        assert fields(DEFAULT_TRANSLATIONS['es'][key]) == fields(source), key
