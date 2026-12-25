"""Games section (anetbbs-cfg) -- door games, categories, active sessions.

Mirrors anetbbs/web/games_admin.py's GameForm field set. The InterBBS
score-sharing area (msgbase_area_id) is entered by its echo tag, or
NETWORK/TAG when two networks carry the same tag.
"""
import os
from datetime import datetime

from sqlalchemy.exc import IntegrityError

from anetbbs.cfg import ui
from anetbbs.models import db, Game, GameCategory, GameSession, EchoArea, EchomailNetwork

GAME_TYPE_CHOICES = [
    "builtin_web", "builtin_python", "door_dos_browser", "door_dos", "door_dosemu",
    "door_mystic", "door_mystic_mps", "door_native", "door_synchronet",
    "door_rlogin", "door_telnet",
]

# Pre-existing drift found and closed while adding idle_timeout_enabled
# below: this list was missing 'chain.txt' and 'sfdoors.dat' entirely,
# even though the web admin's own drop_file_type dropdown
# (web/games_admin.py's GameForm) already offered both.
DROP_FILE_CHOICES = ["none", "door.sys", "door.sys.gap", "dorinfo",
                     "door32.sys", "door32.sys.local", "chain.txt",
                     "sfdoors.dat", "bbsdev.drp"]

GAME_FIELDS = [
    {"key": "name", "label": "Name", "kind": "text"},
    {"key": "slug", "label": "Slug (URL-safe)", "kind": "text"},
    {"key": "description", "label": "Description", "kind": "text_nullable"},
    {"key": "category", "label": "Category (slug)", "kind": "text_nullable"},
    {"key": "min_access_level", "label": "Min Access Level", "kind": "int"},
    {"key": "game_type", "label": "Game Type", "kind": "choice", "choices": GAME_TYPE_CHOICES},
    {"key": "icon", "label": "Bootstrap Icon Class", "kind": "text_nullable"},
    {"key": "max_nodes", "label": "Max Simultaneous Players", "kind": "int"},
    {"key": "sort_order", "label": "Sort Order", "kind": "int"},
    {"key": "is_active", "label": "Active", "kind": "bool"},
    {"key": "is_multiplayer", "label": "Multiplayer", "kind": "bool"},
    {"key": "web_enabled", "label": "Web Enabled", "kind": "bool"},
    {"key": "terminal_enabled", "label": "Terminal Enabled", "kind": "bool"},
    {"key": "share_scores_interbbs", "label": "Share Scores InterBBS", "kind": "bool"},
    {"key": "executable_path", "label": "Executable Path", "kind": "text_nullable"},
    {"key": "working_directory", "label": "Working Directory", "kind": "text_nullable"},
    {"key": "command_line_args", "label": "Command Line Args", "kind": "text_nullable"},
    {"key": "rlogin_bbs_tag", "label": "rlogin BBS Tag", "kind": "text_nullable"},
    {"key": "drop_file_type", "label": "Drop File Type", "kind": "choice", "choices": DROP_FILE_CHOICES},
    {"key": "drop_file_path", "label": "Drop File Path", "kind": "text_nullable"},
    {"key": "use_dosbox", "label": "Use DOSBox/dosemu2", "kind": "bool"},
    {"key": "needs_fossil_driver", "label": "Needs FOSSIL Driver", "kind": "bool"},
    {"key": "idle_timeout_enabled", "label": "Auto-abort on Inactivity", "kind": "bool"},
    {"key": "mystic_script_path", "label": "Mystic Script Path (.mpy)", "kind": "text_nullable"},
    {"key": "synchronet_script_path", "label": "Synchronet Script Path (.js)", "kind": "text_nullable"},
    {"key": "synchronet_exec_dir", "label": "Synchronet Exec Dir", "kind": "text_nullable"},
    {"key": "msgbase_area_id", "label": "InterBBS Score Area (echo tag)", "kind": "text_nullable"},
    {"key": "web_game_module", "label": "Web Game Module Name", "kind": "text_nullable"},
    {"key": "web_game_url", "label": "Web Game URL", "kind": "text_nullable"},
]
if os.name == 'nt':
    # "Use DOSBox/dosemu2" is a Linux-era setting no launcher reads; on
    # Windows DOS doors always run in DOSBox-X, so don't offer it there.
    GAME_FIELDS = [f for f in GAME_FIELDS if f["key"] != "use_dosbox"]

GAME_HELP = [
    "Drop file: door.sys = TW2002/LORD layout; door.sys.gap = the common GAP "
    "layout (try it if a door says no time left); OpenDoors doors: bbsdev.drp.",
    "door32.sys.local = DOOR32.SYS type 0, for OpenDoors 6.4+ doors on Linux "
    "that exit at start with plain door32.sys.",
    "InterBBS Score-Sharing Area ID: raw EchoArea id (see Echomail section); blank = off.",
    "Auto-abort on Inactivity: ON by default. Turn OFF for chat-type doors "
    "(MRC clients, IRC bridges) where sitting idle is normal, not a hang.",
]

GAME_NEW_DEFAULTS = {
    "name": "", "slug": "", "description": None, "category": "other",
    "min_access_level": 0, "game_type": "door_dos", "icon": None,
    "max_nodes": 1, "sort_order": 0, "is_active": True, "is_multiplayer": False,
    "web_enabled": True, "terminal_enabled": True, "share_scores_interbbs": True,
    "executable_path": None, "working_directory": None, "command_line_args": None,
    "rlogin_bbs_tag": None, "drop_file_type": "none", "drop_file_path": None,
    "use_dosbox": False, "needs_fossil_driver": False, "idle_timeout_enabled": True,
    "mystic_script_path": None,
    "synchronet_script_path": None, "synchronet_exec_dir": None,
    "msgbase_area_id": None, "web_game_module": None, "web_game_url": None,
}

GAME_COLUMNS = [
    ("Order", 6, lambda g: g.sort_order),
    ("Name", 22, lambda g: g.name),
    ("Type", 16, lambda g: g.game_type),
    ("Category", 12, lambda g: g.category or ""),
    ("Active", 6, lambda g: "Yes" if g.is_active else "No"),
]

CATEGORY_FIELDS = [
    {"key": "name", "label": "Name", "kind": "text"},
    {"key": "slug", "label": "Slug (URL-safe)", "kind": "text"},
    {"key": "sort_order", "label": "Sort Order", "kind": "int"},
    {"key": "as_submenu", "label": "Show As Submenu Section", "kind": "bool"},
]

CATEGORY_NEW_DEFAULTS = {"name": "", "slug": "", "sort_order": 0, "as_submenu": False}

CATEGORY_COLUMNS = [
    ("Order", 6, lambda c: c.sort_order),
    ("Name", 24, lambda c: c.name),
    ("Slug", 24, lambda c: c.slug),
    ("Submenu", 8, lambda c: "Yes" if c.as_submenu else "No"),
]

SESSION_COLUMNS = [
    ("ID", 6, lambda s: s.id),
    ("Game", 20, lambda s: s.game.name if s.game else "?"),
    ("User", 16, lambda s: s.user.username if s.user else "?"),
    ("Node", 5, lambda s: s.node_number),
    ("Started", 20, lambda s: s.started_at.strftime("%Y-%m-%d %H:%M") if s.started_at else ""),
]


class GameFormError(ValueError):
    """A form value that can't be saved; shown to the sysop as is."""


def area_label(area_id):
    """The tag the form shows for an EchoArea id: TAG, or NETWORK/TAG
    when another network has an area with the same tag."""
    a = db.session.get(EchoArea, area_id) if area_id else None
    if a is None:
        return None
    if EchoArea.query.filter(EchoArea.tag == a.tag, EchoArea.id != a.id).count():
        return f"{a.network.name}/{a.tag}" if a.network else a.tag
    return a.tag


def resolve_area(text):
    """TAG or NETWORK/TAG -> EchoArea id; blank -> None."""
    text = (text or "").strip()
    if not text:
        return None
    net_name, _, tag = text.rpartition("/")
    q = EchoArea.query.filter(db.func.upper(EchoArea.tag) == tag.strip().upper())
    if net_name:
        q = q.join(EchomailNetwork, EchoArea.network_id == EchomailNetwork.id).filter(
            db.func.lower(EchomailNetwork.name) == net_name.strip().lower())
    areas = q.all()
    if not areas:
        raise GameFormError(f"No echo area {text!r} (see Echomail Networks & Areas).")
    if len(areas) > 1:
        raise GameFormError(f"More than one network has {tag!r}; write it as NETWORK/{tag}.")
    return areas[0].id


def _from_form(data):
    data = dict(data)
    if "msgbase_area_id" in data:
        data["msgbase_area_id"] = resolve_area(data["msgbase_area_id"])
    return data


def list_games():
    return Game.query.order_by(Game.sort_order, Game.name).all()


def values_from_game(g):
    vals = {f["key"]: getattr(g, f["key"]) for f in GAME_FIELDS}
    if "msgbase_area_id" in vals:
        vals["msgbase_area_id"] = area_label(g.msgbase_area_id)
    return vals


def create_game(data):
    g = Game(**_from_form(data))
    db.session.add(g)
    db.session.commit()
    return g


def update_game(g, data):
    for k, v in _from_form(data).items():
        setattr(g, k, v)
    db.session.commit()


def delete_game(g):
    db.session.delete(g)
    db.session.commit()


def list_categories():
    return GameCategory.query.order_by(GameCategory.sort_order, GameCategory.name).all()


def values_from_category(c):
    return {f["key"]: getattr(c, f["key"]) for f in CATEGORY_FIELDS}


def create_category(data):
    c = GameCategory(**data)
    db.session.add(c)
    db.session.commit()
    return c


def update_category(c, data):
    for k, v in data.items():
        setattr(c, k, v)
    db.session.commit()


def delete_category(c):
    db.session.delete(c)
    db.session.commit()


def list_active_sessions():
    return (GameSession.query.filter_by(status="active")
            .order_by(GameSession.started_at.desc()).all())


def disconnect_session(session_id):
    from anetbbs.games.door_runner import terminate_session
    terminate_session(session_id)
    gs = GameSession.query.get(session_id)
    if gs:
        gs.status = "completed"
        gs.ended_at = datetime.utcnow()
        db.session.commit()


def clear_stale_sessions():
    count = GameSession.query.filter_by(status="active").update(
        {"status": "stale", "ended_at": datetime.utcnow()})
    db.session.commit()
    return count


def _add_game(stdscr):
    data = ui.run_form(stdscr, "New Game", GAME_FIELDS, dict(GAME_NEW_DEFAULTS), help_lines=GAME_HELP)
    if data is None:
        return
    if not data.get("name") or not data.get("slug"):
        ui.show_message(stdscr, "Name and Slug are required.", error=True)
        return
    try:
        create_game(data)
    except GameFormError as exc:
        ui.show_message(stdscr, str(exc), error=True)
    except IntegrityError:
        db.session.rollback()
        ui.show_message(stdscr, "A game with that slug already exists.", error=True)


def _edit_game(stdscr, g):
    data = ui.run_form(stdscr, f"Edit Game: {g.name}", GAME_FIELDS, values_from_game(g), help_lines=GAME_HELP)
    if data is None:
        return
    try:
        update_game(g, data)
    except GameFormError as exc:
        ui.show_message(stdscr, str(exc), error=True)
    except IntegrityError:
        db.session.rollback()
        ui.show_message(stdscr, "A game with that slug already exists.", error=True)


def _delete_game(stdscr, g):
    if ui.confirm(stdscr, f"Delete game '{g.name}'?"):
        delete_game(g)


def _reorder_game(stdscr, g, direction):
    """Move `g` one slot up (direction=-1) or down (+1) among games
    CURRENTLY ORDERED BY sort_order -- swaps sort_order with whichever
    neighbor is there, same adjacent-swap convention already
    established by menu.py's reorder_item() for BBS menu items. "Best
    we can for a TUI" equivalent of the web admin's mouse drag-and-drop
    (see games_admin.py's reorder_games()/renumber_games()): no mouse
    here, but [+]/[-] on the selected row does the same job, one step
    at a time."""
    ordered = list_games()
    idx = ordered.index(g)
    new_idx = idx + direction
    if 0 <= new_idx < len(ordered):
        other = ordered[new_idx]
        g.sort_order, other.sort_order = other.sort_order, g.sort_order
        db.session.commit()


def _run_games(stdscr):
    ui.run_list(
        stdscr, "Games", GAME_COLUMNS, list_games,
        on_add=_add_game, on_edit=_edit_game, on_delete=_delete_game,
        on_reorder=_reorder_game,
    )


def _add_category(stdscr):
    data = ui.run_form(stdscr, "New Category", CATEGORY_FIELDS, dict(CATEGORY_NEW_DEFAULTS))
    if data is None:
        return
    if not data.get("name") or not data.get("slug"):
        ui.show_message(stdscr, "Name and Slug are required.", error=True)
        return
    try:
        create_category(data)
    except IntegrityError:
        db.session.rollback()
        ui.show_message(stdscr, "A category with that slug already exists.", error=True)


def _edit_category(stdscr, c):
    data = ui.run_form(stdscr, f"Edit Category: {c.name}", CATEGORY_FIELDS, values_from_category(c))
    if data is None:
        return
    try:
        update_category(c, data)
    except IntegrityError:
        db.session.rollback()
        ui.show_message(stdscr, "A category with that slug already exists.", error=True)


def _delete_category(stdscr, c):
    if ui.confirm(stdscr, f"Delete category '{c.name}'?"):
        delete_category(c)


def _reorder_category(stdscr, c, direction):
    """Same adjacent-swap convention as _reorder_game() above, scoped
    to GameCategory.sort_order -- which matters because an
    as_submenu=True category's own sort_order is what's displayed as
    its menu number at the top level in the terminal door menu (see
    features/games.py), sharing that number space with ordinary
    games."""
    ordered = list_categories()
    idx = ordered.index(c)
    new_idx = idx + direction
    if 0 <= new_idx < len(ordered):
        other = ordered[new_idx]
        c.sort_order, other.sort_order = other.sort_order, c.sort_order
        db.session.commit()


def _run_categories(stdscr):
    ui.run_list(
        stdscr, "Game Categories", CATEGORY_COLUMNS, list_categories,
        on_add=_add_category, on_edit=_edit_category, on_delete=_delete_category,
        on_reorder=_reorder_category,
    )


def _disconnect(stdscr, s):
    if ui.confirm(stdscr, f"Disconnect session #{s.id} ({s.user.username if s.user else '?'})?"):
        disconnect_session(s.id)


def _clear_stale(stdscr, _row):
    if ui.confirm(stdscr, "Mark ALL active sessions as stale?"):
        count = clear_stale_sessions()
        ui.show_message(stdscr, f"Marked {count} session(s) as stale.")


def _run_sessions(stdscr):
    ui.run_list(
        stdscr, "Active Game Sessions", SESSION_COLUMNS, list_active_sessions,
        on_delete=_disconnect,
        extra_actions={"c": ("ClearStale", _clear_stale)},
        empty_hint="(no active sessions)",
    )


def run(stdscr):
    from anetbbs.cfg.sections import games_extra
    items = [("games", "Games"), ("categories", "Categories"), ("sessions", "Active Sessions")]
    items += [(k, label) for k, label, _fn in games_extra.SCREENS]
    extra = {k: fn for k, _label, fn in games_extra.SCREENS}
    while True:
        choice = ui.run_menu(stdscr, "Games", items)
        if choice is None:
            return
        if choice == "games":
            _run_games(stdscr)
        elif choice == "categories":
            _run_categories(stdscr)
        elif choice == "sessions":
            _run_sessions(stdscr)
        else:
            extra[choice](stdscr)
