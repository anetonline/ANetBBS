"""More of the Games section (anetbbs-cfg): InterBBS sharing (Wall, Last
Callers, game scores, fsxNet IBOL/IBLC), DoorParty, The Shattered Realm
(MUD) world, received fsxNet data, the Trade Wars universe reset and the
door error log. The rules live in anetbbs/core/games_ops.py, shared with
the web admin.
"""
from flask import current_app

from anetbbs.cfg import ui
from anetbbs.core import games_ops as go
from anetbbs.models import (db, EchomailNetwork, MudRoom, MudExit, MudItemTemplate,
                            MudMobTemplate, MudQuestTemplate, FsxnetOneliner,
                            FsxnetLastCaller)

NO_NETWORK = "(none)"


def _app():
    return current_app._get_current_object()


def _guard(stdscr, fn, *a, **k):
    try:
        return fn(*a, **k)
    except go.GamesOpError as exc:
        db.session.rollback()
        ui.show_message(stdscr, str(exc), error=True)
    except OSError as exc:
        ui.show_message(stdscr, f"Could not save to .env: {exc}", error=True)
    return None


def _saved(stdscr, warning):
    ui.show_message(stdscr, warning or "Saved. The web pages and new sessions use the new "
                                       "settings; restart running services to be sure.",
                    error=bool(warning))


def _binkp_networks():
    return EchomailNetwork.query.filter_by(is_active=True, network_type="binkp").order_by(
        EchomailNetwork.name).all()


def _network_field(label="Network to share over (BinkP)"):
    return {"key": "network", "label": label, "kind": "choice",
            "choices": [NO_NETWORK] + [n.name for n in _binkp_networks()]}


def _network_name(network_id):
    try:
        n = db.session.get(EchomailNetwork, int(network_id)) if network_id else None
    except (TypeError, ValueError):
        n = None
    return n.name if n else NO_NETWORK


def _network_id(name):
    n = EchomailNetwork.query.filter_by(name=name).first() if name != NO_NETWORK else None
    return str(n.id) if n else ""


def _on(key):
    v = current_app.config.get(key)
    return v if isinstance(v, bool) else str(v or "").lower() == "true"


# ---------------------------------------------------------------- InterBBS sharing

def _wall(stdscr):
    from anetbbs.features.wall import WALL_SCHEMES
    cfg = current_app.config
    data = ui.run_form(stdscr, "Graffiti Wall settings", [
        {"key": "scheme", "label": "Color scheme", "kind": "choice", "choices": list(WALL_SCHEMES)},
        {"key": "enabled", "label": "Share the wall InterBBS (ANET_WALL)", "kind": "bool"},
        _network_field()], {
        "scheme": cfg.get("WALL_COLOR_SCHEME") or "cyan", "enabled": _on("WALL_INTERBBS_ENABLED"),
        "network": _network_name(cfg.get("WALL_INTERBBS_NETWORK_ID"))})
    if data is not None:
        r = _guard(stdscr, lambda: ("ok", go.save_wall_settings(
            _app(), data["scheme"], data["enabled"], _network_id(data["network"]))))
        if r:
            _saved(stdscr, r[1])


def _lastcallers(stdscr):
    cfg = current_app.config
    counts = [str(c) for c in go.DISPLAY_COUNT_CHOICES]
    cur = str(cfg.get("LASTCALLERS_DISPLAY_COUNT") or 20)
    data = ui.run_form(stdscr, "Last Callers settings", [
        {"key": "enabled", "label": "Share last callers InterBBS", "kind": "bool"},
        _network_field(),
        {"key": "hide", "label": "Hide sysop logins", "kind": "bool"},
        {"key": "count", "label": "How many to show", "kind": "choice", "choices": counts}], {
        "enabled": _on("LASTCALLERS_INTERBBS_ENABLED"),
        "network": _network_name(cfg.get("LASTCALLERS_INTERBBS_NETWORK_ID")),
        "hide": _on("LASTCALLERS_HIDE_SYSOP"), "count": cur if cur in counts else "20"})
    if data is not None:
        r = _guard(stdscr, lambda: ("ok", go.save_lastcallers_settings(
            _app(), data["enabled"], _network_id(data["network"]), data["hide"], int(data["count"]))))
        if r:
            _saved(stdscr, r[1])


def _scores(stdscr):
    cfg = current_app.config
    data = ui.run_form(stdscr, "InterBBS game score sharing", [
        {"key": "enabled", "label": "Share game scores InterBBS", "kind": "bool"},
        _network_field()], {
        "enabled": _on("GAMES_INTERBBS_ENABLED"),
        "network": _network_name(cfg.get("GAMES_INTERBBS_NETWORK_ID"))},
        help_lines=["Turning it on resets the casino starting balances to the shared",
                    "standard; changing them later turns sharing off again."])
    if data is None:
        return
    if data["enabled"] and not _on("GAMES_INTERBBS_ENABLED") and not ui.confirm(
            stdscr, "Reset the casino starting balances to the shared standard?"):
        return
    r = _guard(stdscr, lambda: ("ok", go.save_scores_settings(
        _app(), data["enabled"], _network_id(data["network"]))))
    if r:
        _saved(stdscr, r[1])


def _fsxnet(stdscr):
    cfg = current_app.config
    data = ui.run_form(stdscr, "fsxNet IBOL / IBLC", [
        {"key": "ibol", "label": "Share oneliners (IBOL)", "kind": "bool"},
        {"key": "iblc", "label": "Share last callers (IBLC)", "kind": "bool"},
        _network_field("fsxNet network (BinkP)"),
        {"key": "tag", "label": "Area tag", "kind": "text"},
        {"key": "name", "label": "System name sent", "kind": "text"},
        {"key": "port", "label": "Telnet port sent (blank = none)", "kind": "text"},
        {"key": "hide", "label": "Hide sysop logins", "kind": "bool"}], {
        "ibol": _on("FSXNET_IBOL_ENABLED"), "iblc": _on("FSXNET_IBLC_ENABLED"),
        "network": _network_name(cfg.get("FSXNET_NETWORK_ID")),
        "tag": cfg.get("FSXNET_AREA_TAG") or "FSX_DAT", "name": cfg.get("FSXNET_SYSTEM_NAME") or "",
        "port": str(cfg.get("FSXNET_TELNET_PORT") or ""), "hide": _on("FSXNET_HIDE_SYSOP")})
    if data is not None:
        r = _guard(stdscr, lambda: ("ok", go.save_fsxnet_settings(
            _app(), data["ibol"], data["iblc"], _network_id(data["network"]), data["tag"],
            data["name"], data["port"], data["hide"])))
        if r:
            _saved(stdscr, r[1])


def _fsxnet_data(stdscr):
    def _rm(s, row):
        if ui.confirm(s, "Delete this entry?"):
            db.session.delete(row)
            db.session.commit()
    while True:
        c = ui.run_menu(stdscr, "fsxNet data received", [("ol", "Oneliners (IBOL)"),
                                                         ("lc", "Last callers (IBLC)")])
        if c is None:
            return
        if c == "ol":
            ui.run_list(stdscr, "fsxNet oneliners",
                        [("When", 16, lambda r: r.created_at.strftime("%Y-%m-%d %H:%M")),
                         ("Author", 16, lambda r: r.author), ("BBS", 20, lambda r: r.source_bbs),
                         ("Text", 40, lambda r: r.body)],
                        lambda: FsxnetOneliner.query.order_by(FsxnetOneliner.created_at.desc()).limit(500).all(),
                        on_delete=_rm, empty_hint="(none received)")
        else:
            ui.run_list(stdscr, "fsxNet last callers",
                        [("When", 16, lambda r: r.created_at.strftime("%Y-%m-%d %H:%M")),
                         ("Alias", 16, lambda r: r.alias), ("BBS", 22, lambda r: r.bbs_name),
                         ("Location", 20, lambda r: r.location or "")],
                        lambda: FsxnetLastCaller.query.order_by(FsxnetLastCaller.created_at.desc()).limit(500).all(),
                        on_delete=_rm, empty_hint="(none received)")


def _interbbs(stdscr):
    items = [("wall", "Graffiti Wall"), ("lastcallers", "Last Callers"),
             ("scores", "Game scores"), ("fsxnet", "fsxNet IBOL / IBLC"),
             ("fsxdata", "fsxNet data received")]
    fns = {"wall": _wall, "lastcallers": _lastcallers, "scores": _scores, "fsxnet": _fsxnet,
           "fsxdata": _fsxnet_data}
    while True:
        c = ui.run_menu(stdscr, "InterBBS sharing", items)
        if c is None:
            return
        fns[c](stdscr)


# ---------------------------------------------------------------- DoorParty

def _doorparty(stdscr):
    def _settings(s):
        cfg = current_app.config
        data = ui.run_form(s, "DoorParty connection", [
            {"key": "port", "label": "Local connector port", "kind": "text"},
            {"key": "tag", "label": "BBS tag", "kind": "text"},
            {"key": "secret", "label": "Shared secret", "kind": "text"}], {
            "port": str(cfg.get("DOORPARTY_LOCAL_PORT") or ""), "tag": cfg.get("DOORPARTY_BBS_TAG") or "",
            "secret": cfg.get("DOORPARTY_SHARED_SECRET") or ""})
        if data is not None and _guard(s, lambda: go.save_doorparty_settings(
                _app(), data["port"], data["tag"], data["secret"]) or True):
            ui.show_message(s, "DoorParty connection settings saved.")

    def _add(s):
        name = ui.prompt_text(s, "Game name:")
        if not name:
            return
        code = ui.prompt_text(s, "DoorParty door code (blank = DoorParty's menu):")
        if code is not None:
            _guard(s, go.add_doorparty_game, _app(), name, code)

    def _rm(s, g):
        if ui.confirm(s, f'Remove "{g.name}"?'):
            db.session.delete(g)
            db.session.commit()
    ui.run_list(stdscr, "DoorParty games",
                [("Name", 30, lambda g: g.name), ("Slug", 30, lambda g: g.slug),
                 ("Active", 6, lambda g: "yes" if g.is_active else "")],
                go.doorparty_games, on_add=_add, on_delete=_rm,
                list_actions={"s": ("Connection", _settings)},
                empty_hint="(none -- press S for the connection, then A to add a game)")


# ---------------------------------------------------------------- MUD world

def _pick(stdscr, title, rows, label, allow_none=False):
    items = ([("", "(none)")] if allow_none else []) + [(str(r.id), label(r)) for r in rows]
    if not items:
        ui.show_message(stdscr, "Nothing to choose from yet.", error=True)
        return None
    c = ui.run_menu(stdscr, title, items)
    return None if c is None else (int(c) if c else 0)


def _rooms():
    return MudRoom.query.order_by(MudRoom.zone, MudRoom.name).all()


def _edit_room(stdscr, room):
    fields = [{"key": "name", "label": "Name", "kind": "text"},
              {"key": "zone", "label": "Zone", "kind": "text"},
              {"key": "description", "label": "Description", "kind": "text"},
              {"key": "feature", "label": "Feature", "kind": "choice",
               "choices": ["none", "shop", "healer"]}]
    values = {"name": "", "zone": "village", "description": "", "feature": "none"}
    if room is None:
        fields.insert(0, {"key": "slug", "label": "Slug (unique, never changes)", "kind": "text"})
        values["slug"] = ""
    else:
        values = {"name": room.name, "zone": room.zone, "description": room.description or "",
                  "feature": room.feature or "none"}
    data = ui.run_form(stdscr, "Room" if room is None else f"Room: {room.slug}", fields, values)
    if data is None:
        return
    data["feature"] = "" if data["feature"] == "none" else data["feature"]
    data["mob_template_id"] = room.mob_template_id if room else None
    if ui.confirm(stdscr, "Choose the monster that spawns here?"):
        mob = _pick(stdscr, "Spawns", MudMobTemplate.query.order_by(MudMobTemplate.name).all(),
                    lambda m: f"{m.name} (level {m.level})", allow_none=True)
        if mob is not None:
            data["mob_template_id"] = mob or None
    saved = _guard(stdscr, go.save_room, room, data)
    if saved is not None and room is None:
        _exits(stdscr, saved)


def _exits(stdscr, room):
    def _add(s):
        d = ui.prompt_text(s, "Direction (north, up, gate...):")
        if not d:
            return
        target = _pick(s, f"Exit {d} leads to", [r for r in _rooms() if r.id != room.id],
                       lambda r: f"{r.zone}: {r.name}")
        if target:
            _guard(s, go.add_exit, room, d, target)

    def _rm(s, e):
        if ui.confirm(s, f"Remove the {e.direction} exit?"):
            db.session.delete(e)
            db.session.commit()

    def _target(e):
        r = db.session.get(MudRoom, e.target_room_id)
        return f"{r.zone}: {r.name}" if r else "?"
    ui.run_list(stdscr, f"Exits from {room.name}",
                [("Direction", 14, lambda e: e.direction), ("Leads to", 40, _target)],
                lambda: MudExit.query.filter_by(room_id=room.id).order_by(MudExit.direction).all(),
                on_add=_add, on_delete=_rm)


def _mud_rooms(stdscr):
    def _mob(r):
        m = db.session.get(MudMobTemplate, r.mob_template_id) if r.mob_template_id else None
        return m.name if m else ""
    ui.run_list(stdscr, "MUD rooms",
                [("Zone", 12, lambda r: r.zone), ("Name", 26, lambda r: r.name),
                 ("Slug", 20, lambda r: r.slug), ("Feature", 8, lambda r: r.feature or ""),
                 ("Spawns", 16, _mob)],
                _rooms, on_add=lambda s: _edit_room(s, None), on_edit=_edit_room,
                on_delete=lambda s, r: ui.confirm(s, f"Delete room {r.name} and its exits?") and go.delete_room(r),
                extra_actions={"x": ("Exits", _exits)})


ITEM_FIELDS = [("name", "Name", "text"), ("description", "Description", "text"),
               ("item_type", "Type", "item_type"), ("attack_bonus", "Attack bonus", "int"),
               ("defense_bonus", "Defense bonus", "int"), ("heal_amount", "Heal amount", "int"),
               ("value", "Value (gold)", "int"), ("is_shop_stock", "Sold in shops", "bool"),
               ("required_class", "Class only (blank = any)", "text")]
MOB_FIELDS = [("name", "Name", "text"), ("description", "Description", "text"),
              ("level", "Level", "int"), ("hp", "Hit points", "int"), ("attack", "Attack", "int"),
              ("defense", "Defense", "int"), ("xp_reward", "XP reward", "int"),
              ("gold_reward", "Gold reward", "int")]
QUEST_FIELDS = [("name", "Name", "text"), ("description", "Description", "text"),
                ("target_mob_slug", "Monster to defeat (slug)", "text"),
                ("target_count", "How many", "int"), ("reward_xp", "XP reward", "int"),
                ("reward_gold", "Gold reward", "int"),
                ("reward_item_slug", "Item reward (slug, blank = none)", "text")]
DEFAULTS = {"int": 0, "text": "", "bool": False, "item_type": "misc"}
NEW_VALUES = {"level": 1, "hp": 10, "attack": 3, "xp_reward": 10, "gold_reward": 5,
              "target_count": 1}


def _template_form(stdscr, title, spec, obj):
    fields = []
    for key, label, kind in spec:
        f = {"key": key, "label": label, "kind": kind}
        if kind == "item_type":
            f.update(kind="choice", choices=go.ITEM_TYPE_CHOICES)
        fields.append(f)
    if obj is None:
        fields.insert(0, {"key": "slug", "label": "Slug (unique, never changes)", "kind": "text"})
        values = {"slug": ""}
        values.update({k: NEW_VALUES.get(k, DEFAULTS[kind]) for k, _l, kind in spec})
    else:
        values = {k: (getattr(obj, k) if getattr(obj, k) is not None else DEFAULTS[kind])
                  for k, _l, kind in spec}
    return ui.run_form(stdscr, title if obj is None else f"{title}: {obj.slug}", fields, values)


def _template_screen(stdscr, title, model, spec, save, order, cols, delete=None, before_save=None):
    def _edit(s, obj):
        data = _template_form(s, title, spec, obj)
        if data is not None and (before_save is None or before_save(s, obj, data)):
            _guard(s, save, obj, data)

    def _rm(s, obj):
        if ui.confirm(s, f"Delete {obj.name}?"):
            if delete:
                _guard(s, delete, obj)
            else:
                db.session.delete(obj)
                db.session.commit()
    ui.run_list(stdscr, title, cols, lambda: model.query.order_by(*order).all(),
                on_add=lambda s: _edit(s, None), on_edit=_edit, on_delete=_rm)


def _quest_giver(stdscr, quest, data):
    giver = _pick(stdscr, "Which room gives this quest?", _rooms(), lambda r: f"{r.zone}: {r.name}")
    if not giver:
        return False
    data["giver_room_id"] = giver
    return True


def _mud(stdscr):
    screens = {
        "rooms": _mud_rooms,
        "items": lambda s: _template_screen(
            s, "MUD items", MudItemTemplate, ITEM_FIELDS, go.save_item, (MudItemTemplate.name,),
            [("Name", 24, lambda i: i.name), ("Type", 10, lambda i: i.item_type),
             ("Atk", 4, lambda i: i.attack_bonus), ("Def", 4, lambda i: i.defense_bonus),
             ("Value", 6, lambda i: i.value), ("Shop", 5, lambda i: "yes" if i.is_shop_stock else "")]),
        "mobs": lambda s: _template_screen(
            s, "MUD monsters", MudMobTemplate, MOB_FIELDS, go.save_mob,
            (MudMobTemplate.level, MudMobTemplate.name),
            [("Lvl", 4, lambda m: m.level), ("Name", 26, lambda m: m.name), ("HP", 5, lambda m: m.hp),
             ("Atk", 4, lambda m: m.attack), ("XP", 5, lambda m: m.xp_reward)], delete=go.delete_mob),
        "quests": lambda s: _template_screen(
            s, "MUD quests", MudQuestTemplate, QUEST_FIELDS, go.save_quest, (MudQuestTemplate.name,),
            [("Name", 26, lambda q: q.name), ("Defeat", 22, lambda q: f"{q.target_count} x {q.target_mob_slug}"),
             ("XP", 6, lambda q: q.reward_xp), ("Gold", 6, lambda q: q.reward_gold)],
            before_save=_quest_giver),
    }
    while True:
        c = ui.run_menu(stdscr, "The Shattered Realm (MUD) world", [
            ("rooms", f"Rooms and exits ({MudRoom.query.count()})"),
            ("items", f"Items ({MudItemTemplate.query.count()})"),
            ("mobs", f"Monsters ({MudMobTemplate.query.count()})"),
            ("quests", f"Quests ({MudQuestTemplate.query.count()})")])
        if c is None:
            return
        screens[c](stdscr)


# ---------------------------------------------------------------- Trade Wars, door errors

def _tw2_reset(stdscr):
    files = go.tw2_state_files(_app())
    if not files:
        ui.show_message(stdscr, "Nothing to reset -- no Trade Wars state on disk yet.")
        return
    typed = ui.prompt_text(stdscr, f"Type DELETE to wipe the Trade Wars universe ({len(files)} file(s)):")
    if typed != "DELETE":
        return
    removed = go.reset_tw2_universe(_app())
    ui.show_message(stdscr, f"Trade Wars universe reset -- {len(removed)} file(s) removed. "
                            "The next launch generates a new universe.")


def _door_errors(stdscr):
    app = _app()

    def _rows():
        return go.door_errors(app)[0]

    def _title():
        size = go.door_errors(app)[1]
        return f"Door errors ({go.door_error_log_path(app)}, {size // 1024} KB)"

    def _view(s, e):
        ui.show_message(s, f"{e['ts']}  door={e['slug']}  user={e['user']}\n\n" + e["trace"][-1500:])

    def _clear(s):
        if ui.confirm(s, "Clear the door error log?"):
            ui.show_message(s, "Door-errors log cleared." if go.clear_door_errors(app)
                            else "Log file was already gone.")
    ui.run_list(stdscr, _title,
                [("When", 10, lambda e: go.error_age(e["ts"])), ("Door", 20, lambda e: e["slug"]),
                 ("User", 16, lambda e: e["user"]),
                 ("Error", 40, lambda e: (e["trace"].strip().splitlines() or [""])[-1])],
                _rows, on_edit=_view, list_actions={"c": ("ClearLog", _clear)},
                empty_hint="(no door errors logged)")


SCREENS = [
    ("interbbs", "InterBBS Sharing (Wall, Last Callers, scores, fsxNet)", _interbbs),
    ("doorparty", "DoorParty", _doorparty),
    ("mud", "The Shattered Realm (MUD) World", _mud),
    ("door_errors", "Door Error Log", _door_errors),
    ("tw2", "Reset the Trade Wars Universe", _tw2_reset),
]
