"""Terminal screens whose query count no longer grows with the data.

Load tests on a Raspberry Pi 3 showed these lists looking rows up one at
a time: Who's Online fetched each online user separately (about 10% of
the terminal server's CPU with 40 callers), the board list counted each
board's posts separately, and every menu redraw rewrote the node's
NodeActivity row even when nothing had changed.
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
        self.user = {'id': user_id, 'username': 'p2reader', 'access_level': 100,
                     'is_admin': True}
        self.window_size = (100, 24)
        self.written = []

    async def write(self, text):
        self.written.append(text)

    async def read_key_arrow(self):
        return 'Q'

    async def read_key(self, *a, **k):
        return 'Q'

    async def read_line(self, prompt=''):
        return ''

    def transcript(self):
        return ''.join(self.written)


class PerfPhase2QueryTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls._orig = cfg_mod.TestingConfig.SQLALCHEMY_DATABASE_URI
        cls._tmp_db = str(Path(__file__).resolve().parent / '.perf_phase2_queries_test.db')
        for suffix in ('', '-wal', '-shm'):
            if os.path.exists(cls._tmp_db + suffix):
                os.remove(cls._tmp_db + suffix)
        cfg_mod.TestingConfig.SQLALCHEMY_DATABASE_URI = f'sqlite:///{cls._tmp_db}'
        os.environ['FLASK_ENV'] = 'testing'
        from anetbbs.web_app import create_app
        from anetbbs.models import db, User, Board, Post, UserSession, NodeActivity
        cls.app = create_app('testing')
        cls.app.config['TESTING'] = True
        with cls.app.app_context():
            db.create_all()
            reader = User(username='p2reader', email='p2reader@example.com', password_hash='x')
            db.session.add(reader)
            db.session.flush()
            now = datetime.utcnow()
            for i in range(30):
                u = User(username=f'p2online{i:02d}', email=f'p2o{i}@example.com',
                         password_hash='x')
                db.session.add(u)
                db.session.flush()
                db.session.add(UserSession(user_id=u.id, session_key=f'p2-{i}',
                                           page='[telnet] boards' if i % 2 else '/files/',
                                           last_seen=now - timedelta(seconds=i)))
            for b in range(8):
                board = Board(name=f'P2Board{b}', description='d', is_active=True)
                db.session.add(board)
                db.session.flush()
                for p in range(b):
                    db.session.add(Post(board_id=board.id, author_id=reader.id,
                                        subject=f's{p}', content='c',
                                        created_at=now - timedelta(hours=b, minutes=p)))
            node = NodeActivity(slot=7, user_id=reader.id, username='p2reader',
                                protocol='telnet', peer='1.2.3.4')
            db.session.add(node)
            db.session.commit()
            cls.reader_id = reader.id
            cls.node_id = node.id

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

    def _count(self, fn):
        from anetbbs.models import db
        statements = []
        with self.app.app_context():
            engine = db.engine

        def on_exec(conn, cursor, statement, params, context, executemany):
            statements.append(statement)
        event.listen(engine, 'before_cursor_execute', on_exec)
        try:
            with patch('anetbbs.features.bbs_ui._app', return_value=self.app):
                fn()
        finally:
            event.remove(engine, 'before_cursor_execute', on_exec)
        return statements

    def test_whos_online_is_one_query_and_lists_everyone(self):
        from anetbbs.features.bbs_ui import BBSMenuUI
        session = _FakeSession(self.reader_id)
        statements = self._count(lambda: asyncio.run(BBSMenuUI(session).show_online()))
        selects = [s for s in statements if s.lstrip().upper().startswith('SELECT')]
        self.assertLessEqual(len(selects), 2, selects)
        out = session.transcript()
        for i in range(30):
            self.assertIn(f'p2online{i:02d}', out)
        self.assertLess(out.index('p2online00'), out.index('p2online29'))
        self.assertIn('telnet', out)

    def test_board_list_counts_posts_in_one_query(self):
        from anetbbs.features.bbs_ui import BBSMenuUI
        session = _FakeSession(self.reader_id)
        statements = self._count(lambda: asyncio.run(BBSMenuUI(session).list_boards()))
        post_queries = [s for s in statements if 'FROM posts' in s]
        self.assertLessEqual(len(post_queries), 1, post_queries)
        out = session.transcript()
        self.assertIn('P2Board7', out)
        self.assertRegex(out, r'P2Board7.*?\(\s*7 threads\)')
        self.assertRegex(out, r'P2Board0.*?\(\s*0 threads\)')

    def _session(self):
        from anetbbs.core.session import BBSSession
        s = BBSSession.__new__(BBSSession)
        s._node_activity_id = self.node_id
        return s

    def test_unchanged_heartbeat_skips_the_database_write(self):
        s = self._session()
        first = self._count(lambda: s._heartbeat_node(page='Main', action='menu'))
        self.assertTrue(any('UPDATE' in q.upper() for q in first))
        again = self._count(lambda: s._heartbeat_node(page='Main', action='menu'))
        self.assertEqual(again, [])
        again = self._count(lambda: s._heartbeat_node(page='Main'))
        self.assertEqual(again, [])

    def test_changed_heartbeat_still_writes(self):
        from anetbbs.models import db, NodeActivity
        s = self._session()
        s._heartbeat_node(page='Main', action='menu')
        s._heartbeat_node(page='Files', action='menu')
        s._heartbeat_node(action='Reading README')
        with self.app.app_context():
            row = db.session.get(NodeActivity, self.node_id)
            self.assertEqual((row.page, row.action), ('Files', 'Reading README'))
        writes = self._count(lambda: s._heartbeat_node(screen='<span>x</span>'))
        self.assertTrue(any('UPDATE' in q.upper() for q in writes))


if __name__ == '__main__':
    unittest.main()
