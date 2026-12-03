"""Offline migration regressions using complete synthetic legacy SQLite data."""
from contextlib import closing
import hashlib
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
            connection.execute('ALTER TABLE file_queue ADD COLUMN published_upload_id INTEGER')
            connection.commit()
    before = legacy.read_bytes()
    with pytest.raises(FileQueueMigrationError):
        migrate_file_queue_sqlite(legacy, offline_confirmed=partial)
    assert legacy.read_bytes() == before
    assert not list(legacy.parent.glob('.file-queue-migration-backups/*'))


def test_factory_refuses_legacy_queue_before_automatic_schema_writes(legacy, tmp_path):
    import anetbbs.config as config
    from anetbbs import web_app
    from anetbbs.models import db
    before = legacy.read_bytes()
    with patch.object(config.TestingConfig, 'SQLALCHEMY_DATABASE_URI', 'sqlite:///' + str(legacy)), \
            patch.object(config.TestingConfig, 'DATA_DIR', str(tmp_path / 'data')), \
            patch.object(config.TestingConfig, 'LOG_FILE', str(tmp_path / 'synthetic.log')), \
            patch.object(web_app, '_lightweight_migrate') as migrate, patch.object(db, 'create_all') as create:
        with pytest.raises(RuntimeError, match='explicit offline migration'):
            web_app.create_app('testing')
    migrate.assert_not_called()
    create.assert_not_called()
    assert legacy.read_bytes() == before
