"""Messaging & Announcements section (anetbbs-cfg).

The terminal side of the web admin's Taglines, MOTD, IRC Presets, Chat
Bans, Newsletter and Broadcast pages (anetbbs/web/admin.py
taglines_admin, motd_admin, irc_presets, chat_bans, newsletter,
broadcast), with the same rules. The plain functions at the top hold
every rule and database change: the curses screens below and the
non-interactive anetbbs-admin command both call them.

Things done as a person in the web admin (a chat ban's "issued by", a
newsletter's sender, a broadcast's sender) are done here as an admin
account: the first active admin unless another admin's username is given.
"""
from datetime import datetime, timedelta

from anetbbs.cfg import ui
from anetbbs.models import (db, User, Tagline, MotdEntry, IrcPreset, ChatBan,
                            Newsletter, PrivateMessage, SysopBroadcast)


class OpError(ValueError):
    """A request the rules refuse; the message is for the sysop."""


# ---------------------------------------------------------------- shared

def acting_admin(username=None):
    """The admin account an action is done as."""
    q = User.query.filter_by(is_admin=True, is_active=True)
    if username:
        u = q.filter(db.func.lower(User.username) == username.strip().lower()).first()
        if u is None:
            raise OpError(f"No active admin account named {username!r}.")
        return u
    u = q.order_by(User.id).first()
    if u is None:
        raise OpError("There is no active admin account to act as.")
    return u


def find_user(name_or_id):
    """A user by id or (case-insensitive) username."""
    s = str(name_or_id or "").strip()
    if not s:
        raise OpError("No user given.")
    u = User.query.get(int(s)) if s.isdigit() else None
    if u is None:
        u = User.query.filter(db.func.lower(User.username) == s.lower()).first()
    if u is None:
        raise OpError(f"No user {s!r}.")
    return u


def _username(user_id):
    u = User.query.get(user_id) if user_id else None
    return u.username if u else f"#{user_id}"


def _when(dt):
    return dt.strftime("%Y-%m-%d %H:%M") if dt else ""


# ---------------------------------------------------------------- taglines

def list_taglines():
    return Tagline.query.order_by(Tagline.created_at.desc()).all()


def add_tagline(text):
    text = (text or "").strip()
    if not text:
        raise OpError("A tagline needs text.")
    t = Tagline(text=text[:200], is_active=True)
    db.session.add(t)
    db.session.commit()
    return t


def toggle_active(row):
    row.is_active = not bool(row.is_active)
    db.session.commit()


def delete_row(row):
    db.session.delete(row)
    db.session.commit()


# ---------------------------------------------------------------- MOTD

def list_motds():
    return MotdEntry.query.order_by(MotdEntry.created_at.desc()).all()


def add_motd(text, weight=1):
    text = (text or "").strip()
    if not text:
        raise OpError("A message of the day needs text.")
    m = MotdEntry(text=text, weight=int(weight or 1) or 1, is_active=True)
    db.session.add(m)
    db.session.commit()
    return m


# ---------------------------------------------------------------- IRC presets

IRC_FIELDS = [
    {"key": "name", "label": "Name (e.g. Libera.Chat)", "kind": "text"},
    {"key": "server", "label": "Server", "kind": "text"},
    {"key": "port", "label": "Port", "kind": "int"},
    {"key": "use_ssl", "label": "Use TLS", "kind": "bool"},
    {"key": "default_nick", "label": "Default Nick", "kind": "text_nullable"},
    {"key": "channels", "label": "Auto-join Channels (comma-sep)", "kind": "text_nullable"},
    {"key": "is_active", "label": "Shown to Callers", "kind": "bool"},
    {"key": "order", "label": "Sort Order", "kind": "int"},
]
IRC_DEFAULTS = {"name": "", "server": "", "port": 6667, "use_ssl": False,
                "default_nick": None, "channels": None, "is_active": True, "order": 0}


def list_irc_presets():
    return IrcPreset.query.order_by(IrcPreset.order, IrcPreset.name).all()


def save_irc_preset(data, preset=None):
    name = (data.get("name") or "").strip()
    server = (data.get("server") or "").strip()
    if not name or not server:
        raise OpError("Name and server are required.")
    p = preset or IrcPreset()
    p.name, p.server = name, server
    p.port = int(data.get("port") or 0) or 6667
    p.use_ssl = bool(data.get("use_ssl"))
    p.default_nick = (data.get("default_nick") or "").strip() or None
    p.channels = (data.get("channels") or "").strip() or None
    p.is_active = bool(data.get("is_active"))
    p.order = int(data.get("order") or 0)
    if preset is None:
        db.session.add(p)
    db.session.commit()
    return p


def irc_values(p):
    return {f["key"]: getattr(p, f["key"]) for f in IRC_FIELDS}


# ---------------------------------------------------------------- chat bans

def purge_expired_chat_bans(now=None):
    """Expired bans are removed whenever the list is looked at, as on the web."""
    now = now or datetime.utcnow()
    n = (ChatBan.query.filter(ChatBan.expires_at.isnot(None))
         .filter(ChatBan.expires_at <= now).delete(synchronize_session=False))
    if n:
        db.session.commit()
    return n


def list_chat_bans():
    purge_expired_chat_bans()
    return ChatBan.query.order_by(ChatBan.created_at.desc()).all()


def add_chat_ban(user, room=None, reason=None, hours=None, issued_by=None):
    target = find_user(user) if not isinstance(user, User) else user
    issuer = issued_by if isinstance(issued_by, User) else acting_admin(issued_by)
    hours = int(hours or 0)
    if hours < 0:
        raise OpError("Hours can't be negative (0 means permanent).")
    b = ChatBan(user_id=target.id, room=(room or "").strip() or None,
                reason=(reason or "").strip() or None, issued_by_id=issuer.id,
                expires_at=(datetime.utcnow() + timedelta(hours=hours)) if hours else None)
    db.session.add(b)
    db.session.commit()
    return b


# ---------------------------------------------------------------- newsletter

def newsletter_recipients():
    """Every active user who is verified (or predates verification)."""
    return (User.query.filter_by(is_active=True)
            .filter(db.or_(User.is_verified.is_(True), User.is_verified.is_(None))).all())


def send_newsletter(subject, body, sender=None):
    """Sends it as a private message to every recipient; returns the count."""
    subject = (subject or "").strip()
    body = (body or "").strip()
    if not subject or not body:
        raise OpError("A newsletter needs a subject and a body.")
    by = sender if isinstance(sender, User) else acting_admin(sender)
    nl = Newsletter(subject=subject[:200], body=body, sent_by_id=by.id)
    db.session.add(nl)
    db.session.flush()
    n = 0
    for u in newsletter_recipients():
        db.session.add(PrivateMessage(sender_id=by.id, recipient_id=u.id,
                                      subject=f"[Newsletter] {subject}"[:200], body=body))
        n += 1
    nl.sent_at = datetime.utcnow()
    nl.recipients_count = n
    db.session.commit()
    return n


def list_newsletters(limit=50):
    return Newsletter.query.order_by(Newsletter.created_at.desc()).limit(limit).all()


# ---------------------------------------------------------------- broadcast

def send_broadcast(text, minutes=0, sender=None):
    """A sysop broadcast. Terminal callers and the web home page read
    these from the database; the instant pop-up in already-open browser
    tabs is sent only when the web admin itself posts one."""
    text = (text or "").strip()
    if not text:
        raise OpError("A broadcast needs text.")
    minutes = int(minutes or 0)
    if minutes < 0:
        raise OpError("Minutes can't be negative (0 means it doesn't expire).")
    by = sender if isinstance(sender, User) else acting_admin(sender)
    b = SysopBroadcast(sender_id=by.id, text=text,
                       expires_at=(datetime.utcnow() + timedelta(minutes=minutes)) if minutes else None)
    db.session.add(b)
    db.session.commit()
    return b


def list_broadcasts(limit=20):
    return SysopBroadcast.query.order_by(SysopBroadcast.created_at.desc()).limit(limit).all()


# ================================================================ screens

def _guard(stdscr, fn, *a, **k):
    try:
        return fn(*a, **k)
    except OpError as exc:
        db.session.rollback()
        ui.show_message(stdscr, str(exc), error=True)
        return None


def _confirm_delete(what):
    def _del(stdscr, row):
        if ui.confirm(stdscr, f"Delete this {what}?"):
            delete_row(row)
    return _del


def _toggle(stdscr, row):
    toggle_active(row)


def _taglines(stdscr):
    def _add(s):
        text = ui.prompt_text(s, "Tagline:")
        if text is not None:
            _guard(s, add_tagline, text)
    ui.run_list(stdscr, "Taglines (random pool offered while writing messages)",
                [("Active", 7, lambda t: "yes" if t.is_active else "no"),
                 ("Tagline", 70, lambda t: t.text)],
                list_taglines, on_add=_add, on_delete=_confirm_delete("tagline"),
                extra_actions={"t": ("Toggle", _toggle)})


def _motd(stdscr):
    def _add(s):
        text = ui.edit_text_block(s, "New Message of the Day")
        if not text:
            return
        w = ui.prompt_text(s, "Weight (how often it's picked, default 1):", "1")
        if w is None:
            return
        if not w.strip().isdigit():
            ui.show_message(s, "Weight must be a whole number.", error=True)
            return
        _guard(s, add_motd, text, int(w))
    ui.run_list(stdscr, "Message of the Day (random pool)",
                [("Active", 7, lambda m: "yes" if m.is_active else "no"),
                 ("Wt", 4, lambda m: m.weight),
                 ("Message", 66, lambda m: (m.text or "").replace("\n", " / "))],
                list_motds, on_add=_add, on_delete=_confirm_delete("message of the day"),
                extra_actions={"t": ("Toggle", _toggle)})


def _irc(stdscr):
    def _add(s):
        data = ui.run_form(s, "New IRC Preset", IRC_FIELDS, dict(IRC_DEFAULTS))
        if data is not None:
            _guard(s, save_irc_preset, data)

    def _edit(s, p):
        data = ui.run_form(s, f"Edit IRC Preset: {p.name}", IRC_FIELDS, irc_values(p))
        if data is not None:
            _guard(s, save_irc_preset, data, p)
    ui.run_list(stdscr, "IRC Presets (shown in the terminal IRC menu)",
                [("Active", 7, lambda p: "yes" if p.is_active else "no"),
                 ("Name", 20, lambda p: p.name),
                 ("Server", 28, lambda p: f"{p.server}:{p.port}"),
                 ("TLS", 4, lambda p: "yes" if p.use_ssl else ""),
                 ("Channels", 20, lambda p: p.channels or "")],
                list_irc_presets, on_add=_add, on_edit=_edit,
                on_delete=_confirm_delete("IRC preset"),
                extra_actions={"t": ("Toggle", _toggle)})


def _chat_bans(stdscr):
    fields = [
        {"key": "user", "label": "User (name or id)", "kind": "text"},
        {"key": "room", "label": "Room (blank = all rooms)", "kind": "text_nullable"},
        {"key": "reason", "label": "Reason", "kind": "text_nullable"},
        {"key": "hours", "label": "Hours (0 = permanent)", "kind": "int"},
    ]

    def _add(s):
        data = ui.run_form(s, "New Chat Ban", fields,
                           {"user": "", "room": None, "reason": None, "hours": 0})
        if data is not None:
            b = _guard(s, add_chat_ban, data["user"], data["room"], data["reason"], data["hours"])
            if b is not None:
                ui.show_message(s, f"Banned from {b.room or 'all rooms'}.")

    def _lift(s, b):
        if ui.confirm(s, "Lift this chat ban?"):
            delete_row(b)
    ui.run_list(stdscr, "Chat Bans (MRC rooms)",
                [("User", 18, lambda b: _username(b.user_id)),
                 ("Room", 14, lambda b: b.room or "(all)"),
                 ("Expires", 17, lambda b: _when(b.expires_at) or "never"),
                 ("Reason", 30, lambda b: b.reason or "")],
                list_chat_bans, on_add=_add, on_delete=_lift,
                empty_hint="(no chat bans -- press A to add one)")


def _newsletter(stdscr):
    def _send(s):
        subject = ui.prompt_text(s, "Subject:")
        if not subject:
            return
        body = ui.edit_text_block(s, f"Newsletter: {subject}")
        if not body:
            return
        n = len(newsletter_recipients())
        if ui.confirm(s, f"Send this newsletter as a private message to {n} user(s)?"):
            sent = _guard(s, send_newsletter, subject, body)
            if sent is not None:
                ui.show_message(s, f"Newsletter sent to {sent} user(s).")
    ui.run_list(stdscr, "Newsletters (sent as private messages)",
                [("Sent", 17, lambda n: _when(n.sent_at)),
                 ("To", 6, lambda n: n.recipients_count),
                 ("Subject", 55, lambda n: n.subject)],
                list_newsletters, on_add=_send,
                empty_hint="(none sent yet -- press A to write one)")


def _broadcast(stdscr):
    def _send(s):
        text = ui.prompt_text(s, "Broadcast:")
        if not text:
            return
        m = ui.prompt_text(s, "Show for how many minutes (0 = until deleted):", "0")
        if m is None:
            return
        if not m.strip().isdigit():
            ui.show_message(s, "Minutes must be a whole number.", error=True)
            return
        if _guard(s, send_broadcast, text, int(m)) is not None:
            ui.show_message(s, "Broadcast posted. Callers see it on their next screen;\n"
                               "web visitors on their next page.")
    ui.run_list(stdscr, "Sysop Broadcasts",
                [("Posted", 17, lambda b: _when(b.created_at)),
                 ("Expires", 17, lambda b: _when(b.expires_at) or "never"),
                 ("Text", 44, lambda b: b.text)],
                list_broadcasts, on_add=_send, on_delete=_confirm_delete("broadcast"),
                empty_hint="(no broadcasts -- press A to post one)")


SCREENS = [
    ("taglines", "Taglines", _taglines),
    ("motd", "Message of the Day", _motd),
    ("broadcast", "Sysop Broadcast", _broadcast),
    ("newsletter", "Newsletter", _newsletter),
    ("chat_bans", "Chat Bans", _chat_bans),
    ("irc", "IRC Presets", _irc),
]


def run(stdscr):
    items = [(k, label) for k, label, _fn in SCREENS]
    by_key = {k: fn for k, _label, fn in SCREENS}
    while True:
        choice = ui.run_menu(stdscr, "Messaging & Announcements", items)
        if choice is None:
            return
        by_key[choice](stdscr)
