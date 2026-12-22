"""Regression tests for the post-v1.1.95 audit of moderated file intake.

Each test pins one fix:
  - the SQLite queue upgrade is not blocked by orphan rows in unrelated
    tables (still blocked by orphans in file_queue itself);
  - terminal uploads and download snapshots run off the event loop, and a
    download keeps its real filename;
  - publication falls back to a copy where hard links are unsupported;
  - terminal uploads into an area with no storage path work again;
  - legacy non-public rows whose file never moved stay listed;
  - one misconfigured area no longer breaks downloads elsewhere;
  - publication markers left by a crash are reconciled at startup;
  - every process honours an unfinished queue upgrade, and notices when
    another process completes it;
  - a row whose file is already gone can be withdrawn;
  - approval renames on a name clash;
  - private storage sweeps and owner deletes don't keep files forever.
"""
import asyncio
from contextlib import closing
import os
from pathlib import Path
import sqlite3
import time
from unittest.mock import AsyncMock, patch

import pytest

from tests.test_file_upload_moderation import app, lab, scanner, TerminalSession  # noqa: F401
from tests.test_file_queue_migration import legacy, startup_app  # noqa: F401


# ---------------------------------------------------------------- migration

def test_unrelated_orphan_rows_do_not_block_queue_upgrade(legacy):  # noqa: F811
    from anetbbs.features.file_queue_schema import migrate_file_queue_startup
    with closing(sqlite3.connect(legacy)) as connection:
        connection.executescript("""
            CREATE TABLE tic_files(id INTEGER PRIMARY KEY,
                                   file_upload_id INTEGER REFERENCES file_uploads(id));
            INSERT INTO tic_files VALUES (1, 999999);
        """)
        connection.commit()
    app = startup_app(legacy)
    result = migrate_file_queue_startup(app)
    assert result is not None and result['changed'] is True
    assert app.config['FILE_QUEUE_MIGRATION_FAILED'] is False


def test_orphan_rows_in_file_queue_still_block_upgrade(legacy):  # noqa: F811
    from anetbbs.features.file_queue_schema import migrate_file_queue_startup
    with closing(sqlite3.connect(legacy)) as connection:
        connection.execute("INSERT INTO file_queue VALUES (9,10,4242,'x.txt','/p/x',NULL,1,"
                           "'pending',NULL,NULL,NULL,'2026-12-03')")
        connection.commit()
    app = startup_app(legacy)
    assert migrate_file_queue_startup(app) is None
    assert app.config['FILE_QUEUE_MIGRATION_FAILED'] is True
    assert not list(legacy.parent.glob('.file-queue-migration-backups/*'))


def test_bare_published_column_from_interim_builds_is_upgraded(legacy):  # noqa: F811
    # Exact layout seen on a live install: published_upload_id appended as a
    # bare column (no foreign key, no unique index), file_area_id NOT NULL.
    from anetbbs.features.file_queue_schema import migrate_file_queue_startup
    with closing(sqlite3.connect(legacy)) as connection:
        connection.execute('ALTER TABLE file_queue ADD COLUMN published_upload_id INTEGER')
        connection.executescript("""
            CREATE INDEX ix_file_queue_status ON file_queue(status);
            CREATE INDEX ix_file_queue_user_id ON file_queue(user_id);
        """)
        connection.commit()
    app = startup_app(legacy)
    result = migrate_file_queue_startup(app)
    assert result is not None and result['changed'] is True
    assert app.config['FILE_QUEUE_MIGRATION_FAILED'] is False
    with closing(sqlite3.connect(legacy)) as connection:
        columns = [row[1] for row in connection.execute('PRAGMA table_info(file_queue)')]
        assert columns.count('published_upload_id') == 1
        refs = {(row[2], row[3]) for row in connection.execute('PRAGMA foreign_key_list(file_queue)')}
        assert ('file_uploads', 'published_upload_id') in refs
        notnull = {row[1]: row[3] for row in connection.execute('PRAGMA table_info(file_queue)')}
        assert notnull['file_area_id'] == 0
        assert connection.execute('SELECT count(*) FROM file_queue').fetchone()[0] == 3
    # Second start sees the finished layout and changes nothing.
    again = migrate_file_queue_startup(startup_app(legacy))
    assert again is not None and again['changed'] is False


def test_bare_published_column_in_use_needs_review(legacy):  # noqa: F811
    from anetbbs.features.file_queue_schema import migrate_file_queue_startup
    with closing(sqlite3.connect(legacy)) as connection:
        connection.execute('ALTER TABLE file_queue ADD COLUMN published_upload_id INTEGER')
        connection.execute('UPDATE file_queue SET published_upload_id=100 WHERE id=2')
        connection.commit()
    before = legacy.read_bytes()
    app = startup_app(legacy)
    assert migrate_file_queue_startup(app) is None
    assert legacy.read_bytes() == before


def test_bare_published_column_with_unique_index_needs_review(legacy):  # noqa: F811
    from anetbbs.features.file_queue_schema import migrate_file_queue_startup
    with closing(sqlite3.connect(legacy)) as connection:
        connection.execute('ALTER TABLE file_queue ADD COLUMN published_upload_id INTEGER')
        connection.execute('CREATE UNIQUE INDEX odd ON file_queue(published_upload_id)')
        connection.commit()
    app = startup_app(legacy)
    assert migrate_file_queue_startup(app) is None
    assert app.config['FILE_QUEUE_MIGRATION_FAILED'] is True


def test_readiness_check_lifts_guard_when_another_process_upgraded(legacy):  # noqa: F811
    from anetbbs.features import file_queue_schema as schema
    from anetbbs.models import db
    app = startup_app(legacy, uploads_enabled=True)
    db.init_app(app)
    try:
        with patch.object(schema, '_apply_migration',
                          side_effect=sqlite3.OperationalError('synthetic')):
            assert schema.migrate_file_queue_startup(app) is None
        assert app.config['FILE_UPLOADS_ENABLED'] is False
        assert schema.queue_schema_ready(app, max_age=0) is False
        # "Another process" completes the upgrade.
        schema.migrate_file_queue_sqlite(legacy, offline_confirmed=True)
        assert schema.queue_schema_ready(app, max_age=0) is True
        assert app.config['FILE_QUEUE_MIGRATION_FAILED'] is False
        assert app.config['FILE_UPLOADS_ENABLED'] is True
    finally:
        with app.app_context():
            db.session.remove()
            db.engine.dispose()


def test_unready_schema_blocks_intake_in_any_process(lab):  # noqa: F811
    from anetbbs.features.file_ingest import UploadError, authorize_upload
    with lab.app.app_context(), \
            patch('anetbbs.features.file_queue_schema.queue_schema_ready', return_value=False):
        with pytest.raises(UploadError) as raised:
            authorize_upload({'id': lab.author_id})
    assert raised.value.status == 503


# ------------------------------------------------------- event loop / names

def _ticker(stop, counter):
    async def run():
        while not stop.is_set():
            counter.append(1)
            await asyncio.sleep(0.02)
    return run()


def _slow(real, counter, need=5, ceiling=10):
    """Wrap a blocking call so it holds on until the event loop has ticked
    `need` more times while it runs (or `ceiling` seconds pass). Run off
    the loop, the ticker keeps going and the call returns quickly; run on
    the loop (the regression), no tick can happen during it. wrapper.during
    records the ticks seen, so the check is about order, not elapsed time."""
    def wrapper(*args, **kwargs):
        start = len(counter)
        deadline = time.monotonic() + ceiling
        while len(counter) - start < need and time.monotonic() < deadline:
            time.sleep(0.005)
        wrapper.during = max(wrapper.during, len(counter) - start)
        return real(*args, **kwargs)
    wrapper.during = 0
    return wrapper


def test_terminal_upload_scan_runs_off_the_event_loop(lab, scanner):  # noqa: F811
    from anetbbs.features.bbs_ui import BBSMenuUI
    lab.app.config['FILE_MOD_QUEUE_ENABLED'] = False
    received = lab.root / 'received'
    received.mkdir()
    source = received / 'payload'
    source.write_bytes(lab.content)
    ui = object.__new__(BBSMenuUI)
    ui.session = TerminalSession(lab.author_id)
    ticks = []
    scanner.side_effect = slow = _slow(lambda path: scanner.return_value, ticks)

    async def scenario():
        stop = asyncio.Event()
        tick = asyncio.ensure_future(_ticker(stop, ticks))
        await ui._upload_terminal_file(lab.area_id, '/x', ['zmodem'], storage_path='/x')
        stop.set()
        await tick

    with patch('anetbbs.features.bbs_ui._app', return_value=lab.app), \
            patch('anetbbs.features.xfer.recv_file', new_callable=AsyncMock,
                  return_value=[('loop-test.txt', str(source))]), \
            patch('anetbbs.features.bbs_ui.asyncio.sleep', new=_real_sleep_only_for_ticker()):
        asyncio.run(scenario())
    assert (lab.storage / 'loop-test.txt').read_bytes() == lab.content
    # Blocking the loop during the scan would allow no tick while it runs.
    assert slow.during >= 5, 'the event loop did not run while the scan was in progress'


def _real_sleep_only_for_ticker():
    real = asyncio.sleep

    async def sleep(delay, *args, **kwargs):
        # The UI's 1-second "begin your send" pause is skipped; the
        # ticker's short sleeps are real.
        return await real(delay if delay < 0.5 else 0, *args, **kwargs)
    return sleep


def test_terminal_download_snapshot_off_loop_and_keeps_real_name(lab):  # noqa: F811
    from anetbbs.features.bbs_ui import BBSMenuUI
    target = lab.storage / 'two words.txt'
    target.write_bytes(lab.content)
    session = TerminalSession(lab.author_id, answers=('X', ''))
    session._log_activity = lambda *args: None
    ui = object.__new__(BBSMenuUI)
    ui.session = session
    seen = {}

    async def fake_send(sess, path, protocol):
        seen['name'] = os.path.basename(path)
        seen['bytes'] = Path(path).read_bytes()
        seen['path'] = path
        return True

    file = {'name': 'two words.txt', 'size': len(lab.content), 'path': str(target),
            'area_id_for_web': lab.area_id}
    ticks = []

    async def scenario():
        stop = asyncio.Event()
        tick = asyncio.ensure_future(_ticker(stop, ticks))
        await ui._download_file(file, 'http://web', ['xmodem'])
        stop.set()
        await tick

    real_link = os.link
    with patch('anetbbs.features.bbs_ui._app', return_value=lab.app), \
            patch('anetbbs.features.xfer.send_file', new=fake_send), \
            patch('anetbbs.features.bbs_ui.asyncio.sleep', new=_real_sleep_only_for_ticker()), \
            patch('os.link', new=(slow := _slow(real_link, ticks))):
        asyncio.run(scenario())
    assert seen['name'] == 'two words.txt'
    assert seen['bytes'] == lab.content
    assert not os.path.exists(seen['path'])
    assert slow.during >= 5, 'the event loop did not run while the snapshot was taken'


def test_download_name_falls_back_only_for_unsafe_names():
    from anetbbs.features.bbs_ui import _download_name
    assert _download_name('two words.txt') == 'two words.txt'
    assert _download_name('../etc/passwd') == 'etc_passwd'
    assert _download_name('.hidden') == 'hidden'
    assert _download_name('esc\x1b[2J.txt') != 'esc\x1b[2J.txt'
    assert _download_name('') == 'download'


# ------------------------------------------------------------- publication

def test_publication_falls_back_to_copy_without_hard_links(lab, scanner):  # noqa: F811
    from anetbbs.models import FileUpload
    import errno

    def no_links(*args, **kwargs):
        raise OSError(errno.EPERM, 'Operation not permitted')

    with patch('anetbbs.features.file_ingest.os.link', new=no_links):
        response = lab.upload(client=lab.sysop, name='fat32.txt')
    assert response.status_code == 302
    assert (lab.storage / 'fat32.txt').read_bytes() == lab.content
    with lab.app.app_context():
        assert FileUpload.query.filter_by(filename='fat32.txt', is_public=True).count() == 1
    assert not [p for p in lab.storage.iterdir() if p.name.startswith('.upload-')]


def test_terminal_upload_into_area_without_storage_path(lab, scanner):  # noqa: F811
    from anetbbs.features.bbs_ui import BBSMenuUI
    from anetbbs.models import db, FileArea, FileUpload
    lab.app.config['FILE_MOD_QUEUE_ENABLED'] = False
    with lab.app.app_context():
        area = FileArea(tag='LAB.NOPATH', name='No path', storage_path=None,
                        is_active=True, upload_permission='users', min_access_level=0)
        db.session.add(area)
        db.session.commit()
        area_id = area.id
    received = lab.root / 'received-nopath'
    received.mkdir()
    source = received / 'payload'
    source.write_bytes(lab.content)
    ui = object.__new__(BBSMenuUI)
    ui.session = TerminalSession(lab.author_id)
    with patch('anetbbs.features.bbs_ui._app', return_value=lab.app), \
            patch('anetbbs.features.xfer.recv_file', new_callable=AsyncMock,
                  return_value=[('nopath.txt', str(source))]), \
            patch('anetbbs.features.bbs_ui.asyncio.sleep', new_callable=AsyncMock):
        asyncio.run(ui._upload_terminal_file(area_id, '/x', ['zmodem']))
    with lab.app.app_context():
        record = FileUpload.query.filter_by(file_area_id=area_id).one()
        assert record.is_public and record.original_filename == 'nopath.txt'
        assert Path(record.file_path).parent == Path(lab.app.config['UPLOADS_DIR']).resolve()
        assert Path(record.file_path).read_bytes() == lab.content


def test_approval_renames_on_name_clash(lab, scanner):  # noqa: F811
    from anetbbs.features.file_ingest import approve_entry
    from anetbbs.models import db, FileQueueEntry, User
    assert lab.upload(name='clash.txt').status_code == 302
    entry_id, _, _ = lab.pending()
    (lab.storage / 'clash.txt').write_bytes(b'already here')
    with lab.app.app_context():
        entry = db.session.get(FileQueueEntry, entry_id)
        record = approve_entry(entry, db.session.get(User, lab.sysop_id))
        assert record.filename == f'clash-{entry_id}.txt'
    assert (lab.storage / 'clash.txt').read_bytes() == b'already here'
    assert (lab.storage / f'clash-{entry_id}.txt').read_bytes() == lab.content


# ----------------------------------------------------------------- listing

def test_legacy_non_public_row_with_file_in_place_stays_listed(lab):  # noqa: F811
    from anetbbs.models import db, FileArea, FileUpload
    from anetbbs.web.file_areas import _visible_listing_files
    (lab.storage / 'ftp-sysop.txt').write_bytes(b'x')
    with lab.app.app_context():
        db.session.add_all([
            FileUpload(uploader_id=lab.sysop_id, filename='ftp-sysop.txt',
                       original_filename='ftp-sysop.txt', file_size=1,
                       file_path=str(lab.storage / 'ftp-sysop.txt'),
                       file_area_id=lab.area_id, is_public=False),
            FileUpload(uploader_id=lab.sysop_id, filename='withdrawn.txt',
                       original_filename='withdrawn.txt', file_size=1,
                       file_path=str(lab.root / 'data/file-queue/.withdrawn-abc'),
                       file_area_id=lab.area_id, is_public=False),
        ])
        db.session.commit()
        area = db.session.get(FileArea, lab.area_id)
        rows = _visible_listing_files(area, [{'name': 'ftp-sysop.txt'}, {'name': 'withdrawn.txt'}])
    assert [r['name'] for r in rows] == ['ftp-sysop.txt']


def test_misconfigured_area_blocks_uploads_but_not_downloads(lab):  # noqa: F811
    from anetbbs.models import db, FileArea
    (lab.storage / 'readable.txt').write_bytes(lab.content)
    with lab.app.app_context():
        db.session.add(FileArea(tag='LAB.BAD', name='Bad', storage_path=lab.app.config['DATA_DIR'],
                                is_active=True, upload_permission='users', min_access_level=0))
        db.session.commit()
    response = lab.request(lab.normal, 'get', f'/file-areas/{lab.area_id}/readable.txt')
    assert response.status_code == 200, response.data
    from anetbbs.features.file_ingest import UploadError, authorize_upload
    with lab.app.app_context(), pytest.raises(UploadError) as raised:
        authorize_upload({'id': lab.author_id})
    assert raised.value.key == 'files.intake.private_storage'


# ----------------------------------------------------------------- recovery

def test_startup_recovery_removes_uncommitted_publication(lab):  # noqa: F811
    from anetbbs.features import file_ingest
    from anetbbs.features.file_publication_journal import begin_journal, unfinished_journal
    with lab.app.app_context():
        qdir = file_ingest._private_directory()
        directory = file_ingest._target_directory(
            file_ingest.db.session.get(file_ingest.FileArea, lab.area_id))
        dest = os.path.join(directory, 'half-published.txt')
        Path(dest).write_bytes(b'uncommitted')
        begin_journal(qdir, directory, {'operation': 'publish', 'filename': 'half-published.txt',
                                        'destination': dest, 'staging': None})
        assert unfinished_journal(qdir, directory)
    results = file_ingest.recover_publication_journals(lab.app)
    assert results and results[0][1] == 'removed uncommitted file'
    assert not os.path.exists(dest)
    with lab.app.app_context():
        assert not unfinished_journal(file_ingest._qdir(), directory)


def test_startup_recovery_restores_interrupted_withdrawal(lab, scanner):  # noqa: F811
    from anetbbs.features import file_ingest
    from anetbbs.features.file_publication_journal import begin_journal
    from anetbbs.models import FileUpload
    assert lab.upload(client=lab.sysop, name='keep.txt').status_code == 302
    public = lab.storage / 'keep.txt'
    with lab.app.app_context():
        record = FileUpload.query.filter_by(filename='keep.txt').one()
        qdir = file_ingest._private_directory()
        private = os.path.join(qdir, '.withdrawn-crash')
        Path(private).write_bytes(public.read_bytes())
        directory = file_ingest._target_directory(record.file_area)
        begin_journal(qdir, directory, {'operation': 'withdraw', 'filename': 'keep.txt',
                                        'destination': str(public), 'backup': private,
                                        'upload_id': record.id})
        public.unlink()  # crash after unlink, before the DB commit
    file_ingest.recover_publication_journals(lab.app)
    assert public.read_bytes() == lab.content
    assert not os.path.exists(private)


def test_withdraw_row_whose_file_is_gone(lab, scanner):  # noqa: F811
    from anetbbs.features.file_ingest import withdraw_own_upload
    from anetbbs.models import db, FileUpload, User
    lab.app.config['FILE_MOD_QUEUE_ENABLED'] = False
    assert lab.upload(name='vanished.txt').status_code == 302
    (lab.storage / 'vanished.txt').unlink()
    with lab.app.app_context():
        record = FileUpload.query.filter_by(filename='vanished.txt').one()
        withdraw_own_upload(record, db.session.get(User, lab.author_id))
        assert db.session.get(FileUpload, record.id).is_public is False


def test_owner_delete_does_not_keep_private_copy(lab, scanner):  # noqa: F811
    from anetbbs.features.file_ingest import withdraw_own_upload
    from anetbbs.models import db, FileUpload, User
    lab.app.config['FILE_MOD_QUEUE_ENABLED'] = False
    assert lab.upload(name='mine.txt').status_code == 302
    with lab.app.app_context():
        record = FileUpload.query.filter_by(filename='mine.txt').one()
        withdraw_own_upload(record, db.session.get(User, lab.author_id))
        record = db.session.get(FileUpload, record.id)
        assert record.is_public is False
        assert not os.path.exists(record.file_path)
    assert not (lab.storage / 'mine.txt').exists()


def test_sweep_removes_stale_unreferenced_private_files(lab):  # noqa: F811
    from anetbbs.features import file_ingest
    with lab.app.app_context():
        qdir = Path(file_ingest._private_directory())
    stale = qdir / '.intake-old-x.txt'
    fresh = qdir / '.intake-new-x.txt'
    orphan = qdir / '.withdrawn-orphan'
    for path in (stale, fresh, orphan):
        path.write_bytes(b'x')
    old = time.time() - 3 * 86400
    os.utime(stale, (old, old))
    os.utime(orphan, (old, old))
    removed = file_ingest.sweep_private_storage(lab.app)
    assert removed == 2
    assert fresh.exists() and not stale.exists() and not orphan.exists()



def test_purging_a_reviewer_keeps_other_users_review_history(lab, scanner):  # noqa: F811
    from anetbbs.features.file_ingest import approve_entry
    from anetbbs.models import db, FileQueueEntry, User
    from anetbbs.web.admin import _purge_user_and_related_rows
    assert lab.upload(name='reviewed.txt').status_code == 302
    entry_id, _, _ = lab.pending()
    with lab.app.app_context():
        second = User(username='sysop2', email='sysop2@example.invalid', access_level=255,
                      is_admin=True, is_active=True, is_locked=False, is_verified=True)
        second.set_password('x' * 12)
        db.session.add(second)
        db.session.commit()
        approve_entry(db.session.get(FileQueueEntry, entry_id), second)
        _purge_user_and_related_rows(second.id)
        entry = db.session.get(FileQueueEntry, entry_id)
        assert entry is not None and entry.status == 'approved'
        assert entry.reviewed_by_id is None and entry.user_id == lab.author_id
