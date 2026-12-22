"""NAS listings never scan storage in a request; stale data survives outages."""
import datetime
import threading
import time
import sys
from unittest.mock import patch

import pytest

from anetbbs.features.file_listing_cache import FileListingCache


def native_event():
    patcher = sys.modules.get('eventlet.patcher')
    module = patcher.original('threading') if patcher else threading
    return module.Event()


def wait_event(event, seconds=2):
    # The owner may be an Eventlet green thread; never block its hub on
    # a native Event while the worker is waiting to be scheduled.
    deadline = time.monotonic() + seconds
    while not event.is_set() and time.monotonic() < deadline:
        time.sleep(.005)
    return event.is_set()


@pytest.fixture
def cache(tmp_path):
    obj = FileListingCache(str(tmp_path / 'cache'))
    yield obj
    obj.pool.shutdown(wait=True)


def row(name='game.zip'):
    return dict(name=name, size=123, mtime=datetime.datetime(2026, 12, 1),
                description='', is_image=False)


def wait(cache):
    # Two barriers: one worker could finish this future while the other is busy.
    with cache.lock:
        jobs = bool(cache.jobs)
    for _ in range(1000):
        with cache.lock:
            if not cache.jobs:
                return
        time.sleep(.005)
    assert not jobs, 'background refresh did not finish'


def test_cold_and_warm_requests_never_wait_for_nas(cache):
    entered, release = native_event(), native_event()
    def scan(publish, rescan):
        entered.set()
        assert release.wait(5)
        return [row()]
    try:
        files, state = cache.get('roms', scan)
        assert files == [] and not state['ready'] and state['pending']
        assert wait_event(entered)
        for _ in range(10):
            assert cache.get('roms', scan)[0] == []
    finally:
        release.set()
    wait(cache)
    def forbidden(*args):
        pytest.fail('warm cache touched NAS')
    with patch('anetbbs.features.file_listing_cache.os.scandir', side_effect=forbidden):
        files, state = cache.get('roms', forbidden)
    assert files == [row()] and state['ready'] and not state['pending']


def test_metadata_visible_before_descriptions_complete(cache):
    metadata, release = native_event(), native_event()
    def scan(publish, rescan):
        publish([row()])
        metadata.set()
        assert release.wait(5)
        return [dict(row(), description='A game')]
    try:
        cache.get('roms', scan)
        assert wait_event(metadata)
        assert cache.get('roms', scan)[0] == [row()]
    finally:
        release.set()
    wait(cache)
    assert cache.get('roms', scan)[0][0]['description'] == 'A game'


def test_snapshot_survives_process_restart(cache, tmp_path):
    cache.get('roms', lambda *args: [row()])
    wait(cache)
    other = FileListingCache(cache.root)
    try:
        files, state = other.get('roms', lambda *args: pytest.fail('rescan'))
        assert files == [row()] and state['ready']
    finally:
        other.pool.shutdown()


def test_stale_listing_survives_nas_outage_and_retry_is_throttled(cache):
    cache.get('roms', lambda *args: [row()])
    wait(cache)
    cache.invalidate('roms')
    def offline(*args):
        raise OSError('NAS offline')
    assert cache.get('roms', offline)[0] == [row()]
    wait(cache)
    files, state = cache.get('roms', lambda *args: pytest.fail('retry storm'))
    assert files == [row()] and state['error'] and not state['pending']


def test_mutation_during_scan_cannot_publish_old_listing(cache):
    started, release = native_event(), native_event()
    def old_scan(*args):
        started.set()
        assert release.wait(5)
        return [row('deleted.zip')]
    try:
        cache.get('roms', old_scan)
        assert wait_event(started)
        cache.invalidate('roms', rescan=True)
    finally:
        release.set()
    wait(cache)
    seen = []
    cache.get('roms', lambda publish, rescan: seen.append(rescan) or [row()])
    wait(cache)
    assert seen == [True]
    assert cache.get('roms', None)[0] == [row()]


def test_cross_worker_lock_prevents_duplicate_scan(cache):
    other = FileListingCache(cache.root)
    started, release = native_event(), native_event()
    def scan(*args):
        started.set()
        assert release.wait(5)
        return [row()]
    try:
        cache.get('roms', scan)
        assert wait_event(started)
        other.get('roms', lambda *args: pytest.fail('duplicate scan'))
        wait(other)
    finally:
        release.set()
        other.pool.shutdown()
    wait(cache)


@pytest.fixture
def web_app(tmp_path):
    from flask import Flask
    from flask_login import LoginManager
    from anetbbs.models import db, FileArea, User
    from anetbbs.web.file_areas import file_areas_bp
    app = Flask(__name__)
    app.config.update(SECRET_KEY='test', TESTING=True,
                      SQLALCHEMY_DATABASE_URI='sqlite:///' + str(tmp_path / 'test.db'),
                      DATA_DIR=str(tmp_path / 'local'))
    db.init_app(app)
    login = LoginManager(app)
    login.user_loader(lambda uid: db.session.get(User, int(uid)))
    app.register_blueprint(file_areas_bp)
    with app.app_context():
        db.create_all()
        user = User(username='sysop', email='s@example.test', is_admin=True,
                    access_level=255)
        user.set_password('test')
        roms = tmp_path / 'nas'
        roms.mkdir()
        (roms / 'game.zip').write_bytes(b'game')
        (roms / '.hidden').write_bytes(b'hidden')
        (roms / 'directory').mkdir()
        area = FileArea(tag='NES', name='NES ROMs', storage_path=str(roms),
                        is_active=True)
        db.session.add_all([user, area])
        db.session.commit()
        app.config['USER_ID'], app.config['AREA_ID'] = user.id, area.id
    yield app
    cache = app.extensions.get('file_listing_cache')
    if cache:
        cache.pool.shutdown(wait=True)
    with app.app_context():
        db.session.remove()
        db.engine.dispose()


def client(app):
    c = app.test_client()
    with c.session_transaction() as s:
        s['_user_id'] = str(app.config['USER_ID'])
        s['_fresh'] = True
    return c


def test_web_routes_return_before_scan_and_warm_routes_do_no_nas_io(web_app):
    from anetbbs.web import file_areas as views
    started, release = native_event(), native_event()
    real_scan = views._scan_area
    def slow_scan(*args, **kwargs):
        started.set()
        assert release.wait(5)
        return real_scan(*args, **kwargs)
    captured = []
    def render(template, **context):
        captured.append((template, context))
        return 'listing'
    c = client(web_app)
    try:
        with patch.object(views, '_scan_area', side_effect=slow_scan), \
                patch.object(views, 'render_template', side_effect=render), \
                patch.object(views, 'extract_archive_description', return_value='ROM'):
            assert c.get('/file-areas/').status_code == 200
            assert wait_event(started)
            assert c.get('/file-areas/1').status_code == 200
            assert not captured[-1][1]['listing_state']['ready']
            release.set()
            wait(web_app.extensions['file_listing_cache'])
    finally:
        release.set()
    with patch.object(views, 'render_template', side_effect=render), \
            patch.object(views.os, 'scandir', side_effect=AssertionError('NAS scan')), \
            patch.object(views.os.path, 'isfile', side_effect=AssertionError('NAS stat')), \
            patch.object(views, 'extract_archive_description', side_effect=AssertionError('archive')):
        assert c.get('/file-areas/').status_code == 200
        assert captured[-1][1]['rows'][0]['count'] == 1
        assert c.get('/file-areas/1').status_code == 200
        assert [f['name'] for f in captured[-1][1]['files']] == ['game.zip']
        assert captured[-1][1]['files'][0]['description'] == 'ROM'


def test_large_disk_images_never_probed_for_archive_descriptions(web_app):
    from anetbbs.models import FileArea
    from anetbbs.web import file_areas as views
    with web_app.app_context():
        area = FileArea.query.first()
        import os
        with open(os.path.join(area.storage_path, 'disk.iso'), 'wb') as fh:
            fh.truncate(65 * 1024 * 1024)
        with patch.object(views, 'extract_archive_description', return_value='ROM') as extract:
            files = views._scan_area(area, strict=True)
        assert len(files) == 2
        assert extract.call_count == 1
        assert extract.call_args.args[0].endswith('game.zip')


def test_unauthorized_requests_cannot_start_a_scan(web_app):
    from anetbbs.models import db, User
    with web_app.app_context():
        user = db.session.get(User, web_app.config['USER_ID'])
        user.is_admin = False
        user.access_level = 0
        db.session.commit()
    assert client(web_app).get('/file-areas/1').status_code == 403
    assert 'file_listing_cache' not in web_app.extensions


def test_eventlet_worker_uses_native_threads_for_blocking_nas_io(tmp_path):
    import subprocess
    import sys
    script = '''
import eventlet
eventlet.monkey_patch()
from eventlet import patcher
from anetbbs.features.file_listing_cache import FileListingCache
import sys
native_threading = patcher.original('threading')
cache = FileListingCache(sys.argv[1])
hub_ran = native_threading.Event()
def blocked_nas(*args):
    # A real blocking wait in the NAS call: it ends once the eventlet hub
    # has run another green thread while it is in progress (or after 10 s).
    # If the call blocked the hub, nothing else could run, so the hub
    # could only resume after it -- checked by order, not elapsed time.
    hub_ran.wait(10)
    return []
cache.get('roms', blocked_nas)
eventlet.sleep(0.05)
still_scanning = 'roms' in cache.jobs
hub_ran.set()
assert still_scanning, 'NAS I/O blocked eventlet hub'
while cache.jobs:
    eventlet.sleep(0.01)
cache.pool.shutdown()
'''
    result = subprocess.run([sys.executable, '-c', script, str(tmp_path)],
                            capture_output=True, text=True, timeout=60)
    assert result.returncode == 0, result.stdout + result.stderr


def test_large_area_keeps_counts_sorting_and_pagination(web_app):
    from anetbbs.models import FileArea
    from anetbbs.web import file_areas as views
    files = [row('game%04d.zip' % n) for n in range(1250)]
    with web_app.app_context():
        area = FileArea.query.first()
        cache = views._listing_cache()
        key = views._listing_key(area)
        cache.get(key, lambda *args: files)
    wait(cache)
    captured = {}
    def render(template, **context):
        captured.update(context)
        return 'listing'
    with patch.object(views, 'render_template', side_effect=render):
        c = client(web_app)
        assert c.get('/file-areas/').status_code == 200
        assert captured['rows'][0]['count'] == 1250
        assert captured['rows'][0]['total_size'] == 1250 * 123
        assert c.get('/file-areas/1?sort=-name&page=2').status_code == 200
        assert len(captured['files']) == 50
        assert captured['files'][0]['name'] == 'game1199.zip'
        assert captured['pagination'].total == 1250


def test_rescan_runs_off_request_thread_and_updates_descriptions(web_app):
    from anetbbs.web import file_areas as views
    c = client(web_app)
    with patch.object(views, 'render_template', return_value='listing'), \
            patch.object(views, 'extract_archive_description', return_value='original'):
        c.get('/file-areas/1')
        wait(web_app.extensions['file_listing_cache'])
    started, release = native_event(), native_event()
    clear = views._clear_desc_cache
    def slow_clear(area):
        started.set()
        assert release.wait(5)
        clear(area)
    try:
        with patch.object(views, '_clear_desc_cache', side_effect=slow_clear), \
                patch.object(views, 'extract_archive_description', return_value='new'):
            assert c.post('/file-areas/1/rescan-descriptions').status_code == 302
            assert wait_event(started)
            release.set()
            wait(web_app.extensions['file_listing_cache'])
    finally:
        release.set()
    with web_app.app_context():
        from anetbbs.models import FileArea
        files, state = views._cached_area(FileArea.query.first())
    assert files[0]['description'] == 'new' and state['ready']


@pytest.mark.parametrize('bad_data', ['[]', '{"checked_at":"bad"}',
                                     '{"files":[{"name":"bad"}]}'])
def test_invalid_local_snapshot_is_rebuilt(cache, bad_data):
    import os
    os.makedirs(cache.root)
    with open(cache._path('roms') + '.json', 'w') as fh:
        fh.write(bad_data)
    files, state = cache.get('roms', lambda *args: [row()])
    assert files == [] and not state['ready']
    wait(cache)
    assert cache.get('roms', None)[0] == [row()]


def test_listing_templates_render_pending_and_ready_states(web_app):
    from pathlib import Path
    from jinja2 import ChoiceLoader, DictLoader, FileSystemLoader
    templates = Path(__file__).resolve().parents[1] / 'anetbbs' / 'templates'
    web_app.jinja_loader = ChoiceLoader([
        DictLoader({'base.html': '{% block content %}{% endblock %}'}),
        FileSystemLoader(str(templates))])
    web_app.jinja_env.globals.update(csrf_token=lambda: '', t=lambda key, fallback: fallback)
    web_app.jinja_env.filters.update(eastern=lambda date, fmt: date.strftime(fmt),
                                    strip_ansi=lambda s: s, ansi_art=lambda s: s)
    web_app.add_url_rule('/admin/file-areas', endpoint='admin.file_areas_admin',
                         view_func=lambda: '')
    c = client(web_app)
    response = c.get('/file-areas/1')
    assert response.status_code == 200
    assert b'Preparing the file listing' in response.data
    wait(web_app.extensions['file_listing_cache'])
    response = c.get('/file-areas/1')
    assert response.status_code == 200 and b'game.zip' in response.data
    response = c.get('/file-areas/')
    assert response.status_code == 200 and b'NES ROMs' in response.data
    response = c.get('/file-areas/1/manage')
    assert response.status_code == 200 and b'game.zip' in response.data


def test_native_scan_errors_are_logged_on_the_owner_thread(tmp_path):
    import subprocess
    script = '''
import eventlet
eventlet.monkey_patch()
from eventlet import patcher
import logging,sys,time
from anetbbs.features.file_listing_cache import FileListingCache
native_threading = patcher.original('threading')
owner = native_threading.get_ident()
class OwnerHandler(logging.Handler):
    def emit(self, record):
        assert native_threading.get_ident() == owner, 'native worker logged directly'
handler = OwnerHandler()
logger = logging.getLogger('anetbbs.features.file_listing_cache')
logger.addHandler(handler)
logger.setLevel(logging.ERROR)
cache = FileListingCache(sys.argv[1])
def missing(*args):
    raise FileNotFoundError('area directory missing')
handler.acquire()
try:
    cache.get('missing', missing)
    deadline = time.monotonic() + 3
    path = cache._path('missing') + '.json'
    while not cache._snapshot(path).get('error') and time.monotonic() < deadline:
        eventlet.sleep(.01)
    assert cache._snapshot(path).get('error'), 'worker deadlocked before saving error state'
finally:
    handler.release()
deadline = time.monotonic() + 3
while cache.jobs and time.monotonic() < deadline:
    eventlet.sleep(.01)
assert not cache.jobs, 'error reporting did not finish'
cache.pool.shutdown()
'''
    result = subprocess.run([sys.executable, '-c', script, str(tmp_path)],
                            capture_output=True, text=True, timeout=12)
    assert result.returncode == 0, result.stdout + result.stderr


def test_background_archive_errors_can_be_reported_without_native_logging(tmp_path):
    from anetbbs.features import archive_meta
    path = tmp_path / 'game.zip'
    path.write_bytes(b'broken')
    with patch.object(archive_meta.zipfile, 'is_zipfile', side_effect=OSError('read failed')), \
            patch.object(archive_meta.logger, 'exception') as log:
        with pytest.raises(OSError, match='read failed'):
            archive_meta.extract_archive_description(str(path), raise_errors=True)
        log.assert_not_called()
        assert archive_meta.extract_archive_description(str(path)) == ''
        log.assert_called_once()
