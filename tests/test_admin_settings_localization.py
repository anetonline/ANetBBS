from bs4 import BeautifulSoup


def test_settings_localizes_every_label_without_changing_the_form(tmp_path, monkeypatch):
    from anetbbs import runtime
    from anetbbs.config import TestingConfig
    from anetbbs.features.i18n import DEFAULT_TRANSLATIONS, seed_default_translations
    from anetbbs.models import MenuTranslation, User, db
    from anetbbs.web import admin
    from anetbbs.web_app import create_app

    env_file = tmp_path / '.env'
    env_content = 'BBS_NAME=Settings Test BBS\nGAMES_ENABLED=false\nWEB_TERMINAL_MODE=local\n'
    env_file.write_text(env_content, encoding='utf-8')
    monkeypatch.setattr(admin, '_env_path', lambda: str(env_file))
    monkeypatch.setattr(runtime, 'RUNTIME', 'docker')
    monkeypatch.setattr(TestingConfig, 'SQLALCHEMY_DATABASE_URI', f'sqlite:///{tmp_path / "settings.sqlite"}')
    monkeypatch.setenv('FLASK_ENV', 'testing')
    app = create_app('testing')
    app.config['WTF_CSRF_ENABLED'] = False

    with app.app_context():
        sysops = {
            lang: User(username=f'Settings{lang.upper()}', email=f'{lang}@example.test',
                       password_hash='unused', is_admin=True, access_level=100, language=lang)
            for lang in ('es', 'en')
        }
        db.session.add_all(sysops.values())
        db.session.commit()
        identities = {lang: str(user.id) for lang, user in sysops.items()}
        key = 'admin.settings.option.bbs_location'
        custom = MenuTranslation.query.filter_by(lang='es', key=key).one()
        custom.text = 'Ubicación personalizada'
        user = User(username='Reader', email='reader@example.test', password_hash='unused', language='es')
        db.session.add(user)
        db.session.commit()
        user_id = str(user.id)
        seed_default_translations()

    try:
        client = app.test_client()
        assert client.get('/admin/settings').status_code == 302
        with client.session_transaction() as session:
            session['_user_id'], session['_fresh'] = user_id, True
        assert client.get('/admin/settings').status_code == 403

        pages = {}
        for lang, identity in identities.items():
            client = app.test_client()
            with client.session_transaction() as session:
                session['_user_id'], session['_fresh'] = identity, True
            response = client.get('/admin/settings')
            assert response.status_code == 200
            pages[lang] = BeautifulSoup(response.get_data(as_text=True), 'html.parser')

        for key, english, kind, requires_restart in admin.EDITABLE_SETTINGS:
            for lang, page in pages.items():
                expected_label = english
                if lang == 'es':
                    label_key = ('terminal.mode.label' if key == 'WEB_TERMINAL_MODE'
                                 else f'admin.settings.option.{key.lower()}')
                    expected_label = DEFAULT_TRANSLATIONS['es'][label_key]
                    if key == 'BBS_LOCATION':
                        expected_label = 'Ubicación personalizada'
                label = page.find('label', attrs={'for': key}).get_text(' ', strip=True)
                assert label.startswith(expected_label)
                control = page.find(attrs={'id': key})
                assert control['name'] == key
                assert control.name == ('select' if kind == 'select' else 'input')
                if requires_restart:
                    assert page.find('label', attrs={'for': key}).find('span') is not None

        for page in pages.values():
            assert page.find(id='BBS_NAME')['value'] == 'Settings Test BBS'
            assert page.find(id='GAMES_ENABLED')['value'] == 'false'
            assert page.find(id='WEB_TERMINAL_MODE').find(selected=True)['value'] == 'local'
            assert page.find('th', scope='row').find('code').get_text(strip=True) == 'BBS_NAME'

        spanish, english = (pages[lang].get_text(' ', strip=True) for lang in ('es', 'en'))
        assert 'Configuración del sistema' in pages['es'].title.get_text()
        assert 'System Settings' in pages['en'].title.get_text()
        assert '0.05' in pages['es'].find('label', attrs={'for': 'RATIO_MIN'}).get_text()
        assert 'Ubicación personalizada' in spanish
        assert 'Dirección de escucha del correo de Internet' in spanish
        assert 'Modo de depuración' in spanish and 'Debug mode' in english
        assert 'Los campos vacíos conservan el valor guardado.' in spanish
        assert 'puede prevalecer sobre los valores guardados aquí.' in spanish
        assert 'Blank fields keep their saved values.' in english
        assert 'Deployment settings can override the values saved here.' in english
        assert 'docker restart <container> (reinicia toda la BBS)' in spanish
        assert 'docker restart <container> (the whole BBS restarts)' in english
        # Exercise save notices without writing settings or starting any services.
        monkeypatch.setattr(admin, '_write_env_keys', lambda *args: None)
        for lang, identity in identities.items():
            client = app.test_client()
            with client.session_transaction() as session:
                session['_user_id'], session['_fresh'] = identity, True
            app.config['GAMES_INTERBBS_ENABLED'] = True
            response = client.post('/admin/settings', data={'CASINO_SLOTS_START': '321', 'TELNET_PORT': '2233'},
                                   follow_redirects=True)
            body = BeautifulSoup(response.get_data(as_text=True), 'html.parser').get_text(' ', strip=True)
            assert ('un saldo inicial del casino' if lang == 'es' else 'a casino starting balance') in body
            assert ('Configuración guardada.' if lang == 'es' else 'Settings saved.') in body
        assert env_file.read_text(encoding='utf-8') == env_content
    finally:
        with app.app_context():
            db.session.remove()
            db.engine.dispose()
