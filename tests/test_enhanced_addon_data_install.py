"""The Enhanced Client as a regular Admin -> Add-ons add-on: installed
under DATA_DIR/addons/enhanced_client (so core upgrades keep it), loaded
from there by the terminal service, and switched on from Admin -> Add-ons
as well as by ENHANCED_ENABLED.
"""
import json
import os
import subprocess
import sys
import textwrap
from pathlib import Path
from unittest import mock

import pytest

from anetbbs import enhanced_addon

ROOT = Path(__file__).resolve().parents[1]

FAKE_SERVER = textwrap.dedent('''
    import os
    from ..features import enhanced_protocol
    _CLIENT_HTML_PATH = os.path.join(
        os.path.dirname(os.path.dirname(__file__)), 'enhanced_client', 'index.html')
    class EnhancedServer:
        MARK = 'from-data-dir'
''')


def _install_fake(data_dir):
    base = Path(data_dir) / 'addons' / 'enhanced_client' / 'anetbbs'
    (base / 'core').mkdir(parents=True)
    (base / 'features').mkdir(parents=True)
    (base / 'enhanced_client').mkdir(parents=True)
    (base / 'core' / 'enhanced_server.py').write_text(FAKE_SERVER)
    (base / 'features' / 'enhanced_protocol.py').write_text("MARK = 'protocol-from-data-dir'\n")
    (base / 'enhanced_client' / 'index.html').write_text('<html>data</html>')
    return base


class _Cfg(dict):
    pass


def test_activate_makes_the_data_dir_copy_win(tmp_path):
    base = _install_fake(tmp_path)
    code = textwrap.dedent(f'''
        import json, os
        from anetbbs import enhanced_addon
        class C: DATA_DIR = {str(tmp_path)!r}; ENHANCED_ENABLED = False
        assert enhanced_addon.installed_in_data(C)
        assert enhanced_addon.activate(C) is True
        enhanced_addon.activate(C)   # idempotent
        import anetbbs.core, anetbbs.features
        from anetbbs.core.enhanced_server import EnhancedServer, _CLIENT_HTML_PATH
        from anetbbs.features import enhanced_protocol
        print(json.dumps({{
            'mark': EnhancedServer.MARK,
            'protocol': enhanced_protocol.MARK,
            'html': open(_CLIENT_HTML_PATH).read(),
            'core_path_count': anetbbs.core.__path__.count({str(base / 'core')!r}),
        }}))
    ''')
    proc = subprocess.run([sys.executable, '-c', code], cwd=str(ROOT),
                          capture_output=True, text=True, timeout=60,
                          env=dict(os.environ, FLASK_ENV='testing'))
    assert proc.returncode == 0, proc.stderr
    out = json.loads(proc.stdout.strip().splitlines()[-1])
    assert out == {'mark': 'from-data-dir', 'protocol': 'protocol-from-data-dir',
                   'html': '<html>data</html>', 'core_path_count': 1}


def test_activate_does_nothing_without_a_data_dir_install(tmp_path):
    cfg = _Cfg(DATA_DIR=str(tmp_path))
    assert enhanced_addon.installed_in_data(cfg) is False
    assert enhanced_addon.activate(cfg) is False


def test_partial_install_is_not_installed(tmp_path):
    base = _install_fake(tmp_path)
    (base / 'enhanced_client' / 'index.html').unlink()
    assert enhanced_addon.installed_in_data(_Cfg(DATA_DIR=str(tmp_path))) is False


def test_switch_is_off_by_default_and_persists(tmp_path):
    cfg = _Cfg(DATA_DIR=str(tmp_path), ENHANCED_ENABLED=False)
    assert enhanced_addon.enabled(cfg) is False
    assert enhanced_addon.listener_wanted(cfg) is False
    enhanced_addon.set_enabled(cfg, True)
    assert enhanced_addon.enabled(cfg) is True
    assert enhanced_addon.listener_wanted(cfg) is True
    enhanced_addon.set_enabled(cfg, False)
    assert enhanced_addon.listener_wanted(cfg) is False


def test_env_flag_still_turns_the_listener_on(tmp_path):
    class C:
        DATA_DIR = str(tmp_path)
        ENHANCED_ENABLED = True
    assert enhanced_addon.listener_wanted(C) is True


def test_corrupt_setting_reads_as_off(tmp_path):
    (tmp_path / enhanced_addon.SETTING).write_text('{not json')
    assert enhanced_addon.enabled(_Cfg(DATA_DIR=str(tmp_path))) is False


def test_main_activates_before_importing_the_server():
    src = (ROOT / 'anetbbs' / 'main.py').read_text(encoding='utf-8')
    act = src.index('_enhanced_activate(config_class)')
    imp = src.index('from anetbbs.core.enhanced_server import EnhancedServer')
    assert act < imp
    assert 'listener_wanted as _enhanced_wanted' in src


def test_registry_installs_into_data_dir_with_a_switch():
    from anetbbs.web.addons import ADDONS
    entry = next(a for a in ADDONS if a['id'] == 'enhanced_client')
    assert entry['extract_mode'] == 'addon_data'
    assert entry['data_subdir'] == 'addons/enhanced_client'
    assert entry['replace_existing'] is True
    assert entry['toggleable'] is True
    from anetbbs.config import Config
    assert Config.ENHANCED_CLIENT_ADDON_URL.endswith('/ANetBBS-EnhancedClient-addon.tar.gz')


@pytest.fixture
def app(tmp_path):
    os.environ['FLASK_ENV'] = 'testing'
    import anetbbs.config as cfg_mod
    orig = cfg_mod.TestingConfig.SQLALCHEMY_DATABASE_URI
    cfg_mod.TestingConfig.SQLALCHEMY_DATABASE_URI = f'sqlite:///{tmp_path / "t.db"}'
    from anetbbs.web_app import create_app
    from anetbbs.models import db, User
    application = create_app('testing')
    application.config['TESTING'] = True
    application.config['DATA_DIR'] = str(tmp_path / 'data')
    with application.app_context():
        db.create_all()
        admin = User.query.filter_by(username='enhadmin').first()
        if admin is None:
            admin = User(username='enhadmin', email='enh@example.com', is_active=True,
                         is_admin=True, access_level=100)
            admin.set_password('password12345')
            db.session.add(admin)
            db.session.commit()
        application.config['_test_admin'] = admin.id
    yield application
    cfg_mod.TestingConfig.SQLALCHEMY_DATABASE_URI = orig


def _admin(app):
    c = app.test_client()
    with c.session_transaction() as s:
        s['_user_id'] = str(app.config['_test_admin'])
        s['_fresh'] = True
    return c


def test_admin_switch_needs_install_and_real_boolean(app):
    c = _admin(app)
    with mock.patch.object(enhanced_addon, 'installed_in_tree', return_value=False):
        r = c.post('/admin/addons/enhanced_client/toggle', json={'enabled': True})
        assert r.status_code == 409
        assert r.json['error'] == 'Install Enhanced Client before enabling it.'
        _install_fake(app.config['DATA_DIR'])
        assert c.post('/admin/addons/enhanced_client/toggle', json={'enabled': 'yes'}).status_code == 400
        assert c.post('/admin/addons/enhanced_client/toggle', json={'enabled': True}).json == {'enabled': True}
        assert enhanced_addon.enabled(app.config) is True
        page = c.get('/admin/addons/').get_data(as_text=True)
        assert 'Run the Enhanced Client listener' in page
        assert c.post('/admin/addons/enhanced_client/toggle', json={'enabled': False}).json == {'enabled': False}
        assert enhanced_addon.enabled(app.config) is False


def test_untoggleable_addon_has_no_switch(app):
    assert _admin(app).post('/admin/addons/console/toggle', json={'enabled': True}).status_code == 404
