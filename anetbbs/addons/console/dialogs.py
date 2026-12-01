"""Modal dialogs: confirm, kick reason, record form, node spy, text viewer."""
from rich.text import Text
from textual.app import ComposeResult
from textual.binding import Binding
from textual.containers import Horizontal, Vertical, VerticalScroll
from textual.screen import ModalScreen
from textual.widgets import Button, Checkbox, Input, Label, RichLog, Select, Static

from . import config_specs


class _Dialog(ModalScreen):
    """Applies the app's compact class to modal screens too."""

    def _apply_compact(self):
        size = self.app.size
        self.set_class(size.width < 100 or size.height < 30, 'compact')

    def on_screen_resume(self, _event=None):
        self._apply_compact()

    def on_resize(self, _event=None):
        self._apply_compact()


class ConfirmDialog(_Dialog):
    BINDINGS = [Binding('escape', 'cancel', 'Cancel'), Binding('n', 'cancel', show=False)]

    def __init__(self, message, yes_label='Yes', danger=False):
        super().__init__()
        self._c_message = message
        self._c_yes_label = yes_label
        self._c_danger = danger

    def compose(self) -> ComposeResult:
        with Vertical(classes='dialog'):
            yield Static(self._c_message, classes='dialog-body')
            with Horizontal(classes='dialog-buttons'):
                yield Button(self._c_yes_label, id='yes',
                             variant='error' if self._c_danger else 'primary')
                yield Button('Cancel', id='no')

    def on_mount(self):
        self.query_one('#no' if self._c_danger else '#yes', Button).focus()

    def on_button_pressed(self, event: Button.Pressed):
        self.dismiss(event.button.id == 'yes')

    def action_cancel(self):
        self.dismiss(False)


class KickDialog(_Dialog):
    """Returns the reason string, or None when cancelled."""
    BINDINGS = [Binding('escape', 'cancel', 'Cancel')]

    def __init__(self, slot, username):
        super().__init__()
        self._c_slot = slot
        self._c_username = username

    def compose(self) -> ComposeResult:
        with Vertical(classes='dialog'):
            yield Static(f'Disconnect [b]{self._c_username}[/b] from node {self._c_slot}?',
                         classes='dialog-title')
            yield Label('Reason shown to the caller (optional):')
            yield Input(placeholder='Disconnected by sysop', id='reason', max_length=200)
            with Horizontal(classes='dialog-buttons'):
                yield Button('Kick', id='kick', variant='error')
                yield Button('Cancel', id='cancel')

    def on_mount(self):
        self.query_one('#reason', Input).focus()

    def on_input_submitted(self, _event):
        self.dismiss(self.query_one('#reason', Input).value)

    def on_button_pressed(self, event: Button.Pressed):
        if event.button.id == 'kick':
            self.dismiss(self.query_one('#reason', Input).value)
        else:
            self.dismiss(None)

    def action_cancel(self):
        self.dismiss(None)


class RecordForm(_Dialog):
    """Edit form built from a section's FIELDS table. Returns the
    converted data dict, or None when cancelled. Save/Cancel are real
    buttons reachable with Tab + Enter, not only Ctrl+S/Esc, for the
    same reason anetbbs-cfg's forms have them (function and escape keys
    don't arrive reliably from every SSH client)."""

    BINDINGS = [Binding('ctrl+s', 'save', 'Save'), Binding('escape', 'cancel', 'Cancel')]

    def __init__(self, title, fields, values, help_lines=(), check=None):
        super().__init__()
        self._c_title = title
        self._c_fields = fields
        self._c_values = values
        self._c_help = list(help_lines or ())
        self._c_check = check

    def _widget_for(self, f):
        key, kind = f['key'], f['kind']
        val = self._c_values.get(key)
        wid = f'f-{key}'
        if kind == 'bool':
            return Checkbox('Yes', value=bool(val), id=wid, compact=True)
        if kind == 'choice':
            choices = list(f.get('choices') or [])
            if val is not None and val not in choices:
                choices.insert(0, val)
            opts = [(str(c), c) for c in choices]
            if not opts:
                return Input(value='' if val is None else str(val), id=wid, compact=True)
            return Select(opts, value=val if val in choices else choices[0],
                          allow_blank=False, id=wid, compact=True)
        text = '' if val is None else str(val)
        if kind in ('int', 'int_nullable'):
            return Input(value=text, type='integer', id=wid, compact=True,
                         placeholder='blank = default' if kind == 'int_nullable' else '')
        return Input(value=text, id=wid, compact=True,
                     placeholder='(blank)' if kind == 'text_nullable' else '')

    def compose(self) -> ComposeResult:
        with Vertical(classes='dialog form-dialog'):
            yield Static(self._c_title, classes='dialog-title')
            with VerticalScroll(classes='form-fields'):
                for f in self._c_fields:
                    with Horizontal(classes='form-row'):
                        yield Label(f['label'], classes='form-label')
                        yield self._widget_for(f)
            if self._c_help:
                yield Static('\n'.join(self._c_help), classes='form-help')
            yield Static('', id='form-error')
            with Horizontal(classes='dialog-buttons'):
                yield Button('Save', id='save', variant='success')
                yield Button('Cancel', id='cancel')

    def on_mount(self):
        if self._c_fields:
            self.query_one(f"#f-{self._c_fields[0]['key']}").focus()

    def collect(self):
        data = {}
        for f in self._c_fields:
            w = self.query_one(f"#f-{f['key']}")
            value, err = config_specs.convert(f, w.value)
            if err:
                return None, err, w
            data[f['key']] = value
        if self._c_check:
            err = self._c_check(data)
            if err:
                return None, err, None
        return data, None, None

    def action_save(self):
        data, err, widget = self.collect()
        if err:
            self.query_one('#form-error', Static).update(Text(err, style='bold red'))
            if widget is not None:
                widget.focus()
            return
        self.dismiss(data)

    def action_cancel(self):
        self.dismiss(None)

    def on_button_pressed(self, event: Button.Pressed):
        if event.button.id == 'save':
            self.action_save()
        else:
            self.dismiss(None)


def runs_to_text(runs):
    text = Text()
    for chunk, fg, bg in runs:
        style = ' '.join(filter(None, [fg, f'on {bg}' if bg else None]))
        text.append(chunk, style=style or None)
    return text


class SpyScreen(_Dialog):
    """Read-only mirror of what a caller sees, from the same snapshot
    the web NodeSpy panel shows. Refreshes once a second."""
    BINDINGS = [Binding('escape', 'close', 'Close'), Binding('q', 'close', show=False),
                Binding('k', 'kick', 'Kick')]

    def __init__(self, slot, username, fetch, on_kick):
        super().__init__()
        self._c_slot = slot
        self._c_username = username
        self._c_fetch = fetch          # zero-arg callable -> html or None (thread-safe)
        self._c_on_kick = on_kick

    def compose(self) -> ComposeResult:
        with Vertical(classes='spy-frame') as v:
            v.border_title = f' Node {self._c_slot} · {self._c_username} '
            v.border_subtitle = ' live view · Esc closes · K kicks '
            yield Static('Loading…', id='spy-screen')

    def on_mount(self):
        self._poll()
        self.set_interval(1.0, self._poll)

    def _poll(self):
        self.run_worker(self._load, thread=True, exclusive=True, group='spy')

    def _load(self):
        from . import data
        try:
            html = self._c_fetch()
        except Exception as exc:  # database hiccup -- keep the dialog alive
            self.app.call_from_thread(self._show, Text(f'Error: {exc}', style='red'))
            return
        if html is None:
            body = Text('This caller has disconnected.', style='bold yellow')
        elif not html:
            body = Text('No screen captured yet.', style='dim')
        else:
            body = runs_to_text(data.parse_spy_html(html))
        self.app.call_from_thread(self._show, body)

    def _show(self, body):
        self.query_one('#spy-screen', Static).update(body)

    def action_close(self):
        self.dismiss(None)

    def action_kick(self):
        self.dismiss(None)
        self._c_on_kick()


class TextViewer(_Dialog):
    BINDINGS = [Binding('escape', 'close', 'Close'), Binding('q', 'close', show=False)]

    def __init__(self, title, lines):
        super().__init__()
        self._c_title = title
        self._c_lines = lines

    def compose(self) -> ComposeResult:
        with Vertical(classes='viewer-frame') as v:
            v.border_title = f' {self._c_title} '
            v.border_subtitle = ' Esc closes '
            yield RichLog(id='viewer-log', max_lines=5000, wrap=False)

    def on_mount(self):
        log = self.query_one('#viewer-log', RichLog)
        for line in self._c_lines:
            log.write(Text(line))
        log.focus()

    def action_close(self):
        self.dismiss(None)
