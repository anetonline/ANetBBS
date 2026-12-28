"""ANetBBS Console -- Textual sysop console.

Views: Dashboard (stat tiles, 24h call graph, live nodes with kick and
spy, recent log), Callers, Logs (live follow with filter), Services
(systemd units + journal), Configure (native editors for the common
anetbbs-cfg sections, classic screen for the rest).

Every database call runs in a worker thread inside its own Flask app
context (see ConsoleApp.db), so a slow query never freezes the screen.
The stock curses tools (anetbbs-cfg, anetbbs-monitor) are unchanged and
remain the right choice for screen-reader users.
"""
import json
import os
import time

from rich.text import Text
from textual import on
from textual.app import App, ComposeResult
from textual.binding import Binding
from textual.containers import Horizontal, Vertical
from textual.theme import Theme
from textual.widgets import (
    Button, ContentSwitcher, DataTable, Digits, Footer, Input, Label,
    OptionList, RichLog, Select, Sparkline, Static,
)
from textual.widgets.option_list import Option

from . import __version__, config_specs, data
from .dialogs import ConfirmDialog, KickDialog, RecordForm, SpyScreen, TextViewer

THEMES = [
    Theme(name='anet-modern', dark=True,
          primary='#4FD1C5', secondary='#7AA2F7', accent='#F6AD55',
          warning='#F6C177', error='#F7768E', success='#9ECE6A',
          foreground='#E6EDF3', background='#0E1419', surface='#151C24',
          panel='#1C2631'),
    # Classic DOS-era sysop console: blue field, cyan frames, yellow
    # highlights -- the 16-colour CGA palette BBS sysops grew up on.
    Theme(name='anet-classic', dark=True,
          primary='#55FFFF', secondary='#55FF55', accent='#FFFF55',
          warning='#FFFF55', error='#FF5555', success='#55FF55',
          foreground='#FFFFFF', background='#0000AA', surface='#0000AA',
          panel='#000080', boost='#5555FF'),
]
DEFAULT_THEME = 'anet-modern'

STATE_STYLE = {'active': 'bold', 'afk': 'yellow', 'stale': 'red', 'waiting': 'dim'}
LEVEL_STYLE = {'DEBUG': 'dim', 'WARNING': 'yellow', 'ERROR': 'bold red',
               'CRITICAL': 'bold white on red'}
LEVEL_RANK = {'': 1, 'DEBUG': 0, 'INFO': 1, 'WARNING': 2, 'ERROR': 3, 'CRITICAL': 4}

def is_compact(size):
    """80x24-class terminals get the compact layout (no sidebar, one-line
    stats, borderless spy view)."""
    return size.width < 100 or size.height < 30


VIEWS = [('dashboard', 'Dashboard', '1'), ('callers', 'Last Callers', '2'),
         ('logs', 'Logs', '3'), ('services', 'Services', '4'),
         ('configure', 'Configure', '5')]


# ── Settings ─────────────────────────────────────────────────────────

def _settings_path(config):
    return os.path.join(config['DATA_DIR'], 'console-settings.json')


def load_settings(config):
    try:
        with open(_settings_path(config), encoding='utf-8') as fh:
            value = json.load(fh)
        return value if isinstance(value, dict) else {}
    except (OSError, ValueError):
        return {}


def save_settings(config, settings):
    path = _settings_path(config)
    tmp = path + '.tmp'
    try:
        with open(tmp, 'w', encoding='utf-8') as fh:
            json.dump(settings, fh)
        os.replace(tmp, path)
    except OSError:
        pass


# ── Widgets ──────────────────────────────────────────────────────────

class TopBar(Horizontal):
    def __init__(self, bbs_name):
        super().__init__(id='topbar')
        self._c_bbs_name = bbs_name

    def compose(self) -> ComposeResult:
        yield Static(' ▓▒░ ANetBBS Console ', id='brand')
        yield Static(self._c_bbs_name, id='bbsname')
        yield Static('', id='clock')

    def on_mount(self):
        self._tick()
        self.set_interval(1.0, self._tick)

    def _tick(self):
        from anetbbs.core.tz import to_eastern
        from datetime import datetime
        now = to_eastern(datetime.utcnow())
        self.query_one('#clock', Static).update(now.strftime('%a %b %d  %H:%M:%S %Z '))


class StatTile(Vertical):
    def __init__(self, label, tile_id):
        super().__init__(id=tile_id, classes='tile')
        self._c_label = label

    def compose(self) -> ComposeResult:
        yield Digits('0', classes='tile-value')
        yield Label(self._c_label, classes='tile-label')
        yield Label('', classes='tile-sub')

    def set(self, value, sub=''):
        self.query_one(Digits).update(str(value))
        self.query_one('.tile-sub', Label).update(sub)


class DashboardView(Vertical):
    BINDINGS = [Binding('k', 'kick', 'Kick'), Binding('s', 'spy', 'Spy'),
                Binding('r', 'refresh', 'Refresh')]

    def compose(self) -> ComposeResult:
        with Horizontal(id='tiles'):
            yield StatTile('Online', 't-online')
            yield StatTile('Calls today', 't-calls')
            yield StatTile('New users', 't-users')
            yield StatTile('Posts', 't-posts')
            yield StatTile('Mail', 't-mail')
            yield StatTile('Uploads', 't-files')
        yield Static('', id='statline')
        with Vertical(id='nodes-panel', classes='panel') as p:
            p.border_title = ' Nodes '
            p.border_subtitle = ' Enter/S spy \u00b7 K kick '
            yield DataTable(id='nodes', cursor_type='row', zebra_stripes=True)
        with Horizontal(id='dash-bottom'):
            with Vertical(id='graph-panel', classes='panel') as g:
                g.border_title = ' Calls \u00b7 last 24 hours '
                yield Sparkline([0] * 24, id='calls-graph')
                yield Label('', id='graph-caption')
            with Vertical(id='recent-panel', classes='panel') as r:
                r.border_title = ' Recent log '
                yield RichLog(id='recent-log', max_lines=200, wrap=False)

    def on_mount(self):
        t = self.query_one('#nodes', DataTable)
        self._c_cols = [t.add_column(label, width=width) for label, width in (
            ('Node', 4), ('User', 16), ('Via', 6), ('From', 15),
            ('Doing', 30), ('Online', 7), ('Idle', 5))]
        self._c_nodes = []
        self._c_rows = {}        # row key -> (style, cells) on screen
        self._c_shown = {}       # widget id -> last value written
        self._c_stats = None
        self._c_hourly = None

    def _put(self, wid, value, write):
        """Write to a widget only when its value changed: every write
        costs a re-layout and repaint, and the dashboard refreshes every
        couple of seconds."""
        if self._c_shown.get(wid) != value:
            self._c_shown[wid] = value
            write(value)

    def apply(self, snap):
        # Statistics come every STATS_REFRESH seconds; node lists every tick.
        if snap.get('stats') is not None:
            self._c_stats = snap['stats']
            self._c_hourly = snap['hourly']
        s, hourly = self._c_stats, self._c_hourly
        tile = lambda wid: (lambda v: self.query_one(wid, StatTile).set(*v))
        self._put('t-online', (snap['online'], f"of {snap['total_slots']} nodes"), tile('#t-online'))
        if s is not None:
            self._put('t-calls', (s['logons_today'], f"{s['logons_total']:,} total"), tile('#t-calls'))
            self._put('t-users', (s['new_users_today'], f"{s['new_users_total']:,} users"),
                      tile('#t-users'))
            self._put('t-posts', (s['posts_today'], f"{s['posts_total']:,} total"), tile('#t-posts'))
            self._put('t-mail', (s['email_today'], f"{s['email_total']:,} total"), tile('#t-mail'))
            self._put('t-files', (s['uploads_today_files'],
                                  f"{data.fmt_bytes(s['uploads_today_bytes'])} · {s['downloads_today']} dl"),
                      tile('#t-files'))
            self._put('statline',
                      f"[b]Online[/b] {snap['online']}/{snap['total_slots']}  "
                      f"[b]Calls[/b] {s['logons_today']}  [b]New[/b] {s['new_users_today']}  "
                      f"[b]Posts[/b] {s['posts_today']}  [b]Mail[/b] {s['email_today']}  "
                      f"[b]Up[/b] {s['uploads_today_files']}  [b]Dn[/b] {s['downloads_today']}",
                      lambda v: self.query_one('#statline', Static).update(Text.from_markup(v)))
            self._put('calls-graph', tuple(hourly),
                      lambda v: setattr(self.query_one('#calls-graph', Sparkline), 'data', list(v)))
            peak = max(hourly) if hourly else 0
            self._put('graph-caption', f'{sum(hourly)} calls · peak {peak}/hour · '
                                       f"{data.fmt_hms(s['time_today'])} online today",
                      lambda v: self.query_one('#graph-caption', Label).update(v))
        self._apply_nodes(snap['nodes'])

    def _apply_nodes(self, nodes):
        """Changes only the cells that changed. Rebuilds the table only
        when the set of slots changes (BBS_NODES edited)."""
        table = self.query_one('#nodes', DataTable)
        self._c_nodes = nodes
        rows = {}
        for n in nodes:
            if n.username:
                cells = (str(n.slot), n.username, n.protocol, n.peer, n.doing,
                         n.online_for, n.idle)
            else:
                cells = (str(n.slot), 'waiting for call', '', '', '', '', '')
            rows[str(n.slot)] = (STATE_STYLE.get(n.state, ''), cells)
        cell = lambda style, c: Text(c, style=style, overflow='ellipsis', no_wrap=True)
        if list(rows) != list(self._c_rows):
            row_idx = table.cursor_row
            table.clear()
            for key, (style, cells) in rows.items():
                table.add_row(*[cell(style, c) for c in cells], key=key)
            if rows:
                table.move_cursor(row=min(row_idx, len(rows) - 1))
        else:
            for key, (style, cells) in rows.items():
                old_style, old_cells = self._c_rows[key]
                for col, c, old in zip(self._c_cols, cells, old_cells):
                    if c != old or style != old_style:
                        table.update_cell(key, col, cell(style, c))
        self._c_rows = rows

    def add_log_lines(self, lines):
        log = self.query_one('#recent-log', RichLog)
        for line in lines[-200:]:
            log.write(ConsoleApp.style_log_line(line, data.compact_log_line(line)))

    def _selected(self):
        table = self.query_one('#nodes', DataTable)
        if not self._c_nodes or table.cursor_row is None:
            return None
        n = self._c_nodes[min(table.cursor_row, len(self._c_nodes) - 1)]
        return n if n.username else None

    def action_kick(self):
        n = self._selected()
        if n is None:
            self.app.notify('Pick a node with someone on it first.', severity='warning')
            return
        self.app.kick_dialog(n.slot, n.username)

    def action_spy(self):
        n = self._selected()
        if n is None:
            self.app.notify('That node is waiting for a call.', severity='warning')
            return
        self.app.spy(n.slot, n.username)

    def action_refresh(self):
        self.app.refresh_dashboard()

    @on(DataTable.RowSelected, '#nodes')
    def _row_selected(self, _event):
        self.action_spy()


class CallersView(Vertical):
    BINDINGS = [Binding('r', 'refresh', 'Refresh')]

    def compose(self) -> ComposeResult:
        with Vertical(classes='panel') as p:
            p.border_title = ' Last callers · most recent 300 '
            yield DataTable(id='callers-table', cursor_type='row', zebra_stripes=True)

    def on_mount(self):
        self.query_one('#callers-table', DataTable).add_columns(
            'When', 'User', 'Via', 'IP', 'Country', 'Time on', 'From BBS')

    def apply(self, rows):
        t = self.query_one('#callers-table', DataTable)
        t.clear()
        for r in rows:
            t.add_row(*r)

    def action_refresh(self):
        self.app.load_callers()


class LogsView(Vertical):
    BINDINGS = [Binding('f', 'toggle_follow', 'Follow'), Binding('/', 'search', 'Filter'),
                Binding('c', 'clear_filter', 'Clear filter')]

    def compose(self) -> ComposeResult:
        with Horizontal(id='log-bar'):
            yield Input(placeholder='Filter text (Enter to apply)…', id='log-filter')
            yield Select([('All levels', 'DEBUG'), ('Info and up', 'INFO'),
                          ('Warnings and up', 'WARNING'), ('Errors only', 'ERROR')],
                         value='DEBUG', allow_blank=False, id='log-level')
        with Vertical(classes='panel', id='log-panel') as p:
            p.border_title = ' bbs.log '
            p.border_subtitle = ' following '
            yield RichLog(id='log', max_lines=5000, wrap=False)

    def on_mount(self):
        self.follow = True
        self.filter_text = ''
        self.min_level = 'DEBUG'

    def matches(self, line):
        if self.filter_text and self.filter_text.lower() not in line.lower():
            return False
        return LEVEL_RANK.get(data.log_level(line), 1) >= LEVEL_RANK[self.min_level]

    def add_lines(self, lines):
        log = self.query_one('#log', RichLog)
        for line in lines:
            if self.matches(line):
                log.write(ConsoleApp.style_log_line(line))

    def rerender(self, all_lines):
        self.query_one('#log', RichLog).clear()
        self.add_lines(list(all_lines))

    @on(Input.Submitted, '#log-filter')
    def _filter(self, event):
        self.filter_text = event.value.strip()
        self.app.rerender_log()
        self.query_one('#log', RichLog).focus()

    @on(Select.Changed, '#log-level')
    def _level(self, event):
        self.min_level = event.value
        self.app.rerender_log()

    def action_search(self):
        self.query_one('#log-filter', Input).focus()

    def action_clear_filter(self):
        self.query_one('#log-filter', Input).value = ''
        self.filter_text = ''
        self.app.rerender_log()

    def action_toggle_follow(self):
        self.follow = not self.follow
        log = self.query_one('#log', RichLog)
        log.auto_scroll = self.follow
        if self.follow:
            log.scroll_end(animate=False)
        self.query_one('#log-panel').border_subtitle = ' following ' if self.follow else ' paused '


class ServicesView(Vertical):
    BINDINGS = [Binding('r', 'refresh', 'Refresh'), Binding('j', 'journal', 'Journal')]

    def compose(self) -> ComposeResult:
        with Vertical(classes='panel', id='svc-panel') as p:
            p.border_title = ' Services '
            p.border_subtitle = ' Enter/J shows journal '
            yield DataTable(id='services-table', cursor_type='row', zebra_stripes=True)
        yield Static('', id='svc-note', classes='hint')

    def on_mount(self):
        self.query_one('#services-table', DataTable).add_columns(
            'Unit', 'State', 'PID', 'Memory', 'Since', 'Description')
        self._c_units = []

    def apply(self, rows, message):
        t = self.query_one('#services-table', DataTable)
        idx = t.cursor_row
        t.clear()
        self._c_units = [r['unit'] for r in rows]
        for r in rows:
            ok = r['active'] == 'active'
            state = Text(f"● {r['active']}/{r['sub']}",
                         style='bold green' if ok else ('red' if r['active'] == 'failed' else 'yellow'))
            t.add_row(r['unit'], state, r['pid'], r['memory'], r['since'], r['description'])
        if rows:
            t.move_cursor(row=min(idx, len(rows) - 1))
        note = message or ('Read-only view. To restart a program: the Control Center, or '
                           'python -m anetbbs.winsvc restart <unit> as an administrator'
                           if os.name == 'nt' else
                           'Read-only view. To restart a service: '
                           + {'rcd': 'service <name> restart, as root',
                              'launchd': 'sudo launchctl kickstart -k system/<name>'}
                           .get(data.runtime(), 'sudo systemctl restart <unit>'))
        self.query_one('#svc-note', Static).update(note)

    def action_refresh(self):
        self.app.load_services()

    def action_journal(self):
        t = self.query_one('#services-table', DataTable)
        if self._c_units and t.cursor_row is not None:
            self.app.show_journal(self._c_units[min(t.cursor_row, len(self._c_units) - 1)])

    @on(DataTable.RowSelected, '#services-table')
    def _sel(self, _event):
        self.action_journal()


def _short(label, limit=26):
    return label if len(label) <= limit else label[:limit - 1] + '\u2026'


class ConfigureView(Horizontal):
    BINDINGS = [Binding('a', 'add', 'Add'), Binding('e', 'edit', 'Edit'),
                Binding('d', 'delete', 'Delete'), Binding('minus', 'move(-1)', 'Up'),
                Binding('plus', 'move(1)', 'Down'), Binding('r', 'refresh', show=False)]

    def __init__(self):
        super().__init__(id='configure')
        self.spec = None
        self.classic = None
        self._c_keys = []

    def compose(self) -> ComposeResult:
        with Vertical(id='cfg-nav-panel', classes='panel') as p:
            p.border_title = ' Sections '
            yield OptionList(id='cfg-nav')
        with Vertical(id='cfg-body', classes='panel') as b:
            b.border_title = ' Configure '
            yield Static('Pick a section on the left.', id='cfg-intro')
            yield DataTable(id='cfg-table', cursor_type='row', zebra_stripes=True)
            with Horizontal(id='cfg-buttons'):
                yield Button('Add', id='cfg-add', variant='success')
                yield Button('Edit', id='cfg-edit', variant='primary')
                yield Button('Delete', id='cfg-delete', variant='error')
                yield Button('Move up', id='cfg-up')
                yield Button('Move down', id='cfg-down')
                yield Button('Open classic screen', id='cfg-classic')

    def on_mount(self):
        from anetbbs.cfg.app import SECTIONS
        with self.app.flask_app.app_context():
            self.specs = config_specs.build_specs()
        self.classic_sections = {key: (label, fn) for key, label, fn in SECTIONS}
        nav = self.query_one('#cfg-nav', OptionList)
        nav.add_option(Option(Text('Quick editors', style='bold'), disabled=True))
        for s in self.specs:
            nav.add_option(Option(f'  {_short(s.title)}', id=f'spec:{s.key}'))
        nav.add_option(None)
        nav.add_option(Option(Text('Classic anetbbs-cfg', style='bold'), disabled=True))
        for key, label, _fn in SECTIONS:
            nav.add_option(Option(f'  {_short(label)}', id=f'classic:{key}'))
        self._show_mode(None)

    def _show_mode(self, mode):
        self.query_one('#cfg-intro').display = mode != 'spec'
        self.query_one('#cfg-table').display = mode == 'spec'
        for bid in ('cfg-add', 'cfg-edit', 'cfg-delete', 'cfg-up', 'cfg-down'):
            self.query_one(f'#{bid}').display = mode == 'spec'
        self.query_one('#cfg-classic').display = mode == 'classic'
        if mode == 'spec' and self.spec and not self.spec.reorder_fn:
            self.query_one('#cfg-up').display = False
            self.query_one('#cfg-down').display = False

    @on(OptionList.OptionSelected, '#cfg-nav')
    def _pick(self, event):
        kind, _, key = (event.option.id or '').partition(':')
        body = self.query_one('#cfg-body')
        if kind == 'spec':
            self.spec = next(s for s in self.specs if s.key == key)
            self.classic = None
            body.border_title = f' {self.spec.title} '
            body.border_subtitle = ' A add · Enter/E edit · D delete '
            t = self.query_one('#cfg-table', DataTable)
            t.clear(columns=True)
            t.add_columns(*[c[0] for c in self.spec.columns])
            self._show_mode('spec')
            self.reload()
            t.focus()
        elif kind == 'classic':
            label, fn = self.classic_sections[key]
            self.spec = None
            self.classic = (label, fn)
            body.border_title = f' {label} '
            body.border_subtitle = ''
            self.query_one('#cfg-intro', Static).update(
                f'[b]{label}[/b] uses the classic anetbbs-cfg screen.\n\n'
                'The console steps aside while it runs and comes back when you exit it '
                '(Esc or the Back item).')
            self._show_mode('classic')
            self.query_one('#cfg-classic', Button).focus()

    def reload(self):
        if self.spec:
            self.app.cfg_load(self.spec)

    def apply_rows(self, spec, rows):
        if spec is not self.spec:
            return
        t = self.query_one('#cfg-table', DataTable)
        idx = t.cursor_row
        t.clear()
        self._c_keys = [k for k, _ in rows]
        for k, cells in rows:
            t.add_row(*cells)
        if rows:
            t.move_cursor(row=min(idx, len(rows) - 1))

    def selected_key(self):
        t = self.query_one('#cfg-table', DataTable)
        if not self._c_keys or t.cursor_row is None:
            return None
        return self._c_keys[min(t.cursor_row, len(self._c_keys) - 1)]

    def select_key(self, key):
        if key in self._c_keys:
            self.query_one('#cfg-table', DataTable).move_cursor(row=self._c_keys.index(key))

    @on(DataTable.RowSelected, '#cfg-table')
    def _row(self, _event):
        self.action_edit()

    def on_button_pressed(self, event: Button.Pressed):
        bid = event.button.id
        if bid == 'cfg-add':
            self.action_add()
        elif bid == 'cfg-edit':
            self.action_edit()
        elif bid == 'cfg-delete':
            self.action_delete()
        elif bid == 'cfg-up':
            self.action_move(-1)
        elif bid == 'cfg-down':
            self.action_move(1)
        elif bid == 'cfg-classic' and self.classic:
            self.app.open_classic(*self.classic)

    def action_add(self):
        if self.spec:
            self.app.cfg_edit(self.spec, None)

    def action_edit(self):
        if self.spec and self.selected_key() is not None:
            self.app.cfg_edit(self.spec, self.selected_key())

    def action_delete(self):
        if self.spec and self.selected_key() is not None:
            self.app.cfg_delete(self.spec, self.selected_key())

    def action_move(self, direction):
        if self.spec and self.spec.reorder_fn and self.selected_key() is not None:
            self.app.cfg_reorder(self.spec, self.selected_key(), direction)

    def action_refresh(self):
        self.reload()


# ── App ──────────────────────────────────────────────────────────────

class ConsoleApp(App):
    CSS_PATH = 'console.tcss'
    TITLE = 'ANetBBS Console'
    BINDINGS = [
        Binding('1', "show('dashboard')", 'Dashboard'),
        Binding('2', "show('callers')", 'Callers'),
        Binding('3', "show('logs')", 'Logs'),
        Binding('4', "show('services')", 'Services'),
        Binding('5', "show('configure')", 'Configure'),
        Binding('t', 'cycle_theme', 'Theme'),
        Binding('q', 'quit', 'Quit'),
    ]

    DASH_REFRESH = 2.0
    # The tiles' totals count whole tables (every caller, post and
    # message ever): far too costly to rerun every couple of seconds on
    # a big board, and they barely move. Node lists stay on DASH_REFRESH.
    STATS_REFRESH = 30.0
    LOG_POLL = 1.0
    SERVICES_REFRESH = 5.0

    def __init__(self, flask_app):
        super().__init__()
        self.flask_app = flask_app
        self.settings = load_settings(flask_app.config)
        self.follower = None
        self._stats_at = float('-inf')

    # Database calls always run here: a fresh app context per call, in
    # whatever worker thread invoked it.
    def db(self, fn, *args, **kwargs):
        with self.flask_app.app_context():
            return fn(*args, **kwargs)

    def _q(self, selector, expect_type=None):
        """Query the main screen even while a dialog is on top. App.query_one
        searches the active screen, which during a spy view or form is the
        modal, so timers and workers updating the dashboard would raise
        NoMatches and take the whole console down."""
        main = self.screen_stack[0]
        return main.query_one(selector, expect_type) if expect_type else main.query_one(selector)

    @staticmethod
    def style_log_line(line, display=None):
        return Text(line if display is None else display,
                    style=LEVEL_STYLE.get(data.log_level(line), ''), no_wrap=True)

    def compose(self) -> ComposeResult:
        yield TopBar(self.flask_app.config.get('BBS_NAME') or 'ANetBBS')
        with Horizontal(id='body'):
            with Vertical(id='sidebar'):
                yield OptionList(*[Option(f' {num}  {label}', id=vid) for vid, label, num in VIEWS],
                                 id='nav')
                yield Static(f'v{__version__}', id='sidebar-version')
            with ContentSwitcher(initial='dashboard', id='views'):
                yield DashboardView(id='dashboard')
                yield CallersView(id='callers')
                yield LogsView(id='logs')
                yield ServicesView(id='services')
                yield ConfigureView()
        yield Footer()

    def on_mount(self):
        for theme in THEMES:
            self.register_theme(theme)
        wanted = self.settings.get('theme') or DEFAULT_THEME
        try:
            self.theme = wanted
        except Exception:
            self.theme = DEFAULT_THEME
        self.refresh_dashboard()
        self.set_interval(self.DASH_REFRESH, self._dash_tick)
        self._start_log()
        self.set_interval(self.LOG_POLL, self._log_tick)
        self.set_interval(self.SERVICES_REFRESH, self._services_tick)
        self._q('#nodes', DataTable).focus()
        self.screen.set_class(is_compact(self.size), 'compact')

    def on_resize(self, event):
        for screen in self.screen_stack:
            screen.set_class(is_compact(event.size), 'compact')

    def watch_theme(self, theme):
        if getattr(self, 'settings', None) is not None and self.settings.get('theme') != theme:
            self.settings['theme'] = theme
            save_settings(self.flask_app.config, self.settings)

    # navigation
    def action_show(self, view):
        self._q('#views', ContentSwitcher).current = view
        nav = self._q('#nav', OptionList)
        nav.highlighted = [v[0] for v in VIEWS].index(view)
        if view == 'callers':
            self.load_callers()
            self._q('#callers-table', DataTable).focus()
        elif view == 'services':
            self.load_services()
            self._q('#services-table', DataTable).focus()
        elif view == 'logs':
            self._q('#log', RichLog).focus()
        elif view == 'dashboard':
            self.refresh_dashboard()
            self._q('#nodes', DataTable).focus()
        elif view == 'configure':
            self._q('#cfg-nav', OptionList).focus()

    @on(OptionList.OptionSelected, '#nav')
    def _nav(self, event):
        self.action_show(event.option.id)

    def action_cycle_theme(self):
        names = [t.name for t in THEMES]
        cur = names.index(self.theme) if self.theme in names else -1
        self.theme = names[(cur + 1) % len(names)]
        self.notify(f'Theme: {self.theme}  (Ctrl+P → "theme" lists all)', timeout=3)

    def _current(self):
        return self._q('#views', ContentSwitcher).current

    # dashboard
    def _dash_tick(self):
        if self._current() == 'dashboard' and not self.screen.is_modal:
            self.refresh_dashboard(stats=False)

    def refresh_dashboard(self, stats=True):
        """stats=False refreshes only the node list, unless the totals
        are older than STATS_REFRESH."""
        now = time.monotonic()
        if stats or now - self._stats_at >= self.STATS_REFRESH:
            self._stats_at = now
            stats = True
        self.run_worker(lambda: self._dash_worker(stats), thread=True,
                        exclusive=True, group='dash')

    def _dash_worker(self, stats=True):
        try:
            snap = self.db(data.dashboard_snapshot, stats=stats)
        except Exception as exc:
            self.call_from_thread(self.notify, f'Database error: {exc}',
                                  severity='error', timeout=6)
            return
        self.call_from_thread(self._q('#dashboard', DashboardView).apply, snap)

    def kick_dialog(self, slot, username):
        def done(reason):
            if reason is None:
                return
            self.run_worker(lambda: self._kick_worker(slot, reason), thread=True)
        self.push_screen(KickDialog(slot, username), done)

    def _kick_worker(self, slot, reason):
        try:
            ok, msg = self.db(data.kick, slot, reason)
        except Exception as exc:
            ok, msg = False, f'Kick failed: {exc}'
        self.call_from_thread(self.notify, msg, severity='information' if ok else 'error')
        self.call_from_thread(self.refresh_dashboard)

    def spy(self, slot, username):
        self.push_screen(SpyScreen(
            slot, username, fetch=lambda: self.db(data.node_screen_html, slot),
            on_kick=lambda: self.kick_dialog(slot, username)))

    # callers
    def load_callers(self):
        self.run_worker(self._callers_worker, thread=True, exclusive=True, group='callers')

    def _callers_worker(self):
        try:
            rows = self.db(data.recent_callers)
        except Exception as exc:
            self.call_from_thread(self.notify, f'Database error: {exc}', severity='error')
            return
        self.call_from_thread(self._q('#callers', CallersView).apply, rows)

    # logs
    def _start_log(self):
        path = data.default_log_path(self.flask_app.config)
        self._q('#log-panel').border_title = f' {path} '
        self.follower = data.LogFollower(path)
        self.run_worker(self._log_init_worker, thread=True, group='log')

    def _log_init_worker(self):
        try:
            lines = self.follower.initial()
        except OSError as exc:
            self.call_from_thread(self._q('#log', RichLog).write,
                                  Text(f'Cannot read log: {exc}', style='red'))
            self.follower = None
            return
        self.call_from_thread(self._apply_log_lines, lines)

    def _log_tick(self):
        if self.follower is not None and self.follower._pos is not None:
            self.run_worker(self._log_poll_worker, thread=True, exclusive=True, group='logpoll')

    def _log_poll_worker(self):
        new = self.follower.poll() if self.follower else []
        if new:
            self.call_from_thread(self._apply_log_lines, new)

    def _apply_log_lines(self, lines):
        self._q('#logs', LogsView).add_lines(lines)
        self._q('#dashboard', DashboardView).add_log_lines(lines[-12:])

    def rerender_log(self):
        if self.follower is not None:
            self._q('#logs', LogsView).rerender(self.follower.lines)

    # services
    def _services_tick(self):
        if self._current() == 'services' and not self.screen.is_modal:
            self.load_services()

    def load_services(self):
        self.run_worker(self._services_worker, thread=True, exclusive=True, group='svc')

    def _services_worker(self):
        rows, msg = data.list_services()
        self.call_from_thread(self._q('#services', ServicesView).apply, rows, msg)

    def show_journal(self, unit):
        def worker():
            lines = data.service_journal(unit)
            self.call_from_thread(self.push_screen, TextViewer(f'journal · {unit}', lines))
        self.run_worker(worker, thread=True, group='journal')

    # configure
    def _cfg_view(self):
        return self._q('#configure', ConfigureView)

    def cfg_load(self, spec, select=None):
        def worker():
            try:
                rows = self.db(config_specs.load_rows, spec)
            except Exception as exc:
                self.call_from_thread(self.notify, f'Could not load: {exc}', severity='error')
                return
            def apply():
                self._cfg_view().apply_rows(spec, rows)
                if select is not None:
                    self._cfg_view().select_key(select)
            self.call_from_thread(apply)
        self.run_worker(worker, thread=True, exclusive=True, group='cfg')

    def cfg_edit(self, spec, ident):
        def worker():
            try:
                fields = self.db(spec.get_fields)
                if ident is None:
                    values, label = dict(spec.new_defaults), None
                else:
                    values, label = self.db(config_specs.get_record, spec, ident)
            except Exception as exc:
                self.call_from_thread(self.notify, f'Could not load: {exc}', severity='error')
                return
            if values is None:
                self.call_from_thread(self.notify, 'That record no longer exists.', severity='warning')
                self.call_from_thread(self.cfg_load, spec)
                return
            title = f'New {spec.singular}' if ident is None else f'Edit {spec.singular}: {label}'
            form = RecordForm(title, fields, values, spec.help,
                              check=lambda d: config_specs.check(spec, d))
            self.call_from_thread(self.push_screen, form,
                                  lambda result: self._cfg_saved(spec, ident, result))
        self.run_worker(worker, thread=True, group='cfgform')

    def _cfg_saved(self, spec, ident, result):
        if result is None:
            return
        def worker():
            try:
                err = self.db(config_specs.save, spec, ident, result)
            except Exception as exc:
                err = f'Save failed: {exc}'
            if err:
                self.call_from_thread(self.notify, err, severity='error', timeout=6)
            else:
                self.call_from_thread(self.notify, 'Saved.', timeout=2)
            self.call_from_thread(self.cfg_load, spec, ident)
        self.run_worker(worker, thread=True, group='cfgsave')

    def cfg_delete(self, spec, ident):
        def worker():
            try:
                prompt = self.db(config_specs.delete_prompt, spec, ident)
            except Exception as exc:
                self.call_from_thread(self.notify, f'Error: {exc}', severity='error')
                return
            if prompt is None:
                self.call_from_thread(self.cfg_load, spec)
                return
            self.call_from_thread(self.push_screen,
                                  ConfirmDialog(prompt, yes_label='Delete', danger=True),
                                  lambda yes: yes and self._cfg_do_delete(spec, ident))
        self.run_worker(worker, thread=True, group='cfgdel')

    def _cfg_do_delete(self, spec, ident):
        def worker():
            try:
                err = self.db(config_specs.delete, spec, ident)
            except Exception as exc:
                err = f'Delete failed: {exc}'
            self.call_from_thread(self.notify, err or 'Deleted.',
                                  severity='error' if err else 'information')
            self.call_from_thread(self.cfg_load, spec)
        self.run_worker(worker, thread=True, group='cfgdel')

    def cfg_reorder(self, spec, ident, direction):
        def worker():
            try:
                err = self.db(config_specs.reorder, spec, ident, direction)
            except Exception as exc:
                err = f'Move failed: {exc}'
            if err:
                self.call_from_thread(self.notify, err, severity='error')
            self.call_from_thread(self.cfg_load, spec, ident)
        self.run_worker(worker, thread=True, exclusive=True, group='cfgmove')

    def open_classic(self, label, fn):
        import curses
        from anetbbs.cfg import ui

        def inner(stdscr):
            ui.safe_curs_set(0)
            try:
                ui.init_colors()
            except curses.error:
                pass
            fn(stdscr)

        try:
            with self.suspend():
                with self.flask_app.app_context():
                    try:
                        curses.wrapper(inner)
                    except KeyboardInterrupt:
                        pass
        except Exception as exc:   # e.g. SuspendNotSupported in a web/headless driver
            self.notify(f'Could not open the classic screen: {exc}', severity='error')
            return
        self.refresh()


def run(flask_app):
    ConsoleApp(flask_app).run()
