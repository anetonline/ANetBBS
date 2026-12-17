"""BBS Menu editor section (anetbbs-cfg) -- telnet/SSH/rlogin terminal
menus. Two-level list like the Echomail section: pick a menu, drill into
its items. A menu's ANSI screen is loaded from a .ans file (key I) or
cleared (key C); drawing one needs the web ANSI editor, or any ANSI
editor and then I. A file at data/mods/text/menus/<name>.ans is shown
instead of the stored screen, as the BBS always did.
"""
import os

from sqlalchemy.exc import IntegrityError

from anetbbs.cfg import ui
from anetbbs.models import db, BbsMenu, BbsMenuItem
from anetbbs.features.menu_engine import ACTION_TYPE_CHOICES as _ACTION_TYPE_CHOICES_WITH_LABELS

MENU_FIELDS = [
    {"key": "name", "label": "Name (internal key)", "kind": "text"},
    {"key": "title", "label": "Title", "kind": "text"},
    {"key": "prompt", "label": "Prompt", "kind": "text_nullable"},
    {"key": "is_default", "label": "Default Menu (shown after login)", "kind": "bool"},
    {"key": "min_access", "label": "Min Access Level", "kind": "int"},
]

MENU_HELP = ["ANSI screen: from the menu list, I loads a .ans file, C clears it."]
SCREEN_MAX_BYTES = 1024 * 1024

MENU_NEW_DEFAULTS = {
    "name": "", "title": "", "prompt": "Choice: ", "is_default": False, "min_access": 0,
}

MENU_COLUMNS = [
    ("Name", 16, lambda m: m.name),
    ("Title", 24, lambda m: m.title),
    ("Default", 8, lambda m: "Yes" if m.is_default else "No"),
    ("MinAccess", 10, lambda m: m.min_access),
    ("Screen", 7, lambda m: "yes" if m.ansi_screen else ""),
]

# Derived from the same canonical (value, label) list the web admin
# uses (anetbbs/features/menu_engine.py's ACTION_TYPE_CHOICES) rather
# than a separately hand-maintained copy -- this cfg section's own
# list had already drifted, missing several action types (exec, ansi,
# wall, games, guru, multinode, oneliners, lastcallers, dialout, page,
# imsg, imsg_send) the web UI already offered. cfg's "choice" field
# kind only supports a flat list of values (cycled with Left/Right,
# no separate label shown), unlike the web dropdown's (value, label)
# pairs, hence the comprehension.
ACTION_TYPE_CHOICES = [value for value, _label in _ACTION_TYPE_CHOICES_WITH_LABELS]

ITEM_FIELDS = [
    {"key": "hotkey", "label": "Hotkey", "kind": "text"},
    {"key": "label", "label": "Label", "kind": "text"},
    {"key": "action_type", "label": "Action Type", "kind": "choice", "choices": ACTION_TYPE_CHOICES},
    {"key": "action_args", "label": "Action Args", "kind": "text_nullable"},
    {"key": "min_access", "label": "Min Access Level", "kind": "int"},
    {"key": "sort_order", "label": "Sort Order", "kind": "int"},
    {"key": "is_visible", "label": "Visible", "kind": "bool"},
]

ITEM_HELP = [
    "action_args meaning depends on action_type: 'goto'=menu name, 'door'=Game slug or id, etc.",
]

ITEM_NEW_DEFAULTS = {
    "hotkey": "", "label": "", "action_type": "goto", "action_args": None,
    "min_access": 0, "sort_order": 0, "is_visible": True,
}

ITEM_COLUMNS = [
    ("Order", 6, lambda i: i.sort_order),
    ("Key", 5, lambda i: i.hotkey),
    ("Label", 22, lambda i: i.label),
    ("Action", 14, lambda i: i.action_type),
    ("Args", 16, lambda i: i.action_args or ""),
    ("Vis", 4, lambda i: "Yes" if i.is_visible else "No"),
]


def list_menus():
    return BbsMenu.query.order_by(BbsMenu.name).all()


def values_from_menu(m):
    return {f["key"]: getattr(m, f["key"]) for f in MENU_FIELDS}


def create_menu(data):
    m = BbsMenu(**data)
    db.session.add(m)
    db.session.commit()
    return m


def update_menu(m, data):
    for k, v in data.items():
        setattr(m, k, v)
    db.session.commit()


def delete_menu(m):
    db.session.delete(m)
    db.session.commit()


def list_items(menu):
    return BbsMenuItem.query.filter_by(menu_id=menu.id).order_by(BbsMenuItem.sort_order).all()


def values_from_item(i):
    return {f["key"]: getattr(i, f["key"]) for f in ITEM_FIELDS}


def create_item(menu, data):
    i = BbsMenuItem(menu_id=menu.id, **data)
    db.session.add(i)
    db.session.commit()
    return i


def update_item(i, data):
    for k, v in data.items():
        setattr(i, k, v)
    db.session.commit()


def delete_item(i):
    db.session.delete(i)
    db.session.commit()


def reorder_item(menu, i, direction):
    ordered = list_items(menu)
    idx = ordered.index(i)
    new_idx = idx + direction
    if 0 <= new_idx < len(ordered):
        other = ordered[new_idx]
        i.sort_order, other.sort_order = other.sort_order, i.sort_order
        db.session.commit()


def load_screen_file(m, path):
    """Store a .ans file as the menu's ANSI screen, the way the menu
    engine reads art files: SAUCE record stripped, bytes kept as-is
    (latin-1). Returns the number of bytes stored."""
    from anetbbs.features.sauce import strip as strip_sauce
    path = os.path.expanduser((path or "").strip())
    if not os.path.isfile(path):
        raise ValueError(f"No file at {path}.")
    if os.path.getsize(path) > SCREEN_MAX_BYTES:
        raise ValueError("That file is over 1 MiB; menu screens are a screenful or two.")
    with open(path, "rb") as fh:
        data = strip_sauce(fh.read())
    m.ansi_screen = data.decode("latin-1")
    db.session.commit()
    return len(data)


def clear_screen(m):
    m.ansi_screen = ""
    db.session.commit()


def _import_screen(stdscr, m):
    path = ui.prompt_text(stdscr, f"ANSI file for menu '{m.name}': ")
    if not path:
        return
    try:
        n = load_screen_file(m, path)
    except (OSError, ValueError) as exc:
        ui.show_message(stdscr, str(exc), error=True)
        return
    ui.show_message(stdscr, f"Loaded {n} bytes as the screen for '{m.name}'.")


def _clear_screen(stdscr, m):
    if m.ansi_screen and ui.confirm(stdscr, f"Clear the ANSI screen of menu '{m.name}'?"):
        clear_screen(m)


def _add_menu(stdscr):
    data = ui.run_form(stdscr, "New Menu", MENU_FIELDS, dict(MENU_NEW_DEFAULTS), help_lines=MENU_HELP)
    if data is None:
        return
    if not data.get("name") or not data.get("title"):
        ui.show_message(stdscr, "Name and Title are required.", error=True)
        return
    try:
        create_menu(data)
    except IntegrityError:
        db.session.rollback()
        ui.show_message(stdscr, "A menu with that name already exists.", error=True)


def _edit_menu_settings(stdscr, m):
    data = ui.run_form(stdscr, f"Menu Settings: {m.name}", MENU_FIELDS, values_from_menu(m), help_lines=MENU_HELP)
    if data is None:
        return
    try:
        update_menu(m, data)
    except IntegrityError:
        db.session.rollback()
        ui.show_message(stdscr, "A menu with that name already exists.", error=True)


def _delete_menu(stdscr, m):
    item_count = BbsMenuItem.query.filter_by(menu_id=m.id).count()
    warn = f"\nWARNING: this deletes {item_count} menu item(s) too." if item_count else ""
    if ui.confirm(stdscr, f"Delete menu '{m.name}'?{warn}"):
        delete_menu(m)


def _add_item(menu):
    def _cb(stdscr):
        data = ui.run_form(stdscr, f"New Item in {menu.name}", ITEM_FIELDS, dict(ITEM_NEW_DEFAULTS), help_lines=ITEM_HELP)
        if data is None:
            return
        if not data.get("hotkey") or not data.get("label"):
            ui.show_message(stdscr, "Hotkey and Label are required.", error=True)
            return
        create_item(menu, data)
    return _cb


def _edit_item(stdscr, i):
    data = ui.run_form(stdscr, f"Edit Item: {i.label}", ITEM_FIELDS, values_from_item(i), help_lines=ITEM_HELP)
    if data is None:
        return
    update_item(i, data)


def _delete_item(stdscr, i):
    if ui.confirm(stdscr, f"Delete menu item '{i.label}' ({i.hotkey})?"):
        delete_item(i)


def _manage_items(stdscr, m):
    def _reorder_cb(stdscr, i, direction):
        reorder_item(m, i, direction)

    ui.run_list(
        stdscr, f"Menu Items: {m.name}", ITEM_COLUMNS, lambda: list_items(m),
        on_add=_add_item(m), on_edit=_edit_item, on_delete=_delete_item,
        on_reorder=_reorder_cb,
    )


def run(stdscr):
    ui.run_list(
        stdscr, "BBS Menus", MENU_COLUMNS, list_menus,
        on_add=_add_menu, on_edit=_manage_items, on_delete=_delete_menu,
        extra_actions={"s": ("Settings", _edit_menu_settings),
                       "i": ("Load screen", _import_screen),
                       "c": ("Clear screen", _clear_screen)},
    )
