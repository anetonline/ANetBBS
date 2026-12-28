"""ANetBBS Console add-on: drives the real Textual app headlessly
(App.run_test / Pilot) against a throwaway database.

Skipped when Textual isn't importable (the add-on bundles its own copy;
requirements-dev.txt pins the same version for local runs). Add-on-only
test: excluded from the stock release tarball (build-release.sh).
"""
import asyncio
import json
import sys
from datetime import datetime
from pathlib import Path

import pytest

pytest.importorskip('textual')
pytest.importorskip('anetbbs.addons.console.app')
sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from anetbbs.addons.console.app import ConsoleApp, DEFAULT_THEME  # noqa: E402


@pytest.fixture
def flask_app(tmp_path, monkeypatch):
    from flask import Flask
    from anetbbs.config import get_config
    from anetbbs.models import db, NodeActivity
    monkeypatch.setenv('BBS_NODES', '4')
    log = tmp_path / 'bbs.log'
    log.write_text('2026-12-01 10:00:00,000 - anetbbs.core.session - ERROR - boom\n')
    app = Flask('console-ui-test')
    app.config.from_object(get_config('testing'))
    app.config.update(SQLALCHEMY_DATABASE_URI='sqlite:///' + str(tmp_path / 'ui.db'),
                      DATA_DIR=str(tmp_path), LOG_FILE=str(log), BBS_NAME='Test BBS')
    db.init_app(app)
    with app.app_context():
        db.create_all()
        now = datetime.utcnow()
        db.session.add(NodeActivity(slot=1, username='alice', protocol='ssh', peer='1.2.3.4',
                                    action='Reading mail', started_at=now, last_seen=now,
                                    last_screen='<span style="color:#ffff55">Main Menu</span>'))
        db.session.commit()
    yield app
    with app.app_context():
        db.session.remove()
        db.engine.dispose()


async def _settle(pilot, app, seconds=0.3):
    await pilot.pause(seconds)
    await app.workers.wait_for_complete()
    await pilot.pause(0.1)


def _run(coro):
    asyncio.run(coro)


def test_dashboard_lists_every_slot_and_switches_views(flask_app):
    async def go():
        app = ConsoleApp(flask_app)
        async with app.run_test(size=(120, 36)) as pilot:
            await _settle(pilot, app, 0.6)
            from textual.widgets import DataTable, ContentSwitcher
            nodes = app.query_one('#nodes', DataTable)
            assert nodes.row_count == 4
            assert 'alice' in str(nodes.get_row_at(0)[1])
            for key, view in (('2', 'callers'), ('3', 'logs'), ('4', 'services'),
                              ('5', 'configure'), ('1', 'dashboard')):
                await pilot.press(key)
                await _settle(pilot, app)
                assert app.query_one('#views', ContentSwitcher).current == view
    _run(go())


def test_kick_from_dashboard_sets_flag(flask_app):
    async def go():
        app = ConsoleApp(flask_app)
        async with app.run_test(size=(120, 36)) as pilot:
            await _settle(pilot, app, 0.6)
            await pilot.press('k')
            await pilot.pause(0.2)
            await pilot.press(*'bye now')
            await pilot.press('enter')
            await _settle(pilot, app, 0.5)
    _run(go())
    from anetbbs.models import NodeActivity
    with flask_app.app_context():
        row = NodeActivity.query.filter_by(slot=1).one()
        assert row.kick_requested and row.kick_reason == 'bye now'


def test_spy_shows_snapshot(flask_app):
    async def go():
        app = ConsoleApp(flask_app)
        async with app.run_test(size=(120, 36)) as pilot:
            await _settle(pilot, app, 0.6)
            await pilot.press('s')
            await _settle(pilot, app, 0.5)
            from anetbbs.addons.console.dialogs import SpyScreen
            assert isinstance(app.screen, SpyScreen)
            body = app.screen.query_one('#spy-screen')
            assert 'Main Menu' in str(body.render())
            # Background refreshes keep running under the dialog: a dashboard
            # tick (2s) and a new log line must not crash the app.
            with open(flask_app.config['LOG_FILE'], 'a') as fh:
                fh.write('2026-12-01 10:00:01,000 - anetbbs.web - INFO - while spying\n')
            await pilot.pause(2.5)
            await app.workers.wait_for_complete()
            assert isinstance(app.screen, SpyScreen) and app.is_running
            await pilot.press('escape')
            await pilot.pause(0.1)
            assert not isinstance(app.screen, SpyScreen)
    _run(go())


def test_add_board_through_form_with_validation(flask_app):
    async def go():
        app = ConsoleApp(flask_app)
        async with app.run_test(size=(120, 40)) as pilot:
            await _settle(pilot, app, 0.4)
            await pilot.press('5')
            await _settle(pilot, app)
            await pilot.press('down', 'enter')          # first quick editor: Boards
            await _settle(pilot, app)
            await pilot.press('a')
            await _settle(pilot, app)
            from anetbbs.addons.console.dialogs import RecordForm
            assert isinstance(app.screen, RecordForm)
            await pilot.press('ctrl+s')                 # empty name -> stays open with error
            await pilot.pause(0.1)
            assert isinstance(app.screen, RecordForm)
            assert 'Name is required' in str(app.screen.query_one('#form-error').render())
            await pilot.press(*'Lobby')                 # focus starts on the Name field
            await pilot.press('ctrl+s')
            await _settle(pilot, app, 0.4)
            assert not isinstance(app.screen, RecordForm)
            from textual.widgets import DataTable
            t = app.query_one('#cfg-table', DataTable)
            assert t.row_count == 1 and 'Lobby' in [str(c) for c in t.get_row_at(0)]
    _run(go())
    from anetbbs.models import Board
    with flask_app.app_context():
        assert Board.query.filter_by(name='Lobby').count() == 1


def test_theme_toggle_is_saved(flask_app):
    async def go():
        app = ConsoleApp(flask_app)
        async with app.run_test(size=(120, 36)) as pilot:
            await _settle(pilot, app)
            assert app.theme == DEFAULT_THEME
            await pilot.press('t')
            await pilot.pause(0.2)
            assert app.theme == 'anet-classic'
    _run(go())
    saved = json.loads(Path(flask_app.config['DATA_DIR'], 'console-settings.json').read_text())
    assert saved['theme'] == 'anet-classic'

    async def again():
        app = ConsoleApp(flask_app)
        async with app.run_test(size=(120, 36)) as pilot:
            await _settle(pilot, app)
            assert app.theme == 'anet-classic'
    _run(again())


def test_compact_layout_at_80x24(flask_app):
    async def go():
        app = ConsoleApp(flask_app)
        async with app.run_test(size=(80, 24)) as pilot:
            await _settle(pilot, app, 0.5)
            assert app.screen.has_class('compact')
            assert not app.query_one('#sidebar').display or \
                app.query_one('#sidebar').styles.display == 'none'
            assert 'Online' in str(app.query_one('#statline').render())
    _run(go())


def test_log_view_filters_by_level(flask_app):
    async def go():
        app = ConsoleApp(flask_app)
        async with app.run_test(size=(120, 36)) as pilot:
            await _settle(pilot, app, 0.5)
            with open(flask_app.config['LOG_FILE'], 'a') as fh:
                fh.write('2026-12-01 10:00:01,000 - anetbbs.web - INFO - hello\n')
            await pilot.pause(1.3)
            await app.workers.wait_for_complete()
            lines = list(app.follower.lines)
            assert lines[-1].endswith('hello')
            logs = app.query_one('#logs')
            logs.min_level = 'ERROR'
            assert logs.matches(lines[0]) and not logs.matches(lines[-1])
    _run(go())


def test_dashboard_ticks_refresh_nodes_not_totals(flask_app, monkeypatch):
    """Idle cost: the totals count whole tables, so a dashboard tick must
    not rerun them; the node table must change cells in place, not be
    rebuilt every tick. Both ran every 2 s before and kept an idle
    console near a third of a core on a big live board."""
    import anetbbs.monitor.app as monitor_app
    from textual.widgets import DataTable
    calls = {'stats': 0, 'clear': 0}
    real_stats = monitor_app.fetch_stats

    def counting_stats():
        calls['stats'] += 1
        return real_stats()
    monkeypatch.setattr(monitor_app, 'fetch_stats', counting_stats)
    real_clear = DataTable.clear

    def counting_clear(self, *a, **k):
        if self.id == 'nodes':
            calls['clear'] += 1
        return real_clear(self, *a, **k)
    monkeypatch.setattr(DataTable, 'clear', counting_clear)

    monkeypatch.setattr(ConsoleApp, 'DASH_REFRESH', 0.2)

    async def go():
        app = ConsoleApp(flask_app)
        async with app.run_test(size=(120, 36)) as pilot:
            await _settle(pilot, app, 0.6)
            first = dict(calls)
            from anetbbs.models import db, NodeActivity
            with flask_app.app_context():
                NodeActivity.query.filter_by(slot=1).one().action = 'Playing LORD'
                db.session.commit()
            await pilot.pause(2.0)
            await app.workers.wait_for_complete()
            await pilot.pause(0.1)
            nodes = app.query_one('#nodes', DataTable)
            assert 'Playing LORD' in str(nodes.get_row_at(0)[4])
            assert nodes.row_count == 4
            # ~10 ticks: totals not rerun, table changed in place.
            assert calls['stats'] == first['stats'], calls
            assert calls['clear'] == first['clear'], calls
            # A manual refresh still reruns the totals.
            await pilot.press('r')
            await _settle(pilot, app)
            assert calls['stats'] == first['stats'] + 1, calls
    _run(go())
