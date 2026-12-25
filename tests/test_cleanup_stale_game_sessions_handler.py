"""Test for the events.handlers.cleanup_stale_game_sessions scheduled-
event handler -- real gap found in a security/performance audit:
anetbbs/games/node_manager.py's own cleanup_stale_sessions() (a
GameSession-row backstop -- releases the node slot of any door session
a crashed/killed process left stuck at status='active' forever) already
existed but nothing anywhere ever called it, so a door crash
permanently held a node slot other players could never reclaim on a
long-running install. Wired into the scheduled-event registry the same
way the pre-existing UserSession backstop (cleanup_stale_sessions,
tests/test_cleanup_stale_sessions_handler.py) already is.

Since door audit A4 a row is closed only when its door is no longer
running (it used to free the node of anyone who had played for over an
hour when the event ran), so the stale rows here carry the pid of a
door that has exited. Rows with no pid at all wait 12 hours.
"""
import os
import subprocess
import sys
import unittest
from datetime import datetime, timedelta
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

import anetbbs.config as cfg_mod


def _exited_pid():
    """The pid of a process that has run and been reaped."""
    p = subprocess.Popen([sys.executable, '-c', 'pass'])
    p.wait()
    return p.pid


class CleanupStaleGameSessionsHandlerTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls._orig_db_uri = cfg_mod.TestingConfig.SQLALCHEMY_DATABASE_URI
        cls._tmp_db = str(Path(__file__).resolve().parent / '.cleanup_stale_game_sessions_test.db')
        if os.path.exists(cls._tmp_db):
            os.remove(cls._tmp_db)
        cfg_mod.TestingConfig.SQLALCHEMY_DATABASE_URI = f'sqlite:///{cls._tmp_db}'
        os.environ['FLASK_ENV'] = 'testing'

        from anetbbs.web_app import create_app
        from anetbbs.models import db, User, Game
        cls.app = create_app('testing')
        cls.app.config['TESTING'] = True
        with cls.app.app_context():
            db.create_all()
            u = User(username='cleanupstalegametest', email='csgt@example.com',
                    is_active=True)
            u.set_password('x')
            db.session.add(u)
            g = Game(name='Test Door', slug='test-door-cleanup',
                     game_type='door_native', max_nodes=4)
            db.session.add(g)
            db.session.commit()
            cls.user_id = u.id
            cls.game_id = g.id

    @classmethod
    def tearDownClass(cls):
        cfg_mod.TestingConfig.SQLALCHEMY_DATABASE_URI = cls._orig_db_uri
        for suffix in ('', '-wal', '-shm'):
            path = cls._tmp_db + suffix
            if os.path.exists(path):
                os.remove(path)

    def setUp(self):
        from anetbbs.models import db, GameSession
        from anetbbs.games import node_manager
        with self.app.app_context():
            GameSession.query.delete()
            db.session.commit()
        node_manager._active.clear()

    def test_closes_only_sessions_older_than_the_timeout_and_releases_the_node(self):
        from anetbbs.models import db, GameSession
        from anetbbs.games import node_manager
        from anetbbs.events.handlers import cleanup_stale_game_sessions

        with self.app.app_context():
            stale = GameSession(game_id=self.game_id, user_id=self.user_id,
                                node_number=1, status='active', pid=_exited_pid(),
                                started_at=datetime.utcnow() - timedelta(hours=2))
            fresh = GameSession(game_id=self.game_id, user_id=self.user_id,
                                node_number=2, status='active',
                                started_at=datetime.utcnow())
            db.session.add_all([stale, fresh])
            db.session.commit()
            stale_id, fresh_id = stale.id, fresh.id

            node_manager._active[(self.game_id, 1)] = stale_id
            node_manager._active[(self.game_id, 2)] = fresh_id

            ok, msg = cleanup_stale_game_sessions(self.app, {'timeout_seconds': 3600})
            self.assertTrue(ok, msg)

            self.assertEqual(GameSession.query.get(stale_id).status, 'timeout')
            self.assertEqual(GameSession.query.get(fresh_id).status, 'active')
            # The stale session's node slot must be released so a new
            # player can claim it; the fresh session's slot must not be.
            self.assertNotIn((self.game_id, 1), node_manager._active)
            self.assertIn((self.game_id, 2), node_manager._active)

    def test_respects_the_timeout_seconds_param(self):
        from anetbbs.models import db, GameSession
        from anetbbs.events.handlers import cleanup_stale_game_sessions

        with self.app.app_context():
            gs = GameSession(game_id=self.game_id, user_id=self.user_id,
                             node_number=3, status='active', pid=_exited_pid(),
                             started_at=datetime.utcnow() - timedelta(minutes=30))
            db.session.add(gs)
            db.session.commit()
            gs_id = gs.id

            # 1-hour threshold -- a 30-minute-old session must survive.
            ok, msg = cleanup_stale_game_sessions(self.app, {'timeout_seconds': 3600})
            self.assertTrue(ok, msg)
            self.assertEqual(GameSession.query.get(gs_id).status, 'active')

            # 10-minute threshold -- now it must be closed.
            ok, msg = cleanup_stale_game_sessions(self.app, {'timeout_seconds': 600})
            self.assertTrue(ok, msg)
            self.assertEqual(GameSession.query.get(gs_id).status, 'timeout')

    def test_defaults_to_one_hour_when_no_params_given(self):
        from anetbbs.models import db, GameSession
        from anetbbs.events.handlers import cleanup_stale_game_sessions

        with self.app.app_context():
            gs = GameSession(game_id=self.game_id, user_id=self.user_id,
                             node_number=4, status='active', pid=_exited_pid(),
                             started_at=datetime.utcnow() - timedelta(hours=2))
            db.session.add(gs)
            db.session.commit()
            gs_id = gs.id

            ok, msg = cleanup_stale_game_sessions(self.app, {})
            self.assertTrue(ok, msg)
            self.assertEqual(GameSession.query.get(gs_id).status, 'timeout')

    def _row(self, node, age, pid=None):
        from anetbbs.models import db, GameSession
        gs = GameSession(game_id=self.game_id, user_id=self.user_id, node_number=node,
                         status='active', pid=pid, started_at=datetime.utcnow() - age)
        db.session.add(gs)
        db.session.commit()
        return gs.id

    def test_a_door_still_running_keeps_its_node(self):
        from anetbbs.models import GameSession
        from anetbbs.events.handlers import cleanup_stale_game_sessions
        door = subprocess.Popen([sys.executable, '-c', 'import time; time.sleep(30)'])
        self.addCleanup(lambda: (door.kill(), door.wait()))
        import psutil
        from unittest.mock import patch
        from anetbbs.models import db
        with self.app.app_context():
            # A row whose door really is running: its process started when
            # the row says it did. The clock is moved 2 hours on.
            gs_id = self._row(1, timedelta(0), pid=door.pid)
            started = datetime.utcfromtimestamp(psutil.Process(door.pid).create_time())
            GameSession.query.get(gs_id).started_at = started
            db.session.commit()
            with patch('anetbbs.games.node_manager.datetime') as dt:
                dt.utcnow.return_value = started + timedelta(hours=2)
                ok, msg = cleanup_stale_game_sessions(self.app, {'timeout_seconds': 3600})
            self.assertTrue(ok, msg)
            self.assertEqual(GameSession.query.get(gs_id).status, 'active')

    def test_a_reused_pid_is_not_taken_for_the_door(self):
        # The pid is alive, but its process started long after the row.
        from anetbbs.models import GameSession
        from anetbbs.events.handlers import cleanup_stale_game_sessions
        with self.app.app_context():
            gs_id = self._row(2, timedelta(hours=3), pid=os.getpid())
            ok, msg = cleanup_stale_game_sessions(self.app, {'timeout_seconds': 3600})
            self.assertTrue(ok, msg)
            self.assertEqual(GameSession.query.get(gs_id).status, 'timeout')

    def test_rows_without_a_pid_wait_twelve_hours(self):
        from anetbbs.models import GameSession
        from anetbbs.events.handlers import cleanup_stale_game_sessions
        with self.app.app_context():
            young = self._row(1, timedelta(hours=2))      # e.g. a long rlogin game
            old = self._row(2, timedelta(hours=13))
            ok, msg = cleanup_stale_game_sessions(self.app, {'timeout_seconds': 3600})
            self.assertTrue(ok, msg)
            self.assertEqual(GameSession.query.get(young).status, 'active')
            self.assertEqual(GameSession.query.get(old).status, 'timeout')
            ok, msg = cleanup_stale_game_sessions(
                self.app, {'timeout_seconds': 3600, 'no_pid_timeout_seconds': 3600})
            self.assertEqual(GameSession.query.get(young).status, 'timeout')

    def test_is_registered_in_the_scheduler(self):
        from anetbbs.events.handlers import REGISTRY, HANDLER_META, DEFAULT_EVENTS
        self.assertIn('cleanup_stale_game_sessions', REGISTRY)
        self.assertIn('cleanup_stale_game_sessions', HANDLER_META)
        self.assertTrue(
            any(ev['handler_key'] == 'cleanup_stale_game_sessions' for ev in DEFAULT_EVENTS),
            'must be auto-seeded so existing (not just fresh) installs get '
            'the backstop -- ensure_default_events() only inserts rows '
            "whose handler_key isn't already present, so every install "
            'picks this up on next restart')


if __name__ == '__main__':
    unittest.main()
