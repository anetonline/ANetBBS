"""Synthetic Flask/SQLite acceptance; scanner outcomes are explicitly simulated.

Real login, CSRF, templates, queue, storage and NAS cache are used. No external
scanner, network peer, production account or existing database participates.
"""
import asyncio
import gc
import html
import io
import logging
import os
from pathlib import Path
import re
import sys
import tempfile
import threading
import time
from unittest.mock import patch
from unittest.mock import AsyncMock

import pytest


def native_event():
    patcher = sys.modules.get('eventlet.patcher')
    return (patcher.original('threading') if patcher else threading).Event()


def wait_until(predicate):
    deadline = time.monotonic() + 5
    while not predicate() and time.monotonic() < deadline:
        time.sleep(.005)
    assert predicate(), 'synthetic background operation did not finish'


def wait_cache(cache):
    def idle():
        with cache.lock:
            return not cache.jobs
    wait_until(idle)


def listing_rows(response, *, required=False):
    """Inspect file-table entries, excluding the uploader's receipt flashes.

    Both real templates render filenames, download links and share controls
    inside tbody. Gallery always has a table, including its empty-state row;
    an empty area deliberately has no file table. Do not silently accept a
    missing gallery table or an error response as evidence of privacy.
    """
    assert response.status_code == 200
    bodies = re.findall(rb'<tbody\b[^>]*>(.*?)</tbody\s*>', response.data, re.I | re.S)
    if required:
        assert bodies, 'actual file gallery table was not rendered'
    return b'\n'.join(bodies)


@pytest.fixture(scope='module')
def app():
    import anetbbs.config as config
    from sqlalchemy.pool import NullPool
    from anetbbs.models import db

    with tempfile.TemporaryDirectory(prefix='anetbbs-moderation-') as folder:
        root = Path(folder)
        changes = {
            'SQLALCHEMY_DATABASE_URI': 'sqlite:///' + str(root / 'synthetic.db'),
            'DATA_DIR': str(root / 'data'), 'INSTALL_DIR': str(root),
            'UPLOADS_DIR': str(root / 'data/uploads'),
            'AVATARS_DIR': str(root / 'data/avatars'),
            'NETWORK_JOIN_DIR': str(root / 'data/network_join'),
            'LOG_FILE': str(root / 'synthetic.log'),
            'SECRET_KEY': 'synthetic-csrf-key-not-for-service-use',
            'WTF_CSRF_ENABLED': True,
            'SQLALCHEMY_ENGINE_OPTIONS': {'poolclass': NullPool, 'connect_args': {'timeout': 15}},
        }
        with patch.multiple(config.TestingConfig, **changes), \
                patch.dict('os.environ', {'FLASK_ENV': 'testing', 'ANETBBS_SCHEMA_MIGRATE_ONLY': '1'}):
            from anetbbs.web_app import create_app
            application = create_app('testing')
            yield application
            cache = application.extensions.pop('file_listing_cache', None)
            if cache:
                wait_cache(cache)
                cache.pool.shutdown(wait=True)
            with application.app_context():
                db.session.remove()
                db.engine.dispose()
        for logger in [logging.getLogger()] + list(logging.Logger.manager.loggerDict.values()):
            if isinstance(logger, logging.Logger):
                for handler in logger.handlers[:]:
                    if isinstance(handler, logging.FileHandler) and Path(handler.baseFilename).is_relative_to(root):
                        logger.removeHandler(handler)
                        handler.close()
        gc.collect()


class Lab:
    password = 'Synthetic-moderation-password'
    content = b'Synthetic contribution: exact bytes preserved.\n'

    def __init__(self, app, root):
        from anetbbs.models import db, User, FileArea
        from anetbbs.features import rate_limit
        self.app, self.root = app, root
        self.storage = root / 'area'
        self.storage.mkdir()
        app.config.update(DATA_DIR=str(root / 'data'), UPLOADS_DIR=str(root / 'data/uploads'),
                          FILE_UPLOADS_ENABLED=True, FILE_MOD_QUEUE_ENABLED=True,
                          FILE_UPLOAD_MIN_ACCESS_LEVEL=0, UPLOAD_MAX_SIZE=4096,
                          ALLOWED_EXTENSIONS={'txt', 'zip'}, REGISTRATION_REQUIRE_VERIFIED_EMAIL=True,
                          TESTING=True, WTF_CSRF_ENABLED=True)
        rate_limit._buckets.clear()
        with app.app_context():
            db.session.remove()
            db.drop_all()
            db.create_all()
            normal = User(username='normal', email='normal@example.invalid', access_level=10,
                          is_admin=False, is_active=True, is_locked=False, is_verified=True)
            sysop = User(username='sysop', email='sysop@example.invalid', access_level=255,
                         is_admin=True, is_active=True, is_locked=False, is_verified=True)
            for user in (normal, sysop):
                user.set_password(self.password)
            area = FileArea(tag='LAB.FILES', name='Synthetic files', storage_path=str(self.storage),
                            is_active=True, upload_permission='users', min_access_level=0)
            db.session.add_all([normal, sysop, area])
            db.session.commit()
            self.author_id, self.sysop_id, self.area_id = normal.id, sysop.id, area.id
        self.tokens = {}
        self.normal, self.sysop = self.login('normal'), self.login('sysop')
        self.anonymous = app.test_client()

    def request(self, client, method, url, **kwargs):
        response = getattr(client, method)(url, **kwargs)
        response.get_data()
        response.close()
        return response

    def csrf(self, client, route='/files/upload'):
        key = (client, route)
        if key not in self.tokens:
            response = self.request(client, 'get', route)
            assert response.status_code == 200
            match = re.search(rb'name="csrf_token"[^>]*value="([^"]+)"', response.data)
            assert match, 'real form did not issue CSRF token'
            self.tokens[key] = html.unescape(match.group(1).decode())
        return self.tokens[key]

    def login(self, name):
        client = self.app.test_client()
        token = self.csrf(client, '/auth/login')
        with patch('anetbbs.echomail.interbbs_sync.post_lastcaller_to_interbbs'):
            response = self.request(client, 'post', '/auth/login', data={
                'username': name, 'password': self.password, 'csrf_token': token})
        assert response.status_code == 302
        with client.session_transaction() as session:
            assert int(session['_user_id'].split(':')[0]) == (self.author_id if name == 'normal' else self.sysop_id)
        return client

    def upload(self, route='area', name='contribution.txt', *, client=None, csrf=True, content=None):
        client = client or self.normal
        paths = {'gallery': '/files/upload', 'top': '/files/upload',
                 'area': f'/file-areas/{self.area_id}/upload', 'smart': '/file-areas/smart-upload',
                 'manage': f'/file-areas/{self.area_id}/manage/upload'}
        data = {'file': (io.BytesIO(self.content if content is None else content), name),
                'description': 'Synthetic contributor description',
                'file_area_id': str(0 if route == 'top' else self.area_id), 'area_id': str(self.area_id)}
        if csrf:
            data['csrf_token'] = self.csrf(client)
        return self.request(client, 'post', paths[route], data=data, content_type='multipart/form-data')

    def review(self, entry_id, action, *, client=None, csrf=True):
        client = client or self.sysop
        data = {'csrf_token': self.csrf(client)} if csrf else {}
        return self.request(client, 'post', f'/admin/file-queue/{entry_id}/{action}', data=data)

    def pending(self):
        from anetbbs.models import FileQueueEntry
        with self.app.app_context():
            entry = FileQueueEntry.query.one()
            return entry.id, entry.filename, Path(entry.quarantine_path)

    def cache_and_key(self):
        from anetbbs.models import db, FileArea
        from anetbbs.web.file_areas import _listing_cache, _listing_key
        with self.app.app_context():
            return _listing_cache(), _listing_key(db.session.get(FileArea, self.area_id))

    def warm(self, name):
        response = self.request(self.normal, 'get', f'/file-areas/{self.area_id}')
        assert response.status_code == 200
        cache, key = self.cache_and_key()
        wait_cache(cache)
        response = self.request(self.normal, 'get', f'/file-areas/{self.area_id}')
        rows = listing_rows(response, required=True)
        assert name.encode() in rows, 'positive control must be visible in actual hot NAS listing'
        assert f'/file-areas/{self.area_id}/{name}'.encode() in rows
        wait_cache(cache)
        return cache, key

    def assert_private(self, name, record_id=1, token=None):
        for client in (self.normal, self.anonymous):
            listing = self.request(client, 'get', '/files/')
            rows = listing_rows(listing, required=True)
            assert name.encode() not in rows
            assert not re.search(rb'/files/download/' + str(record_id).encode() + rb'\b', rows)
            assert self.request(client, 'get', f'/files/download/{record_id}').status_code == 404
        listing = self.request(self.normal, 'get', f'/file-areas/{self.area_id}')
        rows = listing_rows(listing)
        assert name.encode() not in rows
        for route in ('', 'share/', 'thumb/'):
            assert f'/file-areas/{self.area_id}/{route}{name}'.encode() not in rows
        assert self.request(self.normal, 'get', f'/file-areas/{self.area_id}/{name}').status_code == 404
        if token:
            assert self.request(self.anonymous, 'get', '/file-areas/shared/' + token).status_code == 404

    def approved(self, scan, name='published.txt'):
        from anetbbs.models import db, FileQueueEntry, FileUpload
        self.upload(name=name)
        entry_id, _, _ = self.pending()
        self.review(entry_id, 'approve')
        with self.app.app_context():
            entry = db.session.get(FileQueueEntry, entry_id)
            record = FileUpload.query.one()
            assert entry.status == 'approved' and entry.published_upload_id == record.id
            assert record.uploader_id == self.author_id
            record_id = record.id
        self.request(self.normal, 'post', f'/file-areas/{self.area_id}/share/{name}',
                     data={'csrf_token': self.csrf(self.normal)})
        from anetbbs.models import SharedFileLink
        with self.app.app_context():
            token = SharedFileLink.query.one().token
        for client, url in [(self.normal, f'/file-areas/{self.area_id}/{name}'),
                            (self.anonymous, f'/files/download/{record_id}'),
                            (self.anonymous, '/file-areas/shared/' + token)]:
            response = self.request(client, 'get', url)
            assert response.status_code == 200 and response.data == self.content
        return entry_id, record_id, token


@pytest.fixture
def lab(app, tmp_path):
    from anetbbs.models import db
    value = Lab(app, tmp_path)
    yield value
    cache = app.extensions.pop('file_listing_cache', None)
    if cache:
        wait_cache(cache)
        cache.pool.shutdown(wait=True)
    with app.app_context():
        db.session.remove()


@pytest.fixture
def scanner():
    from anetbbs.features.virus_scan import ScanResult
    with patch('anetbbs.features.virus_scan.scan_path', return_value=ScanResult(False, '', 'clean', True)) as scan:
        yield scan


@pytest.mark.parametrize('route', ['gallery', 'area', 'smart', 'top'])
def test_pending_is_private_on_every_read_path_with_hot_nas_cache(lab, scanner, route):
    from anetbbs.models import db, FileQueueEntry, FileUpload, SharedFileLink
    (lab.storage / 'existing-public.txt').write_bytes(b'legacy public positive control')
    lab.warm('existing-public.txt')
    name = route + '-pending.txt'
    response = lab.upload(route, name)
    assert response.status_code == 302
    entry_id, _, private = lab.pending()
    assert private.read_bytes() == lab.content and private.parent != lab.storage
    with lab.app.app_context():
        assert FileUpload.query.count() == 0
        assert db.session.get(FileQueueEntry, entry_id).file_area_id == (None if route == 'top' else lab.area_id)
    scanner.assert_not_called()
    lab.assert_private(name)
    assert lab.request(lab.normal, 'get', f'/admin/file-queue/{entry_id}/download').status_code == 403
    preview = lab.request(lab.sysop, 'get', f'/admin/file-queue/{entry_id}/download')
    assert preview.status_code == 200 and preview.data == lab.content
    lab.request(lab.normal, 'post', f'/file-areas/{lab.area_id}/share/{name}',
                data={'csrf_token': lab.csrf(lab.normal)})
    with lab.app.app_context():
        assert SharedFileLink.query.count() == 0
        db.session.add(SharedFileLink(token='synthetic-stale-pending-link', created_by_id=lab.author_id,
                                     file_area_id=lab.area_id, filename=name))
        db.session.commit()
    lab.assert_private(name, token='synthetic-stale-pending-link')


@pytest.mark.parametrize('reason', ['scanner not installed', 'scan timed out', 'scanner error', 'raised'])
@pytest.mark.parametrize('route,actor', [
    ('gallery', 'normal'), ('area', 'normal'), ('smart', 'normal'), ('top', 'normal'),
    ('gallery', 'sysop'), ('area', 'sysop'), ('smart', 'sysop'), ('manage', 'sysop'),
])
def test_optional_scanner_preserves_direct_uploads(lab, scanner, reason, route, actor):
    from anetbbs.models import FileQueueEntry, FileUpload
    from anetbbs.features.virus_scan import ScanResult
    lab.app.config['FILE_MOD_QUEUE_ENABLED'] = False
    if reason == 'raised':
        scanner.side_effect = RuntimeError('synthetic scanner failure')
    else:
        scanner.return_value = ScanResult(False, '', reason, reason != 'scanner not installed')
    response = lab.upload(route, 'optional-scan.txt', client=getattr(lab, actor))
    assert response.status_code == 302
    scanner.assert_called_once()
    with lab.app.app_context():
        assert FileQueueEntry.query.count() == 0
        record = FileUpload.query.one()
        assert record.is_public
        assert record.uploader_id == (lab.author_id if actor == 'normal' else lab.sysop_id)
        assert Path(record.file_path).read_bytes() == lab.content


@pytest.mark.parametrize('route', ['area', 'top'])
def test_approval_rescans_rejects_infection_and_keeps_original_author(lab, scanner, route):
    from anetbbs.models import db, FileQueueEntry, FileUpload
    from anetbbs.features.virus_scan import ScanResult
    name = route + '-review.txt'
    lab.upload(route, name)
    entry_id, _, private = lab.pending()
    scanner.assert_not_called()
    scanner.return_value = ScanResult(True, 'Synthetic.Signature', 'infected', True)
    lab.review(entry_id, 'approve')
    assert private.read_bytes() == lab.content
    with lab.app.app_context():
        assert db.session.get(FileQueueEntry, entry_id).status == 'pending'
        assert FileUpload.query.count() == 0
    lab.assert_private(name)
    scanner.return_value = ScanResult(False, '', 'clean', True)
    lab.review(entry_id, 'approve')
    assert scanner.call_count == 2
    with lab.app.app_context():
        entry = db.session.get(FileQueueEntry, entry_id)
        record = FileUpload.query.one()
        assert entry.status == 'approved' and entry.published_upload_id == record.id
        assert record.uploader_id == lab.author_id and Path(record.file_path).read_bytes() == lab.content
        record_id = record.id
    assert lab.request(lab.anonymous, 'get', f'/files/download/{record_id}').data == lab.content
    lab.review(entry_id, 'approve')
    assert scanner.call_count == 2
    with lab.app.app_context():
        assert FileUpload.query.count() == 1


@pytest.mark.parametrize('route', ['area', 'top'])
def test_moderation_approval_keeps_scanner_optional(lab, scanner, route):
    from anetbbs.models import db, FileQueueEntry, FileUpload
    from anetbbs.features.virus_scan import ScanResult
    name = route + '-optional-review.txt'
    lab.upload(route, name)
    entry_id, _, private = lab.pending()
    scanner.assert_not_called()
    lab.assert_private(name)
    scanner.return_value = ScanResult(False, '', 'scanner not installed', False)
    response = lab.review(entry_id, 'approve')
    assert response.status_code == 302
    scanner.assert_called_once()
    assert not private.exists()
    with lab.app.app_context():
        record = FileUpload.query.one()
        assert db.session.get(FileQueueEntry, entry_id).published_upload_id == record.id
        assert record.is_public and record.uploader_id == lab.author_id
        assert Path(record.file_path).read_bytes() == lab.content


def test_approval_rechecks_author_permissions_before_scanning(lab, scanner):
    from anetbbs.models import db, User, FileQueueEntry, FileUpload
    lab.upload(name='revoked.txt')
    entry_id, _, private = lab.pending()
    with lab.app.app_context():
        db.session.get(User, lab.author_id).is_locked = True
        db.session.commit()
    lab.review(entry_id, 'approve')
    scanner.assert_not_called()
    assert private.exists()
    with lab.app.app_context():
        assert db.session.get(FileQueueEntry, entry_id).status == 'pending'
        assert FileUpload.query.count() == 0


def test_csrf_and_normal_account_cannot_approve_pending(lab, scanner):
    from anetbbs.models import db, FileQueueEntry, FileUpload
    assert lab.upload(csrf=False).status_code == 400
    lab.upload()
    entry_id, _, _ = lab.pending()
    assert lab.review(entry_id, 'approve', csrf=False).status_code == 400
    assert lab.review(entry_id, 'approve', client=lab.normal).status_code == 403
    with lab.app.app_context():
        assert db.session.get(FileQueueEntry, entry_id).status == 'pending'
        assert FileUpload.query.count() == 0
    scanner.assert_not_called()


def test_approved_review_history_cannot_be_deleted_to_unlock_author_withdrawal(lab, scanner):
    from anetbbs.models import db, FileQueueEntry, FileUpload
    name = 'approved-history.txt'
    entry_id, record_id, token = lab.approved(scanner, name)
    with lab.app.app_context():
        entry = db.session.get(FileQueueEntry, entry_id)
        decision = (entry.status, entry.published_upload_id, entry.user_id,
                    entry.reviewed_by_id, entry.reviewed_at)
    assert lab.review(entry_id, 'delete', client=lab.normal).status_code == 403
    assert lab.review(entry_id, 'delete').status_code == 302
    # Removing a review row must not convert a reviewed publication into an
    # unreviewed owner-deletable upload. Check the actual owner endpoint too.
    response = lab.request(lab.normal, 'post', f'/files/delete/{record_id}',
                           data={'csrf_token': lab.csrf(lab.normal)})
    assert response.status_code == 403
    with lab.app.app_context():
        entry = db.session.get(FileQueueEntry, entry_id)
        assert entry is not None
        assert (entry.status, entry.published_upload_id, entry.user_id,
                entry.reviewed_by_id, entry.reviewed_at) == decision
        assert db.session.get(FileUpload, record_id).is_public
    assert (lab.storage / name).read_bytes() == lab.content
    response = lab.request(lab.anonymous, 'get', '/file-areas/shared/' + token)
    assert response.status_code == 200 and response.data == lab.content
    scanner.assert_called_once()


def test_sysop_replacement_keeps_latest_public_version_visible_in_warm_listing(lab, scanner):
    from anetbbs.models import db, FileQueueEntry, FileUpload
    from anetbbs.web import file_areas as views
    name = 'same-name.txt'
    entry_id, old_id, token = lab.approved(scanner, name)
    cache, key = lab.warm(name)
    assert any(row['name'] == name for row in cache._snapshot(cache._path(key) + '.json')['files'])
    replacement = b'Distinct new bytes from the SysOp replacement.\n'
    response = lab.upload('manage', name, client=lab.sysop, content=replacement)
    assert response.status_code == 302
    with lab.app.app_context():
        old = db.session.get(FileUpload, old_id)
        latest = FileUpload.query.filter_by(is_public=True).one()
        assert latest.id > old_id and latest.uploader_id == lab.sysop_id
        assert not old.is_public and Path(old.file_path).read_bytes() == lab.content
        assert db.session.get(FileQueueEntry, entry_id).status == 'withdrawn'
        assert Path(latest.file_path).read_bytes() == replacement
        latest_id = latest.id
    # The last good NAS snapshot has the old name. While a refresh fails, the
    # older withdrawn row must not hide the newer public row with that name.
    with patch.object(views, '_scan_area', side_effect=OSError('synthetic NAS refresh failure')):
        listing = lab.request(lab.normal, 'get', f'/file-areas/{lab.area_id}')
        assert listing.status_code == 200
        assert f'/file-areas/{lab.area_id}/{name}'.encode() in listing.data
        wait_cache(cache)
        listing = lab.request(lab.normal, 'get', f'/file-areas/{lab.area_id}')
        assert f'/file-areas/{lab.area_id}/{name}'.encode() in listing.data
    gallery = lab.request(lab.normal, 'get', '/files/')
    assert f'/files/download/{latest_id}'.encode() in gallery.data
    for client, url in [(lab.normal, f'/file-areas/{lab.area_id}/{name}'),
                        (lab.anonymous, f'/files/download/{latest_id}')]:
        download = lab.request(client, 'get', url)
        assert download.status_code == 200 and download.data == replacement
    assert lab.request(lab.anonymous, 'get', f'/files/download/{old_id}').status_code == 404
    assert lab.request(lab.anonymous, 'get', '/file-areas/shared/' + token).status_code == 404
    assert scanner.call_count == 2


def test_withdrawal_hides_hot_and_persisted_stale_cache_without_nas_access(lab, scanner):
    from anetbbs.models import db, FileQueueEntry, FileUpload, SharedFileLink
    from anetbbs.web import file_areas as views
    name = 'withdrawn.txt'
    entry_id, record_id, token = lab.approved(scanner, name)
    cache, key = lab.warm(name)
    path = cache._path(key) + '.json'
    old_snapshot = cache._snapshot(path)
    assert any(row['name'] == name for row in old_snapshot['files'])
    lab.review(entry_id, 'withdraw')
    lab.assert_private(name, record_id, token)
    with lab.app.app_context():
        assert db.session.get(FileQueueEntry, entry_id).status == 'withdrawn'
        assert not db.session.get(FileUpload, record_id).is_public
        assert SharedFileLink.query.one().is_revoked
    # Model a stale persisted snapshot from another worker during NAS outage.
    # Database visibility must win before a replacement scan can finish.
    cache._write(path, old_snapshot)
    with patch.object(views, '_scan_area', side_effect=OSError('synthetic NAS unavailable')):
        lab.assert_private(name, record_id, token)
        wait_cache(cache)
        lab.assert_private(name, record_id, token)


def test_withdrawal_during_inflight_scan_cannot_resurrect_cached_file(lab, scanner):
    from anetbbs.web import file_areas as views
    name = 'inflight-withdrawn.txt'
    entry_id, record_id, token = lab.approved(scanner, name)
    cache, key = lab.warm(name)
    scanned, release = native_event(), native_event()
    original = views._scan_area
    def delayed_scan(*args, **kwargs):
        rows = original(*args, **kwargs)
        assert any(row['name'] == name for row in rows), 'in-flight positive control must capture old row'
        scanned.set()
        assert release.wait(5)
        return rows
    try:
        with patch.object(views, '_scan_area', side_effect=delayed_scan):
            cache.invalidate(key)
            lab.request(lab.normal, 'get', f'/file-areas/{lab.area_id}')
            wait_until(scanned.is_set)
            lab.review(entry_id, 'withdraw')
            lab.assert_private(name, record_id, token)
            release.set()
            wait_cache(cache)
        lab.assert_private(name, record_id, token)
        wait_cache(cache)
        lab.assert_private(name, record_id, token)
    finally:
        release.set()
        wait_cache(cache)


def test_cross_filesystem_approval_and_rollback_preserve_public_bytes(lab, scanner):
    """The Linux lab supplies /tmp tmpfs and /out on another filesystem."""
    from werkzeug.datastructures import FileStorage
    from anetbbs.models import db, FileArea, FileQueueEntry, FileUpload, User
    from anetbbs.features.file_ingest import submit_upload, withdraw_entry
    output = Path(os.environ.get('ANETBBS_TEST_OUTPUT_DIR', '/out'))
    if not output.is_dir() or not os.access(output, os.W_OK):
        pytest.skip('no writable isolated output mount for a cross-filesystem storage test')
    if not Path('/tmp').is_dir() or output.stat().st_dev == Path('/tmp').stat().st_dev:
        pytest.skip('/tmp and isolated output mount do not provide distinct filesystem devices')
    with tempfile.TemporaryDirectory(prefix='moderation-private-', dir=output) as private, \
            tempfile.TemporaryDirectory(prefix='moderation-area-', dir='/tmp') as public:
        lab.app.config['DATA_DIR'] = private
        lab.storage = Path(public)
        with lab.app.app_context():
            db.session.get(FileArea, lab.area_id).storage_path = public
            db.session.commit()
        assert Path(private).stat().st_dev != lab.storage.stat().st_dev
        name = 'cross-filesystem.txt'
        entry_id, record_id, token = lab.approved(scanner, name)
        with lab.app.app_context():
            actor = db.session.get(User, lab.sysop_id)
            area = db.session.get(FileArea, lab.area_id)
            # A failed replacement must restore the original publication,
            # even though its private rollback copy lives on another device.
            with patch.object(db.session, 'commit', side_effect=RuntimeError('synthetic replacement commit failure')):
                with pytest.raises(RuntimeError, match='replacement commit failure'):
                    submit_upload(FileStorage(stream=io.BytesIO(b'replacement must not survive'), filename=name),
                                  actor, area)
            assert (lab.storage / name).read_bytes() == lab.content
            assert FileUpload.query.count() == 1
            assert db.session.get(FileUpload, record_id).is_public
            assert db.session.get(FileQueueEntry, entry_id).status == 'approved'
            # Exercise the reverse direction as well: failed withdrawal
            # restores public bytes from the other-device private backup.
            with patch.object(db.session, 'commit', side_effect=RuntimeError('synthetic withdrawal commit failure')):
                with pytest.raises(RuntimeError, match='withdrawal commit failure'):
                    withdraw_entry(db.session.get(FileQueueEntry, entry_id), actor)
            assert (lab.storage / name).read_bytes() == lab.content
            assert db.session.get(FileUpload, record_id).is_public
            assert db.session.get(FileQueueEntry, entry_id).status == 'approved'
        assert lab.request(lab.anonymous, 'get', '/file-areas/shared/' + token).data == lab.content
        lab.review(entry_id, 'withdraw')
        lab.assert_private(name, record_id, token)
        with lab.app.app_context():
            record = db.session.get(FileUpload, record_id)
            assert not record.is_public and Path(record.file_path).read_bytes() == lab.content
            assert Path(record.file_path).stat().st_dev == Path(private).stat().st_dev
        cache = lab.app.extensions.get('file_listing_cache')
        if cache:
            wait_cache(cache)


class TerminalSession:
    def __init__(self, user_id, answers=('Z', '', '')):
        self.user = {'id': user_id, 'language': 'en'}
        self.answers, self.written = iter(answers), []

    async def read_line(self, prompt=''):
        return next(self.answers, '')

    async def write(self, text):
        self.written.append(text)


@pytest.mark.parametrize('batch', [False, True], ids=['single', 'batch'])
def test_terminal_cannot_send_a_pending_private_payload(lab, scanner, batch):
    from anetbbs.features.bbs_ui import BBSMenuUI
    from anetbbs.features.file_quota import consume_quota
    from anetbbs.models import db, FileQueueEntry, FileQuotaTier, FileQuotaUsage
    assert lab.upload(name='terminal-private.txt').status_code == 302
    entry_id, name, private = lab.pending()
    with lab.app.app_context():
        db.session.add(FileQuotaTier(min_access_level=0, daily_quota_bytes=1000))
        db.session.commit()
    session = TerminalSession(lab.author_id, answers=('X', ''))
    session._log_activity = lambda *args: None
    ui = object.__new__(BBSMenuUI)
    ui.session = session
    # Even a forged browser selection with a valid public area ID must not
    # turn a known private quarantine path into an admitted transfer.
    file = {'name': name, 'size': len(lab.content), 'path': str(private),
            'area_id_for_web': lab.area_id}
    with patch('anetbbs.features.bbs_ui._app', return_value=lab.app), \
            patch('anetbbs.features.xfer.send_file', new_callable=AsyncMock) as transport, \
            patch('anetbbs.features.file_quota.consume_quota', wraps=consume_quota) as consume:
        operation = ui._batch_download([file], 'http://web', ['xmodem']) if batch else \
            ui._download_file(file, 'http://web', ['xmodem'])
        asyncio.run(operation)
    transport.assert_not_called()
    consume.assert_not_called()
    assert private.read_bytes() == lab.content
    with lab.app.app_context():
        entry = db.session.get(FileQueueEntry, entry_id)
        assert entry.status == 'pending' and entry.published_upload_id is None
        usage = FileQuotaUsage.query.filter_by(user_id=lab.author_id).first()
        assert (usage.bytes_used_today if usage else 0) == 0


def test_terminal_receiver_uses_private_queue_and_preserves_contributor(lab, scanner):
    from anetbbs.features.bbs_ui import BBSMenuUI
    from anetbbs.models import FileQueueEntry, FileUpload
    received = lab.root / 'received'
    received.mkdir()
    source = received / 'payload'
    source.write_bytes(lab.content)
    ui = object.__new__(BBSMenuUI)
    ui.session = TerminalSession(lab.author_id)
    with patch('anetbbs.features.bbs_ui._app', return_value=lab.app), \
            patch('anetbbs.features.xfer.recv_file', new_callable=AsyncMock,
                  return_value=[('terminal-pending.txt', str(source))]) as receive, \
            patch('anetbbs.features.bbs_ui.asyncio.sleep', new_callable=AsyncMock):
        asyncio.run(ui._upload_terminal_file(lab.area_id, '/synthetic/caller-directory-not-authoritative',
                                            ['zmodem'], storage_path='/synthetic/caller-area-not-authoritative'))
    receive.assert_called_once()
    scanner.assert_not_called()
    with lab.app.app_context():
        entry = FileQueueEntry.query.one()
        assert (entry.status, entry.user_id, entry.file_area_id) == ('pending', lab.author_id, lab.area_id)
        assert Path(entry.quarantine_path).read_bytes() == lab.content
        assert FileUpload.query.count() == 0
    assert not source.exists() and not (lab.storage / 'terminal-pending.txt').exists()
    assert 'pending sysop approval' in ''.join(ui.session.written)
    lab.assert_private('terminal-pending.txt')


@pytest.mark.parametrize('action,status', [('A', 'approved'), ('X', 'rejected')])
def test_terminal_review_delegates_to_shared_real_policy(lab, scanner, action, status):
    from anetbbs.features.bbs_ui import BBSMenuUI
    from anetbbs.features import file_ingest
    from anetbbs.models import db, FileQueueEntry
    lab.upload(name='terminal-review.txt')
    entry_id, _, _ = lab.pending()
    ui = object.__new__(BBSMenuUI)
    ui.session = TerminalSession(lab.sysop_id, answers=('synthetic review reason', ''))
    async def select_action(title, fetch, render, hints, *, actions, **kwargs):
        row, = fetch()
        assert row[0] == entry_id
        await actions[action](ui, row)
    ui._sysop_record_list = select_action
    with patch('anetbbs.features.bbs_ui._app', return_value=lab.app), \
            patch.object(file_ingest, 'approve_entry', wraps=file_ingest.approve_entry) as approve, \
            patch.object(file_ingest, 'reject_entry', wraps=file_ingest.reject_entry) as reject:
        asyncio.run(ui.sysop_file_queue())
    (approve if action == 'A' else reject).assert_called_once()
    (reject if action == 'A' else approve).assert_not_called()
    with lab.app.app_context():
        assert db.session.get(FileQueueEntry, entry_id).status == status
