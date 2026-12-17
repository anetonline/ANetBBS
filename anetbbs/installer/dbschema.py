"""Bring an existing SQLite database up to the current models, as an
update does: add every column a model declares that its table lacks,
then create missing tables (db.create_all()). Nothing is dropped or
changed.

The same pass as update.sh's schema step, as a module so update-freebsd.sh
can run it (as the service user, never root) and tests can exercise it:

    python -m anetbbs.installer.dbschema

It reads DATABASE_URL and the rest of the settings from the environment
and .env, and prints SCHEMA_OK on success.
"""
import os
import sqlite3
import sys


def sqlite_type(column):
    from sqlalchemy.types import Boolean, Date, DateTime, Float, Integer, LargeBinary
    t = column.type
    if isinstance(t, Boolean):
        return 'BOOLEAN'
    if isinstance(t, Integer):
        return 'INTEGER'
    if isinstance(t, (DateTime, Date)):
        return 'DATETIME'
    if isinstance(t, Float):
        return 'FLOAT'
    if isinstance(t, LargeBinary):
        return 'BLOB'
    return 'TEXT'


def _default_clause(column):
    default = getattr(column.default, 'arg', None) if column.default is not None else None
    if isinstance(default, bool):
        return f' DEFAULT {1 if default else 0}'
    if isinstance(default, (int, float)):
        return f' DEFAULT {default}'
    if isinstance(default, str):
        return " DEFAULT '" + default.replace("'", "''") + "'"
    return ''


def add_missing_columns(db_path, metadata):
    """ALTER TABLE ... ADD COLUMN for each model column an existing table
    lacks. Returns the 'table.column' names added."""
    added = []
    conn = sqlite3.connect(db_path)
    try:
        cur = conn.cursor()
        cur.execute("SELECT name FROM sqlite_master WHERE type='table'")
        existing_tables = {row[0] for row in cur.fetchall()}
        for table_name, table in metadata.tables.items():
            if table_name not in existing_tables:
                continue      # create_all() makes it whole
            cur.execute(f'PRAGMA table_info("{table_name}")')
            existing = {row[1] for row in cur.fetchall()}
            for column in table.columns:
                if column.name in existing:
                    continue
                # SQLite can't add a NOT NULL column without a default.
                default = _default_clause(column)
                not_null = ' NOT NULL' if not column.nullable and default else ''
                try:
                    cur.execute(f'ALTER TABLE "{table_name}" ADD COLUMN "{column.name}" '
                                f'{sqlite_type(column)}{not_null}{default}')
                    added.append(f'{table_name}.{column.name}')
                except sqlite3.OperationalError as exc:
                    print(f'  could not add {table_name}.{column.name}: {exc}', file=sys.stderr)
        conn.commit()
    finally:
        conn.close()
    return added


def _db_path(url):
    if not url.startswith('sqlite:///'):
        return None
    path = url[len('sqlite:///'):]
    return path if path.startswith('/') else os.path.abspath(path)


def main():
    from dotenv import load_dotenv
    install_dir = os.environ.get('INSTALL_DIR') or os.getcwd()
    load_dotenv(os.path.join(install_dir, '.env'))
    from flask import Flask
    from anetbbs.config import get_config
    from anetbbs.models import db

    app = Flask(__name__)
    app.config.from_object(get_config(os.environ.get('FLASK_ENV', 'production')))
    db.init_app(app)
    with app.app_context():
        path = _db_path(app.config['SQLALCHEMY_DATABASE_URI'])
        if path and os.path.exists(path):
            for name in add_missing_columns(path, db.metadata):
                print(f'  + {name}')
        db.create_all()
    print('SCHEMA_OK')
    return 0


if __name__ == '__main__':
    sys.exit(main())
