"""Echomail Networks & Areas section (anetbbs-cfg).

Pick a network, then its echo areas, settings, polling and AreaFix
tools. The network form has every setting the web admin's has (BinkP,
QWK, CRAM-MD5, TLS, packet password, netmail defaults). The Echomail
section menu also covers the bad-area log, unclaimed netmail, the
private-message ownership review, AKAs and FREQ requests; those rules
live in anetbbs/core/echomail_ops.py, shared with the web admin.
"""
from sqlalchemy.exc import IntegrityError

import fnmatch

from flask import current_app

from anetbbs.cfg import ui
from anetbbs.core import echomail_ops as eo
from anetbbs.models import db, EchomailNetwork, EchoArea, User

NETWORK_FIELDS = [
    {"key": "name", "label": "Name", "kind": "text"},
    {"key": "network_type", "label": "Type", "kind": "choice", "choices": ["binkp", "qwk"]},
    {"key": "description", "label": "Description", "kind": "text_nullable"},
    {"key": "our_address", "label": "Our FTN address (e.g. 1:234/567)", "kind": "text_nullable"},
    {"key": "hub_address", "label": "Hub FTN address", "kind": "text_nullable"},
    {"key": "ftn_domain", "label": "Domain suffix override (max 8)", "kind": "text_nullable"},
    {"key": "binkp_host", "label": "BinkP host", "kind": "text_nullable"},
    {"key": "binkp_port", "label": "BinkP port", "kind": "int"},
    {"key": "binkp_password", "label": "BinkP password", "kind": "text_nullable"},
    {"key": "areafix_password", "label": "AreaFix password (blank = BinkP's)", "kind": "text_nullable"},
    {"key": "require_cram", "label": "Require CRAM-MD5 (never plain password)", "kind": "bool"},
    {"key": "binkp_tls", "label": "Use TLS for outbound BinkP", "kind": "bool"},
    {"key": "packet_password", "label": "Packet password (FTS-0001, max 20)", "kind": "text_nullable"},
    {"key": "default_crash", "label": "Netmail default: Crash", "kind": "bool"},
    {"key": "default_hold", "label": "Netmail default: Hold", "kind": "bool"},
    {"key": "default_direct", "label": "Netmail default: Direct", "kind": "bool"},
    {"key": "compress_outbound", "label": "Compress outbound bundles", "kind": "bool"},
    {"key": "default_recipient", "label": "Default netmail recipient (username)", "kind": "text_nullable"},
    {"key": "require_real_name_netmail", "label": "Require real name for netmail", "kind": "bool"},
    {"key": "qwk_host", "label": "QWK host", "kind": "text_nullable"},
    {"key": "qwk_port", "label": "QWK port", "kind": "int_nullable"},
    {"key": "qwk_username", "label": "QWK username (QNET-FTP: = packet ID)", "kind": "text_nullable"},
    {"key": "qwk_password", "label": "QWK password", "kind": "text_nullable"},
    {"key": "qwk_packet_id", "label": "QWK packet ID (YOUR node ID)", "kind": "text_nullable"},
    {"key": "qwk_hub_id", "label": "QWK hub system ID (e.g. VERT)", "kind": "text_nullable"},
    {"key": "qwk_download_url", "label": "QWK download URL (blank = default)", "kind": "text_nullable"},
    {"key": "qwk_upload_url", "label": "QWK upload URL (blank = default)", "kind": "text_nullable"},
    {"key": "poll_interval_minutes", "label": "Poll interval (minutes)", "kind": "int"},
    {"key": "is_active", "label": "Active", "kind": "bool"},
]

NETWORK_HELP = [
    "BinkP networks use the BinkP/FTN fields; QWK networks the QWK ones.",
    "QWK URLs take {host} {port} {user} {password} {packet} {hub_id}; DOVE-Net needs none.",
]

NETWORK_NEW_DEFAULTS = {f["key"]: None for f in NETWORK_FIELDS}
NETWORK_NEW_DEFAULTS.update({
    "name": "", "network_type": "binkp", "binkp_port": 24554, "poll_interval_minutes": 60,
    "is_active": True, "require_cram": False, "binkp_tls": False, "default_crash": False,
    "default_hold": False, "default_direct": False, "compress_outbound": False,
    "require_real_name_netmail": False,
})

_NETWORK_LIMITS = {"name": 100, "binkp_host": 255, "our_address": 50, "hub_address": 50,
                   "ftn_domain": 8, "packet_password": 20, "default_recipient": 100,
                   "qwk_host": 255, "qwk_username": 255, "qwk_packet_id": 20, "qwk_hub_id": 16,
                   "qwk_download_url": 500, "qwk_upload_url": 500}


def check_network(data):
    """The web form's limits. Returns an error message, or None."""
    if not (data.get("name") or "").strip():
        return "Name is required."
    for key, limit in _NETWORK_LIMITS.items():
        if len(data.get(key) or "") > limit:
            label = next(f["label"] for f in NETWORK_FIELDS if f["key"] == key)
            return f"{label}: at most {limit} characters."
    for key, lo, hi in (("binkp_port", 1, 65535), ("qwk_port", 1, 65535),
                        ("poll_interval_minutes", 1, 10080)):
        v = data.get(key)
        if v is not None and not lo <= v <= hi:
            return f"{key.replace('_', ' ')} must be {lo} to {hi}."
    if data.get("ftn_domain"):
        data["ftn_domain"] = data["ftn_domain"].strip().lower()
    return None


NETWORK_COLUMNS = [
    ("Name", 22, lambda n: n.name),
    ("Type", 6, lambda n: n.network_type),
    ("Our Address", 16, lambda n: n.our_address or ""),
    ("Hub Address", 16, lambda n: n.hub_address or ""),
    ("Active", 6, lambda n: "Yes" if n.is_active else "No"),
]

AREA_FIELDS = [
    {"key": "tag", "label": "Tag", "kind": "text"},
    {"key": "name", "label": "Name", "kind": "text"},
    {"key": "description", "label": "Description", "kind": "text_nullable"},
    {"key": "category", "label": "Category", "kind": "text_nullable"},
    {"key": "order", "label": "Sort Order", "kind": "int"},
    {"key": "min_access_level", "label": "Min Access Level", "kind": "int"},
    {"key": "is_sysop_only", "label": "Sysop Only", "kind": "bool"},
    {"key": "is_active", "label": "Active", "kind": "bool"},
    {"key": "is_subscribed", "label": "Subscribed (receive from upstream)", "kind": "bool"},
    {"key": "require_real_name", "label": "Require Real Name", "kind": "bool"},
    {"key": "jam_export_enabled", "label": "Export to JAM message base", "kind": "bool"},
]

AREA_NEW_DEFAULTS = {
    "tag": "", "name": "", "description": None, "category": None, "order": 0,
    "min_access_level": 10, "is_sysop_only": False, "is_active": True,
    "is_subscribed": True, "require_real_name": False, "jam_export_enabled": False,
}

AREA_COLUMNS = [
    ("Order", 6, lambda a: a.order),
    ("Tag", 20, lambda a: a.tag),
    ("Name", 24, lambda a: a.name),
    ("MinLvl", 7, lambda a: a.min_access_level),
    ("Active", 6, lambda a: "Yes" if a.is_active else "No"),
]


def list_networks():
    return EchomailNetwork.query.order_by(EchomailNetwork.name).all()


def values_from_network(n):
    return {f["key"]: getattr(n, f["key"]) for f in NETWORK_FIELDS}


def create_network(data):
    n = EchomailNetwork(**data)
    db.session.add(n)
    db.session.commit()
    return n


def update_network(n, data):
    for k, v in data.items():
        setattr(n, k, v)
    db.session.commit()


def delete_network(n):
    db.session.delete(n)
    db.session.commit()


def list_areas(network):
    return EchoArea.query.filter_by(network_id=network.id).order_by(EchoArea.order, EchoArea.name).all()


def values_from_area(a):
    return {f["key"]: getattr(a, f["key"]) for f in AREA_FIELDS}


def create_area(network, data):
    a = EchoArea(network_id=network.id, **data)
    db.session.add(a)
    db.session.commit()
    return a


def update_area(a, data):
    for k, v in data.items():
        setattr(a, k, v)
    db.session.commit()


def delete_area(a):
    db.session.delete(a)
    db.session.commit()


def reorder_area(network, a, direction):
    ordered = list_areas(network)
    idx = ordered.index(a)
    new_idx = idx + direction
    if 0 <= new_idx < len(ordered):
        other = ordered[new_idx]
        a.order, other.order = other.order, a.order
        db.session.commit()


def _add_network(stdscr):
    data = ui.run_form(stdscr, "New Network", NETWORK_FIELDS, dict(NETWORK_NEW_DEFAULTS), help_lines=NETWORK_HELP)
    if data is None:
        return
    problem = check_network(data)
    if problem:
        ui.show_message(stdscr, problem, error=True)
        return
    try:
        create_network(data)
    except IntegrityError:
        db.session.rollback()
        ui.show_message(stdscr, "Could not create network (constraint violation).", error=True)


def _edit_network_settings(stdscr, n):
    data = ui.run_form(stdscr, f"Network Settings: {n.name}", NETWORK_FIELDS, values_from_network(n), help_lines=NETWORK_HELP)
    if data is None:
        return
    problem = check_network(data)
    if problem:
        ui.show_message(stdscr, problem, error=True)
        return
    try:
        update_network(n, data)
    except IntegrityError:
        db.session.rollback()
        ui.show_message(stdscr, "Could not save (constraint violation).", error=True)


def _delete_network(stdscr, n):
    area_count = EchoArea.query.filter_by(network_id=n.id).count()
    warn = f"\nWARNING: this deletes {area_count} echo area(s) and all their messages too." if area_count else ""
    if ui.confirm(stdscr, f"Delete network '{n.name}'?{warn}"):
        delete_network(n)


def _add_area(network):
    def _cb(stdscr):
        data = ui.run_form(stdscr, f"New Area in {network.name}", AREA_FIELDS, dict(AREA_NEW_DEFAULTS))
        if data is None:
            return
        if not data.get("tag") or not data.get("name"):
            ui.show_message(stdscr, "Tag and Name are required.", error=True)
            return
        try:
            create_area(network, data)
        except IntegrityError:
            db.session.rollback()
            ui.show_message(stdscr, "Could not create area (duplicate tag?).", error=True)
    return _cb


def _edit_area(stdscr, a):
    data = ui.run_form(stdscr, f"Edit Area: {a.tag}", AREA_FIELDS, values_from_area(a))
    if data is None:
        return
    try:
        update_area(a, data)
    except IntegrityError:
        db.session.rollback()
        ui.show_message(stdscr, "Could not save (duplicate tag?).", error=True)


def _delete_area(stdscr, a):
    msg_count = a.messages.count()
    warn = f"\nWARNING: this deletes {msg_count} message(s) in this area too." if msg_count else ""
    if ui.confirm(stdscr, f"Delete area '{a.tag}'?{warn}"):
        delete_area(a)


def _guard(stdscr, fn, *a, **k):
    try:
        return fn(*a, **k)
    except eo.EchomailOpError as exc:
        db.session.rollback()
        ui.show_message(stdscr, str(exc), error=True)
        return None


def _when(dt):
    return dt.strftime("%Y-%m-%d %H:%M") if dt else ""


def _queued(stdscr, nm_id, what):
    if nm_id:
        ui.show_message(stdscr, f"Queued {what} (netmail #{nm_id}). The next poll delivers it.")
    else:
        ui.show_message(stdscr, f"Could not queue {what}: the network needs a hub address "
                                "and a BinkP or AreaFix password.", error=True)


BULK_CHOICES = [
    ("set_active", "Set active"), ("set_inactive", "Set inactive"),
    ("set_subscribed", "Mark subscribed (local only)"),
    ("set_unsubscribed", "Mark unsubscribed (local only)"),
    ("set_active_subscribed", "Set active + subscribed"),
    ("set_sysop_only", "Set sysop-only"), ("clear_sysop_only", "Clear sysop-only"),
    ("set_access_level", "Set minimum access level..."), ("delete", "Delete areas"),
]


def areas_matching(network, pattern):
    """Areas of a network whose tag matches a shell-style pattern (* ?)."""
    pattern = (pattern or "*").strip().upper() or "*"
    return [a for a in list_areas(network) if fnmatch.fnmatchcase(a.tag.upper(), pattern)]


def _bulk(stdscr, n):
    pattern = ui.prompt_text(stdscr, "Areas whose tag matches (e.g. FSX_* or * for all):", "*")
    if pattern is None:
        return
    areas = areas_matching(n, pattern)
    if not areas:
        ui.show_message(stdscr, "No areas match.", error=True)
        return
    action = ui.run_menu(stdscr, f"Apply to {len(areas)} area(s) matching {pattern}", BULK_CHOICES)
    if action is None:
        return
    level = None
    if action == "set_access_level":
        v = ui.prompt_text(stdscr, "Minimum access level:", "10")
        if not v or not v.strip().isdigit():
            return
        level = int(v)
    label = dict(BULK_CHOICES)[action]
    if ui.confirm(stdscr, f"{label}: {len(areas)} area(s)?"):
        _guard(stdscr, eo.bulk_update_areas, areas, action, level)


def _manage_areas(stdscr, n):
    def _reorder_cb(stdscr, a, direction):
        reorder_area(n, a, direction)

    def _toggle_sub(s, a):
        a.is_subscribed = not a.is_subscribed
        db.session.commit()

    def _rescan(s, a):
        if ui.confirm(s, f"Ask the hub to resend the {a.tag} backlog (%RESCAN)?"):
            result = _guard(s, eo.rescan, n, a)
            if result is not None:
                _queued(s, result[1], f"%RESCAN {a.tag}")

    ui.run_list(
        stdscr, f"Echo Areas: {n.name}", AREA_COLUMNS + [
            ("Sub", 4, lambda a: "yes" if a.is_subscribed else "")],
        lambda: list_areas(n),
        on_add=_add_area(n), on_edit=_edit_area, on_delete=_delete_area,
        on_reorder=_reorder_cb,
        extra_actions={"u": ("SubscribeToggle", _toggle_sub), "r": ("Rescan", _rescan)},
        list_actions={"b": ("Bulk", lambda s: _bulk(s, n))},
    )


def _import_echolist(stdscr, n):
    path = ui.prompt_text(stdscr, "Echolist / backbone file to import (path on this machine):")
    if not path:
        return
    try:
        with open(path.strip(), "rb") as f:
            text = eo.decode_backbone(f.read())
    except OSError as exc:
        ui.show_message(stdscr, f"Could not read it: {exc}", error=True)
        return
    sub = ui.confirm(stdscr, "Mark the imported areas subscribed?")
    result = _guard(stdscr, eo.import_echolist, n, text, sub)
    if result:
        ui.show_message(stdscr, f"Imported {result[0]} areas, skipped {result[1]} duplicates.")


def _qwk_quick_add(stdscr, n):
    text = ui.edit_text_block(stdscr, f"QWK areas for {n.name}: one '<conference number> <name>' per line")
    if text:
        r = _guard(stdscr, eo.qwk_quick_add, n, text)
        if r:
            ui.show_message(stdscr, f"QWK areas: added {r[0]}, updated {r[1]}, skipped {r[2]}.")


def _network_menu(stdscr, n):
    app = current_app._get_current_object()
    while True:
        items = [("areas", "Echo areas"), ("settings", "Network settings"),
                 ("poll", "Poll now"), ("test", "Test connection"),
                 ("import", "Import areas from an echolist/backbone file")]
        if n.network_type == "binkp":
            items += [("areafix", "AreaFix: add/drop areas at the hub (+TAG / -TAG)"),
                      ("custom", "AreaFix/FileFix: send custom commands"),
                      ("suball", "Subscribe to every known area (asks the hub)"),
                      ("unsuball", "Unsubscribe from every area (asks the hub)"),
                      ("rescanall", "Rescan every subscribed area")]
        else:
            items.append(("quickadd", "Add QWK conferences by number"))
        choice = ui.run_menu(stdscr, f"Network: {n.name} ({n.network_type})", items)
        if choice is None:
            return
        if choice == "areas":
            _manage_areas(stdscr, n)
        elif choice == "settings":
            _edit_network_settings(stdscr, n)
        elif choice == "poll":
            ui.show_notice(stdscr, f"Polling {n.name}...")
            try:
                eo.poll_network(app, n)
                ui.show_message(stdscr, "Poll finished -- see Echomail Hub > Echomail Poll Log.")
            except Exception as exc:   # the poller reports its own failures in the log
                ui.show_message(stdscr, f"Poll error: {exc}", error=True)
        elif choice == "test":
            ui.show_notice(stdscr, f"Testing the connection to {n.name}...")
            ok, msg = eo.test_network_connection(n)
            ui.show_message(stdscr, msg.replace("  ;  ", "\n"), error=not ok)
        elif choice == "import":
            _import_echolist(stdscr, n)
        elif choice == "quickadd":
            _qwk_quick_add(stdscr, n)
        elif choice == "areafix":
            plus = ui.prompt_text(stdscr, "Tags to ADD (space or comma separated, blank = none):")
            if plus is None:
                continue
            minus = ui.prompt_text(stdscr, "Tags to DROP (blank = none):")
            if minus is None:
                continue
            nm_id = _guard(stdscr, eo.areafix_request, n, plus, minus)
            if nm_id is not None or (plus or minus):
                _queued(stdscr, nm_id, "the AreaFix request")
        elif choice == "custom":
            robot = ui.run_menu(stdscr, "Send to which robot?", [("AreaFix", "AreaFix"),
                                                                 ("FileFix", "FileFix")])
            if robot:
                body = ui.edit_text_block(stdscr, f"{robot} commands, one per line (e.g. %LIST, +TAG)")
                if body:
                    nm = _guard(stdscr, eo.custom_areafix, n, body, robot)
                    if nm is not None:
                        ui.show_message(stdscr, f"Queued {robot} netmail #{nm.id} to {n.hub_address}.")
        elif choice in ("suball", "unsuball"):
            verb = "Subscribe to" if choice == "suball" else "Unsubscribe from"
            if ui.confirm(stdscr, f"{verb} every area of {n.name}, and tell the hub?"):
                r = _guard(stdscr, eo.subscribe_all if choice == "suball" else eo.unsubscribe_all, n)
                if r is not None:
                    _queued(stdscr, r[1], f"AreaFix for {r[0]} area(s)")
        elif choice == "rescanall":
            if ui.confirm(stdscr, "Ask the hub to resend every subscribed area's backlog?"):
                r = _guard(stdscr, eo.rescan, n)
                if r is not None:
                    _queued(stdscr, r[1], f"%RESCAN for {r[0]} area(s)")


def _run_networks(stdscr):
    ui.run_list(
        stdscr, "Echomail Networks (Enter = network menu)", NETWORK_COLUMNS, list_networks,
        on_add=_add_network, on_edit=_network_menu, on_delete=_delete_network,
        extra_actions={"s": ("Settings", _edit_network_settings)},
    )


def _bad_areas(stdscr):
    def _net(r):
        n = db.session.get(EchomailNetwork, r.network_id)
        return n.name if n else "?"

    def _subscribe(s, r):
        if ui.confirm(s, f"Subscribe to {r.tag} and ask the hub for it?"):
            tag, nm_id = eo.subscribe_bad_area(r)
            ui.show_message(s, f'Subscribed to "{tag}".'
                            + (" AreaFix netmail queued for the hub." if nm_id else ""))

    def _dismiss(s, r):
        db.session.delete(r)
        db.session.commit()

    def _clear(s):
        if ui.confirm(s, "Clear every bad-area entry?"):
            from anetbbs.models import BadAreaLog
            BadAreaLog.query.delete()
            db.session.commit()
    ui.run_list(stdscr, "Bad Areas (mail received for areas we don't carry)",
                [("Tag", 26, lambda r: r.tag), ("Network", 16, _net),
                 ("Seen", 6, lambda r: getattr(r, "count", "") or ""),
                 ("Last seen", 16, lambda r: _when(r.last_seen_at))],
                eo.bad_areas, on_delete=_dismiss,
                extra_actions={"p": ("Subscribe", _subscribe)},
                list_actions={"c": ("ClearAll", _clear)}, empty_hint="(no unknown areas seen)")


def _find_user(stdscr, prompt):
    name = ui.prompt_text(stdscr, prompt)
    if not name:
        return None
    u = User.query.filter(db.func.lower(User.username) == name.strip().lower()).first()
    if u is None:
        ui.show_message(stdscr, "No account with that exact username.", error=True)
    return u


def _unclaimed(stdscr):
    def _view(s, m):
        ui.show_message(s, f"From {m.from_name} ({m.from_address}) to {m.to_name} ({m.to_address})\n"
                           f"{_when(m.received_at)}  Subject: {m.subject or ''}\n\n"
                           + (m.body or "")[:900])

    def _assign(s, m):
        u = _find_user(s, "Give this netmail to which user (exact username)?")
        if u is not None:
            eo.assign_netmail(m, u, "sysop (terminal)")

    def _clear(s):
        if ui.confirm(s, "Delete every unclaimed netmail?"):
            ui.show_message(s, f"Cleared {eo.clear_unclaimed_netmail()} message(s).")
    ui.run_list(stdscr, "Unclaimed Netmail (no local user matched)",
                [("Received", 16, lambda m: _when(m.received_at)), ("From", 18, lambda m: m.from_name or ""),
                 ("To", 18, lambda m: m.to_name or ""), ("Subject", 26, lambda m: m.subject or "")],
                eo.unclaimed_netmail, on_edit=_view,
                extra_actions={"g": ("GiveToUser", _assign)},
                list_actions={"c": ("ClearAll", _clear)}, empty_hint="(nothing unclaimed)")


def _ownership(stdscr):
    def _who(u):
        return u.username if u else ""

    def _act(s, row):
        r = row["review"]
        lines = [f"{r.message_kind} message #{r.message_id}, {r.party} side", row["reason"]]
        if row["prefill"]:
            lines.append(f"Previously linked to: {row['prefill'].username}")
        if row["holder"]:
            lines.append(f"Name matches: {row['holder'].username} (not pre-filled)")
        ui.show_message(s, "\n".join(lines))
        action = ui.run_menu(s, "Owner of this message", [
            ("assign", "Assign to a user (exact username)"),
            ("clear", "Clear the owner (admins only can read it)"),
            ("dismiss", "Leave as admin-only and close the review")])
        if action is None:
            return
        username = None
        if action == "assign":
            username = ui.prompt_text(s, "Exact username:", row["prefill"].username if row["prefill"] else "")
            if not username:
                return
        if action in ("assign", "clear") and not ui.confirm(s, "Change who owns this message?"):
            return
        _guard(s, eo.set_message_owner, r.message_kind, r.message_id, r.party, action,
               "sysop (terminal)", username)
    ui.run_list(stdscr, "Private Message Owners to Review",
                [("Kind", 8, lambda x: x["review"].message_kind), ("Msg", 7, lambda x: x["review"].message_id),
                 ("Side", 5, lambda x: x["review"].party), ("Reason", 44, lambda x: x["reason"]),
                 ("Suggest", 14, lambda x: _who(x["prefill"]))],
                eo.ownership_reviews, on_edit=_act, empty_hint="(nothing to review)")


def _akas(stdscr):
    user = _find_user(stdscr, "Manage the FTN AKAs of which account (exact username)?")
    if user is None:
        return

    def _add(s):
        addr = ui.prompt_text(s, "FTN address (zone:net/node[.point]):")
        if not addr:
            return
        domain = ui.prompt_text(s, "Domain:", "fidonet")
        if domain is not None:
            _guard(s, eo.add_aka, user, addr, domain)

    def _delete(s, a):
        if ui.confirm(s, f"Delete AKA {a.address}?"):
            db.session.delete(a)
            db.session.commit()
    ui.run_list(stdscr, f"FTN AKAs of {user.username}",
                [("Address", 24, lambda a: a.address), ("Domain", 14, lambda a: a.domain or ""),
                 ("Primary", 8, lambda a: "yes" if a.is_primary else "")],
                lambda: eo.list_akas(user), on_add=_add, on_delete=_delete,
                extra_actions={"p": ("MakePrimary", lambda s, a: eo.set_primary_aka(a))})


def _freqs(stdscr):
    def _add(s):
        fields = [{"key": "target", "label": "Peer FTN address (e.g. 1:234/567)", "kind": "text"},
                  {"key": "pattern", "label": "Filename or wildcard (no path)", "kind": "text"},
                  {"key": "password", "label": "Password (only if the peer needs one)", "kind": "text_nullable"}]
        data = ui.run_form(s, "New File Request (FREQ)", fields,
                           {"target": "", "pattern": "", "password": None},
                           help_lines=["Sent on the next session with that peer."])
        if data is not None:
            admin = User.query.filter_by(is_admin=True, is_active=True).order_by(User.id).first()
            _guard(s, eo.add_freq, data["target"], data["pattern"], data["password"], admin)

    def _delete(s, r):
        if ui.confirm(s, f"Remove the request for {r.filename_pattern}?"):
            db.session.delete(r)
            db.session.commit()
    ui.run_list(stdscr, "Outbound File Requests (WaZOO FREQ)",
                [("Queued", 16, lambda r: _when(r.created_at)), ("Peer", 18, lambda r: r.target_address),
                 ("File", 24, lambda r: r.filename_pattern), ("Status", 9, lambda r: r.status or "")],
                eo.list_freqs, on_add=_add, on_delete=_delete)


SCREENS = [
    ("networks", "Networks & Areas", _run_networks),
    ("bad", "Bad Areas", _bad_areas),
    ("unclaimed", "Unclaimed Netmail", _unclaimed),
    ("ownership", "Private Message Owners to Review", _ownership),
    ("akas", "FTN AKAs", _akas),
    ("freq", "File Requests (FREQ)", _freqs),
]


def run(stdscr):
    items = [(key, label) for key, label, _fn in SCREENS]
    screens = {key: fn for key, _label, fn in SCREENS}
    while True:
        choice = ui.run_menu(stdscr, "Echomail", items)
        if choice is None:
            return
        screens[choice](stdscr)
