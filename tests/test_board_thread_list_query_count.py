"""Opening a message board's thread list costs a fixed number of
database queries, not two more per thread.

The list used to load each thread's author and reply count one thread
at a time: 101 queries for a 50-thread board, about a third of the
terminal server's CPU in load tests on a Raspberry Pi 3. It's now one
joined query. These tests drive the real list and check both the query
count and what the rows show.
"""
import asyncio
import os
import sys
import unittest
from datetime import datetime, timedelta
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

import anetbbs.config as cfg_mod
from sqlalchemy import event


class _FakeSession:
    def __init__(self, user_id):
        self.user = {'id': user_id, 'username': 'reader', 'access_level': 100,
                     'is_admin': True}
        self.window_size = (100, 24)
        self.written = []

    async def write(self, text):
        self.written.append(text)

    async def read_key_arrow(self):
        return 'Q'

    async def read_line(self, prompt=''):
        return ''

    def transcript(self):
        return ''.join(self.written)


class BoardThreadListQueryCountTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls._orig = cfg_mod.TestingConfig.SQLALCHEMY_DATABASE_URI
        cls._tmp_db = str(Path(__file__).resolve().parent / '.thread_list_qcount_test.db')
        for suffix in ('', '-wal', '-shm'):
            if os.path.exists(cls._tmp_db + suffix):
                os.remove(cls._tmp_db + suffix)
        cfg_mod.TestingConfig.SQLALCHEMY_DATABASE_URI = f'sqlite:///{cls._tmp_db}'
        os.environ['FLASK_ENV'] = 'testing'
        from anetbbs.web_app import create_app
        from anetbbs.models import db, User, Board, Post
        cls.app = create_app('testing')
        cls.app.config['TESTING'] = True
        with cls.app.app_context():
            db.create_all()
            reader = User(username='qcreader', email='qcreader@example.com', password_hash='x')
            authors = [User(username=f'qcauthor{i}', email=f'qca{i}@example.com',
                            password_hash='x') for i in range(5)]
            db.session.add_all([reader] + authors)
            board = Board(name='QCountBoard', description='test')
            db.session.add(board)
            db.session.flush()
            base = datetime.utcnow() - timedelta(days=1)
            for i in range(60):
                t = Post(board_id=board.id, author_id=authors[i % 5].id,
                         subject=f'Thread number {i:02d}', content='x' * 500,
                         created_at=base + timedelta(minutes=i))
                db.session.add(t)
                db.session.flush()
                for r in range(i % 4):
                    db.session.add(Post(board_id=board.id, author_id=reader.id,
                                        parent_id=t.id, subject='re', content='r',
                                        created_at=base + timedelta(minutes=i, seconds=r + 1)))
            db.session.commit()
            cls.reader_id = reader.id
            cls.board_id = board.id

    @classmethod
    def tearDownClass(cls):
        from anetbbs.models import db
        with cls.app.app_context():
            db.session.remove()
            db.engine.dispose()
        cfg_mod.TestingConfig.SQLALCHEMY_DATABASE_URI = cls._orig
        for suffix in ('', '-wal', '-shm'):
            if os.path.exists(cls._tmp_db + suffix):
                os.remove(cls._tmp_db + suffix)

    def _open_list(self):
        from anetbbs.features.bbs_ui import BBSMenuUI
        from anetbbs.models import db
        session = _FakeSession(self.reader_id)
        statements = []
        with self.app.app_context():
            engine = db.engine

        def count(conn, cursor, statement, params, context, executemany):
            if statement.lstrip().upper().startswith('SELECT'):
                statements.append(statement)
        event.listen(engine, 'before_cursor_execute', count)
        try:
            with patch('anetbbs.features.bbs_ui._app', return_value=self.app):
                asyncio.run(BBSMenuUI(session).list_threads(self.board_id, 'QCountBoard'))
        finally:
            event.remove(engine, 'before_cursor_execute', count)
        return session.transcript(), statements

    def test_query_count_does_not_grow_with_threads(self):
        _, statements = self._open_list()
        thread_queries = [s for s in statements if 'FROM posts' in s]
        self.assertLessEqual(len(thread_queries), 2, thread_queries)
        self.assertLess(len(statements), 15, f'{len(statements)} SELECTs')

    def test_rows_show_newest_first_with_author_and_reply_count(self):
        out, _ = self._open_list()
        self.assertIn('Thread number 59', out)
        self.assertNotIn('Thread number 09', out)       # only the newest 50
        self.assertLess(out.index('Thread number 59'), out.index('Thread number 58'))
        # Thread n: author qcauthor(n % 5), n % 4 replies ("[3]", blank for 0).
        import re
        for n in (59, 56, 54):
            m = re.search(r'(\[\d+\]|   )\s*\x1b\[0m\x1b\[1;37mThread number %d\b.*?'
                          r'(qcauthor\d)' % n, out)
            self.assertIsNotNone(m, n)
            want = f'[{n % 4}]' if n % 4 else '   '
            self.assertEqual(m.group(1), want, n)
            self.assertEqual(m.group(2), f'qcauthor{n % 5}', n)

if __name__ == '__main__':
    unittest.main()
