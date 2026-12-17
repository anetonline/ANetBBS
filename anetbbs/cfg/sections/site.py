"""Website & Directory section (anetbbs-cfg): themes, webhooks, RSS feeds,
the social-posting review queue, the BBS directory, dial-out
destinations, the connection test and, on the federation hub, the
registry of other ANetBBS systems. The rules live in
anetbbs/core/site_admin.py, shared with the web admin.

The registry and social-posting settings themselves (hub mode, probe
timings, Bluesky/Mastodon credentials) are .env settings: see
System / Network Settings.
"""
import json

from flask import current_app

from anetbbs.cfg import ui
from anetbbs.core import site_admin as sa
from anetbbs.models import db, Theme, Webhook, RssFeed, PeerBbs, DialoutDestination, Board


def _guard(stdscr, fn, *a, **k):
    try:
        return fn(*a, **k)
    except ValueError as exc:      # SiteAdminError, or a bad number
        db.session.rollback()
        ui.show_message(stdscr, str(exc), error=True)
        return None


def _when(dt):
    return dt.strftime("%Y-%m-%d %H:%M") if dt else ""


def _yes(v):
    return "yes" if v else ""


def _delete(label_fn):
    def _cb(stdscr, row):
        if ui.confirm(stdscr, f"Delete {label_fn(row)}?"):
            db.session.delete(row)
            db.session.commit()
    return _cb


def _toggle_active(stdscr, row):
    row.is_active = not row.is_active
    db.session.commit()


# ---------------------------------------------------------------- themes

THEME_FIELDS = [
    {"key": "name", "label": "Name (slug)", "kind": "text"},
    {"key": "display_name", "label": "Display name", "kind": "text"},
    {"key": "description", "label": "Description", "kind": "text_nullable"},
    {"key": "is_default", "label": "Default theme", "kind": "bool"},
    {"key": "is_active", "label": "Active", "kind": "bool"},
]


def _edit_theme(stdscr, theme):
    values = {"name": "", "display_name": "", "description": None, "is_default": False,
              "is_active": True}
    css = "{}"
    if theme is not None:
        values = {f["key"]: getattr(theme, f["key"]) for f in THEME_FIELDS}
        css = theme.css_variables or "{}"
        try:
            css = json.dumps(json.loads(css), indent=2)
        except ValueError:
            pass
    data = ui.run_form(stdscr, "Theme" if theme is None else f"Theme: {theme.name}",
                       THEME_FIELDS, values,
                       help_lines=["After saving you edit the CSS variables (JSON)."])
    if data is None:
        return
    text = ui.edit_text_block(stdscr, 'CSS variables as JSON, e.g. {"--bg": "#000"}', css)
    if text is None:
        return
    data["css_variables"] = text
    _guard(stdscr, sa.save_theme, theme, data)


def _themes(stdscr):
    ui.run_list(stdscr, "Web Themes",
                [("Name", 18, lambda t: t.name), ("Display name", 26, lambda t: t.display_name),
                 ("Default", 8, lambda t: _yes(t.is_default)), ("Active", 7, lambda t: _yes(t.is_active))],
                lambda: Theme.query.order_by(Theme.name).all(),
                on_add=lambda s: _edit_theme(s, None), on_edit=_edit_theme,
                on_delete=lambda s, t: ui.confirm(s, f"Delete theme {t.name}?") and _guard(s, sa.delete_theme, t),
                extra_actions={"t": ("ToggleActive", _toggle_active)})


# ---------------------------------------------------------------- webhooks

def _board_choices():
    return ["(all boards)"] + [b.name for b in Board.query.order_by(Board.name).all()]


def _edit_webhook(stdscr, hook):
    fields = [
        {"key": "name", "label": "Name", "kind": "text"},
        {"key": "url", "label": "URL (http/https, POSTed to)", "kind": "text"},
        {"key": "event", "label": "Event", "kind": "choice", "choices": sa.WEBHOOK_EVENTS},
        {"key": "board", "label": "Board (post event only)", "kind": "choice", "choices": _board_choices()},
        {"key": "template", "label": "Body template (blank = default JSON)", "kind": "text_nullable"},
        {"key": "secret", "label": "Signing secret (optional)", "kind": "text_nullable"},
        {"key": "is_active", "label": "Active", "kind": "bool"},
    ]
    values = {"name": "", "url": "", "event": "shout", "board": "(all boards)", "template": None,
              "secret": None, "is_active": True}
    if hook is not None:
        board = db.session.get(Board, hook.board_id) if hook.board_id else None
        values = {"name": hook.name, "url": hook.url, "event": hook.event,
                  "board": board.name if board else "(all boards)", "template": hook.template,
                  "secret": hook.secret, "is_active": hook.is_active}
    data = ui.run_form(stdscr, "Webhook", fields, values)
    if data is None:
        return
    board = Board.query.filter_by(name=data.pop("board")).first()
    data["board_id"] = board.id if board else None
    _guard(stdscr, sa.save_webhook, hook, data)


def _webhooks(stdscr):
    def _last(h):
        if h.last_error:
            return f"error: {h.last_error}"
        return f"{h.last_status} at {_when(h.last_called_at)}" if h.last_called_at else ""
    ui.run_list(stdscr, "Webhooks",
                [("Name", 18, lambda h: h.name), ("Event", 11, lambda h: h.event),
                 ("Active", 6, lambda h: _yes(h.is_active)), ("URL", 30, lambda h: h.url),
                 ("Last call", 24, _last)],
                lambda: Webhook.query.order_by(Webhook.event, Webhook.name).all(),
                on_add=lambda s: _edit_webhook(s, None), on_edit=_edit_webhook,
                on_delete=_delete(lambda h: f"webhook {h.name}"),
                extra_actions={"t": ("ToggleActive", _toggle_active)})


# ---------------------------------------------------------------- RSS

FEED_FIELDS = [
    {"key": "name", "label": "Name", "kind": "text"},
    {"key": "url", "label": "Feed URL (http/https)", "kind": "text"},
    {"key": "site_url", "label": "Site URL", "kind": "text_nullable"},
    {"key": "description", "label": "Description", "kind": "text_nullable"},
    {"key": "category", "label": "Category", "kind": "text"},
    {"key": "sort_order", "label": "Sort order", "kind": "int"},
    {"key": "min_access_level", "label": "Minimum access level", "kind": "int"},
    {"key": "is_active", "label": "Active", "kind": "bool"},
]


def _fetch(stdscr, feed):
    ui.show_notice(stdscr, f"Fetching {feed.name}...")
    try:
        n = sa.refresh_feed(feed)
        db.session.refresh(feed)
        if feed.last_error:
            ui.show_message(stdscr, f"Fetch failed: {feed.last_error}", error=True)
        else:
            ui.show_message(stdscr, f'Refreshed "{feed.name}" — {n} new item(s).')
    except Exception as exc:
        ui.show_message(stdscr, f"Refresh failed: {exc}", error=True)


def _edit_feed(stdscr, feed):
    values = ({f["key"]: getattr(feed, f["key"]) for f in FEED_FIELDS} if feed is not None else
              {"name": "", "url": "", "site_url": None, "description": None, "category": "general",
               "sort_order": 0, "min_access_level": 0, "is_active": True})
    data = ui.run_form(stdscr, "RSS Feed", FEED_FIELDS, values)
    if data is None:
        return
    saved = _guard(stdscr, sa.save_feed, feed, data)
    if saved is not None and feed is None:
        _fetch(stdscr, saved)


def _rss(stdscr):
    ui.run_list(stdscr, "RSS Feeds",
                [("Name", 22, lambda f: f.name), ("Active", 6, lambda f: _yes(f.is_active)),
                 ("Fetched", 16, lambda f: _when(f.last_fetched_at)),
                 ("Error", 30, lambda f: f.last_error or ""), ("URL", 30, lambda f: f.url)],
                lambda: RssFeed.query.order_by(RssFeed.sort_order, RssFeed.name).all(),
                on_add=lambda s: _edit_feed(s, None), on_edit=_edit_feed,
                on_delete=_delete(lambda f: f"feed {f.name} and its items"),
                extra_actions={"f": ("FetchNow", _fetch)})


# ---------------------------------------------------------------- social posting

def _social(stdscr):
    def _title():
        on = [k for k, v in sa.social_platforms(current_app.config).items() if v]
        return "Social Posting Queue — posts to: " + (", ".join(on) or "nothing configured")

    def _new(s):
        text = ui.edit_text_block(s, "New post text")
        if not text:
            return
        png = None
        path = ui.prompt_text(s, "Image file to attach (path; blank for none):")
        if path is None:
            return
        if path.strip():
            try:
                with open(path.strip(), "rb") as f:
                    png = _guard(s, sa.image_to_png, f.read())
            except OSError as exc:
                ui.show_message(s, f"Could not read it: {exc}", error=True)
                return
            if png is None:
                return
        _guard(s, sa.queue_social_post, text, png)

    def _view(s, p):
        extra = ""
        if p.result_json:
            try:
                extra = "\n\n" + "\n".join(f"{k}: {v}" for k, v in json.loads(p.result_json).items())
            except ValueError:
                pass
        ui.show_message(s, f"[{p.status}] {p.trigger_label or ''}\n\n{p.text}{extra}")

    def _edit(s, p):
        if p.status != "pending":
            return _view(s, p)
        text = ui.edit_text_block(s, "Post text", p.text or "")
        if text is not None:
            _guard(s, sa.set_social_text, p, text)

    def _publish(s, p):
        if not ui.confirm(s, "Post this publicly now to every configured platform?"):
            return
        ui.show_notice(s, "Posting...")
        r = _guard(s, sa.publish_social_post, p, current_app.config)
        if r is not None:
            ok, results = r
            ui.show_message(s, ("Posted: " if ok else "All platforms failed: ")
                            + ", ".join(f"{k}: {v}" for k, v in results.items()), error=not ok)

    def _skip(s, p):
        if p.status == "pending" and ui.confirm(s, "Skip this post (never posted)?"):
            sa.skip_social_post(p)
    ui.run_list(stdscr, _title,
                [("Queued", 16, lambda p: _when(p.created_at)), ("Status", 8, lambda p: p.status),
                 ("About", 22, lambda p: p.trigger_label or ""),
                 ("Text", 40, lambda p: (p.text or "").replace("\n", " "))],
                sa.social_queue, on_add=_new, on_edit=_edit,
                extra_actions={"p": ("Publish", _publish), "s": ("Skip", _skip), "v": ("View", _view)},
                empty_hint="(nothing queued -- press A to write a post)")


# ---------------------------------------------------------------- BBS directory

PEER_FIELDS = [
    {"key": "name", "label": "Name", "kind": "text"},
    {"key": "hostname", "label": "Hostname", "kind": "text"},
    {"key": "telnet_port", "label": "Telnet port", "kind": "int"},
    {"key": "web_url", "label": "Web URL", "kind": "text_nullable"},
    {"key": "location", "label": "Location", "kind": "text_nullable"},
    {"key": "software", "label": "Software", "kind": "text_nullable"},
    {"key": "ftn_address", "label": "FTN address", "kind": "text_nullable"},
    {"key": "description", "label": "Description", "kind": "text_nullable"},
    {"key": "is_active", "label": "Active", "kind": "bool"},
]


def _edit_peer(stdscr, peer):
    values = ({f["key"]: getattr(peer, f["key"]) for f in PEER_FIELDS} if peer is not None else
              {"name": "", "hostname": "", "telnet_port": 23, "web_url": None, "location": None,
               "software": None, "ftn_address": None, "description": None, "is_active": True})
    data = ui.run_form(stdscr, "BBS Directory Entry", PEER_FIELDS, values)
    if data is not None:
        _guard(stdscr, sa.save_peer, peer, data)


def _approve_peer(stdscr, p):
    p.is_approved = True
    db.session.commit()


def _peers(stdscr):
    ui.run_list(stdscr, "BBS Directory (submitted and added BBSes)",
                [("Name", 24, lambda p: p.name), ("Host", 26, lambda p: f"{p.hostname}:{p.telnet_port or 23}"),
                 ("Approved", 9, lambda p: _yes(p.is_approved)), ("Active", 6, lambda p: _yes(p.is_active))],
                lambda: PeerBbs.query.order_by(PeerBbs.is_approved, PeerBbs.name).all(),
                on_add=lambda s: _edit_peer(s, None), on_edit=_edit_peer,
                on_delete=_delete(lambda p: p.name),
                extra_actions={"p": ("Approve", _approve_peer), "t": ("ToggleActive", _toggle_active)})


# ---------------------------------------------------------------- dial-out

def _edit_dialout(stdscr, d):
    fields = [
        {"key": "name", "label": "Name", "kind": "text"},
        {"key": "hostname", "label": "Hostname", "kind": "text"},
        {"key": "port", "label": "Port", "kind": "int"},
        {"key": "protocol", "label": "Protocol", "kind": "choice", "choices": sa.DIALOUT_PROTOCOLS},
        {"key": "description", "label": "Description", "kind": "text_nullable"},
        {"key": "sort_order", "label": "Sort order", "kind": "int"},
        {"key": "is_active", "label": "Active", "kind": "bool"},
    ]
    values = ({f["key"]: getattr(d, f["key"]) for f in fields} if d is not None else
              {"name": "", "hostname": "", "port": 23, "protocol": "telnet", "description": None,
               "sort_order": 100, "is_active": True})
    data = ui.run_form(stdscr, "Dial-out Destination", fields, values)
    if data is not None:
        _guard(stdscr, sa.save_dialout, d, data)


def _dialout(stdscr):
    ui.run_list(stdscr, "Dial-out Destinations (BBSes callers can connect to)",
                [("Order", 6, lambda d: d.sort_order), ("Name", 24, lambda d: d.name),
                 ("Address", 30, lambda d: f"{d.protocol}://{d.hostname}:{d.port}"),
                 ("Active", 6, lambda d: _yes(d.is_active))],
                lambda: DialoutDestination.query.order_by(DialoutDestination.sort_order,
                                                          DialoutDestination.name).all(),
                on_add=lambda s: _edit_dialout(s, None), on_edit=_edit_dialout,
                on_delete=_delete(lambda d: d.name),
                extra_actions={"t": ("ToggleActive", _toggle_active)})


# ---------------------------------------------------------------- connection test

def _connection_test(stdscr):
    host = ui.prompt_text(stdscr, "Host to test:", current_app.config.get("BBS_DOMAIN") or "")
    if not host or not host.strip():
        return
    ports = ui.prompt_text(stdscr, "Ports (e.g. Telnet:23,SSH:22; blank = the usual BBS ports):")
    if ports is None:
        return
    ui.show_notice(stdscr, f"Testing {host.strip()}...")
    results = sa.connection_test(host.strip(), sa.parse_probe_ports(ports))
    lines = [f"{'open' if r['ok'] else 'FAIL':4}  {r['label']:<10} {r['port']:>5}  "
             f"{(str(r['ms']) + ' ms') if r['ms'] is not None else '':>7}  {r['note'][:40]}"
             for r in results]
    ui.show_message(stdscr, f"{host.strip()}\n\n" + "\n".join(lines or ["(no valid ports)"]))


# ---------------------------------------------------------------- registry (hub) and self-registration

def _registry(stdscr):
    def _state(e):
        return ("listed" if e.is_listed else "approved" if e.is_approved
                else "verified" if e.is_verified else "unverified")

    def _approve(s, e):
        _guard(s, sa.approve_registry_entry, e)

    def _reject(s, e):
        if ui.confirm(s, f"Delist {e.host}? (kept until deleted)"):
            sa.reject_registry_entry(e)

    def _edit(s, e):
        fields = [{"key": k, "label": lbl, "kind": kind} for k, lbl, kind in (
            ("name", "Name", "text"), ("sysop", "Sysop", "text"), ("location", "Location", "text"),
            ("software", "Software", "text"), ("software_version", "Version", "text"),
            ("notes", "Notes", "text"), ("msp_port", "MSP port", "int"),
            ("systat_port", "Systat port", "int"))]
        values = {f["key"]: getattr(e, f["key"]) if getattr(e, f["key"]) is not None else
                  ("" if f["kind"] == "text" else 0) for f in fields}
        data = ui.run_form(s, f"Registry entry: {e.host}", fields, values,
                           help_lines=["Host and contact email change only by delete + re-register."])
        if data is not None:
            _guard(s, sa.edit_registry_entry, e, data)

    def _probe(s, e):
        ui.show_notice(s, f"Probing {e.host}...")
        ok, ms, detail = sa.probe_registry_entry(e)
        ui.show_message(s, f"{e.host}: {'OK' if ok else 'no answer'} ({ms:.0f} ms) {detail}", error=not ok)

    def _settings(s):
        cfg = current_app.config
        fields = [{"key": "stale", "label": "Heartbeat stale after (hours)", "kind": "int"},
                  {"key": "interval", "label": "Probe every (seconds, >= 60)", "kind": "int"},
                  {"key": "fails", "label": "Delist after N failed probes", "kind": "int"}]
        data = ui.run_form(s, "Registry probe settings", fields, {
            "stale": cfg.get("REGISTRY_HEARTBEAT_STALE_HOURS", 72),
            "interval": cfg.get("REGISTRY_PROBE_INTERVAL_SEC", 3600),
            "fails": cfg.get("REGISTRY_PROBE_FAILURE_THRESHOLD", 72)},
            help_lines=["Saved to .env; the hub reads them on its next probe cycle."])
        if data is None:
            return
        if data["stale"] < 1 or data["interval"] < 60 or data["fails"] < 1:
            ui.show_message(s, "All three must be positive (interval at least 60 seconds).", error=True)
            return
        from anetbbs.cfg.sections import system
        lines = system.load_env_lines()
        system.write_env(system.apply_updates(lines, {
            "REGISTRY_HEARTBEAT_STALE_HOURS": str(data["stale"]),
            "REGISTRY_PROBE_INTERVAL_SEC": str(data["interval"]),
            "REGISTRY_PROBE_FAILURE_THRESHOLD": str(data["fails"])}))
        cfg.update(REGISTRY_HEARTBEAT_STALE_HOURS=data["stale"],
                   REGISTRY_PROBE_INTERVAL_SEC=data["interval"],
                   REGISTRY_PROBE_FAILURE_THRESHOLD=data["fails"])
        ui.show_message(s, "Saved.")

    ui.run_list(stdscr, "Federation Registry (ANetBBS systems registered with this hub)",
                [("Host", 28, lambda e: e.host), ("Name", 22, lambda e: e.name or ""),
                 ("State", 10, _state), ("Fails", 5, lambda e: e.consecutive_probe_failures or 0),
                 ("Heartbeat", 16, lambda e: _when(e.last_heartbeat_at))],
                sa.registry_entries, on_edit=_edit,
                on_delete=_delete(lambda e: f"{e.host} (it can re-register with a fresh token)"),
                extra_actions={"p": ("Approve", _approve), "x": ("Delist", _reject), "o": ("Probe", _probe)},
                list_actions={"s": ("ProbeSettings", _settings)},
                empty_hint="(no registrations yet)")


def _self_registration(stdscr):
    app = current_app._get_current_object()
    while True:
        st = sa.self_registration_status(app)
        enabled = bool(app.config.get("REGISTRY_SELF_REGISTER"))
        info = [f"Self-registration: {'on' if enabled else 'off'} (REGISTRY_SELF_REGISTER)",
                f"Hub: {app.config.get('REGISTRY_URL') or '(not set)'}"]
        info += [f"{k}: {v}" for k, v in sorted(st.items()) if not isinstance(v, (dict, list))][:12]
        choice = ui.run_menu(stdscr, "This BBS in the federation directory", [
            ("show", "Show status"), ("now", "Register / heartbeat now")])
        if choice is None:
            return
        if choice == "show":
            ui.show_message(stdscr, "\n".join(info))
        elif choice == "now":
            ui.show_notice(stdscr, "Contacting the hub...")
            ok, msg = sa.self_register_now(app)
            ui.show_message(stdscr, msg, error=not ok)


SCREENS = [
    ("themes", "Web Themes", _themes),
    ("webhooks", "Webhooks", _webhooks),
    ("rss", "RSS Feeds", _rss),
    ("social", "Social Posting Queue", _social),
    ("peers", "BBS Directory", _peers),
    ("dialout", "Dial-out Destinations", _dialout),
    ("conntest", "Connection Test", _connection_test),
    ("selfreg", "This BBS in the Federation Directory", _self_registration),
]


def run(stdscr):
    from anetbbs.cfg.sections.hub_nodes import hub_mode
    screens = list(SCREENS)
    if hub_mode():
        screens.append(("registry", "Federation Registry (hub)", _registry))
    items = [(k, label) for k, label, _f in screens]
    fns = {k: f for k, _label, f in screens}
    while True:
        choice = ui.run_menu(stdscr, "Website & Directory", items)
        if choice is None:
            return
        fns[choice](stdscr)

