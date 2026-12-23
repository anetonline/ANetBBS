"""ANetBBS Console add-on: data layer and config editors
(anetbbs/addons/console/data.py, config_specs.py). Needs no Textual.

Add-on-only test: excluded from the stock release tarball along with
anetbbs/addons/console/ itself (build-release.sh), and run in CI by the
"Test optional ANetBBS Console separately" step of docker-build.yml.
"""
import os
import sys
from datetime import datetime, timedelta
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

# The add-on source is excluded from the stock image (.dockerignore);
# CI mounts it read-only for this file in its own step.
data = pytest.importorskip('anetbbs.addons.console.data')
from anetbbs.addons.console import config_specs  # noqa: E402


@pytest.fixture
def app(tmp_path, monkeypatch):
    from flask import Flask
    from anetbbs.config import get_config
    from anetbbs.models import db
    monkeypatch.setenv('BBS_NODES', '4')
    app = Flask('console-test')
    app.config.from_object(get_config('testing'))
    app.config.update(SQLALCHEMY_DATABASE_URI='sqlite:///' + str(tmp_path / 'c.db'),
                      DATA_DIR=str(tmp_path))
    db.init_app(app)
    with app.app_context():
        db.create_all()
        yield app
        db.session.remove()
        db.engine.dispose()


# ── nodes / stats ────────────────────────────────────────────────────

def test_node_rows_cover_every_slot_and_classify_state(app):
    from anetbbs.models import db, NodeActivity
    now = datetime.utcnow()
    db.session.add_all([
        NodeActivity(slot=1, username='alice', protocol='ssh', peer='1.2.3.4',
                     action='Reading mail', started_at=now - timedelta(minutes=3),
                     last_seen=now - timedelta(seconds=2)),
        NodeActivity(slot=2, username='bob', protocol='telnet', action='Possibly AFK',
                     started_at=now, last_seen=now),
        NodeActivity(slot=3, username='carol', protocol='rlogin', action='Doors',
                     started_at=now, last_seen=now - timedelta(seconds=250)),
        NodeActivity(slot=6, username='gone', protocol='ssh', started_at=now,
                     last_seen=now - timedelta(minutes=10)),   # past the cutoff
    ])
    db.session.commit()
    rows = data.node_rows(now=now)
    assert [r.slot for r in rows] == [1, 2, 3, 4]
    assert (rows[0].username, rows[0].protocol, rows[0].state) == ('alice', 'SSH', 'active')
    assert rows[0].online_for == '3:00'
    assert rows[1].state == 'afk'
    assert rows[2].state == 'stale'
    assert rows[3].username == '' and rows[3].state == 'waiting'


def test_live_slot_above_bbs_nodes_still_shown(app):
    from anetbbs.models import db, NodeActivity
    now = datetime.utcnow()
    db.session.add(NodeActivity(slot=7, username='x', started_at=now, last_seen=now))
    db.session.commit()
    assert [r.slot for r in data.node_rows(now=now)] == list(range(1, 8))


def test_calls_per_hour_buckets_oldest_first(app):
    from anetbbs.models import db, CallerLog
    now = datetime(2026, 12, 1, 15, 30)
    for delta in (timedelta(minutes=5), timedelta(minutes=20), timedelta(hours=2),
                  timedelta(hours=30)):
        db.session.add(CallerLog(username='u', started_at=now - delta))
    db.session.commit()
    buckets = data.calls_per_hour(hours=24, now=now)
    assert len(buckets) == 24
    assert buckets[-1] == 2 and buckets[-3] == 1 and sum(buckets) == 3


def test_dashboard_snapshot_shape(app):
    snap = data.dashboard_snapshot()
    assert snap['total_slots'] == 4 and snap['online'] == 0
    assert 'logons_today' in snap['stats'] and len(snap['hourly']) == 24


def test_kick_sets_flag_through_monitor_logic(app):
    from anetbbs.models import NodeActivity, db
    now = datetime.utcnow()
    db.session.add(NodeActivity(slot=2, username='bob', started_at=now, last_seen=now))
    db.session.commit()
    ok, msg = data.kick(2, '  ')
    assert ok and 'bob' in msg
    row = NodeActivity.query.filter_by(slot=2).one()
    assert row.kick_requested and row.kick_reason == 'Disconnected by sysop'


# ── node spy ─────────────────────────────────────────────────────────

def test_spy_html_parses_colours_and_rows():
    from anetbbs.features.ansi_html import cells_to_html
    cells = {(0, 0): ('H', '#55ffff', '#0000aa', False), (0, 1): ('i', '#55ffff', '#0000aa', False),
             (2, 0): ('&', '#ffff55', None, False)}
    runs = data.parse_spy_html(cells_to_html(cells, 2))
    text = ''.join(r[0] for r in runs)
    lines = text.split('\n')
    assert len(lines) == 3 and lines[0].startswith('Hi') and lines[2].startswith('&')
    assert ('Hi', '#55ffff', '#0000aa') in runs


def test_spy_html_trimmed_mid_tag_drops_partial_first_row():
    html = 'or:#ffffff">junk</span><br><span style="color:#aaaaaa">menu</span>'
    runs = data.parse_spy_html(html)
    text = ''.join(r[0] for r in runs)
    assert 'junk' not in text and 'menu' in text and '<' not in text


def test_node_screen_html_only_for_live_slots(app):
    from anetbbs.models import NodeActivity, db
    now = datetime.utcnow()
    db.session.add_all([
        NodeActivity(slot=1, username='a', started_at=now, last_seen=now, last_screen='<span>x</span>'),
        NodeActivity(slot=2, username='b', started_at=now, last_seen=now - timedelta(minutes=9),
                     last_screen='old')])
    db.session.commit()
    assert data.node_screen_html(1) == '<span>x</span>'
    assert data.node_screen_html(2) is None
    assert data.node_screen_html(3) is None


# ── logs ─────────────────────────────────────────────────────────────

def test_log_follower_appends_partial_lines_and_rotation(tmp_path):
    log = tmp_path / 'bbs.log'
    log.write_text('one\ntwo\n')
    f = data.LogFollower(str(log), keep=100)
    assert f.initial() == ['one', 'two']
    assert f.poll() == []
    with open(log, 'a') as fh:
        fh.write('three\nfou')
    assert f.poll() == ['three']
    with open(log, 'a') as fh:
        fh.write('r\n')
    assert f.poll() == ['four']
    os.rename(log, tmp_path / 'bbs.log.1')       # rotation: new inode
    log.write_text('fresh\n')
    assert f.poll() == ['fresh']
    log.write_text('')                            # truncation in place
    assert f.poll() == []
    with open(log, 'a') as fh:
        fh.write('after\n')
    assert f.poll() == ['after']


def test_log_follower_is_bounded(tmp_path):
    log = tmp_path / 'bbs.log'
    log.write_text('')
    f = data.LogFollower(str(log), keep=10, max_read=100)
    f.initial()
    with open(log, 'a') as fh:
        fh.write(''.join(f'line {i:04d}\n' for i in range(100)))   # 1000 bytes
    first = f.poll()
    assert len(first) <= 10                       # max_read caps one poll
    for _ in range(20):
        f.poll()
    assert len(f.lines) == 10 and f.lines[-1] == 'line 0099'


def test_log_follower_missing_file_raises_on_initial(tmp_path):
    with pytest.raises(OSError):
        data.LogFollower(str(tmp_path / 'nope.log')).initial()


def test_compact_log_line_and_level():
    line = '2026-12-01 10:38:00,123 - anetbbs.echomail.binkp - WARNING - Poll failed'
    assert data.compact_log_line(line) == '10:38:00 W binkp: Poll failed'
    assert data.log_level(line) == 'WARNING'
    assert data.compact_log_line('Traceback (most recent call last):') == \
        'Traceback (most recent call last):'
    assert data.log_level('  File "x.py", line 1') == ''


# ── services ─────────────────────────────────────────────────────────

def test_parse_systemctl_show():
    text = ('Id=anetbbs.service\nDescription=ANetBBS\nActiveState=active\nSubState=running\n'
            'MainPID=123\nMemoryCurrent=10485760\nActiveEnterTimestamp=Tue 2026-12-01 09:00:00 EST\n\n'
            'Id=anetbbs-binkp.service\nDescription=BinkP\nActiveState=failed\nSubState=failed\n'
            'MainPID=0\nMemoryCurrent=[not set]\nActiveEnterTimestamp=\n')
    rows = data.parse_systemctl_show(text)
    assert [r['unit'] for r in rows] == ['anetbbs-binkp.service', 'anetbbs.service']
    assert rows[1]['memory'] == '10.0 MB' and rows[1]['pid'] == '123'
    assert rows[0]['pid'] == '' and rows[0]['memory'] == '' and rows[0]['active'] == 'failed'


def test_service_journal_rejects_odd_unit_names():
    assert data.service_journal('anetbbs; rm -rf /') == ['Invalid unit name.']


def test_launchd_services_from_launchctl(monkeypatch):
    # macOS: rows come from the LaunchDaemons that are installed, with
    # launchd's own view of each (running, held back, stopped).
    from anetbbs import launchd
    monkeypatch.setattr(data, 'runtime', lambda: 'launchd')
    monkeypatch.setattr(data.os, 'name', 'posix')
    installed = {'anetbbs', 'anetbbs-web', 'anetbbs-binkp'}
    monkeypatch.setattr(launchd, 'installed', lambda u: u in installed)
    states = {'anetbbs-web': {'loaded': True, 'state': 'running', 'pid': os.getpid(), 'last_exit': ''},
              'anetbbs': {'loaded': True, 'state': 'waiting', 'pid': None, 'last_exit': '1'},
              'anetbbs-binkp': {'loaded': False, 'state': '', 'pid': None, 'last_exit': ''}}
    monkeypatch.setattr(launchd, 'status', lambda u, run=None: states[u])
    rows, message = data.list_services()
    assert message is None
    by = {r['unit']: r for r in rows}
    assert set(by) == installed
    assert (by['anetbbs-web']['active'], by['anetbbs-web']['sub']) == ('active', 'running')
    assert by['anetbbs-web']['pid'] == str(os.getpid()) and by['anetbbs-web']['since']
    assert (by['anetbbs']['active'], by['anetbbs']['sub']) == ('activating', 'auto-restart')
    assert (by['anetbbs-binkp']['active'], by['anetbbs-binkp']['pid']) == ('inactive', '')
    assert by['anetbbs-web']['description'] == launchd.description('anetbbs-web')


def test_launchd_none_installed_says_so(monkeypatch):
    from anetbbs import launchd
    monkeypatch.setattr(data, 'runtime', lambda: 'launchd')
    monkeypatch.setattr(data.os, 'name', 'posix')
    monkeypatch.setattr(launchd, 'installed', lambda u: False)
    assert data.list_services() == ([], 'No anetbbs LaunchDaemons are installed.')


def test_launchd_log_reads_the_service_log(monkeypatch, tmp_path):
    from anetbbs import launchd
    monkeypatch.setattr(data, 'runtime', lambda: 'launchd')
    monkeypatch.setattr(data.os, 'name', 'posix')
    monkeypatch.setattr(launchd, 'LOG_DIR', str(tmp_path))
    (tmp_path / 'anetbbs-web.log').write_text('one\ntwo\nthree\n')
    assert data.service_journal('anetbbs-web', lines=2) == ['two', 'three']
    assert data.service_journal('anetbbs-finger')[0].startswith('No log yet at ')
    assert data.service_journal('sshd') == ['Invalid service name.']


# ── config editors ───────────────────────────────────────────────────

def _spec(key):
    return next(s for s in config_specs.build_specs() if s.key == key)


def test_every_spec_column_and_field_comes_from_its_section(app):
    for spec in config_specs.build_specs():
        keys = [f['key'] for f in spec.get_fields()]
        assert set(spec.new_defaults) >= set(keys) - {'handler_key'}, spec.key
        for k in spec.required:
            assert k in keys, (spec.key, k)


def test_board_create_edit_reorder_delete(app):
    spec = _spec('boards')
    data_new = dict(spec.new_defaults, name='General')
    assert config_specs.save(spec, None, data_new) is None
    assert config_specs.save(spec, None, dict(spec.new_defaults, name='Tech', order=5)) is None
    assert config_specs.save(spec, None, dict(spec.new_defaults, name='General')) == \
        'A board with that name already exists.'
    assert config_specs.save(spec, None, dict(spec.new_defaults, name='')) == 'Name is required.'
    rows = config_specs.load_rows(spec)
    assert [cells[1] for _id, cells in rows] == ['General', 'Tech']
    gid = rows[0][0]
    values, label = config_specs.get_record(spec, gid)
    assert label == 'General'
    assert config_specs.save(spec, gid, dict(values, description='Chat')) is None
    assert config_specs.get_record(spec, gid)[0]['description'] == 'Chat'
    assert config_specs.reorder(spec, gid, 1) is None
    assert 'Delete board' in config_specs.delete_prompt(spec, gid)
    assert config_specs.delete(spec, gid) is None
    assert config_specs.delete(spec, gid) == 'That record no longer exists.'
    assert config_specs.get_record(spec, gid) == (None, None)


def test_event_and_login_module_json_checked(app):
    ev = _spec('events')
    bad = dict(ev.new_defaults, name='Nightly', schedule_json='{nope')
    assert config_specs.save(ev, None, bad) == 'schedule_json is not valid JSON.'
    assert config_specs.save(ev, None, dict(ev.new_defaults, name='Nightly')) is None
    lm = _spec('login_modules')
    assert config_specs.save(lm, None, dict(lm.new_defaults, name='W', params_json='[')) == \
        'params_json is not valid JSON.'
    assert config_specs.save(lm, None, dict(lm.new_defaults, name='W')) is None


def test_file_category_requires_slug_and_reports_duplicates(app):
    spec = _spec('file_categories')
    assert config_specs.save(spec, None, dict(spec.new_defaults, name='Games')) == \
        'Slug (URL-safe) is required.'
    assert config_specs.save(spec, None, dict(spec.new_defaults, name='Games', slug='games')) is None
    assert config_specs.save(spec, None, dict(spec.new_defaults, name='G2', slug='games')) == \
        'A category with that slug already exists.'
    assert config_specs.reorder(spec, 1, 1) == 'This list cannot be reordered here.'


@pytest.mark.parametrize('kind,raw,expected', [
    ('text', '  hi ', ('hi', None)),
    ('text_nullable', '  ', (None, None)),
    ('int', '42', (42, None)),
    ('int_nullable', '', (None, None)),
    ('bool', True, (True, None)),
    ('choice', 'users', ('users', None)),
])
def test_convert_matches_classic_form(kind, raw, expected):
    assert config_specs.convert({'key': 'k', 'label': 'L', 'kind': kind}, raw) == expected


@pytest.mark.parametrize('raw', ['', 'x1'])
def test_convert_rejects_bad_int(raw):
    value, err = config_specs.convert({'key': 'k', 'label': 'Sort Order', 'kind': 'int'}, raw)
    assert value is None and err == 'Sort Order needs a whole number.'
