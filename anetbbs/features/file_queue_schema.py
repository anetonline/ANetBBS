"""Transactional SQLite migration for the moderated file queue.

Normal startup calls this from the lightweight migration flow. A verified
SQLite API backup precedes the queue rebuild; locking and data_version
reject conflicting writes. A failed upgrade disables uploads, not the BBS.
The explicit offline CLI remains available for an operator retry:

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
    # Only the rebuilt table is checked. ANetBBS ran SQLite with foreign
    # keys off for years, so older databases commonly hold orphan rows in
    # unrelated tables (e.g. tic_files pointing at a deleted upload). The
    # migration doesn't touch those rows, and refusing to run because of
    # them left uploads disabled on every boot with no clear cause.
    violations = connection.execute('PRAGMA foreign_key_check(file_queue)').fetchall()
    _require(not violations,
             'SQLite foreign key check failed for file_queue (%d row(s), first: %r); '
             'no migration was committed' % (len(violations), violations[:3]))


def _schema_state(connection):
    columns = connection.execute('PRAGMA table_xinfo(file_queue)').fetchall()
    _require(columns, 'file_queue is absent; use normal initial schema creation for a new database')
    names = {row[1] for row in columns}
    has_published = 'published_upload_id' in names
    # Builds between the column's introduction and the auto-sweep's
    # file_queue skip appended published_upload_id as a bare column (no
    # foreign key, no unique index) to the original table. Treat that as
    # the original layout plus the column and finish the rebuild.
    bare_published = has_published and not any(
        row[3] == 'published_upload_id'
        for row in connection.execute('PRAGMA foreign_key_list(file_queue)'))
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
                                   if has_published and not bare_published else set())
    _require({(row[2], row[3], row[4]) for row in keys} == expected_refs and
             len(keys) == len(expected_refs), 'Unexpected file_queue foreign keys')
    _require(not connection.execute('SELECT 1 FROM sqlite_master WHERE name=?',
                                    (_TEMP_TABLE,)).fetchone(),
             'A migration table already exists; manual review is required')
    indexes = connection.execute('PRAGMA index_list(file_queue)').fetchall()
    if bare_published:
        _require(by_name['published_upload_id'][3] == 0,
                 'published_upload_id must remain nullable')
        _require(not any(
            [part[2] for part in connection.execute('PRAGMA index_info(' + _quote(row[1]) + ')')]
            == ['published_upload_id'] for row in indexes),
            'Partially migrated file_queue; manual review is required')
        # Only an unused column is unambiguous: nothing has published
        # through it, so the rebuild changes no meaning.
        _require(not connection.execute(
            'SELECT 1 FROM file_queue WHERE published_upload_id IS NOT NULL LIMIT 1').fetchone(),
            'Partially migrated file_queue; manual review is required')
    if has_published and not bare_published:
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


def _sqlite_database_path(database_uri, instance_path):
    from sqlalchemy.engine import make_url

    url = make_url(database_uri)
    if url.get_backend_name() != 'sqlite':
        return None
    name = url.database
    if not name or name == ':memory:':
        return None
    if str(url.query.get('uri', '')).lower() in ('1', 'true', 'yes'):
        if name == 'file::memory:' or url.query.get('mode') == 'memory':
            return None
        raise FileQueueMigrationError('Unsupported SQLite file URI; review the queue database path')
    database = Path(name)
    if not database.is_absolute():
        database = Path(instance_path) / database
    return database.resolve()


def _check_non_sqlite_queue(app):
    """Accept an already-current schema; non-SQLite rebuilds remain manual."""
    from sqlalchemy import inspect
    from ..models import db

    inspector = inspect(db.engine)
    columns = {column['name']: column for column in inspector.get_columns('file_queue')}
    nullable = all(columns.get(name, {}).get('nullable') is True
                   for name in ('file_area_id', 'published_upload_id'))
    indexes = inspector.get_indexes('file_queue')
    unique = (any(index.get('unique') and index.get('column_names') == ['published_upload_id'] and
                  not any(value is not None for key, value in index.get('dialect_options', {}).items()
                          if key.endswith('_where')) for index in indexes) or
              any(constraint.get('column_names') == ['published_upload_id']
                  for constraint in inspector.get_unique_constraints('file_queue')))
    reference = any(key.get('constrained_columns') == ['published_upload_id'] and
                    key.get('referred_table') == 'file_uploads' and key.get('referred_columns') == ['id']
                    for key in inspector.get_foreign_keys('file_queue'))
    if nullable and unique and reference:
        return
    _require(db.engine.dialect.name == 'postgresql',
             'Automatic file queue upgrade supports SQLite and PostgreSQL only; '
             'upgrade this queue schema manually')
    # PostgreSQL can alter the table in place inside one transaction.
    with db.engine.begin() as conn:
        if 'published_upload_id' not in columns:
            conn.exec_driver_sql('ALTER TABLE file_queue ADD COLUMN published_upload_id '
                                 'INTEGER REFERENCES file_uploads(id)')
        conn.exec_driver_sql('ALTER TABLE file_queue ALTER COLUMN file_area_id DROP NOT NULL')
        if not unique:
            conn.exec_driver_sql('CREATE UNIQUE INDEX IF NOT EXISTS ' + _PUBLISHED_INDEX +
                                 ' ON file_queue (published_upload_id)')


_READY_CACHE = {}
_READY_MAX_AGE = 30.0


def queue_schema_ready(app, *, max_age=_READY_MAX_AGE):
    """Read-only check, cached briefly, that the live database has the
    current file_queue schema.

    Every process uses this, not only the one that ran the startup
    upgrade: the terminal process never runs it, and a process whose
    own attempt failed should notice when another one has finished it.
    """
    import time
    from sqlalchemy import inspect
    from ..models import db

    key = app.config.get('SQLALCHEMY_DATABASE_URI')
    now = time.monotonic()
    cached = _READY_CACHE.get(key)
    if cached is not None and now - cached[1] < max_age:
        return cached[0]
    try:
        with app.app_context():
            names = {c['name'] for c in inspect(db.engine).get_columns('file_queue')}
        ready = 'published_upload_id' in names
    except Exception:
        ready = False
    _READY_CACHE[key] = (ready, now)
    if ready and app.config.get('FILE_QUEUE_MIGRATION_FAILED'):
        # Another process completed the upgrade: lift this process's guard.
        if 'file_queue_uploads_before_failure' in app.extensions:
            app.config['FILE_UPLOADS_ENABLED'] = app.extensions.pop(
                'file_queue_uploads_before_failure')
        app.config['FILE_QUEUE_MIGRATION_FAILED'] = False
        app.config['FILE_QUEUE_MIGRATION_WARNING'] = None
    return ready


def migrate_file_queue_startup(app):
    """Upgrade a legacy SQLite queue, or keep the board running without uploads.

    This does not assert that other processes are stopped. The same verified
    backup and transactional rebuild as the offline command reject a changed
    or locked database. An unchanged/current queue needs only a schema check.
    No payload path or publication status is changed by the migration.
    """
    warning = ('File uploads are disabled because the file queue upgrade could not complete. '
               'Check the server logs and retry after correcting the database.')
    try:
        from sqlalchemy.engine import make_url
        if make_url(app.config['SQLALCHEMY_DATABASE_URI']).get_backend_name() != 'sqlite':
            _check_non_sqlite_queue(app)
        database = _sqlite_database_path(app.config['SQLALCHEMY_DATABASE_URI'], app.instance_path)
        state = None
        if database is not None and database.exists():
            _require(database.is_file(), 'SQLite database path must name a regular file')
            with closing(sqlite3.connect(database.as_uri() + '?mode=ro', uri=True,
                                         isolation_level=None, timeout=5)) as connection:
                connection.execute('BEGIN')
                if connection.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='file_queue'").fetchone():
                    state = _schema_state(connection)
        result = (_migrate_file_queue_sqlite(database) if state == 'old' else
                  {'changed': False, 'backup_path': None, 'backup_sha256': None})
    except Exception as error:
        if _completed_elsewhere(app):
            # Every service runs this at startup. When two start together,
            # the slower one sees the database change under it ("changed
            # since backup") because the faster one just finished the job.
            app.logger.info('File queue already upgraded by another process')
            result = {'changed': False, 'backup_path': None, 'backup_sha256': None}
        else:
            return _disable_uploads(app, warning, error)
    _READY_CACHE.pop(app.config.get('SQLALCHEMY_DATABASE_URI'), None)
    if 'file_queue_uploads_before_failure' in app.extensions:
        app.config['FILE_UPLOADS_ENABLED'] = app.extensions.pop('file_queue_uploads_before_failure')
    app.config['FILE_QUEUE_MIGRATION_FAILED'] = False
    app.config['FILE_QUEUE_MIGRATION_WARNING'] = None
    if result['changed']:
        app.logger.info('Upgraded file queue; verified backup retained at %s', result['backup_path'])
    return result


def _completed_elsewhere(app):
    """True when the SQLite queue already has the current schema."""
    try:
        database = _sqlite_database_path(app.config['SQLALCHEMY_DATABASE_URI'], app.instance_path)
        if database is None or not database.is_file():
            return False
        with closing(sqlite3.connect(database.as_uri() + '?mode=ro', uri=True,
                                     isolation_level=None, timeout=5)) as connection:
            connection.execute('BEGIN')
            return _schema_state(connection) == 'current'
    except Exception:
        return False


def _disable_uploads(app, warning, error):
    app.extensions.setdefault('file_queue_uploads_before_failure',
                              app.config.get('FILE_UPLOADS_ENABLED', True))
    app.config['FILE_UPLOADS_ENABLED'] = False
    app.config['FILE_QUEUE_MIGRATION_FAILED'] = True
    app.config['FILE_QUEUE_MIGRATION_WARNING'] = warning
    _READY_CACHE.pop(app.config.get('SQLALCHEMY_DATABASE_URI'), None)
    app.logger.warning('%s (%s)', warning, error)
    return None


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
    if not any(_first_identifier(part) == 'published_upload_id' for part in parts):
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
    return _migrate_file_queue_sqlite(path, timeout=timeout)


def _migrate_file_queue_sqlite(path, *, timeout=5):
    """Shared rebuild: backup, exclude concurrent writes, validate and commit."""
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
        _discard_backup(backup)
        raise
    except (OSError, sqlite3.Error) as error:
        _discard_backup(backup)
        raise FileQueueMigrationError('Migration failed; no queue migration was committed') from error
    return {'changed': True, 'backup_path': str(backup), 'backup_sha256': digest}


def _discard_backup(backup):
    """Nothing was committed, so the pre-migration copy is not needed.
    Keeping one full database copy per failed attempt (e.g. every restart
    while another service holds a write lock) could fill the disk."""
    if backup is not None:
        try:
            Path(backup).unlink(missing_ok=True)
        except OSError:
            pass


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
