"""NodeSpy mirrors a caller's screen only while a sysop is watching.

Load tests on a Raspberry Pi 3 showed the always-on mirror (a terminal
emulator run over every byte sent to every caller, plus a database write
before each prompt) using about a third of the terminal server's CPU,
nearly always with nobody watching. Now:

- an unwatched session only buffers its output (no emulation, no writes);
- a viewer (web NodeSpy, Console, Windows Control Center) stamps
  NodeActivity.spy_watched_at;
- the kick watchdog sees the stamp and turns the mirror on, replaying the
  buffer so the first frame is the caller's current screen;
- when the viewers go away the mirror stops and the old picture is cleared.
"""
import asyncio
import os
import sys
import unittest
from datetime import datetime, timedelta
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

import anetbbs.config as cfg_mod
from anetbbs.core.session import BBSSession

SCREEN_1 = '\x1b[2J\x1b[Hold menu\r\n'
SCREEN_2 = ('\x1b[2J\x1b[H\x1b[1;33mMain Menu\x1b[0m\r\n'
            '[M] Messages\r\n[F] Files\r\nCommand: ')


def _bare():
    s = BBSSession.__new__(BBSSession)
    s._spy_state = BBSSession._SPY_TEXT
    s._spy_vt_state = None
    s._spy_last_persist = None
    s.persisted = []
    s._persist_spy_screen = lambda cells, max_row: s.persisted.append(
        __import__('anetbbs.features.ansi_html', fromlist=['x']).cells_to_html(cells, max_row))
    return s


class UnwatchedSessionTests(unittest.TestCase):
    def test_unwatched_output_is_not_emulated_or_persisted(self):
        s = _bare()
        with mock.patch('anetbbs.features.ansi_html._run_vt') as run_vt:
            s._spy_tee(SCREEN_1)
            s._spy_tee(SCREEN_2)
            s._spy_flush()
        run_vt.assert_not_called()
        self.assertEqual(s.persisted, [])

    def test_clear_screen_drops_everything_before_it(self):
        s = _bare()
        s._spy_tee('x' * 5000)
        s._spy_tee(SCREEN_1 + 'more\r\n' + SCREEN_2)
        self.assertEqual(''.join(s._spy_pending), SCREEN_2)

    def test_buffer_is_bounded_without_a_clear_screen(self):
        s = _bare()
        for _ in range(1000):
            s._spy_tee('line of scrolling output without any clear\r\n')
        self.assertLessEqual(s._spy_pending_len, BBSSession._SPY_PENDING_MAX)
        self.assertEqual(s._spy_pending_len, len(''.join(s._spy_pending)))

    def test_starting_to_watch_shows_the_current_screen_at_once(self):
        watched_all_along = _bare()
        watched_all_along._spy_watched = True
        late = _bare()
        for text in (SCREEN_1, SCREEN_2[:20], SCREEN_2[20:]):
            watched_all_along._spy_tee(text)
            late._spy_tee(text)
        watched_all_along._spy_flush()
        late._spy_set_watched(True)
        self.assertTrue(late.persisted, 'no frame persisted when watching began')
        self.assertIn('Main Menu', late.persisted[-1])
        self.assertNotIn('old menu', late.persisted[-1])
        self.assertEqual(late.persisted[-1], watched_all_along.persisted[-1])

    def test_watched_session_keeps_mirroring_live(self):
        s = _bare()
        s._spy_set_watched(True)
        s._spy_tee(SCREEN_2)
        s._spy_flush()
        self.assertIn('Main Menu', s.persisted[-1])

    def test_stopping_watch_goes_back_to_buffering(self):
        s = _bare()
        s._spy_set_watched(True)
        s._spy_tee(SCREEN_1)
        s._spy_set_watched(False)
        n = len(s.persisted)
        s._spy_tee(SCREEN_2)
        s._spy_flush()
        self.assertEqual(len(s.persisted), n)
        s._spy_set_watched(True)
        self.assertIn('Main Menu', s.persisted[-1])


class _DbCase(unittest.TestCase):
    DB_NAME = '.nodespy_on_demand_test.db'

    @classmethod
    def setUpClass(cls):
        cls._orig_db_uri = cfg_mod.TestingConfig.SQLALCHEMY_DATABASE_URI
        cls._tmp_db = str(Path(__file__).resolve().parent / cls.DB_NAME)
        for suffix in ('', '-wal', '-shm'):
            if os.path.exists(cls._tmp_db + suffix):
                os.remove(cls._tmp_db + suffix)
        cfg_mod.TestingConfig.SQLALCHEMY_DATABASE_URI = f'sqlite:///{cls._tmp_db}'
        os.environ['FLASK_ENV'] = 'testing'
        from anetbbs.web_app import create_app
        from anetbbs.models import db, User
        cls.app = create_app('testing')
        cls.app.config['TESTING'] = True
        cls.app.config['WTF_CSRF_ENABLED'] = False
        with cls.app.app_context():
            db.create_all()
            admin = User(username='spyadmin', email='spyadmin@example.com',
                         is_active=True, is_admin=True)
            admin.set_password('password12345')
            db.session.add(admin)
            db.session.commit()
            cls.admin_id = admin.id

    @classmethod
    def tearDownClass(cls):
        from anetbbs.models import db
        with cls.app.app_context():
            db.session.remove()
            db.engine.dispose()
        cfg_mod.TestingConfig.SQLALCHEMY_DATABASE_URI = cls._orig_db_uri
        for suffix in ('', '-wal', '-shm'):
            if os.path.exists(cls._tmp_db + suffix):
                os.remove(cls._tmp_db + suffix)

    def setUp(self):
        from anetbbs.models import db, NodeActivity
        with self.app.app_context():
            NodeActivity.query.delete()
            db.session.commit()

    def _node(self, slot=5, **kw):
        from anetbbs.models import db, NodeActivity
        with self.app.app_context():
            row = NodeActivity(slot=slot, username='caller', protocol='telnet',
                               peer='1.2.3.4', **kw)
            db.session.add(row)
            db.session.commit()
            return row.id

    def _row(self, nid):
        from anetbbs.models import db, NodeActivity
        with self.app.app_context():
            row = db.session.get(NodeActivity, nid)
            db.session.expunge(row)
            return row


class ViewerMarksWatchedTests(_DbCase):
    def _client(self):
        c = self.app.test_client()
        with c.session_transaction() as sess:
            sess['_user_id'] = str(self.admin_id)
            sess['_fresh'] = True
        return c

    def test_screen_poll_marks_the_node_watched(self):
        nid = self._node()
        self.assertIsNone(self._row(nid).spy_watched_at)
        resp = self._client().get('/admin/control/nodespy/5/screen.json')
        self.assertEqual(resp.status_code, 200)
        self.assertIsNotNone(self._row(nid).spy_watched_at)

    def test_nodespy_page_marks_the_node_watched(self):
        nid = self._node()
        resp = self._client().get('/admin/control/nodespy/5')
        self.assertEqual(resp.status_code, 200)
        self.assertIsNotNone(self._row(nid).spy_watched_at)

    def test_viewer_writes_are_throttled(self):
        recent = datetime.utcnow() - timedelta(seconds=2)
        nid = self._node(spy_watched_at=recent)
        self._client().get('/admin/control/nodespy/5/screen.json')
        self.assertEqual(self._row(nid).spy_watched_at, recent)

    def test_console_screen_fetch_marks_the_node_watched(self):
        # The Console add-on ships separately; the Docker image leaves it out.
        try:
            from anetbbs.addons.console import data
        except ImportError:
            self.skipTest('Console add-on not present')
        nid = self._node()
        with self.app.app_context():
            data.node_screen_html(5)
        self.assertIsNotNone(self._row(nid).spy_watched_at)

    def _local(self, query=''):
        from anetbbs.web import control
        token = 'x' * 40
        with mock.patch.object(control, '_RUNTIME', 'windows'), \
                mock.patch.dict(os.environ, {'ANETBBS_SUPERVISOR_TOKEN': token}):
            return self.app.test_client().get(
                '/admin/control/local/live.json' + query,
                headers={'Authorization': f'Bearer {token}'},
                environ_base={'REMOTE_ADDR': '127.0.0.1'})

    def test_tray_background_refresh_does_not_count_as_watching(self):
        nid = self._node()
        self.assertEqual(self._local().status_code, 200)
        self.assertIsNone(self._row(nid).spy_watched_at)

    def test_open_control_center_counts_as_watching(self):
        nid = self._node()
        self.assertEqual(self._local('?screens=1').status_code, 200)
        self.assertIsNotNone(self._row(nid).spy_watched_at)


class WatchdogTurnsMirrorOnAndOffTests(_DbCase):
    DB_NAME = '.nodespy_on_demand_watchdog_test.db'

    def _run_watchdog_once(self, session):
        async def drive():
            calls = {'n': 0}

            async def fast_sleep(_secs):
                calls['n'] += 1
                if calls['n'] >= 2:
                    raise asyncio.CancelledError()
            with mock.patch('anetbbs.core.session.asyncio.sleep', fast_sleep), \
                    mock.patch('anetbbs.features.bbs_ui._app', lambda: self.app):
                session._start_kick_watchdog()
                try:
                    await asyncio.wait_for(session._kick_task, timeout=5)
                except (asyncio.CancelledError, asyncio.TimeoutError):
                    pass
        asyncio.run(drive())

    def _session(self, nid):
        s = BBSSession.__new__(BBSSession)
        s._node_activity_id = nid
        s._spy_state = BBSSession._SPY_TEXT
        s._spy_vt_state = None
        s._spy_last_persist = None
        s.writer = mock.Mock()

        async def _noop(_t):
            pass
        s.write = _noop
        return s

    def test_viewer_stamp_starts_mirror_with_current_screen(self):
        nid = self._node(spy_watched_at=datetime.utcnow())
        s = self._session(nid)
        with mock.patch('anetbbs.features.bbs_ui._app', lambda: self.app):
            s._spy_tee(SCREEN_2)
        self.assertIsNone(self._row(nid).last_screen)
        self._run_watchdog_once(s)
        self.assertTrue(s._spy_watched)
        self.assertIn('Main Menu', self._row(nid).last_screen or '')

    def test_old_stamp_stops_mirror_and_clears_the_picture(self):
        old = datetime.utcnow() - timedelta(seconds=BBSSession._SPY_WATCH_WINDOW + 5)
        nid = self._node(spy_watched_at=old, last_screen='<span>stale</span>')
        s = self._session(nid)
        s._spy_watched = True
        self._run_watchdog_once(s)
        self.assertFalse(s._spy_watched)
        self.assertIsNone(self._row(nid).last_screen)

    def test_never_watched_node_stays_off(self):
        nid = self._node()
        s = self._session(nid)
        self._run_watchdog_once(s)
        self.assertFalse(s._spy_watched)


if __name__ == '__main__':
    unittest.main()
