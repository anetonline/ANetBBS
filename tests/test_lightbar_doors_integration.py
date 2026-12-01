"""Core add-on integration works even when the optional renderer is absent."""
import asyncio
import io
import json
from pathlib import Path
import sys
import tarfile
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

import pytest

bridge = pytest.importorskip('anetbbs.features.door_menu_addon')


@pytest.fixture
def app(tmp_path, monkeypatch):
    from anetbbs import config
    monkeypatch.setattr(config.TestingConfig, 'SQLALCHEMY_DATABASE_URI',
                        'sqlite:///' + str(tmp_path / 'test.db'))
    monkeypatch.setattr(config.TestingConfig, 'DATA_DIR', str(tmp_path / 'data'))
    monkeypatch.setenv('FLASK_ENV', 'testing')
    from anetbbs.web_app import create_app
    from anetbbs.models import db, User
    app = create_app('testing')
    app.config.update(WTF_CSRF_ENABLED=False, INSTALL_DIR=str(tmp_path / 'install'))
    saved = {key:value for key,value in sys.modules.items()
             if key == bridge.MODULE or key.startswith(bridge.MODULE + '.')}
    with app.app_context():
        db.create_all()
        for name, admin, level in [('owner', True, 100), ('caller', False, 10)]:
            user = User(username=name, email=name+'@example.test', password_hash='x',
                        is_admin=admin, access_level=level)
            db.session.add(user)
        db.session.commit()
        app.config['OWNER_ID'] = User.query.filter_by(username='owner').first().id
        app.config['CALLER_ID'] = User.query.filter_by(username='caller').first().id
    monkeypatch.setattr('anetbbs.features.bbs_ui._app', lambda: app)
    monkeypatch.setattr('anetbbs.features.menu_engine._app', lambda: app)
    yield app
    for key in list(sys.modules):
        if key == bridge.MODULE or key.startswith(bridge.MODULE + '.'):
            del sys.modules[key]
    sys.modules.update(saved)
    with app.app_context():
        db.session.remove()
        db.engine.dispose()


def client(app, admin=True):
    c = app.test_client()
    with c.session_transaction() as session:
        session['_user_id'] = str(app.config['OWNER_ID' if admin else 'CALLER_ID'])
        session['_fresh'] = True
    return c


def install_fake(app, body=None):
    root = Path(bridge.addon_path(app.config))
    root.mkdir(parents=True, exist_ok=True)
    (root/'renderer.py').write_text('# optional renderer\n')
    (root/'__init__.py').write_text(body or '''async def center(session, manager, data=None):
    await session.write('ADDON CENTER')
async def doors(session, manager, data):
    session.catalog = data
''')
    return root


def fake_session(app):
    return SimpleNamespace(user={'id':app.config['CALLER_ID'], 'access_level':10},
                           term_mode='ansi', write=AsyncMock(), read_key=AsyncMock(),
                           read_line=AsyncMock(return_value='Q'))


def test_toggle_is_off_by_default_and_shared_between_process_configs(tmp_path):
    config = {'DATA_DIR': str(tmp_path)}
    assert not bridge.enabled(config)
    bridge.set_enabled(config, True)
    assert bridge.enabled(dict(config))
    bridge.set_enabled(dict(config), False)
    assert not bridge.enabled(config)
    Path(bridge.settings_path(config)).write_text('{broken')
    assert not bridge.enabled(config)


def test_admin_toggle_requires_installed_files_and_real_boolean(app):
    c = client(app)
    assert c.post('/admin/addons/lightbar_doors/toggle', json={'enabled':True}).status_code == 409
    install_fake(app)
    assert c.post('/admin/addons/lightbar_doors/toggle', json={'enabled':'false'}).status_code == 400
    assert c.post('/admin/addons/lightbar_doors/toggle', json={'enabled':True}).json == {'enabled':True}
    assert bridge.available(app.config)
    assert c.post('/admin/addons/lightbar_doors/toggle', json={'enabled':False}).json == {'enabled':False}
    assert not bridge.available(app.config)


def test_regular_caller_cannot_install_or_toggle(app):
    c = client(app, admin=False)
    assert c.post('/admin/addons/lightbar_doors/toggle', json={'enabled':True}).status_code == 403
    assert c.post('/admin/addons/lightbar_doors/install').status_code == 403
    assert not bridge.enabled(app.config)


def test_addons_page_lists_documented_off_toggle(app):
    response = client(app).get('/admin/addons/')
    assert response.status_code == 200
    assert b'Lightbar Door Menus' in response.data
    assert b'/docs/41-lightbar-door-menus' in response.data
    assert b'addon-toggle' in response.data
    assert not bridge.enabled(app.config)


def test_installer_writes_only_optional_files_into_shared_data(app, tmp_path):
    archive = tmp_path/'addon.tar.gz'
    with tarfile.open(archive, 'w:gz') as tar:
        for name, value in {
            'anetbbs/addons/lightbar_doors/__init__.py': b'# addon',
            'anetbbs/addons/lightbar_doors/renderer.py': b'# renderer',
            'anetbbs/config.py': b'overwrite core',
            'anetbbs/addons/lightbar_doors/../../config.py': b'escape',
        }.items():
            info=tarfile.TarInfo('Package/'+name);info.size=len(value)
            tar.addfile(info,io.BytesIO(value))
    with patch('anetbbs.web.addons.pinned_download', return_value=str(archive)):
        response=client(app).post('/admin/addons/lightbar_doors/install')
    assert response.status_code == 200
    assert response.json['installed'] == 2
    assert bridge.installed(app.config) and not bridge.enabled(app.config)
    assert not (Path(app.config['INSTALL_DIR'])/'anetbbs/config.py').exists()
    assert not (Path(app.config['DATA_DIR'])/'config.py').exists()


def test_enabled_center_bypasses_custom_art_and_stock_menu(app):
    from anetbbs.features.games import GameManager
    install_fake(app)
    bridge.set_enabled(app.config,True)
    session=fake_session(app)
    manager=GameManager(session)
    with patch.object(manager,'_stock_show_menu',new=AsyncMock()) as stock, \
            patch('anetbbs.features.ansi_ui.write_menu_art',side_effect=AssertionError('art loaded')):
        asyncio.run(manager.show_menu())
    stock.assert_not_awaited()
    session.write.assert_awaited_with('ADDON CENTER')


def test_disabled_or_missing_addon_uses_original_menu(app):
    from anetbbs.features.games import GameManager
    session=fake_session(app)
    manager=GameManager(session)
    with patch.object(manager,'_stock_show_menu',new=AsyncMock()) as stock:
        asyncio.run(manager.show_menu())
        bridge.set_enabled(app.config,True)
        asyncio.run(manager.show_menu())
    assert stock.await_count == 2


def test_catalog_keeps_filtering_category_order_and_menu_numbers(app):
    from anetbbs.features.games import GameManager
    from anetbbs.models import db,Game,GameCategory
    install_fake(app)
    bridge.set_enabled(app.config,True)
    with app.app_context():
        Game.query.delete()
        GameCategory.query.delete()
        db.session.add(GameCategory(name='Adventures',slug='rpg',as_submenu=True,sort_order=4))
        for name,level,active,kind in [('Allowed',10,True,'door_native'),
                                      ('Restricted',100,True,'door_native'),
                                      ('Inactive',0,False,'door_native'),
                                      ('Web only',0,True,'builtin_web')]:
            db.session.add(Game(name=name,slug=name.replace(' ','-').lower(),
                                category='rpg',min_access_level=level,is_active=active,
                                game_type=kind,sort_order=7))
        db.session.commit()
    session=fake_session(app)
    with patch('anetbbs.features.ansi_ui.write_menu_art',side_effect=AssertionError('art loaded')):
        asyncio.run(GameManager(session).show_door_menu())
    assert [game['name'] for game in session.catalog['games']] == ['Allowed']
    assert session.catalog['order'] == [('submenu','rpg')]
    assert session.catalog['numbers']['rpg'] == 4
    assert session.catalog['games'][0]['sort_order'] == 7


def test_no_games_restriction_is_still_enforced(app):
    install_fake(app)
    bridge.set_enabled(app.config,True)
    session=fake_session(app)
    with patch('anetbbs.features.menu_engine._get_flags', return_value=SimpleNamespace(no_games=True)):
        assert asyncio.run(bridge.try_show('center',session,object()))
    assert any('suspended' in call.args[0] for call in session.write.await_args_list)
    assert not any('ADDON' in call.args[0] for call in session.write.await_args_list)


@pytest.mark.parametrize('filename', ['__init__.py', 'renderer.py'])
def test_live_package_updates_reload_without_stale_bytecode(app, filename):
    import os
    import py_compile

    root=install_fake(app)
    source=root/filename
    source.write_text("LABEL='old'\n")
    stamp=1_700_000_000_000_000_000
    os.utime(source, ns=(stamp, stamp))
    # A timestamp-based pyc cannot distinguish equal-size updates in one second.
    py_compile.compile(str(source), doraise=True,
                       invalidation_mode=py_compile.PycInvalidationMode.TIMESTAMP)
    first=bridge._load(app.config)
    module_name=bridge.MODULE + ('.renderer' if filename == 'renderer.py' else '')
    assert sys.modules[module_name].LABEL == 'old'
    source.write_text("LABEL='new'\n")
    os.utime(source, ns=(stamp+1, stamp+1))
    second=bridge._load(app.config)
    assert second is not first
    assert sys.modules[module_name].LABEL == 'new'


@pytest.mark.parametrize('byte,key', [(0x91,'UP'),(0x11,'DOWN'),(0x9d,'LEFT'),
                                      (0x1d,'RIGHT'),(0x13,'HOME'),(0x85,'PGUP'),
                                      (0x86,'PGDN'),(0x87,'HOME'),(0x88,'END'),
                                      (0x0d,'ENTER'),(0x71,'Q')])
def test_real_session_decodes_native_petscii_navigation(byte,key):
    from anetbbs.core.session import BBSSession
    session=object.__new__(BBSSession)
    session._forced_term_mode='petscii'
    session._spy_flush=lambda:None
    session.read_raw=AsyncMock(return_value=bytes([byte]))
    assert asyncio.run(session.read_key_arrow()) == key


def test_game_center_menu_minimum_access_is_preserved(app):
    from anetbbs.models import db, BbsMenu
    install_fake(app)
    bridge.set_enabled(app.config, True)
    with app.app_context():
        target=BbsMenu.query.filter_by(name='game_center').first()
        target.min_access=100
        db.session.commit()
    session=fake_session(app)
    assert asyncio.run(bridge.try_show('center', session, object()))
    session.write.assert_awaited_with('\r\nAccess denied.\r\n')


def test_data_driven_game_center_bypasses_disk_and_saved_art(app):
    from anetbbs.core.session import CarrierLost
    from anetbbs.features import menu_engine
    from anetbbs.models import db, BbsMenu
    install_fake(app)
    bridge.set_enabled(app.config, True)
    session=fake_session(app)
    session.games=SimpleNamespace(show_menu=AsyncMock(side_effect=CarrierLost('test stop')))
    with app.app_context():
        target=BbsMenu.query.filter_by(name='game_center').first()
        target.ansi_screen='CUSTOM ART MUST NOT BE DRAWN'
        db.session.commit()
    with patch.object(menu_engine,'_load_menu_art_from_disk', side_effect=AssertionError('art read')):
        with pytest.raises(CarrierLost, match='test stop'):
            asyncio.run(menu_engine.run_menu(session,start='game_center'))
    session.games.show_menu.assert_awaited_once()
    assert not any('CUSTOM ART' in str(call) for call in session.write.await_args_list)


def test_games_action_selects_addon_instead_of_saved_game_center(app):
    from anetbbs.features import menu_engine
    install_fake(app)
    bridge.set_enabled(app.config, True)
    session=fake_session(app)
    session.games=SimpleNamespace(show_menu=AsyncMock())
    with patch.object(menu_engine,'_picker_goto_or_stock',side_effect=AssertionError('stock route')):
        assert asyncio.run(menu_engine._act_games(SimpleNamespace(session=session),'')) is None
    session.games.show_menu.assert_awaited_once()


def test_petscii_games_menu_uses_optional_native_screen(app):
    from anetbbs.features.petscii_ui import _games_menu
    install_fake(app)
    bridge.set_enabled(app.config,True)
    session=fake_session(app)
    session.term_mode='petscii'
    with patch('anetbbs.features.petscii_ui._header',side_effect=AssertionError('stock header')):
        asyncio.run(_games_menu(session))
    session.write.assert_awaited_with('ADDON CENTER')
