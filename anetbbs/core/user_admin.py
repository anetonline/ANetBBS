"""User administration shared by the web admin (anetbbs/web/admin.py), the
terminal configuration tool (anetbbs-cfg's Users & Security section) and
the scriptable anetbbs-admin command, so each front end applies the same
rules.

Must be called inside a Flask app context with ``db`` bound. Nothing here
imports the web app, so the terminal tools stay quick to start.

The web admin protects the signed-in admin from demoting, deactivating,
locking or deleting their own account. The command-line front ends have
no signed-in account; they refuse instead to remove the last active
admin (``LastAdminError``), so a board is never left without one.
"""
import json
import re
import shlex
import secrets
from datetime import datetime, timedelta

import sqlalchemy as sa
from sqlalchemy.exc import IntegrityError

from ..models import (db, User, UserNote, UserAccessFlags, UserTimeBudget, UserField,
                      UserFieldValue, BuiltinFieldConfig, NewUserQuestion, IpWhitelist,
                      PasswordResetToken, PrivateMessage, UserSession, UserActivity)


class UserAdminError(ValueError):
    """A request the rules refuse; the message is for the sysop."""


class LastAdminError(UserAdminError):
    pass


# ---------------------------------------------------------------- lookup

def find_user(name_or_id):
    """A user by id or case-insensitive username."""
    s = str(name_or_id or '').strip()
    if not s:
        raise UserAdminError('No user given.')
    u = db.session.get(User, int(s)) if s.isdigit() else None
    if u is None:
        u = User.query.filter(db.func.lower(User.username) == s.lower()).first()
    if u is None:
        raise UserAdminError(f'No user {s!r}.')
    return u


def search_users(term='', limit=50):
    q = User.query
    if term:
        like = f'%{term}%'
        q = q.filter(db.or_(User.username.ilike(like), User.email.ilike(like)))
    return q.order_by(User.username).limit(limit).all()


def _other_active_admins(user):
    return (User.query.filter(User.is_admin.is_(True), User.is_active.is_(True),
                              db.or_(User.is_locked.is_(False), User.is_locked.is_(None)),
                              User.id != user.id).count())


def _guard_last_admin(user, is_admin, is_active, is_locked):
    still_admin = bool(is_admin) and bool(is_active) and not bool(is_locked)
    was_admin = bool(user.is_admin) and bool(user.is_active) and not bool(user.is_locked)
    if was_admin and not still_admin and _other_active_admins(user) == 0:
        raise LastAdminError(f'{user.username} is the only active admin: make another '
                             'account an admin first.')


# ---------------------------------------------------------------- accounts

_USERNAME_MIN, _USERNAME_MAX = 3, 80


def _check_username(username, exclude=None):
    username = (username or '').strip()
    if not _USERNAME_MIN <= len(username) <= _USERNAME_MAX:
        raise UserAdminError(f'A username is {_USERNAME_MIN} to {_USERNAME_MAX} characters.')
    other = User.query.filter(db.func.lower(User.username) == username.lower()).first()
    if other is not None and other is not exclude:
        raise UserAdminError('Username already taken.')
    return username


def _check_email(email, exclude=None):
    from email_validator import validate_email, EmailNotValidError
    email = (email or '').strip()
    try:
        # Same check as the web form's Email() validator: syntax only.
        validate_email(email, check_deliverability=False)
    except EmailNotValidError as exc:
        raise UserAdminError(f'Invalid email address: {exc}')
    other = User.query.filter_by(email=email).first()
    if other is not None and other is not exclude:
        raise UserAdminError('Email already registered.')
    return email


def _check_password(password):
    if len(password or '') < 6:
        raise UserAdminError('A password is at least 6 characters.')
    return password


def create_user(username, email, password=None, is_admin=False):
    """A new account (the web admin's Add User). With no password, a random
    one is set; returns (user, password)."""
    username = _check_username(username)
    email = _check_email(email)
    password = _check_password(password) if password else secrets.token_urlsafe(9)
    user = User(username=username, email=email, is_admin=bool(is_admin))
    user.set_password(password)
    user.ensure_auth_version()
    db.session.add(user)
    db.session.commit()
    return user, password


def set_identity(user, username=None, email=None):
    """Rename and/or change the email (unique, as on the web). A new email
    cancels any emailed links sent to the old one."""
    if username is not None and username.strip() != user.username:
        user.username = _check_username(username, exclude=user)
    if email is not None and email.strip().lower() != (user.email or '').lower():
        user.email = _check_email(email, exclude=user)
        user.cancel_emailed_links()
    db.session.commit()


def set_status(user, **flags):
    """Change is_admin / is_active / is_locked / is_verified /
    hide_from_last_callers / access_level / display_name. Refuses to leave
    the board with no active admin."""
    allowed = {'is_admin', 'is_active', 'is_locked', 'is_verified',
               'hide_from_last_callers', 'access_level', 'display_name'}
    unknown = set(flags) - allowed
    if unknown:
        raise UserAdminError('Unknown setting(s): ' + ', '.join(sorted(unknown)))
    _guard_last_admin(user, flags.get('is_admin', user.is_admin),
                      flags.get('is_active', user.is_active),
                      flags.get('is_locked', user.is_locked))
    if 'access_level' in flags:
        flags['access_level'] = int(flags['access_level'])
    if 'display_name' in flags:
        flags['display_name'] = ((flags['display_name'] or '').strip()[:100]) or None
    for k, v in flags.items():
        setattr(user, k, v)
    db.session.commit()


def set_password(user, password=None):
    """Set a password (at least 6 characters), or a random one if none;
    returns it."""
    password = _check_password(password) if password else secrets.token_urlsafe(9)
    user.set_password(password)
    db.session.commit()
    return password


# ---------------------------------------------------------------- deleting

def delete_blocked_message(username):
    """Explain the safe hard-delete path when history prevents deletion."""
    username_arg = shlex.quote(username)
    return (f'Could not delete {username}: related account history must be '
            'removed explicitly. From the ANetBBS install directory, first '
            f'preview it with `python -m tools.delete_user_and_related_data {username_arg}`. '
            'Review the rows carefully; add `--apply` only if you intend to '
            'permanently remove that account and its related records. '
            'Ban/Deactivate keeps the history and disables the account.')


def detach_messages(user_id):
    """Unlink the account from private messages first (kept for review;
    see messaging/recipients.detach_user_from_messages)."""
    from ..messaging.recipients import detach_user_from_messages
    return detach_user_from_messages(db.session.connection(), user_id)


def try_delete_user(user):
    """Delete only accounts with no dependent history; never leak an SQL error."""
    try:
        detach_messages(user.id)
        db.session.delete(user)
        db.session.commit()
        return True
    except IntegrityError:
        db.session.rollback()
        return False


# Columns that record which sysop *acted* on someone else's row. Purging
# that sysop must keep the row (it belongs to another user) and only
# clear the reference; deleting it erased other users' review history.
NULLIFY_USER_REFS = {('file_queue', 'reviewed_by_id')}


def user_fk_columns(conn):
    """Every schema column with an FK to users.id, except the message-party
    columns that deletion unlinks instead of deleting (fresh installs
    declare those FKs, upgraded ones don't)."""
    from ..messaging.recipients import PRESERVED_USER_REFS
    inspector = sa.inspect(conn)
    refs = []
    for table_name in inspector.get_table_names():
        if table_name == 'users':
            continue
        for fk in inspector.get_foreign_keys(table_name):
            if fk.get('referred_table') != 'users':
                continue
            for local_col, remote_col in zip(
                    fk.get('constrained_columns') or [],
                    fk.get('referred_columns') or []):
                if remote_col == 'id' and \
                        (table_name, local_col) not in PRESERVED_USER_REFS:
                    refs.append((table_name, local_col))
    return sorted(set(refs))


def user_related_row_counts(user_id):
    """A schema-derived preview of rows directly owned by a user."""
    conn = db.session.connection()
    refs = user_fk_columns(conn)
    metadata = sa.MetaData()
    rows = []
    for table_name, column_name in refs:
        if (table_name, column_name) in NULLIFY_USER_REFS:
            continue  # only the reference is cleared, nothing is deleted
        table = sa.Table(table_name, metadata, autoload_with=conn)
        count = conn.execute(
            sa.select(sa.func.count()).select_from(table).where(
                table.c[column_name] == user_id)).scalar_one()
        if count:
            rows.append((table_name, column_name, int(count)))
    return rows


def purge_user_and_related_rows(user_id):
    """Delete a user's FK-linked rows and account in one DB transaction.

    The caller requires an exact-username confirmation first. If another
    table depends on these records without a direct user FK, the database
    rejects the operation and the transaction rolls back atomically.
    """
    conn = db.session.connection()
    refs = user_fk_columns(conn)
    metadata = sa.MetaData()
    deleted = 0
    try:
        detach_messages(user_id)
        for table_name, column_name in refs:
            table = sa.Table(table_name, metadata, autoload_with=conn)
            if (table_name, column_name) in NULLIFY_USER_REFS:
                conn.execute(sa.update(table).where(
                    table.c[column_name] == user_id).values({column_name: None}))
                continue
            result = conn.execute(sa.delete(table).where(
                table.c[column_name] == user_id))
            deleted += max(0, result.rowcount or 0)
        conn.execute(sa.delete(User.__table__).where(User.id == user_id))
        db.session.commit()
        return deleted
    except Exception:
        db.session.rollback()
        raise


def delete_user(user, purge=False, confirm_username=None):
    """The command-line Delete: the safe delete, or with purge=True (and
    the exact username typed back) the account and every related record.
    Returns the number of related rows purged (0 for a safe delete)."""
    if bool(user.is_admin) and bool(user.is_active) and _other_active_admins(user) == 0:
        raise LastAdminError(f'{user.username} is the only active admin and cannot be deleted.')
    if purge:
        if (confirm_username or '').strip() != user.username:
            raise UserAdminError('The confirmation username did not match; nothing was deleted.')
        return purge_user_and_related_rows(user.id)
    if not try_delete_user(user):
        raise UserAdminError(delete_blocked_message(user.username))
    return 0


# ---------------------------------------------------------------- per-user extras

ACCESS_FLAGS = ('no_echomail', 'no_mrc', 'no_irc', 'no_games', 'no_qwk', 'no_files')


def get_access_flags(user):
    row = UserAccessFlags.query.filter_by(user_id=user.id).first()
    return {f: bool(getattr(row, f)) if row else False for f in ACCESS_FLAGS}


def set_access_flags(user, flags, updated_by='anetbbs-cfg'):
    unknown = set(flags) - set(ACCESS_FLAGS)
    if unknown:
        raise UserAdminError('Unknown access flag(s): ' + ', '.join(sorted(unknown)))
    row = UserAccessFlags.query.filter_by(user_id=user.id).first()
    if row is None:
        row = UserAccessFlags(user_id=user.id)
        db.session.add(row)
    for f, v in flags.items():
        setattr(row, f, bool(v))
    row.updated_by = updated_by
    db.session.commit()
    return row


def get_time_budget(user):
    b = UserTimeBudget.query.filter_by(user_id=user.id).first()
    return {'time_limit_min': b.time_limit_min if b else 0,
            'daily_limit_min': b.daily_limit_min if b else 0,
            'bank_minutes': b.bank_minutes if b else 0}


def set_time_budget(user, time_limit_min=0, daily_limit_min=0, bank_minutes=0):
    vals = {'time_limit_min': time_limit_min, 'daily_limit_min': daily_limit_min,
            'bank_minutes': bank_minutes}
    try:
        vals = {k: int(v or 0) for k, v in vals.items()}
    except (TypeError, ValueError):
        raise UserAdminError('Time budget values are whole numbers of minutes.')
    b = UserTimeBudget.query.filter_by(user_id=user.id).first()
    if b is None:
        b = UserTimeBudget(user_id=user.id)
        db.session.add(b)
    for k, v in vals.items():
        setattr(b, k, v)
    db.session.commit()
    return b


def list_notes(user):
    return (UserNote.query.filter_by(user_id=user.id)
            .order_by(UserNote.created_at.desc()).all())


def add_note(user, text, author=None):
    text = (text or '').strip()
    if not text:
        raise UserAdminError('A note needs text.')
    n = UserNote(user_id=user.id, author_id=author.id if author else None, note=text[:2000])
    db.session.add(n)
    db.session.commit()
    return n


def delete_note(user, note):
    if note.user_id != user.id:
        raise UserAdminError('That note belongs to another user.')
    db.session.delete(note)
    db.session.commit()


def get_custom_values(user):
    vals = {v.field_id: v.value for v in UserFieldValue.query.filter_by(user_id=user.id).all()}
    return [(f, vals.get(f.id, '')) for f in
            UserField.query.order_by(UserField.sort_order, UserField.id).all()]


def set_custom_value(user, field, value):
    value = (value or '').strip()
    row = UserFieldValue.query.filter_by(user_id=user.id, field_id=field.id).first()
    if value:
        if row:
            row.value = value[:2000]
        else:
            db.session.add(UserFieldValue(user_id=user.id, field_id=field.id, value=value[:2000]))
    elif row:
        db.session.delete(row)
    db.session.commit()


# ---------------------------------------------------------------- new-user approval

def pending_users():
    """Accounts awaiting new-user approval."""
    return User.query.filter_by(is_verified=False).order_by(User.created_at.desc()).all()


def approve_user(user, approver):
    user.is_verified = True
    db.session.commit()
    try:
        db.session.add(PrivateMessage(sender_id=approver.id, recipient_id=user.id,
                                      subject='Welcome — your account has been approved',
                                      body='Your account has been approved. Welcome aboard!'))
        db.session.commit()
    except Exception:   # the approval stands even if the welcome PM can't be sent
        db.session.rollback()


def reject_user(user):
    """Soft reject: deactivate but keep the row for audit."""
    set_status(user, is_active=False)


def inactive_users(days=90):
    days = int(days or 90)
    if days < 1:
        days = 90
    cutoff = datetime.utcnow() - timedelta(days=days)
    return (User.query.filter(db.or_(User.last_login.is_(None), User.last_login < cutoff))
            .filter(User.is_admin.is_(False)).filter(User.is_active.is_(True))
            .order_by(User.last_login.asc().nulls_first()).all())


def message_users(users, subject, body, sender):
    body = (body or '').strip()
    if not body:
        raise UserAdminError('A message needs a body.')
    subject = ((subject or '').strip() or 'We miss you!')[:200]
    for u in users:
        db.session.add(PrivateMessage(sender_id=sender.id, recipient_id=u.id,
                                      subject=subject, body=body))
    db.session.commit()
    return len(users)


# ---------------------------------------------------------------- custom fields

FIELD_TYPES = ('text', 'url', 'number', 'select', 'textarea')


def builtin_fields():
    from ..models import BUILTIN_FIELDS, get_builtin_field_config
    cfg = get_builtin_field_config()
    return [(name, label, cfg.get(name, True)) for name, label in BUILTIN_FIELDS]


def toggle_builtin_field(name):
    from ..models import BUILTIN_FIELDS
    if name not in {n for n, _ in BUILTIN_FIELDS}:
        raise UserAdminError('Unknown field.')
    row = BuiltinFieldConfig.query.filter_by(field_name=name).first()
    if row is None:
        row = BuiltinFieldConfig(field_name=name, enabled=False)
        db.session.add(row)
    else:
        row.enabled = not row.enabled
    db.session.commit()


def list_custom_fields():
    return UserField.query.order_by(UserField.sort_order, UserField.id).all()


def save_custom_field(data, field=None):
    label = (data.get('label') or '').strip()
    ftype = (data.get('field_type') or '').strip()
    if not 1 <= len(label) <= 100:
        raise UserAdminError('A label is 1 to 100 characters.')
    if not ftype or len(ftype) > 20:
        raise UserAdminError(f'Type is one of: {", ".join(FIELD_TYPES)}.')
    if field is None:
        raw = (data.get('name') or '').strip()
        if not 1 <= len(raw) <= 50:
            raise UserAdminError('A field name is 1 to 50 characters.')
        slug = re.sub(r'[^a-z0-9_]', '_', raw.lower())
        if UserField.query.filter_by(name=slug).first():
            raise UserAdminError('A field with that name already exists.')
        field = UserField(name=slug)
        db.session.add(field)
    field.label = label
    field.field_type = ftype
    field.required = bool(data.get('required'))
    field.show_in_profile = bool(data.get('show_in_profile'))
    field.sort_order = int(data.get('sort_order') or 0)
    opts = [l.strip() for l in (data.get('choices') or '').replace(',', '\n').splitlines() if l.strip()]
    field.choices = json.dumps(opts) if ftype == 'select' and opts else None
    db.session.commit()
    return field


def field_choices_text(field):
    try:
        return ', '.join(json.loads(field.choices)) if field.choices else ''
    except (ValueError, TypeError):
        return ''


# ---------------------------------------------------------------- new-user questions

def list_newuser_questions():
    return NewUserQuestion.query.order_by(NewUserQuestion.sort_order, NewUserQuestion.id).all()


def add_newuser_question(prompt, is_required=False, sort_order=0):
    prompt = (prompt or '').strip()
    if not prompt:
        raise UserAdminError('A question needs a prompt.')
    q = NewUserQuestion(prompt=prompt[:280], is_required=bool(is_required),
                        sort_order=int(sort_order or 0), is_active=True)
    db.session.add(q)
    db.session.commit()
    return q


# ---------------------------------------------------------------- IP allowlist

def list_whitelist():
    return IpWhitelist.query.order_by(IpWhitelist.created_at.desc()).all()


def add_whitelist(cidr, note=None, added_by=None):
    import ipaddress
    cidr = (cidr or '').strip()
    if not cidr:
        raise UserAdminError('IP / CIDR required.')
    try:
        ipaddress.ip_network(cidr, strict=False)
    except ValueError:
        raise UserAdminError(f'{cidr!r} is not an IP address or CIDR range.')
    if IpWhitelist.query.filter_by(cidr=cidr).first():
        raise UserAdminError('Already on the allowlist.')
    row = IpWhitelist(cidr=cidr, note=(note or '').strip() or None,
                      added_by_id=added_by.id if added_by else None)
    db.session.add(row)
    db.session.commit()
    return row


# ---------------------------------------------------------------- reset links, sessions, activity

def pending_reset_tokens():
    now = datetime.utcnow()
    rows = (PasswordResetToken.query
            .filter(PasswordResetToken.used_at.is_(None), PasswordResetToken.expires_at > now)
            .order_by(PasswordResetToken.created_at.desc()).all())
    return [r for r in rows if r.is_valid]


def revoke_reset_token(token):
    token.used_at = datetime.utcnow()
    db.session.commit()


def online_sessions(minutes=5):
    from ..core.presence_labels import classify
    cutoff = datetime.utcnow() - timedelta(minutes=minutes)
    rows = (UserSession.query.filter(UserSession.last_seen >= cutoff)
            .order_by(UserSession.last_seen.desc()).all())
    return [(r, classify(r.page)[0]) for r in rows]


def kick_web_session(session, reason='', actor=None):
    """Log out a web session on its next request, as the web admin's
    Who's Online kick does. Terminal sessions are kicked from
    anetbbs-monitor (NodeSpy), not here."""
    from ..core.presence_labels import classify
    protocol = classify(session.page)[0]
    if protocol != 'web':
        raise UserAdminError(f'That is a {protocol} session: kick it from anetbbs-monitor.')
    reason = (reason or '').strip() or 'Disconnected by sysop'
    session.kick_requested = True
    session.kick_reason = reason[:200]
    target = db.session.get(User, session.user_id) if session.user_id else None
    db.session.add(UserActivity(user_id=actor.id if actor else None,
                                activity_type='kick_web_session',
                                details=f'session {session.id} ({target.username if target else "?"}): {reason}',
                                service='cli'))
    db.session.commit()


def recent_activity(user=None, activity_type=None, limit=200):
    q = UserActivity.query
    if user is not None:
        q = q.filter(UserActivity.user_id == user.id)
    if activity_type:
        q = q.filter(UserActivity.activity_type == activity_type)
    return q.order_by(UserActivity.created_at.desc()).limit(limit).all()
