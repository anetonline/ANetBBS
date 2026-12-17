"""Users & Security section (anetbbs-cfg).

Everything the web admin's user pages do: accounts (add, edit, rename,
passwords, access flags, time budgets, notes, custom profile values,
delete), new-user approval, inactive users, the IP allowlist, custom
profile fields, new-user questions, password-reset links, web sessions
and the activity log, plus IP bans, word filters, auto-ban and
password-recovery settings. The rules live in anetbbs/core/user_admin.py,
shared with the web admin and the anetbbs-admin command.
"""
import secrets
from datetime import datetime

from sqlalchemy.exc import IntegrityError

from anetbbs.cfg import ui
from anetbbs.core import user_admin as ua
from anetbbs.models import (db, User, IpBan, WordFilter, AutoBanConfig,
                            RegistrationAttempt, SecurityQuestion,
                            PasswordRecoverySettings, SmtpConfig)

USER_FIELDS = [
    {"key": "display_name", "label": "Display Name", "kind": "text_nullable"},
    {"key": "access_level", "label": "Access Level", "kind": "int"},
    {"key": "is_admin", "label": "Admin", "kind": "bool"},
    {"key": "is_active", "label": "Active", "kind": "bool"},
    {"key": "is_locked", "label": "Locked (sysop lock-out)", "kind": "bool"},
    {"key": "is_verified", "label": "Verified (new-user approval)", "kind": "bool"},
    {"key": "hide_from_last_callers", "label": "Hide from Last Callers", "kind": "bool"},
]

USER_HELP = [
    "Access Level convention: 10=newuser 20=verified 50=power 100=sysop.",
    "Password reset: use [R] from the list, not this form.",
]

USER_COLUMNS = [
    ("Username", 18, lambda u: u.username),
    ("Level", 6, lambda u: u.access_level),
    ("Admin", 6, lambda u: "Yes" if u.is_admin else "No"),
    ("Active", 6, lambda u: "Yes" if u.is_active else "No"),
    ("Locked", 6, lambda u: "Yes" if u.is_locked else "No"),
]

BAN_FIELDS = [
    {"key": "cidr", "label": "IP / CIDR", "kind": "text"},
    {"key": "reason", "label": "Reason", "kind": "text_nullable"},
    {"key": "expires_at", "label": "Expires (YYYY-MM-DD, blank=never)", "kind": "text_nullable"},
]

BAN_NEW_DEFAULTS = {"cidr": "", "reason": None, "expires_at": None}

BAN_COLUMNS = [
    ("IP / CIDR", 20, lambda b: b.cidr),
    ("Reason", 28, lambda b: b.reason or ""),
    ("Expires", 12, lambda b: b.expires_at.strftime("%Y-%m-%d") if b.expires_at else "never"),
]


def search_users(term, limit=50):
    return ua.search_users(term, limit)


def values_from_user(u):
    return {f["key"]: getattr(u, f["key"]) for f in USER_FIELDS}


def update_user(u, data):
    """Refuses (ua.LastAdminError) to leave the board without an active admin."""
    ua.set_status(u, **data)


def reset_password(user):
    temp = secrets.token_urlsafe(9)
    user.set_password(temp)
    db.session.commit()
    return temp


def list_bans():
    return IpBan.query.order_by(IpBan.created_at.desc()).all()


def _parse_expiry(s):
    if not s:
        return None
    try:
        return datetime.strptime(s, "%Y-%m-%d")
    except ValueError:
        raise ValueError(f"Invalid date '{s}' -- use YYYY-MM-DD.")


def values_from_ban(b):
    return {
        "cidr": b.cidr,
        "reason": b.reason,
        "expires_at": b.expires_at.strftime("%Y-%m-%d") if b.expires_at else None,
    }


def create_ban(data):
    b = IpBan(**data)
    db.session.add(b)
    db.session.commit()
    return b


def update_ban(b, data):
    for k, v in data.items():
        setattr(b, k, v)
    db.session.commit()


def delete_ban(b):
    db.session.delete(b)
    db.session.commit()


def _edit_user(stdscr, u):
    data = ui.run_form(stdscr, f"Edit User: {u.username}", USER_FIELDS, values_from_user(u), help_lines=USER_HELP)
    if data is None:
        return
    _guard(stdscr, update_user, u, data)


def _reset_password(stdscr, u):
    if not ui.confirm(stdscr, f"Reset password for '{u.username}'?\nA random temporary password will be generated."):
        return
    temp = reset_password(u)
    ui.show_message(
        stdscr,
        f"New temporary password for {u.username}:\n\n    {temp}\n\n"
        "Give this to the user now -- it will not be shown again.",
    )


def _guard(stdscr, fn, *a, **k):
    """Run fn; show a refused request (or a database error) instead of crashing."""
    try:
        return fn(*a, **k)
    except (ua.UserAdminError, IntegrityError) as exc:
        db.session.rollback()
        ui.show_message(stdscr, str(exc) if isinstance(exc, ua.UserAdminError)
                        else "The database refused that change.", error=True)
        return None


def _when(dt):
    return dt.strftime("%Y-%m-%d %H:%M") if dt else ""


def _acting_admin():
    """The account recorded as having done something (a note's author, a
    welcome PM's sender): the first active admin, as the web admin
    records the signed-in one."""
    return (User.query.filter_by(is_admin=True, is_active=True)
            .order_by(User.id).first())


def _add_user(stdscr):
    fields = [
        {"key": "username", "label": "Username", "kind": "text"},
        {"key": "email", "label": "Email", "kind": "text"},
        {"key": "password", "label": "Password (blank = random)", "kind": "text_nullable"},
        {"key": "is_admin", "label": "Admin", "kind": "bool"},
    ]
    data = ui.run_form(stdscr, "Add User", fields,
                       {"username": "", "email": "", "password": None, "is_admin": False})  # nosec B105 -- empty form default
    if data is None:
        return
    made = _guard(stdscr, ua.create_user, data["username"], data["email"],
                  data["password"], data["is_admin"])
    if made is not None:
        user, password = made
        shown = "" if data["password"] else f"\n\nPassword: {password}\n(shown once)"
        ui.show_message(stdscr, f"Created {user.username}.{shown}")


def _rename(stdscr, u):
    fields = [{"key": "username", "label": "Username", "kind": "text"},
              {"key": "email", "label": "Email", "kind": "text"}]
    data = ui.run_form(stdscr, f"Username / Email: {u.username}", fields,
                       {"username": u.username, "email": u.email or ""},
                       help_lines=["A new email cancels any emailed links sent to the old one."])
    if data is not None:
        _guard(stdscr, ua.set_identity, u, data["username"], data["email"])


def _set_password(stdscr, u):
    pw = ui.prompt_text(stdscr, f"New password for {u.username} (6+ characters):")
    if pw is None:
        return
    if _guard(stdscr, ua.set_password, u, pw) is not None:
        ui.show_message(stdscr, f"Password set for {u.username}.")


def _access_flags(stdscr, u):
    labels = {"no_echomail": "Block echomail", "no_mrc": "Block MRC chat",
              "no_irc": "Block IRC", "no_games": "Block door games",
              "no_qwk": "Block QWK", "no_files": "Block file areas"}
    fields = [{"key": f, "label": labels[f], "kind": "bool"} for f in ua.ACCESS_FLAGS]
    data = ui.run_form(stdscr, f"Access Flags: {u.username}", fields, ua.get_access_flags(u))
    if data is not None:
        _guard(stdscr, ua.set_access_flags, u, data, updated_by="anetbbs-cfg")


def _time_budget(stdscr, u):
    fields = [
        {"key": "time_limit_min", "label": "Per-call limit, minutes (0 = none)", "kind": "int"},
        {"key": "daily_limit_min", "label": "Daily limit, minutes (0 = none)", "kind": "int"},
        {"key": "bank_minutes", "label": "Time bank, minutes", "kind": "int"},
    ]
    data = ui.run_form(stdscr, f"Time Budget: {u.username}", fields, ua.get_time_budget(u),
                       help_lines=["Admins and users with no budget have unlimited time."])
    if data is not None:
        _guard(stdscr, ua.set_time_budget, u, **data)


def _notes(stdscr, u):
    def _add(s):
        text = ui.edit_text_block(s, f"New note on {u.username} (sysops only)")
        if text:
            _guard(s, ua.add_note, u, text, _acting_admin())

    def _view(s, n):
        ui.show_message(s, n.note)

    def _delete(s, n):
        if ui.confirm(s, "Delete this note?"):
            _guard(s, ua.delete_note, u, n)
    ui.run_list(stdscr, f"Sysop Notes: {u.username}",
                [("Date", 16, lambda n: _when(n.created_at)),
                 ("By", 14, lambda n: n.author.username if n.author else ""),
                 ("Note", 46, lambda n: n.note.replace("\n", " / "))],
                lambda: ua.list_notes(u), on_add=_add, on_edit=_view, on_delete=_delete)


def _custom_values(stdscr, u):
    def _edit(s, pair):
        field, value = pair
        new = ui.prompt_text(s, f"{field.label} (blank clears):", value)
        if new is not None:
            _guard(s, ua.set_custom_value, u, field, new)
    ui.run_list(stdscr, f"Profile Fields: {u.username}",
                [("Field", 24, lambda p: p[0].label), ("Value", 50, lambda p: p[1])],
                lambda: ua.get_custom_values(u), on_edit=_edit,
                empty_hint="(no custom profile fields -- add them under Custom Profile Fields)")


def _delete_user(stdscr, u):
    """Return True when the account is gone."""
    choice = ui.run_menu(stdscr, f"Delete {u.username}", [
        ("safe", "Delete (only if the account has no history)"),
        ("purge", "Purge the account and all of its records"),
        ("ban", "Deactivate instead (keeps history)"),
    ])
    if choice == "ban":
        _guard(stdscr, ua.set_status, u, is_active=False)
        return False
    if choice == "safe":
        if not ui.confirm(stdscr, f"Delete {u.username}?"):
            return False
        return _guard(stdscr, ua.delete_user, u) is not None
    if choice == "purge":
        try:
            rows = ua.user_related_row_counts(u.id)
        except Exception:
            db.session.rollback()
            rows = []
        listing = "\n".join(f"  {t}.{c}: {n}" for t, c, n in rows[:12]) or "  (none)"
        if len(rows) > 12:
            listing += f"\n  ... and {len(rows) - 12} more tables"
        ui.show_message(stdscr, f"Purging {u.username} permanently removes:\n{listing}")
        typed = ui.prompt_text(stdscr, f"Type the username ({u.username}) to purge:")
        if typed is None:
            return False
        n = _guard(stdscr, ua.delete_user, u, purge=True, confirm_username=typed)
        if n is not None:
            ui.show_message(stdscr, f"Purged {typed} and {n} related record(s).")
            return True
    return False


def _user_menu(stdscr, u):
    while True:
        items = [("edit", "Status, level and flags"),
                 ("identity", "Username / email"),
                 ("resetpw", "Reset password (random)"),
                 ("setpw", "Set password"),
                 ("flags", "Access flags (block echomail, chat, games...)"),
                 ("time", "Time budget"),
                 ("notes", "Sysop notes"),
                 ("custom", "Custom profile values"),
                 ("activity", "Activity log")]
        if not u.is_verified:
            items.insert(0, ("approve", "Approve new user"))
        items.append(("delete", "Delete..."))
        choice = ui.run_menu(stdscr, f"User: {u.username} (id {u.id})", items)
        if choice is None:
            return
        if choice == "approve":
            _guard(stdscr, ua.approve_user, u, _acting_admin())
        elif choice == "edit":
            _edit_user(stdscr, u)
        elif choice == "identity":
            _rename(stdscr, u)
        elif choice == "resetpw":
            _reset_password(stdscr, u)
        elif choice == "setpw":
            _set_password(stdscr, u)
        elif choice == "flags":
            _access_flags(stdscr, u)
        elif choice == "time":
            _time_budget(stdscr, u)
        elif choice == "notes":
            _notes(stdscr, u)
        elif choice == "custom":
            _custom_values(stdscr, u)
        elif choice == "activity":
            _activity(stdscr, u)
        elif choice == "delete":
            if _delete_user(stdscr, u):
                return


def _run_users(stdscr):
    term = [""]

    def fetch():
        return search_users(term[0])

    def _search(stdscr):
        new = ui.prompt_text(stdscr, "Search username or email: ", term[0])
        if new is not None:
            term[0] = new

    ui.run_list(
        stdscr, "Users (Enter = all actions)", USER_COLUMNS, fetch,
        on_add=_add_user, on_edit=_user_menu,
        extra_actions={"/": ("Search", _search), "r": ("ResetPW", _reset_password)},
    )


def _pending(stdscr):
    def _approve(s, u):
        _guard(s, ua.approve_user, u, _acting_admin())

    def _reject(s, u):
        if ui.confirm(s, f"Reject {u.username}? (deactivates, keeps the account)"):
            _guard(s, ua.reject_user, u)
    ui.run_list(stdscr, "Awaiting Approval",
                [("Username", 20, lambda u: u.username), ("Email", 30, lambda u: u.email or ""),
                 ("Joined", 16, lambda u: _when(u.created_at)),
                 ("Active", 6, lambda u: "yes" if u.is_active else "no")],
                ua.pending_users, on_edit=_user_menu,
                extra_actions={"p": ("Approve", _approve), "x": ("Reject", _reject)},
                empty_hint="(nobody is waiting for approval)")


def _inactive(stdscr):
    days = [90]

    def _days(s):
        v = ui.prompt_text(s, "Not seen for how many days?", str(days[0]))
        if v and v.strip().isdigit() and int(v) > 0:
            days[0] = int(v)

    def _message_all(s):
        rows = ua.inactive_users(days[0])
        if not rows:
            return
        subject = ui.prompt_text(s, "Subject:", "We miss you!")
        if subject is None:
            return
        body = ui.edit_text_block(s, f"Message to {len(rows)} inactive user(s)")
        if body and ui.confirm(s, f"Send this to {len(rows)} user(s)?"):
            n = _guard(s, ua.message_users, rows, subject, body, _acting_admin())
            if n:
                ui.show_message(s, f"Sent {n} message(s).")

    def _deactivate(s, u):
        if ui.confirm(s, f"Deactivate {u.username}?"):
            _guard(s, ua.set_status, u, is_active=False)
    ui.run_list(stdscr, lambda: f"Inactive Users (not seen in {days[0]}+ days, admins excluded)",
                [("Username", 20, lambda u: u.username),
                 ("Last login", 16, lambda u: _when(u.last_login) or "never"),
                 ("Email", 36, lambda u: u.email or "")],
                lambda: ua.inactive_users(days[0]), on_edit=_user_menu,
                extra_actions={"x": ("Deactivate", _deactivate)},
                list_actions={"n": ("Days", _days), "m": ("MessageAll", _message_all)},
                empty_hint="(nobody inactive -- press N to change the number of days)")


def _whitelist(stdscr):
    def _add(s):
        cidr = ui.prompt_text(s, "IP or CIDR to exempt from bans and auto-ban:")
        if not cidr:
            return
        note = ui.prompt_text(s, "Note (optional):")
        _guard(s, ua.add_whitelist, cidr, note, _acting_admin())

    def _delete(s, row):
        if ui.confirm(s, f"Remove {row.cidr} from the allowlist?"):
            db.session.delete(row)
            db.session.commit()
    ui.run_list(stdscr, "IP Allowlist (never banned or auto-banned)",
                [("IP / CIDR", 24, lambda r: r.cidr), ("Note", 36, lambda r: r.note or ""),
                 ("Added", 16, lambda r: _when(r.created_at))],
                ua.list_whitelist, on_add=_add, on_delete=_delete)


CUSTOM_FIELD_FIELDS = [
    {"key": "name", "label": "Name (letters, digits, _)", "kind": "text"},
    {"key": "label", "label": "Label shown to users", "kind": "text"},
    {"key": "field_type", "label": "Type", "kind": "choice", "choices": list(ua.FIELD_TYPES)},
    {"key": "choices", "label": "Choices (comma-separated, select only)", "kind": "text_nullable"},
    {"key": "required", "label": "Required", "kind": "bool"},
    {"key": "show_in_profile", "label": "Show on public profile", "kind": "bool"},
    {"key": "sort_order", "label": "Sort order", "kind": "int"},
]


def _custom_fields(stdscr):
    def _add(s):
        data = ui.run_form(s, "New Profile Field", CUSTOM_FIELD_FIELDS,
                           {"name": "", "label": "", "field_type": "text", "choices": None,
                            "required": False, "show_in_profile": True, "sort_order": 0})
        if data is not None:
            _guard(s, ua.save_custom_field, data)

    def _edit(s, f):
        fields = [x for x in CUSTOM_FIELD_FIELDS if x["key"] != "name"]
        ftype = f.field_type if f.field_type in ua.FIELD_TYPES else "text"
        data = ui.run_form(s, f"Edit Profile Field: {f.name}", fields,
                           {"label": f.label, "field_type": ftype,
                            "choices": ua.field_choices_text(f) or None,
                            "required": bool(f.required),
                            "show_in_profile": bool(f.show_in_profile),
                            "sort_order": f.sort_order or 0})
        if data is not None:
            _guard(s, ua.save_custom_field, data, f)

    def _delete(s, f):
        if ui.confirm(s, f"Delete the field '{f.label}' and every user's value for it?"):
            db.session.delete(f)
            db.session.commit()

    ui.run_list(stdscr, "Custom Profile Fields",
                [("Name", 18, lambda f: f.name), ("Label", 24, lambda f: f.label),
                 ("Type", 9, lambda f: f.field_type), ("Req", 4, lambda f: "yes" if f.required else ""),
                 ("Order", 5, lambda f: f.sort_order)],
                ua.list_custom_fields, on_add=_add, on_edit=_edit, on_delete=_delete)


def _builtin_fields(stdscr):
    while True:
        items = [(name, f"[{'x' if on else ' '}] {label}")
                 for name, label, on in ua.builtin_fields()]
        choice = ui.run_menu(stdscr, "Built-in Profile Fields (Enter toggles)", items)
        if choice is None:
            return
        _guard(stdscr, ua.toggle_builtin_field, choice)


def _newuser_questions(stdscr):
    def _add(s):
        fields = [{"key": "prompt", "label": "Question", "kind": "text"},
                  {"key": "is_required", "label": "Required", "kind": "bool"},
                  {"key": "sort_order", "label": "Sort order", "kind": "int"}]
        data = ui.run_form(s, "New Question for New Users", fields,
                           {"prompt": "", "is_required": False, "sort_order": 0})
        if data is not None:
            _guard(s, ua.add_newuser_question, **data)

    def _toggle(s, q):
        q.is_active = not bool(q.is_active)
        db.session.commit()

    def _delete(s, q):
        if ui.confirm(s, "Delete this question?"):
            db.session.delete(q)
            db.session.commit()
    ui.run_list(stdscr, "New-User Questionnaire",
                [("Active", 7, lambda q: "yes" if q.is_active else "no"),
                 ("Req", 4, lambda q: "yes" if q.is_required else ""),
                 ("Order", 5, lambda q: q.sort_order or 0),
                 ("Question", 60, lambda q: q.prompt)],
                ua.list_newuser_questions, on_add=_add, on_delete=_delete,
                extra_actions={"t": ("Toggle", _toggle)})


def _reset_links(stdscr):
    def _revoke(s, t):
        if ui.confirm(s, f"Revoke the reset link for {t.user.username}?"):
            ua.revoke_reset_token(t)
    ui.run_list(stdscr, "Password Reset Links (unused, unexpired)",
                [("User", 20, lambda t: t.user.username if t.user else "?"),
                 ("Created", 16, lambda t: _when(t.created_at)),
                 ("Expires", 16, lambda t: _when(t.expires_at))],
                ua.pending_reset_tokens, on_delete=_revoke,
                empty_hint="(no pending reset links; D revokes one)")


def _sessions(stdscr):
    def _kick(s, pair):
        row, protocol = pair
        if protocol != "web":
            ui.show_message(s, f"That is a {protocol} session: kick it from anetbbs-monitor.",
                            error=True)
            return
        reason = ui.prompt_text(s, "Reason (shown to the user):", "Disconnected by sysop")
        if reason is not None:
            _guard(s, ua.kick_web_session, row, reason, _acting_admin())
            ui.show_message(s, "Kick requested: it takes effect on their next page load.")

    def _name(pair):
        u = db.session.get(User, pair[0].user_id) if pair[0].user_id else None
        return u.username if u else "?"
    ui.run_list(stdscr, "Online Now (X kicks a web session; terminals: anetbbs-monitor)",
                [("User", 18, _name), ("Via", 8, lambda p: p[1]),
                 ("Where", 24, lambda p: (p[0].page or "")[:24]),
                 ("IP", 16, lambda p: p[0].ip_address or ""),
                 ("Seen", 16, lambda p: _when(p[0].last_seen))],
                ua.online_sessions, extra_actions={"x": ("Kick", _kick)},
                empty_hint="(nobody online in the last 5 minutes)")


def _activity(stdscr, user=None):
    kind = [None]

    def _filter(s):
        v = ui.prompt_text(s, "Show only this activity type (blank = all):", kind[0] or "")
        if v is not None:
            kind[0] = v.strip() or None

    def _view(s, a):
        ui.show_message(s, f"{_when(a.created_at)}  {a.activity_type}  via {a.service or '?'}\n"
                           f"IP {a.ip_address or '-'}\n\n{a.details or ''}")
    base = "Activity Log" + (f": {user.username}" if user else "")
    ui.run_list(stdscr, lambda: base + (f"  (type: {kind[0]})" if kind[0] else ""),
                [("When", 16, lambda a: _when(a.created_at)),
                 ("User", 14, lambda a: a.user.username if a.user else ""),
                 ("Type", 18, lambda a: a.activity_type),
                 ("Details", 28, lambda a: (a.details or "").replace("\n", " "))],
                lambda: ua.recent_activity(user, kind[0]), on_edit=_view,
                list_actions={"f": ("Filter", _filter)}, empty_hint="(no activity recorded)")


def _add_ban(stdscr):
    data = ui.run_form(stdscr, "New IP Ban", BAN_FIELDS, dict(BAN_NEW_DEFAULTS))
    if data is None:
        return
    if not data.get("cidr"):
        ui.show_message(stdscr, "IP/CIDR is required.", error=True)
        return
    try:
        data["expires_at"] = _parse_expiry(data.pop("expires_at"))
    except ValueError as e:
        ui.show_message(stdscr, str(e), error=True)
        return
    try:
        create_ban(data)
    except IntegrityError:
        db.session.rollback()
        ui.show_message(stdscr, "That IP/CIDR is already banned.", error=True)


def _edit_ban(stdscr, b):
    data = ui.run_form(stdscr, f"Edit Ban: {b.cidr}", BAN_FIELDS, values_from_ban(b))
    if data is None:
        return
    try:
        data["expires_at"] = _parse_expiry(data.pop("expires_at"))
    except ValueError as e:
        ui.show_message(stdscr, str(e), error=True)
        return
    try:
        update_ban(b, data)
    except IntegrityError:
        db.session.rollback()
        ui.show_message(stdscr, "That IP/CIDR is already banned.", error=True)


def _delete_ban(stdscr, b):
    if ui.confirm(stdscr, f"Remove ban on '{b.cidr}'?"):
        delete_ban(b)


def _run_bans(stdscr):
    ui.run_list(
        stdscr, "IP Bans", BAN_COLUMNS, list_bans,
        on_add=_add_ban, on_edit=_edit_ban, on_delete=_delete_ban,
    )


WORD_FILTER_FIELDS = [
    {"key": "pattern", "label": "Pattern", "kind": "text"},
    {"key": "replacement", "label": "Replacement", "kind": "text"},
    {"key": "is_active", "label": "Active", "kind": "bool"},
]

WORD_FILTER_NEW_DEFAULTS = {"pattern": "", "replacement": "****", "is_active": True}

WORD_FILTER_COLUMNS = [
    ("Pattern", 24, lambda f: f.pattern),
    ("Replacement", 16, lambda f: f.replacement or ""),
    ("Active", 6, lambda f: "Yes" if f.is_active else "No"),
]

AUTO_BAN_FIELDS = [
    {"key": "enabled", "label": "Enabled", "kind": "bool"},
    {"key": "attempt_limit", "label": "Attempt Limit", "kind": "int"},
    {"key": "window_seconds", "label": "Window (seconds)", "kind": "int"},
    {"key": "ban_duration_hours", "label": "Ban Duration (hours, 0=permanent)", "kind": "int"},
]

REG_ATTEMPT_COLUMNS = [
    ("Date", 17, lambda r: r.created_at.strftime("%Y-%m-%d %H:%M") if r.created_at else ""),
    ("IP", 18, lambda r: r.ip_address),
    ("Username Tried", 18, lambda r: r.username_attempted or ""),
    ("OK", 4, lambda r: "Yes" if r.success else "No"),
    ("Reason", 20, lambda r: r.error_reason or ""),
]


def list_word_filters():
    return WordFilter.query.order_by(WordFilter.pattern).all()


def values_from_word_filter(f):
    return {fl["key"]: getattr(f, fl["key"]) for fl in WORD_FILTER_FIELDS}


def create_word_filter(data):
    f = WordFilter(**data)
    db.session.add(f)
    db.session.commit()
    return f


def update_word_filter(f, data):
    for k, v in data.items():
        setattr(f, k, v)
    db.session.commit()


def delete_word_filter(f):
    db.session.delete(f)
    db.session.commit()


def get_auto_ban_config():
    return AutoBanConfig.get()


def update_auto_ban_config(data):
    cfg = AutoBanConfig.get()
    for k, v in data.items():
        setattr(cfg, k, v)
    db.session.commit()
    return cfg


def list_registration_attempts(limit=200):
    return RegistrationAttempt.query.order_by(RegistrationAttempt.created_at.desc()).limit(limit).all()


def _add_word_filter(stdscr):
    from sqlalchemy.exc import IntegrityError
    data = ui.run_form(stdscr, "New Word Filter", WORD_FILTER_FIELDS, dict(WORD_FILTER_NEW_DEFAULTS))
    if data is None:
        return
    if not data.get("pattern"):
        ui.show_message(stdscr, "Pattern is required.", error=True)
        return
    try:
        create_word_filter(data)
    except IntegrityError:
        db.session.rollback()
        ui.show_message(stdscr, "That pattern is already filtered.", error=True)


def _edit_word_filter(stdscr, f):
    data = ui.run_form(stdscr, f"Edit Filter: {f.pattern}", WORD_FILTER_FIELDS, values_from_word_filter(f))
    if data is None:
        return
    update_word_filter(f, data)


def _delete_word_filter(stdscr, f):
    if ui.confirm(stdscr, f"Delete word filter '{f.pattern}'?"):
        delete_word_filter(f)


def _run_word_filters(stdscr):
    ui.run_list(
        stdscr, "Word Filters", WORD_FILTER_COLUMNS, list_word_filters,
        on_add=_add_word_filter, on_edit=_edit_word_filter, on_delete=_delete_word_filter,
    )


def _run_auto_ban_config(stdscr):
    cfg = get_auto_ban_config()
    values = {f["key"]: getattr(cfg, f["key"]) for f in AUTO_BAN_FIELDS}
    data = ui.run_form(stdscr, "Login Auto-Ban Settings", AUTO_BAN_FIELDS, values)
    if data is None:
        return
    update_auto_ban_config(data)


def _run_registration_attempts(stdscr):
    ui.run_list(stdscr, "Registration Attempts", REG_ATTEMPT_COLUMNS, list_registration_attempts,
                empty_hint="(no registration attempts logged)")


SECURITY_QUESTION_FIELDS = [
    {"key": "text", "label": "Question", "kind": "text"},
    {"key": "sort_order", "label": "Sort Order", "kind": "int"},
    {"key": "is_active", "label": "Active", "kind": "bool"},
]

SECURITY_QUESTION_NEW_DEFAULTS = {"text": "", "sort_order": 0, "is_active": True}

SECURITY_QUESTION_COLUMNS = [
    ("Sort", 5, lambda q: q.sort_order),
    ("Question", 55, lambda q: q.text),
    ("Active", 6, lambda q: "Yes" if q.is_active else "No"),
]

PASSWORD_RECOVERY_FIELDS = [
    {"key": "security_questions_enabled", "label": "Security Questions Enabled", "kind": "bool"},
]


def list_security_questions():
    return SecurityQuestion.query.order_by(
        SecurityQuestion.sort_order, SecurityQuestion.id).all()


def values_from_security_question(q):
    return {f["key"]: getattr(q, f["key"]) for f in SECURITY_QUESTION_FIELDS}


def create_security_question(data):
    q = SecurityQuestion(**data)
    db.session.add(q)
    db.session.commit()
    return q


def update_security_question(q, data):
    for k, v in data.items():
        setattr(q, k, v)
    db.session.commit()


def delete_security_question(q):
    db.session.delete(q)
    db.session.commit()


def _add_security_question(stdscr):
    data = ui.run_form(stdscr, "New Security Question", SECURITY_QUESTION_FIELDS,
                       dict(SECURITY_QUESTION_NEW_DEFAULTS))
    if data is None:
        return
    if not data.get("text"):
        ui.show_message(stdscr, "Question text is required.", error=True)
        return
    create_security_question(data)


def _edit_security_question(stdscr, q):
    data = ui.run_form(stdscr, "Edit Security Question", SECURITY_QUESTION_FIELDS,
                       values_from_security_question(q))
    if data is None:
        return
    if not data.get("text"):
        ui.show_message(stdscr, "Question text is required.", error=True)
        return
    update_security_question(q, data)


def _delete_security_question(stdscr, q):
    # Real gap reported live (2026-09-25): deactivating (not deleting)
    # is the safe way to retire a question -- past answers referencing
    # it by text keep working either way, but deleting just removes it
    # from the sysop's own list, not from anyone's answer history.
    if ui.confirm(stdscr, f"Delete question:\n\n  {q.text}\n\n"
                          "Existing user answers to it are kept but it "
                          "can never be offered again -- consider Edit "
                          "-> Active=No instead if you might want it back."):
        delete_security_question(q)


def _run_security_questions(stdscr):
    ui.run_list(
        stdscr, "Security Questions", SECURITY_QUESTION_COLUMNS,
        list_security_questions,
        on_add=_add_security_question, on_edit=_edit_security_question,
        on_delete=_delete_security_question,
    )


def _run_password_recovery(stdscr):
    """Real gap reported live (2026-09-25): the security-question step
    used to be hardcoded on with no admin control at all -- sysop had
    repeated complaints it felt too personal, and wanted a way to turn
    it off now that SMTP-based recovery (see the SMTP status line
    below) is a real alternative. Email recovery itself has no separate
    switch here -- it already sends automatically whenever SMTP is
    configured (see the main cfg menu's Network/SMTP-equivalent
    section, or Admin -> SMTP Settings on the web side); this form is
    only about the security-question step."""
    settings = PasswordRecoverySettings.get()
    smtp = SmtpConfig.get()
    smtp_line = ("Email recovery: AVAILABLE (SMTP is configured)" if smtp.enabled
                else "Email recovery: NOT available (SMTP isn't configured)")
    values = {f["key"]: getattr(settings, f["key"]) for f in PASSWORD_RECOVERY_FIELDS}
    data = ui.run_form(stdscr, "Password Recovery Settings", PASSWORD_RECOVERY_FIELDS,
                       values, help_lines=[smtp_line])
    if data is None:
        return
    for k, v in data.items():
        setattr(settings, k, v)
    db.session.commit()


SCREENS = [
    ("users", "Users", _run_users),
    ("pending", "Awaiting Approval", _pending),
    ("inactive", "Inactive Users", _inactive),
    ("sessions", "Online Now / Kick Web Session", _sessions),
    ("activity", "Activity Log", _activity),
    ("bans", "IP Bans", _run_bans),
    ("whitelist", "IP Allowlist", _whitelist),
    ("filters", "Word Filters", _run_word_filters),
    ("autoban", "Login Auto-Ban Settings", _run_auto_ban_config),
    ("regattempts", "Registration Attempts", _run_registration_attempts),
    ("customfields", "Custom Profile Fields", _custom_fields),
    ("builtinfields", "Built-in Profile Fields", _builtin_fields),
    ("nuquestions", "New-User Questionnaire", _newuser_questions),
    ("secquestions", "Security Questions", _run_security_questions),
    ("pwrecovery", "Password Recovery Settings", _run_password_recovery),
    ("resetlinks", "Password Reset Links", _reset_links),
]


def run(stdscr):
    items = [(key, label) for key, label, _fn in SCREENS]
    screens = {key: fn for key, _label, fn in SCREENS}
    while True:
        choice = ui.run_menu(stdscr, "Users & Security", items)
        if choice is None:
            return
        screens[choice](stdscr)
