"""PostgreSQL rejects `BOOLEAN ... DEFAULT 0` (integer default on a
boolean) and has no DATETIME type, so those upgrade columns were never
added on PostgreSQL installs (audit after v1.1.95). SQLite DDL must stay
byte-for-byte unchanged."""
import re
import unittest
from pathlib import Path

from anetbbs.web_app import _portable_column_ddl

SRC = Path(__file__).resolve().parents[1] / 'anetbbs/web_app.py'


class PortableDdlTests(unittest.TestCase):
    def test_rewrites_for_postgresql(self):
        self.assertEqual(_portable_column_ddl('BOOLEAN NOT NULL DEFAULT 0', 'postgresql'),
                         'BOOLEAN NOT NULL DEFAULT FALSE')
        self.assertEqual(_portable_column_ddl('BOOLEAN DEFAULT 1', 'postgresql'),
                         'BOOLEAN DEFAULT TRUE')
        self.assertEqual(_portable_column_ddl('DATETIME', 'postgresql'), 'TIMESTAMP')
        self.assertEqual(_portable_column_ddl('INTEGER NOT NULL DEFAULT 0', 'postgresql'),
                         'INTEGER NOT NULL DEFAULT 0')
        self.assertEqual(_portable_column_ddl('INTEGER DEFAULT 10', 'postgresql'),
                         'INTEGER DEFAULT 10')

    def test_sqlite_unchanged(self):
        for ddl in ('BOOLEAN NOT NULL DEFAULT 0', 'DATETIME', 'BOOLEAN DEFAULT 1'):
            self.assertEqual(_portable_column_ddl(ddl, 'sqlite'), ddl)

    def test_every_existing_call_becomes_postgres_safe(self):
        calls = re.findall(r"_ensure_column\(\s*'[^']+',\s*'[^']+',\s*'([^']+)'", SRC.read_text())
        self.assertGreater(len(calls), 40)
        for ddl in calls:
            out = _portable_column_ddl(ddl, 'postgresql')
            if 'BOOLEAN' in out.upper():
                self.assertNotRegex(out, r'DEFAULT\s+[01]\b', ddl)
            self.assertNotRegex(out.upper(), r'^\s*DATETIME\b', ddl)


if __name__ == '__main__':
    unittest.main()
