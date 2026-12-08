"""Automatic and offline queue migrations using synthetic legacy SQLite data."""
from contextlib import closing, nullcontext
import hashlib
import io
from pathlib import Path
import sqlite3
from unittest.mock import patch

import pytest


OLD_QUEUE_SQL = """
CREATE TABLE file_queue (
 id INTEGER NOT NULL PRIMARY KEY,
 file_area_id INTEGER NOT NULL,
 user_id INTEGER NOT NULL,
 filename VARCHAR(255) NOT NULL,
 quarantine_path VARCHAR(500) NOT NULL,
 description TEXT,
 size_bytes BIGINT,
 status VARCHAR(16),
 reviewed_by_id INTEGER,
 reviewed_at DATETIME,
 rejection_reason TEXT,
 created_at DATETIME NOT NULL,
 FOREIGN KEY(file_area_id) REFERENCES file_areas(id),
 FOREIGN KEY(user_id) REFERENCES users(id),
 FOREIGN KEY(reviewed_by_id) REFERENCES users(id)
)
"""


@pytest.fixture
def legacy(tmp_path):
    path = tmp_path / 'synthetic-legacy.db'
    with closing(sqlite3.connect(path)) as connection:
        connection.executescript("""
            PRAGMA foreign_keys=ON;
            PRAGMA user_version=77;
            CREATE TABLE users(id INTEGER PRIMARY KEY, name TEXT);
            CREATE TABLE file_areas(id INTEGER PRIMARY KEY, name TEXT);
            CREATE TABLE file_uploads(id INTEGER PRIMARY KEY, filename TEXT);
            CREATE TABLE unrelated(value TEXT);
            CREATE TABLE decisions(queue_id INTEGER, status TEXT);
            INSERT INTO users VALUES (1,'contributor'),(2,'reviewer');
            INSERT INTO file_areas VALUES (10,'area');
            INSERT INTO file_uploads VALUES (100,'existing.txt');
            INSERT INTO unrelated VALUES ('must survive unchanged');
        """)
        connection.execute(OLD_QUEUE_SQL)
        connection.executescript("""
            CREATE INDEX custom_pending_names ON file_queue(filename COLLATE NOCASE) WHERE status='pending';
            CREATE TRIGGER record_decision AFTER UPDATE OF status ON file_queue
                BEGIN INSERT INTO decisions VALUES (NEW.id,NEW.status); END;
            CREATE VIEW queue_titles AS SELECT id,filename FROM file_queue;
            CREATE TABLE queue_links(id INTEGER PRIMARY KEY,queue_id INTEGER REFERENCES file_queue(id));
        """)
        connection.executemany('INSERT INTO file_queue VALUES (?,?,?,?,?,?,?,?,?,?,?,?)', [
            (1, 10, 1, 'pending.txt', '/synthetic/private/pending.txt', 'pending description', 7,
             'pending', None, None, None, '2026-12-03'),
            (2, 10, 1, 'approved.txt', '/synthetic/private/approved.txt', 'approved description', 8,
             'approved', 2, '2026-12-03', None, '2026-12-02'),
            (3, 10, 1, 'rejected.txt', '/synthetic/private/rejected.txt', 'rejected description', 9,
             'rejected', 2, '2026-12-03', 'synthetic reason', '2026-12-02'),
        ])
        connection.execute('INSERT INTO queue_links VALUES (1,2)')
        connection.commit()
    return path


def rows(path):
    with closing(sqlite3.connect(path)) as connection:
        return connection.execute('SELECT * FROM file_queue ORDER BY id').fetchall()


def test_offline_migration_preserves_data_schema_objects_and_verified_backup(legacy):
    from anetbbs.features.file_queue_schema import migrate_file_queue_sqlite
    original = rows(legacy)
    result = migrate_file_queue_sqlite(legacy, offline_confirmed=True)
    assert result['changed'] is True
    backup = Path(result['backup_path'])
    assert hashlib.sha256(backup.read_bytes()).hexdigest() == result['backup_sha256']
    assert rows(backup) == original
    assert rows(legacy) == [row + (None,) for row in original]
    with closing(sqlite3.connect(legacy)) as connection:
        assert connection.execute('PRAGMA integrity_check').fetchall() == [('ok',)]
        assert connection.execute('PRAGMA foreign_key_check').fetchall() == []
        assert connection.execute('PRAGMA user_version').fetchone() == (77,)
        assert connection.execute('SELECT * FROM unrelated').fetchall() == [('must survive unchanged',)]
        assert connection.execute('SELECT * FROM queue_links').fetchall() == [(1, 2)]
        assert connection.execute('SELECT * FROM queue_titles ORDER BY id').fetchall() == [
            (1, 'pending.txt'), (2, 'approved.txt'), (3, 'rejected.txt')]
        assert connection.execute("SELECT 1 FROM sqlite_master WHERE name='custom_pending_names'").fetchone() == (1,)
        connection.execute("UPDATE file_queue SET status='approved' WHERE id=1")
        assert connection.execute('SELECT * FROM decisions').fetchall() == [(1, 'approved')]
        connection.rollback()
    before = legacy.read_bytes()
    assert migrate_file_queue_sqlite(legacy, offline_confirmed=True) == {
        'changed': False, 'backup_path': None, 'backup_sha256': None}
    assert legacy.read_bytes() == before


def test_migration_supports_top_level_queue_and_enforces_unique_publication_fk(legacy):
    from anetbbs.features.file_queue_schema import migrate_file_queue_sqlite
    migrate_file_queue_sqlite(legacy, offline_confirmed=True)
    with closing(sqlite3.connect(legacy)) as connection:
        connection.execute('PRAGMA foreign_keys=ON')
        connection.execute('UPDATE file_queue SET file_area_id=NULL,published_upload_id=100 WHERE id=2')
        connection.commit()
        with pytest.raises(sqlite3.IntegrityError):
            connection.execute('UPDATE file_queue SET published_upload_id=100 WHERE id=1')
        connection.rollback()
        with pytest.raises(sqlite3.IntegrityError):
            connection.execute('UPDATE file_queue SET published_upload_id=999 WHERE id=1')
        connection.rollback()
        assert connection.execute('PRAGMA foreign_key_check').fetchall() == []


@pytest.mark.parametrize('partial', [False, True])
def test_unconfirmed_or_partial_migration_never_changes_database(legacy, partial):
    from anetbbs.features.file_queue_schema import migrate_file_queue_sqlite, FileQueueMigrationError
    if partial:
        with closing(sqlite3.connect(legacy)) as connection:
            # A bare column that already holds values is ambiguous. (An
            # unused bare column is upgraded: see
            # test_bare_published_column_from_interim_builds_is_upgraded.)
            connection.execute('ALTER TABLE file_queue ADD COLUMN published_upload_id INTEGER')
            connection.execute('UPDATE file_queue SET published_upload_id=100 WHERE id=2')
            connection.commit()
    before = legacy.read_bytes()
    with pytest.raises(FileQueueMigrationError):
        migrate_file_queue_sqlite(legacy, offline_confirmed=partial)
    assert legacy.read_bytes() == before
    assert not list(legacy.parent.glob('.file-queue-migration-backups/*'))


def startup_app(database, uploads_enabled=True):
    from flask import Flask
    app = Flask('synthetic-queue-startup')
    app.config.update(SQLALCHEMY_DATABASE_URI='sqlite:///' + str(database),
                      FILE_UPLOADS_ENABLED=uploads_enabled)
    return app


def test_normal_startup_automatically_upgrades_and_is_idempotent(legacy):
    from anetbbs.features.file_queue_schema import migrate_file_queue_startup
    app = startup_app(legacy)
    original = rows(legacy)
    result = migrate_file_queue_startup(app)
    assert result['changed'] is True
    assert rows(Path(result['backup_path'])) == original
    assert rows(legacy) == [row + (None,) for row in original]
    assert app.config['FILE_UPLOADS_ENABLED'] is True
    assert app.config['FILE_QUEUE_MIGRATION_FAILED'] is False
    assert app.config['FILE_QUEUE_MIGRATION_WARNING'] is None
    before = legacy.read_bytes()
    backups = list(legacy.parent.glob('.file-queue-migration-backups/*'))
    assert migrate_file_queue_startup(app)['changed'] is False
    assert legacy.read_bytes() == before
    assert list(legacy.parent.glob('.file-queue-migration-backups/*')) == backups


@pytest.mark.parametrize('uploads_enabled', [False, True])
def test_failed_upgrade_disables_uploads_then_restores_configured_policy(legacy, caplog, uploads_enabled):
    from anetbbs.features import file_queue_schema as schema
    app = startup_app(legacy, uploads_enabled)
    before, original = legacy.read_bytes(), rows(legacy)
    with patch.object(schema, '_apply_migration', side_effect=sqlite3.OperationalError('synthetic DDL failure')):
        assert schema.migrate_file_queue_startup(app) is None
    assert app.config['FILE_UPLOADS_ENABLED'] is False
    assert app.config['FILE_QUEUE_MIGRATION_FAILED'] is True
    assert 'File uploads are disabled because the file queue upgrade could not complete.' in caplog.text
    assert 'Check the server logs' in app.config['FILE_QUEUE_MIGRATION_WARNING']
    assert legacy.read_bytes() == before
    assert rows(legacy) == original
    # Nothing was committed, so the failed attempt's backup is discarded
    # (one full copy per failed restart could fill the disk).
    assert not list(legacy.parent.glob('.file-queue-migration-backups/*'))
    assert schema.migrate_file_queue_startup(app)['changed'] is True
    assert app.config['FILE_UPLOADS_ENABLED'] is uploads_enabled
    assert app.config['FILE_QUEUE_MIGRATION_FAILED'] is False
    assert app.config['FILE_QUEUE_MIGRATION_WARNING'] is None


def test_unknown_partial_schema_boots_without_uploads_and_stays_unchanged(legacy):
    from anetbbs.features.file_queue_schema import migrate_file_queue_startup
    with closing(sqlite3.connect(legacy)) as connection:
        connection.execute('ALTER TABLE file_queue ADD COLUMN published_upload_id INTEGER')
        connection.execute('UPDATE file_queue SET published_upload_id=100 WHERE id=2')
        connection.commit()
    before = legacy.read_bytes()
    app = startup_app(legacy)
    assert migrate_file_queue_startup(app) is None
    assert app.config['FILE_UPLOADS_ENABLED'] is False
    assert app.config['FILE_QUEUE_MIGRATION_FAILED'] is True
    assert legacy.read_bytes() == before
    assert not list(legacy.parent.glob('.file-queue-migration-backups/*'))


def test_concurrent_writer_rejects_upgrade_without_losing_legacy_rows(legacy):
    from anetbbs.features import file_queue_schema as schema
    original = rows(legacy)
    app = startup_app(legacy)
    migrate = schema._migrate_file_queue_sqlite
    with closing(sqlite3.connect(legacy, isolation_level=None)) as writer:
        writer.execute('BEGIN IMMEDIATE')
        with patch.object(schema, '_migrate_file_queue_sqlite',
                          side_effect=lambda path: migrate(path, timeout=.05)):
            assert schema.migrate_file_queue_startup(app) is None
        assert app.config['FILE_UPLOADS_ENABLED'] is False
        writer.rollback()
    assert rows(legacy) == original
    assert schema.migrate_file_queue_startup(app)['changed'] is True


@pytest.mark.parametrize('uri', ['sqlite:///:memory:', 'sqlite://'])
def test_fresh_in_memory_database_uses_normal_initial_schema_creation(uri):
    from anetbbs.features.file_queue_schema import migrate_file_queue_startup
    app = startup_app(Path('/unused'))
    app.config['SQLALCHEMY_DATABASE_URI'] = uri
    assert migrate_file_queue_startup(app)['changed'] is False
    assert app.config['FILE_UPLOADS_ENABLED'] is True
    assert app.config['FILE_QUEUE_MIGRATION_FAILED'] is False


def test_non_sqlite_schema_gate_requires_current_constraints(legacy):
    # Exercise SQLAlchemy's inspection contract, not a PostgreSQL migration.
    from anetbbs.features.file_queue_schema import (
        _check_non_sqlite_queue, migrate_file_queue_sqlite, FileQueueMigrationError)
    from anetbbs.models import db
    app = startup_app(legacy)
    db.init_app(app)
    try:
        with app.app_context():
            with pytest.raises(FileQueueMigrationError, match='supports SQLite and PostgreSQL only'):
                _check_non_sqlite_queue(app)
            migrate_file_queue_sqlite(legacy, offline_confirmed=True)
            _check_non_sqlite_queue(app)
    finally:
        with app.app_context():
            db.session.remove()
            db.engine.dispose()


@pytest.fixture
def factory_legacy(tmp_path, monkeypatch):
    """Full real model schema, with only the queue reverted to its old shape."""
    from flask import Flask
    import anetbbs.config as config
    from anetbbs.models import db, User, FileArea, FileUpload
    data = tmp_path / 'data'
    uploads, private, area_path = data / 'uploads', data / 'file-queue', data / 'area'
    for path in (uploads, private, area_path):
        path.mkdir(parents=True, exist_ok=True)
    database = tmp_path / 'factory.db'
    uri = 'sqlite:///' + str(database)
    for key, value in {'SQLALCHEMY_DATABASE_URI': uri, 'INSTALL_DIR': str(tmp_path),
                       'DATA_DIR': str(data), 'UPLOADS_DIR': str(uploads),
                       'AVATARS_DIR': str(data / 'avatars'), 'NETWORK_JOIN_DIR': str(data / 'join'),
                       'LOG_FILE': str(tmp_path / 'bbs.log'), 'FILE_UPLOADS_ENABLED': True}.items():
        monkeypatch.setattr(config.TestingConfig, key, value)
    seed = Flask('synthetic-full-legacy-queue')
    seed.config.update(SQLALCHEMY_DATABASE_URI=uri)
    db.init_app(seed)
    public = uploads / 'already-published.txt'
    area_public = area_path / 'already-published-area.txt'
    pending = private / 'legacy-pending.txt'
    public.write_bytes(b'published bytes remain downloadable')
    area_public.write_bytes(b'published area bytes remain downloadable')
    pending.write_bytes(b'private pending bytes remain private')
    with seed.app_context():
        db.create_all()
        contributor = User(username='queue_contributor', email='contributor@example.invalid',
                           password_hash='!', is_active=True, is_locked=False, is_verified=True, access_level=10)
        admin = User(username='queue_admin', email='admin@example.invalid', password_hash='!',
                     is_admin=True, is_active=True, is_locked=False, is_verified=True, access_level=255)
        area = FileArea(tag='QUEUE.TEST', name='Queue test', storage_path=str(area_path), is_active=True)
        db.session.add_all([contributor, admin, area])
        db.session.flush()
        upload = FileUpload(uploader_id=contributor.id, filename=public.name, original_filename=public.name,
                            file_path=str(public), file_size=public.stat().st_size, is_public=True)
        area_upload = FileUpload(uploader_id=contributor.id, filename=area_public.name,
                                 original_filename=area_public.name, file_path=str(area_public),
                                 file_size=area_public.stat().st_size, file_area_id=area.id, is_public=True)
        db.session.add_all([upload, area_upload])
        db.session.commit()
        values = {'user_cookie': contributor.get_id(), 'admin_cookie': admin.get_id(),
                  'user_id': contributor.id, 'admin_id': admin.id, 'area_id': area.id, 'upload_id': upload.id}
        db.session.remove()
        db.engine.dispose()
    with closing(sqlite3.connect(database)) as connection:
        connection.execute('DROP TABLE file_queue')
        connection.execute(OLD_QUEUE_SQL)
        connection.executemany('INSERT INTO file_queue VALUES (?,?,?,?,?,?,?,?,?,?,?,?)', [
            (1, values['area_id'], values['user_id'], pending.name, str(pending), 'private pending',
             pending.stat().st_size, 'pending', None, None, None, '2026-12-03'),
            (2, values['area_id'], values['user_id'], public.name, str(private / 'old-approved-path'),
             'approved history', public.stat().st_size, 'approved', values['admin_id'], '2026-12-03', None, '2026-12-02')])
        connection.commit()
    yield {**values, 'database': database, 'public': public, 'area_public': area_public,
           'pending': pending, 'rows': rows(database)}


@pytest.mark.parametrize('fail_upgrade', [False, True])
def test_minimal_ftp_startup_migrates_or_disables_human_writes(factory_legacy, fail_upgrade, monkeypatch):
    from anetbbs.features import file_queue_schema as schema
    from anetbbs.ftp.server import build_minimal_app, AnetbbsFTPHandler
    from anetbbs.models import db
    monkeypatch.setenv('FLASK_ENV', 'testing')
    failure = (patch.object(schema, '_apply_migration', side_effect=sqlite3.OperationalError('synthetic FTP DDL failure'))
               if fail_upgrade else nullcontext())
    with failure:
        app = build_minimal_app()
    try:
        assert not app.blueprints  # The minimal factory must not start web subsystems.
        assert app.config['FILE_QUEUE_MIGRATION_FAILED'] is fail_upgrade
        assert app.config['FILE_UPLOADS_ENABLED'] is not fail_upgrade
        actual = rows(factory_legacy['database'])
        assert actual == (factory_legacy['rows'] if fail_upgrade else
                          [row + (None,) for row in factory_legacy['rows']])
        handler = object.__new__(AnetbbsFTPHandler)
        handler.app, handler._qwk_node_id = app, None
        replies = []
        handler.respond = replies.append
        assert handler._file_library_ready() is not fail_upgrade
        assert bool(replies) is fail_upgrade
        handler._qwk_node_id = 42
        assert handler._file_library_ready() is True
    finally:
        with app.app_context():
            db.session.remove()
            db.engine.dispose()


@pytest.mark.parametrize('fail_upgrade', [False, True])
def test_factory_boots_migrates_or_disables_uploads_without_exposing_pending(factory_legacy, fail_upgrade):
    from anetbbs import web_app
    from anetbbs.features import file_queue_schema as schema
    from anetbbs.models import db
    fixture = factory_legacy
    failure = (patch.object(schema, '_apply_migration', side_effect=sqlite3.OperationalError('synthetic DDL failure'))
               if fail_upgrade else nullcontext())
    with failure:
        app = web_app.create_app('testing')
    try:
        assert app.config['FILE_QUEUE_MIGRATION_FAILED'] is fail_upgrade
        assert app.config['FILE_UPLOADS_ENABLED'] is not fail_upgrade
        actual = rows(fixture['database'])
        assert actual == (fixture['rows'] if fail_upgrade else [row + (None,) for row in fixture['rows']])
        with app.app_context():
            assert db.session.execute(db.text('SELECT COUNT(*) FROM file_uploads')).scalar() == 2
        normal, admin = app.test_client(), app.test_client()
        for client, cookie in [(normal, fixture['user_cookie']), (admin, fixture['admin_cookie'])]:
            with client.session_transaction() as session:
                session['_user_id'], session['_fresh'] = cookie, True
        downloaded = normal.get('/files/download/' + str(fixture['upload_id']))
        assert downloaded.status_code == 200 and downloaded.data == fixture['public'].read_bytes()
        area_download = normal.get('/file-areas/' + str(fixture['area_id']) + '/' + fixture['area_public'].name)
        assert area_download.status_code == 200 and area_download.data == fixture['area_public'].read_bytes()
        listing = normal.get('/files/')
        assert listing.status_code == 200 and fixture['public'].name.encode() in listing.data
        assert fixture['pending'].name.encode() not in listing.data
        assert normal.get('/file-areas/' + str(fixture['area_id']) + '/' + fixture['pending'].name).status_code == 404
        assert fixture['pending'].read_bytes() == b'private pending bytes remain private'
        warning = b'File uploads are disabled because the file queue upgrade could not complete.'
        assert (warning in admin.get('/').data) is fail_upgrade
        assert warning not in normal.get('/').data
        if fail_upgrade:
            assert warning in admin.get('/').data  # persistent, not a consumed flash
            queue = admin.get('/admin/file-queue/')
            assert queue.status_code == 503 and warning in queue.data
            assert normal.post('/files/delete/' + str(fixture['upload_id'])).status_code == 503
            assert admin.post('/file-areas/' + str(fixture['area_id']) + '/manage/delete',
                              data={'filename': fixture['area_public'].name}).status_code == 503
            assert fixture['area_public'].read_bytes() == b'published area bytes remain downloadable'
            response = normal.post('/files/upload', data={'file': (io.BytesIO(b'new bytes'), 'new.txt')},
                                   content_type='multipart/form-data', follow_redirects=True)
            assert response.status_code == 404
            with app.app_context():
                assert db.session.execute(db.text('SELECT COUNT(*) FROM file_uploads')).scalar() == 2
                assert rows(fixture['database']) == fixture['rows']
    finally:
        cache = app.extensions.pop('file_listing_cache', None)
        if cache:
            cache.pool.shutdown(wait=True)
        with app.app_context():
            db.session.remove()
            db.engine.dispose()
