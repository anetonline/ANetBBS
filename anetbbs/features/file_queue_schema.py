"""Explicit offline SQLite migration for the moderated file queue.

Stop every writer first, including the web app and SMTP receiver. This
module is deliberately not called by application startup. It changes only
file_queue: nullable area for gallery contributions and a unique optional
reference to the published FileUpload. A verified SQLite API backup is
retained before any schema/data modification.

    python -m anetbbs.features.file_queue_schema \
        --database /absolute/private/anetbbs.db --offline-confirmed
"""
import argparse
from contextlib import closing
from datetime import datetime, timezone
import hashlib
import json
import os
from pathlib import Path
import re
import sqlite3
import stat
import sys
import tempfile


class FileQueueMigrationError(RuntimeError):
    """Preconditions failed or the transactional migration was rolled back."""


_TABLE = 'file_queue'
_TEMP_TABLE = '_anetbbs_file_queue_migration'
_PUBLISHED_INDEX = 'ix_file_queue_published_upload_id'
_OLD_TYPES = {
    'id': 'INTEGER', 'file_area_id': 'INTEGER', 'user_id': 'INTEGER',
    'filename': 'VARCHAR(255)', 'quarantine_path': 'VARCHAR(500)',
    'description': 'TEXT', 'size_bytes': 'BIGINT', 'status': 'VARCHAR(16)',
    'reviewed_by_id': 'INTEGER', 'reviewed_at': 'DATETIME',
    'rejection_reason': 'TEXT', 'created_at': 'DATETIME',
}
_REFERENCES = {('file_areas', 'file_area_id', 'id'),
               ('users', 'user_id', 'id'), ('users', 'reviewed_by_id', 'id')}


def _require(condition, message):
    if not condition:
        raise FileQueueMigrationError(message)


def _quote(identifier):
    return '"' + identifier.replace('"', '""') + '"'


def _integrity(connection):
    _require(connection.execute('PRAGMA integrity_check').fetchall() == [('ok',)],
             'SQLite integrity check failed; no migration was committed')
    _require(not connection.execute('PRAGMA foreign_key_check').fetchall(),
             'SQLite foreign key check failed; no migration was committed')


def _schema_state(connection):
    columns = connection.execute('PRAGMA table_xinfo(file_queue)').fetchall()
    _require(columns, 'file_queue is absent; use normal initial schema creation for a new database')
    names = {row[1] for row in columns}
    has_published = 'published_upload_id' in names
    expected = dict(_OLD_TYPES)
    if has_published:
        expected['published_upload_id'] = 'INTEGER'
    _require(names == set(expected), 'Unexpected file_queue columns; manual review is required')
    for row in columns:
        _require(re.sub(r'\s+', '', row[2]).upper() == expected[row[1]] and row[6] == 0,
                 'Unexpected file_queue column definition; manual review is required')
    by_name = {row[1]: row for row in columns}
    _require(by_name['id'][5] == 1 and
             all(row[5] == 0 for row in columns if row[1] != 'id'),
             'Unexpected file_queue primary key')
    for name in ('user_id', 'filename', 'quarantine_path', 'created_at'):
        _require(by_name[name][3] == 1, 'Unexpected file_queue nullability')
    keys = connection.execute('PRAGMA foreign_key_list(file_queue)').fetchall()
    expected_refs = _REFERENCES | ({('file_uploads', 'published_upload_id', 'id')}
                                   if has_published else set())
    _require({(row[2], row[3], row[4]) for row in keys} == expected_refs and
             len(keys) == len(expected_refs), 'Unexpected file_queue foreign keys')
    _require(not connection.execute('SELECT 1 FROM sqlite_master WHERE name=?',
                                    (_TEMP_TABLE,)).fetchone(),
             'A migration table already exists; manual review is required')
    indexes = connection.execute('PRAGMA index_list(file_queue)').fetchall()
    if has_published:
        _require(by_name['published_upload_id'][3] == 0,
                 'published_upload_id must remain nullable')
        unique_published = any(
            row[2] and not row[4] and
            [part[2] for part in connection.execute('PRAGMA index_info(' + _quote(row[1]) + ')')]
            == ['published_upload_id'] for row in indexes)
        _require(unique_published and by_name['file_area_id'][3] == 0,
                 'Partially migrated file_queue; manual review is required')
        return 'current'
    _require(by_name['file_area_id'][3] == 1,
             'Unexpected original file_queue nullability; manual review is required')
    _require(not connection.execute('SELECT 1 FROM sqlite_master WHERE name=?',
                                    (_PUBLISHED_INDEX,)).fetchone(),
             'The new queue index name is already in use')
    return 'old'


def check_file_queue_startup(database_uri, instance_path):
    """Read-only preflight before SQLAlchemy opens a SQLite application DB.

    The engine's normal connect hook sets WAL, so even opening the engine
    first would change the database header. Parse the configured URI only;
    inspect existing files through SQLite ``mode=ro`` instead. New and
    in-memory databases use normal initial schema creation afterwards.
    Returns True when an existing queue has the final schema, False when
    this SQLite migration is not applicable.
    """
    message = ('File queue requires the explicit offline migration; '
               'stop all writers and run anetbbs.features.file_queue_schema first')
    try:
        from sqlalchemy.engine import make_url

        url = make_url(database_uri)
        if url.get_backend_name() != 'sqlite':
            return False
        name = url.database
        if not name or name == ':memory:':
            return False
        uri_mode = str(url.query.get('uri', '')).lower() in ('1', 'true', 'yes')
        if uri_mode:
            # A named shared in-memory SQLite database has no disk file.
            if name in ('file::memory:', ':memory:') or url.query.get('mode') == 'memory':
                return False
            # File-URI variants require a deliberate resolver, rather than
            # accidentally treating their query/authority as a local path.
            raise RuntimeError('Unsupported SQLite file URI for queue preflight; review it before startup')
        database = Path(name)
        if not database.is_absolute():
            database = Path(instance_path) / database
        database = database.resolve()
        if not database.exists():
            return False
        _require(database.is_file(), 'SQLite database path must name a regular file')
        with closing(sqlite3.connect(database.as_uri() + '?mode=ro', uri=True,
                                     isolation_level=None, timeout=5)) as connection:
            connection.execute('BEGIN')
            if not connection.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='file_queue'").fetchone():
                return False
            if _schema_state(connection) != 'current':
                raise RuntimeError(message)
        return True
    except FileQueueMigrationError as error:
        raise RuntimeError(message) from error
    except RuntimeError:
        raise
    except Exception as error:
        raise RuntimeError(message) from error


def _sha256(path):
    digest = hashlib.sha256()
    with path.open('rb') as stream:
        for block in iter(lambda: stream.read(1024 * 1024), b''):
            digest.update(block)
    return digest.hexdigest()


def _backup_database(connection, database):
    folder = database.parent / '.file-queue-migration-backups'
    _require(not folder.is_symlink(), 'Unsafe backup directory')
    folder.mkdir(mode=0o700, exist_ok=True)
    _require(folder.is_dir() and folder.resolve() == folder, 'Unsafe backup directory')
    if os.name == 'posix':
        _require(stat.S_IMODE(folder.stat().st_mode) == 0o700,
                 'Backup directory must have mode 0700')
    stamp = datetime.now(timezone.utc).strftime('%Y%m%dT%H%M%SZ')
    descriptor, name = tempfile.mkstemp(prefix=database.name + '.' + stamp + '.',
                                        suffix='.sqlite3.bak', dir=folder)
    os.close(descriptor)
    backup = Path(name)
    try:
        with closing(sqlite3.connect(backup, isolation_level=None)) as target:
            connection.backup(target)
            _integrity(target)
        backup.chmod(0o600)
        return backup, _sha256(backup)
    except Exception:
        backup.unlink(missing_ok=True)
        raise


def _table_parts(sql):
    """Split the existing CREATE TABLE at its top-level commas only."""
    match = re.match(r'\s*CREATE\s+TABLE\s+(?:"file_queue"|`file_queue`|\[file_queue\]|file_queue)\s*\(',
                     sql, re.IGNORECASE)
    _require(match is not None, 'Unexpected file_queue CREATE statement')
    start = match.end()
    depth, quote, parts, piece_start = 1, None, [], start
    index = start
    while index < len(sql):
        char = sql[index]
        if quote:
            closer = ']' if quote == '[' else quote
            if char == closer:
                if quote != '[' and index + 1 < len(sql) and sql[index + 1] == closer:
                    index += 1
                else:
                    quote = None
        elif char in ('"', "'", '`', '['):
            quote = char
        elif char == '(':
            depth += 1
        elif char == ')':
            depth -= 1
            if depth == 0:
                parts.append(sql[piece_start:index])
                return parts, sql[index + 1:]
        elif char == ',' and depth == 1:
            parts.append(sql[piece_start:index])
            piece_start = index + 1
        index += 1
    raise FileQueueMigrationError('Unbalanced file_queue CREATE statement')


def _first_identifier(definition):
    match = re.match(r'\s*(?:"([^"]+)"|`([^`]+)`|\[([^\]]+)\]|([A-Za-z_][A-Za-z0-9_]*))',
                     definition)
    return next((part.lower() for part in match.groups() if part is not None), '') if match else ''


def _replacement_sql(original):
    parts, suffix = _table_parts(original)
    changed = 0
    for index, part in enumerate(parts):
        if _first_identifier(part) == 'file_area_id':
            # This is the expected .80 INTEGER column, not a table constraint
            # or a string elsewhere in the CREATE statement.
            parts[index], count = re.subn(r'\bNOT\s+NULL\b', '', part, flags=re.IGNORECASE)
            changed += count
    _require(changed == 1, 'Unexpected area constraint; manual review is required')
    constraints = {'constraint', 'primary', 'unique', 'check', 'foreign'}
    position = next((index for index, part in enumerate(parts)
                     if _first_identifier(part) in constraints), len(parts))
    parts.insert(position, '\n published_upload_id INTEGER')
    parts.append('\n FOREIGN KEY(published_upload_id) REFERENCES file_uploads(id)')
    return 'CREATE TABLE ' + _quote(_TEMP_TABLE) + ' (' + ','.join(parts) + ')' + suffix


def _begin_exclusive(connection):
    connection.execute('BEGIN EXCLUSIVE')


def _apply_migration(connection):
    table_sql = connection.execute('SELECT sql FROM sqlite_master WHERE type=? AND name=?',
                                   ('table', _TABLE)).fetchone()[0]
    objects = connection.execute(
        "SELECT sql FROM sqlite_master WHERE tbl_name=? AND type IN ('index','trigger') "
        'AND sql IS NOT NULL ORDER BY type,name', (_TABLE,)).fetchall()
    sequence = None
    if connection.execute("SELECT 1 FROM sqlite_master WHERE name='sqlite_sequence'").fetchone():
        row = connection.execute('SELECT seq FROM sqlite_sequence WHERE name=?', (_TABLE,)).fetchone()
        sequence = row[0] if row else None
    columns = [row[1] for row in connection.execute('PRAGMA table_info(file_queue)')]
    column_sql = ','.join(_quote(column) for column in columns)
    connection.execute(_replacement_sql(table_sql))
    # Schema preflight validates these identifiers; _quote escapes each name.
    # No request data or column values are interpolated into this statement.
    connection.execute('INSERT INTO ' + _quote(_TEMP_TABLE) + ' (' + column_sql + ') SELECT ' +  # nosec B608
                       column_sql + ' FROM file_queue')
    connection.execute('DROP TABLE file_queue')
    connection.execute('ALTER TABLE ' + _quote(_TEMP_TABLE) + ' RENAME TO file_queue')
    for (sql,) in objects:
        connection.execute(sql)
    connection.execute('CREATE UNIQUE INDEX ' + _quote(_PUBLISHED_INDEX) +
                       ' ON file_queue(published_upload_id)')
    if sequence is not None:
        present = connection.execute('SELECT seq FROM sqlite_sequence WHERE name=?', (_TABLE,)).fetchone()
        if present:
            connection.execute('UPDATE sqlite_sequence SET seq=? WHERE name=?',
                               (max(sequence, present[0]), _TABLE))
        else:
            connection.execute('INSERT INTO sqlite_sequence(name,seq) VALUES (?,?)', (_TABLE, sequence))


def migrate_file_queue_sqlite(path, *, offline_confirmed=False, timeout=5):
    """Migrate an existing database offline; return backup metadata only.

    The confirmation is an operator assertion, not a process detector.
    All writers must be stopped. Exclusive locking and data_version also
    reject a contended/changed database instead of committing a stale
    migration. Unknown or partially migrated schemas require review.
    """
    _require(offline_confirmed is True, 'Stop all writers and explicitly confirm offline operation')
    database = Path(path)
    _require(database.is_absolute() and not database.is_symlink() and
             database.resolve() == database and database.is_file(),
             'Database must be an existing absolute regular path without symlinks')
    backup = None
    try:
        with closing(sqlite3.connect(database.as_uri() + '?mode=rw', uri=True,
                                     timeout=timeout, isolation_level=None)) as connection:
            connection.execute('PRAGMA foreign_keys=ON')
            version = connection.execute('PRAGMA data_version').fetchone()[0]
            connection.execute('BEGIN')
            try:
                _integrity(connection)
                if _schema_state(connection) == 'current':
                    connection.rollback()
                    return {'changed': False, 'backup_path': None, 'backup_sha256': None}
                backup, digest = _backup_database(connection, database)
                connection.rollback()
                connection.execute('PRAGMA foreign_keys=OFF')
                # Keep external views/triggers/references pointed at the
                # final table name during the standard rebuild sequence.
                connection.execute('PRAGMA legacy_alter_table=ON')
                _begin_exclusive(connection)
                _require(connection.execute('PRAGMA data_version').fetchone()[0] == version,
                         'Database changed since backup; stop all writers and retry')
                _require(_schema_state(connection) == 'old', 'Queue schema changed since backup')
                _apply_migration(connection)
                _require(_schema_state(connection) == 'current', 'New queue schema validation failed')
                _integrity(connection)
                connection.commit()
            except Exception:
                connection.rollback()
                raise
            finally:
                connection.execute('PRAGMA foreign_keys=ON')
    except FileQueueMigrationError:
        raise
    except (OSError, sqlite3.Error) as error:
        raise FileQueueMigrationError('Migration failed; no queue migration was committed') from error
    return {'changed': True, 'backup_path': str(backup), 'backup_sha256': digest}


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--database', required=True, type=Path)
    parser.add_argument('--offline-confirmed', required=True, action='store_true')
    arguments = parser.parse_args(argv)
    try:
        result = migrate_file_queue_sqlite(arguments.database,
                                           offline_confirmed=arguments.offline_confirmed)
    except FileQueueMigrationError as error:
        print('FILE_QUEUE_MIGRATION_FAILED: ' + str(error), file=sys.stderr)
        return 1
    print(json.dumps(result, sort_keys=True))
    return 0


if __name__ == '__main__':
    raise SystemExit(main())
