"""Long text must not push past its column: a poll's error goes on its
own full-width line under the row, and a wide file description scrolls
inside its own box. Both used to run off the page (checked in a real
browser before and after)."""
import datetime
import types
from pathlib import Path

from jinja2 import DictLoader, Environment

ROOT = Path(__file__).resolve().parents[1]
TPL = ROOT / 'anetbbs/templates'


def _env():
    env = Environment(loader=DictLoader({
        'logs.html': (TPL / 'echomail/admin/logs.html').read_text(),
        'area.html': (TPL / 'file_areas/area.html').read_text(),
        'file_areas/listing_status.html': (TPL / 'file_areas/listing_status.html').read_text(),
        'base.html': '{% block content %}{% endblock %}',
    }), autoescape=True)
    env.filters.update(eastern=lambda v, fmt, *a: str(v), strip_ansi=str, ansi_art=str)
    return env


def test_poll_error_gets_its_own_full_width_row():
    now = datetime.datetime(2026, 12, 17, 12, 0)
    def log(i, err):
        return types.SimpleNamespace(
            id=i, status='error' if err else 'success', error_message=err,
            network=types.SimpleNamespace(name='fsxNet'), node=None, started_at=now,
            completed_at=now, poll_type='binkp', session_completed=None,
            messages_sent=0, messages_pending=None, messages_received=0, transcript=None)
    long_err = 'BinkP session failed: ' + 'x' * 400
    html = _env().get_template('logs.html').render(
        logs=[log(1, None), log(2, long_err)], pagination=types.SimpleNamespace(pages=1),
        network_filter=None, node_filter=None, networks=[], nodes=[],
        url_for=lambda e, **k: '/' + e, t=lambda k, f: f, csrf_token=lambda: 't')
    columns = html.split('<thead>')[1].split('</thead>')[0].count('<th')
    assert f'<td colspan="{columns}" class="poll-detail">{long_err}</td>' in html
    detail_css = html.split('.poll-log .poll-detail')[1].split('}')[0]
    assert 'white-space: pre-wrap' in detail_css and 'overflow-wrap: anywhere' in detail_css
    assert html.count('class="poll-detail"') == 1                # only the row with an error
    assert html.count('<tbody>') == 1                            # the live refresh swaps one tbody


def test_description_cell_cannot_widen_the_table():
    html = _env().get_template('area.html').render(
        area=dict(id=1, tag='T', upload_permission='sysop'), current_user=dict(is_admin=False),
        sort='name', t=lambda k, f: f, csrf_token=lambda: 't', url_for=lambda e, **k: '/' + e,
        files=[dict(name='WIDE.ZIP', size=1, mtime='2026-01-01', description='a' * 300 + '\nb')])
    assert '<td style="width:100%;max-width:0;">' in html
    assert 'overflow-x:auto' in html
