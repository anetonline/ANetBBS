"""Native editors for anetbbs-cfg sections.

Each Spec points at a section's existing data functions (list/create/
update/delete) and its FIELDS/COLUMNS tables in anetbbs/cfg/sections/,
so this file adds no new database logic. The per-section rules that live
in the classic curses layer (required fields, JSON checks, duplicate and
in-use messages) are restated here and covered by
tests/test_console_addon_config_specs.py against the same sections.

Sections without a Spec here are still reachable from the console: the
Configure view opens them in the classic anetbbs-cfg screen.

Every public function here must run inside a Flask app context. Rows
are looked up again by id for each operation, because the console runs
each database call in a fresh worker-thread app context, where an ORM
object from an earlier call would be detached.
"""
import json
from dataclasses import dataclass, field
from typing import Callable, Optional

from sqlalchemy.exc import IntegrityError


@dataclass
class Spec:
    key: str
    title: str
    singular: str
    list_fn: Callable
    values_fn: Callable
    create_fn: Callable
    update_fn: Callable
    delete_fn: Callable
    fields: object                      # list, or zero-arg callable returning one
    columns: list
    new_defaults: dict
    help: list = field(default_factory=list)
    required: tuple = ()
    validate: Optional[Callable] = None
    reorder_fn: Optional[Callable] = None
    ident: Callable = lambda o: o.id
    label: Callable = lambda o: getattr(o, 'name', '') or ''
    duplicate_msg: str = 'A record with that name already exists.'
    delete_note: Callable = lambda o: ''
    delete_blocked_msg: str = 'Could not delete: other records still reference this one.'

    def get_fields(self):
        return self.fields() if callable(self.fields) else self.fields


def _json_fields(*keys):
    def check(data):
        for k in keys:
            try:
                json.loads(data.get(k) or '{}')
            except ValueError:
                return f'{k} is not valid JSON.'
        return None
    return check


def _board_delete_note(b):
    n = b.posts.count()
    return f'This board has {n} post(s), which will also be deleted.' if n else ''


def build_specs():
    from anetbbs.cfg.sections import boards, files, events, login_modules
    return [
        Spec(key='boards', title='Boards & Message Areas', singular='Board',
             list_fn=boards.list_boards, values_fn=boards.values_from_board,
             create_fn=boards.create_board, update_fn=boards.update_board,
             delete_fn=boards.delete_board, reorder_fn=boards.reorder_board,
             fields=boards.FIELDS, columns=boards.COLUMNS,
             new_defaults=boards.NEW_DEFAULTS, help=boards.HELP,
             required=('name',), duplicate_msg='A board with that name already exists.',
             delete_note=_board_delete_note),
        Spec(key='file_areas', title='File Areas', singular='File Area',
             list_fn=files.list_file_areas, values_fn=files.values_from_area,
             create_fn=files.create_file_area, update_fn=files.update_file_area,
             delete_fn=files.delete_file_area,
             fields=files.FIELDS, columns=files.COLUMNS,
             new_defaults=files.NEW_DEFAULTS, help=files.HELP,
             required=('tag',), label=lambda a: a.tag,
             duplicate_msg='A file area with that tag already exists.',
             delete_note=lambda a: 'Files already on disk under its storage path are NOT deleted.',
             delete_blocked_msg=('Could not delete: uploads, TIC queue entries or '
                                 'subscriptions still reference this area.')),
        Spec(key='file_categories', title='File Area Categories', singular='Category',
             list_fn=files.list_categories, values_fn=files.values_from_category,
             create_fn=files.create_category, update_fn=files.update_category,
             delete_fn=files.delete_category,
             fields=files.CATEGORY_FIELDS, columns=files.CATEGORY_COLUMNS,
             new_defaults=files.CATEGORY_NEW_DEFAULTS,
             required=('name', 'slug'),
             duplicate_msg='A category with that slug already exists.'),
        Spec(key='events', title='Scheduled Events', singular='Event',
             list_fn=events.list_events, values_fn=events.values_from_event,
             create_fn=events.create_event, update_fn=events.update_event,
             delete_fn=events.delete_event,
             fields=events._fields_with_handler_choices, columns=events.COLUMNS,
             new_defaults=events.NEW_DEFAULTS, help=events.HELP,
             required=('name',), validate=_json_fields('schedule_json', 'params_json')),
        Spec(key='login_modules', title='Login Modules', singular='Login Module',
             list_fn=login_modules.list_modules, values_fn=login_modules.values_from_module,
             create_fn=login_modules.create_module, update_fn=login_modules.update_module,
             delete_fn=login_modules.delete_module, reorder_fn=login_modules.reorder_module,
             fields=login_modules.FIELDS, columns=login_modules.COLUMNS,
             new_defaults=login_modules.NEW_DEFAULTS, help=login_modules.HELP,
             required=('name',), validate=_json_fields('params_json'),
             duplicate_msg='Could not save the login module.'),
    ]


def _find(spec, ident):
    for obj in spec.list_fn():
        if spec.ident(obj) == ident:
            return obj
    return None


def load_rows(spec):
    """[(ident, [cell strings])] in the section's own list order."""
    out = []
    for obj in spec.list_fn():
        cells = []
        for _title, _w, fn in spec.columns:
            try:
                v = fn(obj)
            except Exception:
                v = ''
            cells.append('' if v is None else str(v))
        out.append((spec.ident(obj), cells))
    return out


def get_record(spec, ident):
    """(values dict, label) for the edit form, or (None, None) if gone."""
    obj = _find(spec, ident)
    if obj is None:
        return None, None
    return spec.values_fn(obj), spec.label(obj)


def check(spec, data):
    for k in spec.required:
        if data.get(k) in (None, ''):
            labels = {f['key']: f['label'] for f in spec.get_fields()}
            return f"{labels.get(k, k)} is required."
    if spec.validate:
        return spec.validate(data)
    return None


def save(spec, ident, data):
    """Create (ident None) or update. Returns an error string or None."""
    from anetbbs.models import db
    err = check(spec, data)
    if err:
        return err
    try:
        if ident is None:
            spec.create_fn(data)
        else:
            obj = _find(spec, ident)
            if obj is None:
                return 'That record no longer exists.'
            spec.update_fn(obj, data)
    except IntegrityError:
        db.session.rollback()
        return spec.duplicate_msg
    return None


def delete_prompt(spec, ident):
    obj = _find(spec, ident)
    if obj is None:
        return None
    note = spec.delete_note(obj)
    text = f"Delete {spec.singular.lower()} '{spec.label(obj)}'?"
    return f"{text}\n\n{note}" if note else text


def delete(spec, ident):
    from anetbbs.models import db
    obj = _find(spec, ident)
    if obj is None:
        return 'That record no longer exists.'
    try:
        spec.delete_fn(obj)
    except IntegrityError:
        db.session.rollback()
        return spec.delete_blocked_msg
    return None


def reorder(spec, ident, direction):
    if spec.reorder_fn is None:
        return 'This list cannot be reordered here.'
    obj = _find(spec, ident)
    if obj is None:
        return 'That record no longer exists.'
    spec.reorder_fn(obj, direction)
    return None


# ── Form value conversion (shared with the Textual form) ─────────────

def convert(field_def, raw):
    """Turns a form widget's raw value into what the section expects,
    matching anetbbs/cfg/ui.py's run_form() conversions. Returns
    (value, error)."""
    kind = field_def['kind']
    if kind == 'bool':
        return bool(raw), None
    if kind == 'choice':
        return raw, None
    text = '' if raw is None else str(raw).strip()
    if kind == 'text':
        return text, None
    if kind == 'text_nullable':
        return (text or None), None
    if kind in ('int', 'int_nullable'):
        if text == '':
            if kind == 'int_nullable':
                return None, None
            return None, f"{field_def['label']} needs a whole number."
        try:
            return int(text), None
        except ValueError:
            return None, f"{field_def['label']} needs a whole number."
    return text, None
