"""Echomail Hub management for anetbbs-cfg: hub identities, downstream
BinkP and QWK nodes (subscriptions, catch-up, polling, hold queue),
network join requests and the join form, and nodelist generation.

These are the web admin's Echomail Hub pages, and like those pages they
only apply when this install is a hub (REGISTRY_MODE_ENABLED=true). The
rules live in anetbbs/core/hub_ops.py, shared with the web admin.
"""
from flask import current_app

from anetbbs.cfg import ui
from anetbbs.core import hub_ops as ho
from anetbbs.models import (db, BinkPNode, QWKNode, EchoArea, EchomailNetwork, FileArea,
                            HubIdentity, NetworkJoinConfig, BinkPHoldQueue)

REVIEWER_LABEL = "sysop (terminal)"
NONE = "(none)"


def hub_mode():
    return bool(current_app.config.get("REGISTRY_MODE_ENABLED"))


def _when(dt):
    return dt.strftime("%Y-%m-%d %H:%M") if dt else ""


def _guard(stdscr, fn, *a, **k):
    try:
        return fn(*a, **k)
    except ho.HubOpError as exc:
        db.session.rollback()
        ui.show_message(stdscr, str(exc), error=True)
        return None


def _pick(stdscr, title, rows, label):
    """Choose one row from a scrolling menu; None if cancelled or empty."""
    if not rows:
        ui.show_message(stdscr, "There is nothing to choose from.", error=True)
        return None
    by_id = {str(i): r for i, r in enumerate(rows)}
    key = ui.run_menu(stdscr, title, [(k, label(r)) for k, r in by_id.items()])
    return by_id.get(key)


def _pick_networks(stdscr, network_type):
    """Tick one or more networks of a type; returns their ids (or [])."""
    nets = (EchomailNetwork.query.filter_by(is_active=True, network_type=network_type)
            .order_by(EchomailNetwork.name).all())
    chosen = set()
    while True:
        items = [(str(n.id), f"[{'x' if n.id in chosen else ' '}] {n.name}") for n in nets]
        items.append(("go", "-- Subscribe to every area of the ticked networks --"))
        key = ui.run_menu(stdscr, f"Pick {network_type} network(s) (Enter ticks)", items)
        if key is None:
            return []
        if key == "go":
            return sorted(chosen)
        chosen ^= {int(key)}


def _identity_choices():
    return [NONE] + [i.name for i in HubIdentity.query.filter_by(is_active=True)
                     .order_by(HubIdentity.name).all()]


def _identity_id(name):
    if not name or name == NONE:
        return None
    row = HubIdentity.query.filter_by(name=name).first()
    return row.id if row else None


def _identity_name(identity_id):
    row = db.session.get(HubIdentity, identity_id) if identity_id else None
    return row.name if row else NONE


# ---------------------------------------------------------------- identities

IDENTITY_FIELDS = [
    {"key": "name", "label": "Name", "kind": "text"},
    {"key": "slug", "label": "URL slug (a-z, 0-9, -)", "kind": "text"},
    {"key": "qwk_hub_id", "label": "QWK hub ID (e.g. ANET)", "kind": "text_nullable"},
    {"key": "binkp_zone", "label": "BinkP zone", "kind": "int_nullable"},
    {"key": "binkp_net", "label": "BinkP net", "kind": "int_nullable"},
    {"key": "binkp_hub_node", "label": "BinkP hub node #", "kind": "int"},
    {"key": "binkp_domain", "label": "FTN domain (e.g. anet)", "kind": "text_nullable"},
    {"key": "nodelist_sysop", "label": "Nodelist sysop name", "kind": "text_nullable"},
    {"key": "nodelist_location", "label": "Nodelist location", "kind": "text_nullable"},
    {"key": "nodelist_phone", "label": "Nodelist phone", "kind": "text_nullable"},
    {"key": "nodelist_speed", "label": "Nodelist speed", "kind": "int"},
    {"key": "is_active", "label": "Active", "kind": "bool"},
    {"key": "is_default", "label": "Default identity", "kind": "bool"},
]


def _identities(stdscr):
    def _vals(i):
        return {f["key"]: getattr(i, f["key"]) for f in IDENTITY_FIELDS}

    def _add(s):
        data = ui.run_form(s, "New Hub Identity", IDENTITY_FIELDS,
                           {"name": "", "slug": "", "qwk_hub_id": None, "binkp_zone": None,
                            "binkp_net": None, "binkp_hub_node": 1, "binkp_domain": None,
                            "nodelist_sysop": None, "nodelist_location": None,
                            "nodelist_phone": None, "nodelist_speed": 115200,
                            "is_active": False, "is_default": False},
                           help_lines=["Starts inactive: turn it on once zone:net and the QWK hub ID are right."])
        if data is not None:
            _guard(s, ho.save_identity, data)

    def _edit(s, i):
        data = ui.run_form(s, f"Edit Hub Identity: {i.name}", IDENTITY_FIELDS, _vals(i))
        if data is not None:
            _guard(s, ho.save_identity, data, i)

    def _delete(s, i):
        if ui.confirm(s, f"Delete hub identity {i.name!r}?"):
            _guard(s, ho.delete_identity, i)

    def _default(s, i):
        ho.set_default_identity(i)
    ui.run_list(stdscr, "Hub Identities",
                [("Name", 20, lambda i: i.name), ("Slug", 12, lambda i: i.slug),
                 ("Zone:Net", 10, lambda i: f"{i.binkp_zone or '?'}:{i.binkp_net or '?'}"),
                 ("QWK ID", 8, lambda i: i.qwk_hub_id or ""),
                 ("Default", 8, lambda i: "yes" if i.is_default else ""),
                 ("Active", 6, lambda i: "yes" if i.is_active else "no")],
                lambda: HubIdentity.query.order_by(HubIdentity.name).all(),
                on_add=_add, on_edit=_edit, on_delete=_delete,
                extra_actions={"f": ("MakeDefault", _default)})


# ---------------------------------------------------------------- BinkP nodes

def binkp_fields():
    nets = [NONE] + [n.name for n in EchomailNetwork.query.filter_by(network_type="binkp")
                     .order_by(EchomailNetwork.name).all()]
    return [
        {"key": "name", "label": "Friendly name", "kind": "text"},
        {"key": "ftn_address", "label": "FTN address (e.g. 1:337/100)", "kind": "text"},
        {"key": "password", "label": "Session password (blank = keep)", "kind": "text_nullable"},
        {"key": "sysop", "label": "Sysop name", "kind": "text_nullable"},
        {"key": "system_name", "label": "System name", "kind": "text_nullable"},
        {"key": "location", "label": "Location", "kind": "text_nullable"},
        {"key": "email", "label": "Sysop email", "kind": "text_nullable"},
        {"key": "phone", "label": "Phone (nodelist)", "kind": "text_nullable"},
        {"key": "baud", "label": "Baud (nodelist)", "kind": "int"},
        {"key": "is_active", "label": "Active", "kind": "bool"},
        {"key": "identity", "label": "Hub identity", "kind": "choice", "choices": _identity_choices()},
        {"key": "network", "label": "BinkP network (blank = auto)", "kind": "choice", "choices": nets},
        {"key": "binkp_host", "label": "BinkP host (for Poll Now)", "kind": "text_nullable"},
        {"key": "binkp_port", "label": "BinkP port", "kind": "int"},
        {"key": "binkp_tls", "label": "Use TLS when polling", "kind": "bool"},
        {"key": "compress_outbound", "label": "Compress outbound bundles", "kind": "bool"},
        {"key": "poll_interval_minutes", "label": "Auto-poll minutes (blank = manual)", "kind": "int_nullable"},
        {"key": "notes", "label": "Notes", "kind": "text_nullable"},
    ]


def binkp_values(node=None):
    if node is None:
        default = ho.resolve_identity()
        return {"name": "", "ftn_address": "", "password": None, "sysop": None,
                "system_name": None, "location": None, "email": None, "phone": None,
                "baud": 115200, "is_active": True,
                "identity": default.name if default else NONE, "network": NONE,
                "binkp_host": None, "binkp_port": 24554, "binkp_tls": False,
                "compress_outbound": False, "poll_interval_minutes": None, "notes": None}
    v = {f["key"]: getattr(node, f["key"], None) for f in binkp_fields()
         if f["key"] not in ("password", "identity", "network")}
    v["password"] = None
    v["identity"] = _identity_name(node.hub_identity_id)
    net = db.session.get(EchomailNetwork, node.network_id) if node.network_id else None
    v["network"] = net.name if net else NONE
    return v


def binkp_from_form(data):
    data = dict(data)
    data["hub_identity_id"] = _identity_id(data.pop("identity", None))
    name = data.pop("network", None)
    net = (EchomailNetwork.query.filter_by(name=name, network_type="binkp").first()
           if name and name != NONE else None)
    data["network_id"] = net.id if net else None
    return data


def _echo_subscriptions(stdscr, node):
    def _add(s):
        areas = (EchoArea.query.join(EchomailNetwork, EchoArea.network_id == EchomailNetwork.id)
                 .filter(EchoArea.is_active == True)  # noqa: E712
                 .order_by(EchomailNetwork.name, EchoArea.tag).all())
        area = _pick(s, f"Subscribe {node.ftn_address} to...", areas,
                     lambda a: f"{a.network.name:<16} {a.tag}")
        if area is not None:
            _guard(s, ho.subscribe_echo, node, area)

    def _remove(s, a):
        if ui.confirm(s, f"Unsubscribe {node.ftn_address} from {a.tag}?"):
            ho.unsubscribe_echo(node, a)

    def _catchup(s, a):
        if ui.confirm(s, f"Queue every existing {a.tag} message for {node.ftn_address}?"):
            ui.show_message(s, f"Queued {ho.catch_up(node, a)} message(s).")

    def _all(s):
        ids = _pick_networks(s, "binkp")
        if ids:
            n = _guard(s, ho.subscribe_all_echo, node, ids)
            if n is not None:
                ui.show_message(s, f"Subscribed to {n} more area(s).")
    ui.run_list(stdscr, f"Echo areas sent to {node.ftn_address}",
                [("Network", 16, lambda a: a.network.name if a.network else ""),
                 ("Tag", 30, lambda a: a.tag)],
                lambda: ho.node_echo_areas(node), on_add=_add, on_delete=_remove,
                extra_actions={"c": ("CatchUp", _catchup)},
                list_actions={"l": ("AllOfNetwork", _all)})


def _file_subscriptions(stdscr, node):
    from anetbbs.models import FileEchoSubscription

    def _rows():
        ids = [s.file_area_id for s in
               FileEchoSubscription.query.filter_by(peer_address=node.ftn_address).all()]
        return (FileArea.query.filter(FileArea.id.in_(ids)).order_by(FileArea.tag).all()
                if ids else [])

    def _add(s):
        area = _pick(s, f"Send file area to {node.ftn_address}...",
                     FileArea.query.filter_by(is_active=True).order_by(FileArea.tag).all(),
                     lambda a: a.tag)
        if area is not None:
            ho.subscribe_file(node, area)

    def _remove(s, a):
        if ui.confirm(s, f"Stop sending {a.tag} to {node.ftn_address}?"):
            ho.unsubscribe_file(node, a)

    def _all(s):
        ui.show_message(s, f"Subscribed to {ho.subscribe_all_files(node)} more file area(s).")
    ui.run_list(stdscr, f"File areas sent to {node.ftn_address}",
                [("Tag", 30, lambda a: a.tag), ("Name", 30, lambda a: a.name or "")],
                _rows, on_add=_add, on_delete=_remove,
                list_actions={"l": ("AllFileAreas", _all)})


def _hold_queue_list(stdscr, node=None):
    status = ["pending"]

    def _cycle(s):
        order = ["pending", "sent", "failed", "all"]
        status[0] = order[(order.index(status[0]) + 1) % len(order)]

    def _view(s, e):
        ui.show_message(s, "\n".join(f"{k}: {getattr(e, k, '')}" for k in
                                     ("id", "status", "queued_at", "sent_at", "message_id")
                                     if hasattr(e, k)))
    title = "Hold Queue" + (f": {node.ftn_address}" if node else "")
    ui.run_list(stdscr, lambda: f"{title}  [{status[0]}]",
                [("Queued", 16, lambda e: _when(e.queued_at)),
                 ("Node", 18, lambda e: e.node.ftn_address if getattr(e, "node", None) else str(e.node_id)),
                 ("Status", 8, lambda e: e.status)],
                lambda: ho.hold_queue(status[0], node), on_edit=_view,
                list_actions={"s": ("Status", _cycle)}, empty_hint="(empty -- S changes status)")


def _binkp_node_menu(stdscr, node):
    while True:
        pending = BinkPHoldQueue.query.filter_by(node_id=node.id, status="pending").count()
        choice = ui.run_menu(stdscr, f"BinkP node {node.ftn_address} ({node.name})", [
            ("edit", "Edit node"),
            ("echo", "Echo area subscriptions"),
            ("files", "File area subscriptions"),
            ("poll", "Poll now (dial out and send)"),
            ("hold", f"Hold queue ({pending} pending)"),
            ("flush", "Flush pending hold queue"),
        ])
        if choice is None:
            return
        if choice == "edit":
            data = ui.run_form(stdscr, f"Edit BinkP Node: {node.ftn_address}", binkp_fields(),
                               binkp_values(node))
            if data is not None:
                _guard(stdscr, ho.save_binkp_node, binkp_from_form(data), node)
        elif choice == "echo":
            _echo_subscriptions(stdscr, node)
        elif choice == "files":
            _file_subscriptions(stdscr, node)
        elif choice == "poll":
            if ui.confirm(stdscr, f"Dial out to {node.binkp_host or '(no host)'} now?"):
                ui.show_notice(stdscr, f"Polling {node.ftn_address}...")
                if _guard(stdscr, ho.poll_binkp_node, current_app._get_current_object(), node) is not None:
                    ui.show_message(stdscr, "Poll finished -- see the Echomail Poll Log for the result.")
        elif choice == "hold":
            _hold_queue_list(stdscr, node)
        elif choice == "flush":
            if ui.confirm(stdscr, f"Delete {pending} pending hold-queue entries for {node.ftn_address}?"):
                ui.show_message(stdscr, f"Flushed {ho.flush_hold_queue(node)} entries.")


def _binkp_nodes(stdscr):
    def _add(s):
        data = ui.run_form(s, "New BinkP Node", binkp_fields(), binkp_values())
        if data is not None:
            _guard(s, ho.save_binkp_node, binkp_from_form(data))

    def _delete(s, n):
        if ui.confirm(s, f"Delete node {n.ftn_address} and its subscriptions?"):
            db.session.delete(n)
            db.session.commit()
    ui.run_list(stdscr, "Downstream BinkP Nodes (Enter = node menu)",
                [("Address", 18, lambda n: n.ftn_address), ("Name", 22, lambda n: n.name),
                 ("Host", 22, lambda n: n.binkp_host or "(poll-in)"),
                 ("Active", 6, lambda n: "yes" if n.is_active else "no")],
                lambda: BinkPNode.query.order_by(BinkPNode.ftn_address).all(),
                on_add=_add, on_edit=_binkp_node_menu, on_delete=_delete)


# ---------------------------------------------------------------- QWK nodes

def qwk_fields():
    return [
        {"key": "packet_id", "label": "Packet ID (2-8 letters/digits)", "kind": "text"},
        {"key": "name", "label": "BBS name", "kind": "text"},
        {"key": "sysop", "label": "Sysop name", "kind": "text_nullable"},
        {"key": "email", "label": "Sysop email", "kind": "text_nullable"},
        {"key": "password", "label": "Download password (blank = keep)", "kind": "text_nullable"},
        {"key": "is_active", "label": "Active", "kind": "bool"},
        {"key": "identity", "label": "Hub identity", "kind": "choice", "choices": _identity_choices()},
        {"key": "notes", "label": "Notes", "kind": "text_nullable"},
    ]


def _qwk_values(node=None):
    if node is None:
        default = ho.resolve_identity()
        return {"packet_id": "", "name": "", "sysop": None, "email": None, "password": None,
                "is_active": True, "identity": default.name if default else NONE, "notes": None}
    return {"packet_id": node.packet_id, "name": node.name, "sysop": node.sysop,
            "email": node.email, "password": None, "is_active": bool(node.is_active),
            "identity": _identity_name(node.hub_identity_id), "notes": node.notes}


def _qwk_from_form(data):
    data = dict(data)
    data["hub_identity_id"] = _identity_id(data.pop("identity", None))
    return data


def _qwk_subscriptions(stdscr, node):
    log = current_app.logger

    def _add(s):
        areas = (EchoArea.query.join(EchomailNetwork, EchoArea.network_id == EchomailNetwork.id)
                 .filter(EchoArea.is_active == True)  # noqa: E712
                 .order_by(EchomailNetwork.name, EchoArea.tag).all())
        area = _pick(s, f"Subscribe {node.packet_id} to...", areas,
                     lambda a: f"{a.network.name:<16} {a.tag}")
        if area is not None:
            _guard(s, ho.qwk_subscribe, node, area, log)

    def _remove(s, sub):
        if ui.confirm(s, f"Unsubscribe {node.packet_id} from conference {sub.conf_number}?"):
            ho.qwk_unsubscribe(node, db.session.get(EchoArea, sub.echo_area_id))

    def _reset(s, sub):
        if ui.confirm(s, "Reset the high-water mark? The node gets every message again."):
            ho.qwk_reset_high_water(node, db.session.get(EchoArea, sub.echo_area_id))

    def _all(s):
        ids = _pick_networks(s, "qwk")
        if ids:
            n = _guard(s, ho.qwk_subscribe_all, node, ids, log)
            if n is not None:
                ui.show_message(s, f"Subscribed to {n} more area(s).")

    def _tag(sub):
        a = db.session.get(EchoArea, sub.echo_area_id)
        return a.tag if a else "?"
    ui.run_list(stdscr, f"Conferences sent to {node.packet_id}",
                [("Conf", 6, lambda x: x.conf_number), ("Area", 30, _tag),
                 ("Last sent id", 12, lambda x: x.last_message_id or "-")],
                lambda: ho.qwk_subscriptions(node), on_add=_add, on_delete=_remove,
                extra_actions={"r": ("ResetHWM", _reset)},
                list_actions={"l": ("AllOfNetwork", _all)})


def _qwk_nodes(stdscr):
    def _add(s):
        data = ui.run_form(s, "New QWK Node", qwk_fields(), _qwk_values())
        if data is not None:
            _guard(s, ho.save_qwk_node, _qwk_from_form(data))

    def _edit(s, n):
        choice = ui.run_menu(s, f"QWK node {n.packet_id} ({n.name})",
                             [("edit", "Edit node"), ("subs", "Conference subscriptions")])
        if choice == "edit":
            data = ui.run_form(s, f"Edit QWK Node: {n.packet_id}", qwk_fields(), _qwk_values(n))
            if data is not None:
                _guard(s, ho.save_qwk_node, _qwk_from_form(data), n)
        elif choice == "subs":
            _qwk_subscriptions(s, n)

    def _delete(s, n):
        if ui.confirm(s, f"Delete QWK node {n.packet_id}?"):
            db.session.delete(n)
            db.session.commit()
    ui.run_list(stdscr, "Downstream QWK Nodes (Enter = node menu)",
                [("Packet", 9, lambda n: n.packet_id), ("Name", 26, lambda n: n.name),
                 ("Sysop", 18, lambda n: n.sysop or ""),
                 ("Active", 6, lambda n: "yes" if n.is_active else "no")],
                lambda: QWKNode.query.order_by(QWKNode.packet_id).all(),
                on_add=_add, on_edit=_edit, on_delete=_delete)


# ---------------------------------------------------------------- join requests

def _join_requests(stdscr):
    status = ["pending"]

    def _cycle(s):
        status[0] = "reviewed" if status[0] == "pending" else "pending"

    def _detail(s, r):
        lines = [f"#{r.id}  {r.bbs_name}  ({r.status})", f"Sysop: {r.name} <{r.email}>",
                 f"Location: {r.location or ''}   Software: {r.bbs_software or ''} / {r.bbs_os or ''}",
                 f"Telnet: {r.telnet_address or ''}   Web: {r.website_url or ''}",
                 f"BinkP address asked: {r.binkp_ftn_address or '-'}   QWK packet ID: {r.qwk_packet_id or '-'}",
                 f"Received {_when(r.created_at)} from {r.ip_address or '?'}"]
        if r.status != "pending":
            lines.append(f"Reviewed {_when(r.reviewed_at)} by {r.reviewed_by or '?'}"
                         + (f": {r.deny_reason}" if r.deny_reason else ""))
        if r.email_error:
            lines.append(f"Last email error: {r.email_error}")
        if r.notes:
            lines += ["", r.notes[:500]]
        ui.show_message(s, "\n".join(lines))

    def _approve(s, r):
        if not ui.confirm(s, f"Approve {r.bbs_name}? Nodes and passwords are created now."):
            return
        result = _guard(s, ho.approve_join_request, r, REVIEWER_LABEL)
        if result is not None:
            ok, msg = result
            creds = []
            if r.generated_binkp_password:
                node = db.session.get(BinkPNode, r.binkp_node_id)
                creds.append(f"BinkP {node.ftn_address if node else '?'}  password {r.generated_binkp_password}")
            if r.generated_qwk_password:
                creds.append(f"QWK {r.qwk_packet_id.upper()}  password {r.generated_qwk_password}")
            ui.show_message(s, ("Approved! " if ok else "Approved, but ") + msg + "\n\n" + "\n".join(creds))

    def _deny(s, r):
        reason = ui.prompt_text(s, "Reason (emailed to the applicant, optional):")
        if reason is not None:
            _guard(s, ho.deny_join_request, r, reason, REVIEWER_LABEL)

    def _resend(s, r):
        if r.status != "approved":
            ui.show_message(s, "Can only resend credentials for an approved request.", error=True)
            return
        ok, msg = ho.send_join_approval_email(r)
        ui.show_message(s, msg, error=not ok)

    def _archive(s, r):
        name = ho.archive_join_request(current_app._get_current_object(), r, REVIEWER_LABEL)
        ui.show_message(s, f"Application archived to {name}.")
    ui.run_list(stdscr, lambda: f"Network Join Requests [{status[0]}]",
                [("Received", 16, lambda r: _when(r.created_at)), ("BBS", 22, lambda r: r.bbs_name),
                 ("Sysop", 16, lambda r: r.name), ("BinkP/QWK", 16,
                  lambda r: " ".join(x for x in ("BinkP" if r.binkp_ftn_address else "",
                                                 "QWK" if r.qwk_packet_id else "") if x)),
                 ("Status", 9, lambda r: r.status)],
                lambda: ho.join_requests(status[0]), on_edit=_detail,
                extra_actions={"p": ("Approve", _approve), "x": ("Deny", _deny),
                               "m": ("ResendEmail", _resend), "v": ("Archive", _archive)},
                list_actions={"s": ("Pending/Reviewed", _cycle)},
                empty_hint="(none -- S switches pending/reviewed)")


def _join_form(stdscr):
    identity = ho.resolve_identity()
    if HubIdentity.query.count() > 1:
        identity = _pick(stdscr, "Join form for which hub identity?",
                         HubIdentity.query.order_by(HubIdentity.name).all(), lambda i: i.name)
    if identity is None:
        return
    app = current_app._get_current_object()
    while True:
        cfg = NetworkJoinConfig.get(hub_identity_id=identity.id)
        choice = ui.run_menu(stdscr, f"Join Form: {identity.name} ({'ON' if cfg.enabled else 'off'})", [
            ("settings", "Settings (on/off, network name, zone:net)"),
            ("intro", "Intro text"),
            ("infopack", f"Install infopack .zip from a file ({cfg.infopack_original_filename or 'none'})"),
            ("rules", f"Rules text from infopack member ({cfg.rules_member_name or 'none'})"),
        ])
        if choice is None:
            return
        if choice == "settings":
            fields = [{"key": "enabled", "label": "Join form enabled", "kind": "bool"},
                      {"key": "network_name", "label": "Network name", "kind": "text_nullable"},
                      {"key": "binkp_zone", "label": "Number new nodes in zone (blank = identity's)", "kind": "int_nullable"},
                      {"key": "binkp_net", "label": "... and net", "kind": "int_nullable"}]
            data = ui.run_form(stdscr, "Join Form Settings", fields,
                               {"enabled": bool(cfg.enabled), "network_name": cfg.network_name,
                                "binkp_zone": cfg.binkp_zone, "binkp_net": cfg.binkp_net})
            if data is not None:
                ho.save_join_config(identity, data["enabled"], data["network_name"], cfg.intro_text,
                                    data["binkp_zone"], data["binkp_net"])
        elif choice == "intro":
            text = ui.edit_text_block(stdscr, "Join form intro text", cfg.intro_text or "")
            if text is not None:
                ho.save_join_config(identity, cfg.enabled, cfg.network_name, text,
                                    cfg.binkp_zone, cfg.binkp_net)
        elif choice == "infopack":
            path = ui.prompt_text(stdscr, "Path to the infopack .zip on this machine:")
            if path:
                result = _guard(stdscr, lambda: (ho.install_infopack(app, identity, path.strip()),))
                if result is not None:
                    picked = result[0]
                    ui.show_message(stdscr, f'Installed. Rules text: "{picked}".' if picked else
                                    "Installed, but it has no .txt files to use as rules text.")
        elif choice == "rules":
            from anetbbs.echomail.network_join import list_txt_members, join_dir_for_identity
            import os
            if not cfg.infopack_filename:
                ui.show_message(stdscr, "No infopack installed yet.", error=True)
                continue
            members = list_txt_members(os.path.join(join_dir_for_identity(app.config, identity),
                                                    cfg.infopack_filename))
            member = _pick(stdscr, "Use which file as the rules text?", members, lambda m: m)
            if member:
                _guard(stdscr, ho.pick_rules_member, app, identity, member)


def _generate_nodelist(stdscr):
    if not ui.confirm(stdscr, "Generate the nodelist now?", default_no=False):
        return
    ui.show_notice(stdscr, "Generating the nodelist...")
    result = _guard(stdscr, ho.generate_nodelist_now, current_app._get_current_object())
    if result is not None:
        ok, out = result
        ui.show_message(stdscr, ("Nodelist generated: " if ok else "Nodelist generation failed: ")
                        + (out or "")[:600], error=not ok)


SCREENS = [
    ("binkp", "Downstream BinkP Nodes", _binkp_nodes),
    ("qwk", "Downstream QWK Nodes", _qwk_nodes),
    ("hold", "Hold Queue (all nodes)", _hold_queue_list),
    ("joinreq", "Network Join Requests", _join_requests),
    ("joinform", "Join Form & Infopack", _join_form),
    ("identities", "Hub Identities", _identities),
    ("nodelist", "Generate Nodelist Now", _generate_nodelist),
]
