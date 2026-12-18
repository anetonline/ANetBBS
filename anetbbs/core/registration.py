"""Persistent registration admission shared by the web and terminal."""

import hmac
import ipaddress
from datetime import datetime, timedelta

from sqlalchemy import func, select, text, update

from ..models import RegistrationAttempt, User, db


REGISTER_LIMIT_COUNT = 3
REGISTER_LIMIT_WINDOW_MINUTES = 60


def registration_ip(ip):
    """Use one key for IPv4 and its IPv4-mapped IPv6 representation."""
    try:
        address = ipaddress.ip_address(ip)
    except ValueError:
        return ip or ''
    return str(getattr(address, 'ipv4_mapped', None) or address)


def invite_matches(required, entered):
    return not required or hmac.compare_digest(
        (entered or '').encode('utf-8', 'replace'),
        required.encode('utf-8', 'replace'))


def reserve_registration_attempt(ip, username='', user_agent=''):
    """Charge an attempt before validation without holding a lock at a prompt."""
    table = RegistrationAttempt.__table__
    ip = registration_ip(ip)
    with db.engine.begin() as conn:
        if conn.dialect.name == 'sqlite':
            conn.execute(text('BEGIN IMMEDIATE'))
        elif conn.dialect.name == 'postgresql':
            conn.execute(select(func.pg_advisory_xact_lock(
                func.hashtext('registration_attempts'), func.hashtext(ip))))
        now = datetime.utcnow()
        recent = conn.scalar(select(func.count()).select_from(table).where(
            table.c.ip_address == ip,
            table.c.created_at >= now - timedelta(minutes=REGISTER_LIMIT_WINDOW_MINUTES)))
        allowed = recent < REGISTER_LIMIT_COUNT
        result = conn.execute(table.insert().values(
            ip_address=ip, username_attempted=username[:80],
            success=False, user_agent=user_agent[:255], created_at=now,
            error_reason='validation_failed' if allowed else 'rate_limited'))
        return result.inserted_primary_key[0] if allowed else None


def complete_registration_attempt(session, attempt_id, username):
    if attempt_id is not None:
        session.execute(update(RegistrationAttempt).where(
            RegistrationAttempt.id == attempt_id).values(
                username_attempted=username[:80], success=True, error_reason=None))


def registration_identity_conflict(session, username, email):
    """Serialize the final case-insensitive identity check and account insert."""
    from ..messaging.recipients import name_conflict

    conn = session.connection()
    if conn.dialect.name == 'sqlite':
        conn.execute(text('BEGIN IMMEDIATE'))
    elif conn.dialect.name == 'postgresql':
        conn.execute(select(func.pg_advisory_xact_lock(
            func.hashtext('registration_accounts'), 0)))

    if (session.scalar(select(User.id).where(func.lower(User.username) == username.lower()).limit(1))
            or (name_conflict(username, None, session=session)
                and session.scalar(select(User.id).limit(1)))):
        return 'username_taken'
    if session.scalar(select(User.id).where(func.lower(User.email) == email.lower()).limit(1)):
        return 'email_taken'
    return None
