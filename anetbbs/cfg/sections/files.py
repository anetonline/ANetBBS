"""File Areas section (anetbbs-cfg) -- file areas and their categories.

Also the upload review queue, download quotas, file-echo
subscriptions, the TIC and hatch logs and the bulk virus scan; their
rules live in anetbbs/core/file_admin.py, shared with the web admin.

Categories mirror anetbbs/cfg/sections/games.py's own GameCategory panel
exactly (same field shape, same [+]/[-] adjacent-swap reorder convention)
-- added because file areas had no grouping concept at all until a sysop
pointed out the gap.
"""
from sqlalchemy.exc import IntegrityError

import os

from anetbbs.cfg import ui
from anetbbs.core import file_admin as fa
from anetbbs.models import db, FileArea, FileAreaCategory, EchomailNetwork, User

FIELDS = [
    {"key": "tag", "label": "Tag", "kind": "text"},
    {"key": "name", "label": "Name", "kind": "text_nullable"},
    {"key": "description", "label": "Description", "kind": "text_nullable"},
    {"key": "storage_path", "label": "Storage Path", "kind": "text_nullable"},
    {"key": "category", "label": "Category (slug)", "kind": "text_nullable"},
    {"key": "sort_order", "label": "Sort Order", "kind": "int"},
    {"key": "min_access_level", "label": "Min Access Level", "kind": "int"},
    {"key": "min_write_level", "label": "Min Upload Level", "kind": "int_nullable"},
    {"key": "upload_permission", "label": "Upload Permission", "kind": "choice",
     "choices": ["users", "sysop", "none"]},
    {"key": "is_active", "label": "Active", "kind": "bool"},
    {"key": "is_subscribed", "label": "Subscribed (receive from upstream)", "kind": "bool"},
    {"key": "is_sysop_only", "label": "Sysop Only", "kind": "bool"},
    {"key": "password", "label": "Area Password", "kind": "text_nullable"},
    {"key": "freq_enabled", "label": "Allow WaZOO FREQ", "kind": "bool"},
    {"key": "freq_password", "label": "FREQ Password (blank = none required)", "kind": "text_nullable"},
    {"key": "is_nodelist_source", "label": "Nodelist source (import nodelists filed here)", "kind": "bool"},
    {"key": "nodelist_domain", "label": "Nodelist domain (e.g. fidonet)", "kind": "text_nullable"},
]

NO_NETWORK = "(none)"

HELP = [
    "Min Upload Level blank = same as Min Access Level.",
    "FREQ: lets other BBSes pull files from this area via WaZOO",
    "file requests (FTS-0006) over BinkP -- see docs/06-echomail.md.",
]

NEW_DEFAULTS = {
    "tag": "", "name": None, "description": None, "storage_path": None,
    "category": "other", "sort_order": 0,
    "min_access_level": 10, "min_write_level": None, "upload_permission": "users",
    "is_active": True, "is_subscribed": True, "is_sysop_only": False, "password": None,
    "freq_enabled": False, "freq_password": None,
    "is_nodelist_source": False, "nodelist_domain": None,
}

COLUMNS = [
    ("Order", 6, lambda a: a.sort_order),
    ("Tag", 18, lambda a: a.tag),
    ("Name", 20, lambda a: a.name or ""),
    ("Category", 12, lambda a: a.category or ""),
    ("MinLvl", 7, lambda a: a.min_access_level),
    ("Active", 6, lambda a: "Yes" if a.is_active else "No"),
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


def list_file_areas():
    return FileArea.query.order_by(FileArea.sort_order, FileArea.tag).all()


def network_names():
    return [n.name for n in EchomailNetwork.query.filter_by(is_active=True)
            .order_by(EchomailNetwork.name).all()]


def form_fields():
    """FIELDS plus the network (TIC routing) as a choice of active networks."""
    return FIELDS + [{"key": "network", "label": "Echomail network (TIC routing)",
                      "kind": "choice", "choices": [NO_NETWORK] + network_names()}]


def values_from_area(a):
    vals = {f["key"]: getattr(a, f["key"]) for f in FIELDS}
    net = db.session.get(EchomailNetwork, a.network_id) if a.network_id else None
    vals["network"] = net.name if net else NO_NETWORK
    return vals


def _from_form(data):
    """Map the form back to columns: network name -> network_id, and tidy
    text as the web admin does (upper-case tag, lower-case domain)."""
    data = dict(data)
    if "network" in data:
        name = data.pop("network")
        net = (EchomailNetwork.query.filter_by(name=name).first()
               if name and name != NO_NETWORK else None)
        data["network_id"] = net.id if net else None
    if data.get("tag"):
        data["tag"] = data["tag"].strip().upper()
    if data.get("nodelist_domain"):
        data["nodelist_domain"] = data["nodelist_domain"].strip().lower()
    return data


def create_file_area(data):
    a = FileArea(**_from_form(data))
    db.session.add(a)
    db.session.commit()
    return a


def update_file_area(a, data):
    for k, v in _from_form(data).items():
        setattr(a, k, v)
    db.session.commit()


def storage_dir_problem(path):
    """None when path is blank or an existing directory; otherwise why not."""
    if not path or os.path.isdir(path):
        return None
    if os.path.exists(path):
        return f'"{path}" exists but is not a directory.'
    return "missing"


def _storage_ok(stdscr, path):
    """The web admin refuses a storage path that doesn't exist unless asked
    to create it; ask the same here."""
    problem = storage_dir_problem(path)
    if problem is None:
        return True
    if problem != "missing":
        ui.show_message(stdscr, problem, error=True)
        return False
    if not ui.confirm(stdscr, f'Directory "{path}" does not exist. Create it?'):
        return False
    try:
        os.makedirs(path, exist_ok=True)
    except OSError as exc:
        ui.show_message(stdscr, f"Could not create it: {exc}", error=True)
        return False
    return True


def delete_file_area(a):
    db.session.delete(a)
    db.session.commit()


def list_categories():
    return FileAreaCategory.query.order_by(
        FileAreaCategory.sort_order, FileAreaCategory.name).all()


def values_from_category(c):
    return {f["key"]: getattr(c, f["key"]) for f in CATEGORY_FIELDS}


def create_category(data):
    c = FileAreaCategory(**data)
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


def _add(stdscr):
    data = ui.run_form(stdscr, "New File Area", form_fields(),
                       dict(NEW_DEFAULTS, network=NO_NETWORK), help_lines=HELP)
    if data is None:
        return
    if not data.get("tag"):
        ui.show_message(stdscr, "Tag is required.", error=True)
        return
    if not _storage_ok(stdscr, data.get("storage_path")):
        return
    try:
        create_file_area(data)
    except IntegrityError:
        db.session.rollback()
        ui.show_message(stdscr, "A file area with that tag already exists.", error=True)


def _edit(stdscr, a):
    data = ui.run_form(stdscr, f"Edit File Area: {a.tag}", form_fields(), values_from_area(a),
                       help_lines=HELP)
    if data is None:
        return
    if data.get("storage_path") != a.storage_path and not _storage_ok(stdscr, data.get("storage_path")):
        data.pop("storage_path")
    try:
        update_file_area(a, data)
    except IntegrityError:
        db.session.rollback()
        ui.show_message(stdscr, "A file area with that tag already exists.", error=True)


def _delete(stdscr, a):
    text = (f"Delete file area '{a.tag}'?\n"
            "This removes the area definition only -- files already on disk\n"
            "under its storage path are NOT deleted.")
    if ui.confirm(stdscr, text):
        try:
            delete_file_area(a)
        except IntegrityError:
            db.session.rollback()
            ui.show_message(
                stdscr,
                "Could not delete: other records (uploads, TIC queue, subscriptions)\n"
                "still reference this area. Clear those first, or use the web admin.",
                error=True,
            )


def _reorder_area(stdscr, a, direction):
    """Move `a` one slot up (direction=-1) or down (+1) among areas
    CURRENTLY ORDERED BY sort_order -- swaps sort_order with whichever
    neighbor is there, same adjacent-swap convention games.py's own
    _reorder_game() already established. "Best we can for a TUI"
    equivalent of the web admin's mouse drag-and-drop."""
    ordered = list_file_areas()
    idx = ordered.index(a)
    new_idx = idx + direction
    if 0 <= new_idx < len(ordered):
        other = ordered[new_idx]
        a.sort_order, other.sort_order = other.sort_order, a.sort_order
        db.session.commit()


def _run_areas(stdscr):
    ui.run_list(
        stdscr, "File Areas", COLUMNS, list_file_areas,
        on_add=_add, on_edit=_edit, on_delete=_delete,
        on_reorder=_reorder_area,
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
    """Same adjacent-swap convention as _reorder_area() above, scoped to
    FileAreaCategory.sort_order -- which matters because an
    as_submenu=True category's own sort_order is what's displayed as
    its menu number in the terminal file-area list (see
    features/bbs_ui.py's list_files())."""
    ordered = list_categories()
    idx = ordered.index(c)
    new_idx = idx + direction
    if 0 <= new_idx < len(ordered):
        other = ordered[new_idx]
        c.sort_order, other.sort_order = other.sort_order, c.sort_order
        db.session.commit()


def _run_categories(stdscr):
    ui.run_list(
        stdscr, "File Area Categories", CATEGORY_COLUMNS, list_categories,
        on_add=_add_category, on_edit=_edit_category, on_delete=_delete_category,
        on_reorder=_reorder_category,
    )


def _when(dt):
    return dt.strftime("%Y-%m-%d %H:%M") if dt else ""


def _size(n):
    n = n or 0
    for unit in ("B", "K", "M", "G"):
        if n < 1024 or unit == "G":
            return f"{n:.0f}{unit}" if unit == "B" else f"{n:.1f}{unit}"
        n /= 1024


def _reviewer():
    """Upload review needs an active admin account to record as reviewer,
    as the web admin records the signed-in one."""
    return (User.query.filter_by(is_admin=True, is_active=True)
            .order_by(User.id).first())


def _guard(stdscr, fn, *a, **k):
    try:
        return fn(*a, **k)
    except (fa.FileAdminError, IntegrityError) as exc:
        db.session.rollback()
        ui.show_message(stdscr, str(exc) if isinstance(exc, fa.FileAdminError)
                        else "The database refused that change.", error=True)
        return None


def _upload_queue(stdscr):
    status = ["pending"]

    def _cycle(s):
        order = list(fa.QUEUE_STATUSES)
        status[0] = order[(order.index(status[0]) + 1) % len(order)]

    def _info(s, e):
        u = db.session.get(User, e.user_id) if e.user_id else None
        ui.show_message(s, f"{e.filename}  ({_size(e.size_bytes)})\n"
                           f"Area: {e.file_area.tag if e.file_area else '?'}   "
                           f"From: {u.username if u else '?'}   {_when(e.created_at)}\n"
                           f"Status: {e.status}"
                           + (f"\nReason: {e.rejection_reason}" if e.rejection_reason else "")
                           + f"\n\n{e.description or ''}")

    def _approve(s, e):
        if e.status == "pending" and ui.confirm(s, f"Publish {e.filename}?"):
            _guard(s, fa.approve_upload, e, _reviewer())

    def _reject(s, e):
        if e.status != "pending":
            return
        reason = ui.prompt_text(s, "Reason (sent to the uploader, optional):")
        if reason is not None:
            _guard(s, fa.reject_upload, e, _reviewer(), reason)

    def _withdraw(s, e):
        if e.status == "approved" and ui.confirm(s, f"Withdraw the published {e.filename}?"):
            _guard(s, fa.withdraw_upload, e, _reviewer())

    def _delete(s, e):
        if ui.confirm(s, f"Delete the review record for {e.filename}?"):
            _guard(s, fa.delete_queue_entry, e, _reviewer())

    def _title():
        c = fa.queue_counts()
        return (f"Uploads: {status[0]}  ("
                + " ".join(f"{k[:3]} {v}" for k, v in c.items()) + ")")
    ui.run_list(stdscr, _title,
                [("File", 26, lambda e: e.filename), ("Size", 7, lambda e: _size(e.size_bytes)),
                 ("Area", 14, lambda e: e.file_area.tag if e.file_area else "?"),
                 ("Received", 16, lambda e: _when(e.created_at)), ("Status", 9, lambda e: e.status)],
                lambda: fa.queue_entries(status[0]), on_edit=_info, on_delete=_delete,
                extra_actions={"p": ("Publish", _approve), "x": ("Reject", _reject),
                               "w": ("Withdraw", _withdraw)},
                list_actions={"s": ("Status", _cycle)},
                empty_hint="(nothing here -- S shows another status)")


def _quotas(stdscr):
    def _add(s):
        fields = [{"key": "level", "label": "From access level", "kind": "int"},
                  {"key": "mb", "label": "Daily download quota (MB)", "kind": "text"}]
        data = ui.run_form(s, "New Quota Tier", fields, {"level": 10, "mb": "50"},
                           help_lines=["The highest tier a caller qualifies for applies."])
        if data is not None:
            _guard(s, fa.add_quota_tier, data["level"], data["mb"])

    def _delete(s, t):
        if ui.confirm(s, f"Delete the tier for level {t.min_access_level}?"):
            db.session.delete(t)
            db.session.commit()
    ui.run_list(stdscr, "Daily Download Quotas (no tier = unlimited)",
                [("From level", 11, lambda t: t.min_access_level),
                 ("Per day", 12, lambda t: _size(t.daily_quota_bytes))],
                fa.list_quota_tiers, on_add=_add, on_delete=_delete)


def _file_echo_subs(stdscr):
    def _add(s):
        fields = [{"key": "area", "label": "File area tag", "kind": "text"},
                  {"key": "peer", "label": "Peer address (zone:net/node)", "kind": "text"}]
        data = ui.run_form(s, "New File-Echo Subscription", fields, {"area": "", "peer": ""})
        if data is not None:
            _guard(s, fa.add_file_echo_sub, data["area"], data["peer"])

    def _toggle(s, sub):
        sub.is_active = not bool(sub.is_active)
        db.session.commit()

    def _delete(s, sub):
        if ui.confirm(s, f"Stop sending this area to {sub.peer_address}?"):
            db.session.delete(sub)
            db.session.commit()
    ui.run_list(stdscr, "File-Echo Subscriptions (which peers get each file area)",
                [("Area", 20, lambda x: x.file_area.tag if getattr(x, "file_area", None)
                  else str(x.file_area_id)),
                 ("Peer", 24, lambda x: x.peer_address),
                 ("Active", 7, lambda x: "yes" if x.is_active else "no")],
                fa.list_file_echo_subs, on_add=_add, on_delete=_delete,
                extra_actions={"t": ("Toggle", _toggle)})


def _tic_log(stdscr):
    def _view(s, t):
        ui.show_message(s, f"{t.filename}  ({_size(t.size_bytes)})  area {t.area_tag}\n"
                           f"From {t.from_address or '?'}  origin {t.origin or '?'}  "
                           f"{_when(t.received_at)}\nStatus: {t.status}"
                           + (f"\nError: {t.error_message}" if t.error_message else "")
                           + f"\n\n{(t.description or '')[:600]}")

    def _rescan(s):
        result = _guard(s, fa.rescan_tics)
        if result is not None:
            d, n = result
            ui.show_message(s, f"Rescanned {d}: processed {n} TIC file(s)." if n
                            else f"Rescanned {d}: no unprocessed .tic files.")

    def _clear(s):
        days = ui.prompt_text(s, "Delete files in inbound/processed/ older than how many days?", "30")
        if not days or not days.strip().isdigit():
            return
        if not ui.confirm(s, f"Delete processed TIC files older than {days} day(s)?"):
            return
        d, n, freed = fa.clear_processed_tics(int(days))
        ui.show_message(s, "There is no processed/ directory yet." if d is None
                        else f"Deleted {n} file(s), freeing {_size(freed)}.")
    ui.run_list(stdscr, "Inbound TIC Log",
                [("Received", 16, lambda t: _when(t.received_at)), ("Area", 14, lambda t: t.area_tag or ""),
                 ("File", 22, lambda t: t.filename or ""), ("From", 14, lambda t: t.from_address or ""),
                 ("Status", 8, lambda t: t.status or "")],
                fa.tic_log, on_edit=_view,
                list_actions={"r": ("RescanInbound", _rescan), "c": ("ClearProcessed", _clear)},
                empty_hint="(no TIC files received -- R rescans the inbound directory)")


def _hatch_log(stdscr):
    status = [None]

    def _cycle(s):
        order = [None] + list(fa.HATCH_STATUSES)
        status[0] = order[(order.index(status[0]) + 1) % len(order)]

    def _view(s, h):
        ui.show_message(s, f"{h.filename} -> {h.peer_address}\nQueued {_when(h.queued_at)}   "
                           f"status {h.status}   retries {h.retry_count or 0}"
                           + (f"\nError: {h.error_message}" if h.error_message else ""))
    ui.run_list(stdscr, lambda: "Outbound Hatch Log (files sent to peers)"
                + (f"  status: {status[0]}" if status[0] else ""),
                [("Queued", 16, lambda h: _when(h.queued_at)), ("File", 24, lambda h: h.filename),
                 ("Peer", 18, lambda h: h.peer_address), ("Status", 8, lambda h: h.status),
                 ("Tries", 5, lambda h: h.retry_count or 0)],
                lambda: fa.hatch_log(status[0]), on_edit=_view,
                list_actions={"s": ("Status", _cycle)}, empty_hint="(nothing hatched)")


def _virus_scan(stdscr):
    if not ui.confirm(stdscr, "Scan every file in every active file area now?\n"
                              "Infected files are renamed with .infected so they can't be downloaded.",
                      default_no=False):
        return
    ui.show_notice(stdscr, "Scanning every file area... this can take a while.")
    results, quarantined = fa.virus_scan_all()
    stdscr.erase()
    stdscr.refresh()
    infected = [r for r in results if r["infected"]]
    lines = [f"Scanned {len(results)} file(s); quarantined {quarantined}."]
    lines += [f"  {r['area']}/{r['file']}: {r['sig'] or r['msg']}" for r in infected[:15]]
    if len(infected) > 15:
        lines.append(f"  ... and {len(infected) - 15} more")
    ui.show_message(stdscr, "\n".join(lines), error=bool(infected))


SCREENS = [
    ("areas", "File Areas", _run_areas),
    ("categories", "Categories", _run_categories),
    ("queue", "Upload Review Queue", _upload_queue),
    ("quotas", "Download Quotas", _quotas),
    ("fileecho", "File-Echo Subscriptions", _file_echo_subs),
    ("tic", "Inbound TIC Log", _tic_log),
    ("hatch", "Outbound Hatch Log", _hatch_log),
    ("virus", "Virus Scan All Files", _virus_scan),
]


def run(stdscr):
    items = [(key, label) for key, label, _fn in SCREENS]
    screens = {key: fn for key, _label, fn in SCREENS}
    while True:
        choice = ui.run_menu(stdscr, "File Areas", items)
        if choice is None:
            return
        screens[choice](stdscr)
