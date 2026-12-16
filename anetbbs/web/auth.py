# anetbbs/web/auth.py
"""
Authentication blueprint for user login, registration, and logout
"""
from copy import copy
import random
import ipaddress
import hmac
import secrets
import threading
import time
import idna
from datetime import datetime, timedelta
from urllib.parse import urlsplit
from sqlalchemy.exc import IntegrityError

from flask import (Blueprint, render_template, redirect, url_for, flash, abort,
                   request, current_app, session as flask_session)
from flask_login import login_user, logout_user, login_required, current_user
from wtforms import StringField, PasswordField, SubmitField, SelectField
from wtforms.validators import DataRequired, EqualTo, Length, Regexp, ValidationError
from flask_wtf import FlaskForm
from werkzeug.security import generate_password_hash, check_password_hash

from .validators import PermissiveEmail as Email
from ..models import (db, User, PasswordResetToken, RegistrationAttempt,
                      UserSecurityAnswer, SecurityQuestion,
                      PasswordRecoverySettings,
                      EmailVerifyToken, AutoBanConfig)
from ..features.rate_limit import rate_limit
from ..features.i18n import FormTranslations, current_language, translate as _t


def _active_security_questions():
    """Ordered question text for every sysop-enabled security question.
    The single source of truth for both the registration form's choices
    and the /forgot decoy-question pool -- see SecurityQuestion's own
    docstring in models.py for why this replaced a hardcoded list."""
    return [q.text for q in SecurityQuestion.query
            .filter_by(is_active=True)
            .order_by(SecurityQuestion.sort_order, SecurityQuestion.id)
            .all()]


def _security_questions_enabled():
    return PasswordRecoverySettings.get().security_questions_enabled


# In-memory country-lookup cache: ip -> (country_code, expiry_timestamp)
_geoip_cache: dict = {}
_geoip_lock = threading.Lock()
# Real gap found in a security/performance audit: entries here were
# written on every cache miss but never evicted -- expiry is only
# checked on READ, so a stale entry for an IP that never comes back
# just sits in the dict forever. On a long-running production process
# with BLOCKED_COUNTRIES set (this feature exists specifically to
# reject scanner/credential-stuffing traffic, so every distinct
# attacking source IP gets its own permanent entry), this is the same
# "quiet unbounded creep on a long-running worker" shape as the
# v1.0.21 incident, and structurally the same bug
# features/rate_limit.py's own _buckets dict already has a fix for
# (probabilistic sweep on write). Same pattern here.
_GEOIP_SWEEP_PROBABILITY = 500  # ~1-in-500 writes triggers a sweep


def _sweep_stale_geoip_entries():
    now = time.time()
    stale_ips = [ip for ip, (_country, expiry) in _geoip_cache.items()
                if expiry < now]
    for ip in stale_ips:
        del _geoip_cache[ip]


def _client_ip():
    """Best-effort client IP.

    Real gap found in a full auth-security audit: this used to read the
    client-supplied X-Forwarded-For header directly, with no concept of
    whether the request actually came through a trusted reverse proxy --
    any direct connection (bypassing the sysop's real nginx, if any)
    could set an arbitrary value here to (a) spoof past the IP-ban and
    country-block checks below, or (b) worse, make the login-rate-limit
    auto-ban land on an arbitrary VICTIM IP instead of the attacker's
    own, since features/rate_limit.py's bucket is keyed on the real
    request.remote_addr while this function used to read the spoofable
    header instead -- a mismatch that meant the attacker's own
    throttling reset normally while an innocent IP got banned. Now just
    request.remote_addr, matching rate_limit.py's own key exactly.
    web_app.py's ProxyFix (opt-in via TRUST_PROXY_HEADERS, see its own
    comment there) is the ONLY place X-Forwarded-For is trusted, and
    only rewrites remote_addr itself when the sysop has explicitly
    confirmed Flask sits behind their own trusted proxy -- so this
    function doesn't need to know or care which case it's in.
    """
    return request.remote_addr or ''


def _cidr_match(ip_str, cidr_list):
    """Return True if ip_str matches any entry in cidr_list (IP strings or CIDR strings)."""
    import ipaddress as _ipa
    try:
        addr = _ipa.ip_address(ip_str)
    except ValueError:
        return False
    for entry in cidr_list:
        try:
            if addr in _ipa.ip_network(entry, strict=False):
                return True
        except ValueError:
            if entry == ip_str:
                return True
    return False


def _ip_is_whitelisted(ip):
    """Return True if ip matches any IpWhitelist row. Whitelisted IPs bypass all blocks."""
    if not ip:
        return False
    try:
        from ..models import IpWhitelist
        rows = IpWhitelist.query.with_entities(IpWhitelist.cidr).all()
        return _cidr_match(ip, [r.cidr for r in rows])
    except Exception:
        return False


def _ip_is_banned(ip):
    """Return True if `ip` matches any active IpBan row. Whitelisted IPs always return False."""
    if not ip:
        return False
    if _ip_is_whitelisted(ip):
        return False
    try:
        from ..models import IpBan
        from datetime import datetime as _dt
        # Real gap found in a security audit: this used to load EVERY
        # IpBan row ever created (expired ones included) on every
        # single login/registration request, then filter expiry in
        # Python. Because _auto_ban_ip() below inserts a new row every
        # time the login rate limiter trips, and a public BBS is a
        # routine target for scanners/credential-stuffing bots, this
        # table only grows -- and so did the per-request cost, the
        # same "quiet unbounded creep on a long-running worker" shape
        # as this project's own v1.0.21 production incident. Filtering
        # expiry in SQL means an expired row costs nothing once it's
        # actually expired, instead of being fetched and discarded
        # forever.
        now = _dt.utcnow()
        rows = (IpBan.query
                .filter(db.or_(IpBan.expires_at.is_(None), IpBan.expires_at >= now))
                .with_entities(IpBan.cidr).all())
        return _cidr_match(ip, [r.cidr for r in rows])
    except Exception:
        return False


def _auto_ban_ip(ip):
    """Write an IpBan row for ip using the sysop-configured AutoBanConfig
    (see /admin/ip-bans). No-op if auto-ban is disabled, ip is empty, or
    ip is already banned/whitelisted. Duration comes from
    ban_duration_hours (0 = permanent, matching the manual-ban form's
    "TTL days, 0 = permanent" convention)."""
    if not ip or _ip_is_whitelisted(ip):
        return
    try:
        cfg = AutoBanConfig.get()
        if not cfg.enabled:
            return
        from ..models import IpBan
        if IpBan.query.filter_by(cidr=ip).first():
            return
        expires_at = (datetime.utcnow() + timedelta(hours=cfg.ban_duration_hours)
                      if cfg.ban_duration_hours else None)
        reason = (f'Auto-ban: login rate limit exceeded '
                  f'({cfg.attempt_limit} attempts / {cfg.window_seconds // 60 or 1} min)')
        db.session.add(IpBan(cidr=ip, reason=reason, banned_by_id=None,
                             expires_at=expires_at))
        db.session.commit()
        # Piggyback a low-frequency purge of long-expired rows onto the
        # "a new ban just happened" event -- keeps the table itself
        # bounded over time (not just the per-request query cost,
        # already fixed in _ip_is_banned() above) without needing a
        # separate cron job. Random 1-in-20 sample rather than every
        # call, since this is a cheap DELETE but there's no reason to
        # pay it on every single auto-ban.
        import random as _random
        if _random.randint(1, 20) == 1:
            try:
                cutoff = datetime.utcnow() - timedelta(days=7)
                IpBan.query.filter(IpBan.expires_at.isnot(None),
                                   IpBan.expires_at < cutoff).delete()
                db.session.commit()
            except Exception:
                db.session.rollback()
        try:
            current_app.logger.warning('Auto-banned IP %s: %s (expires %s)',
                                       ip, reason, expires_at or 'never')
        except RuntimeError:
            pass
    except Exception:
        db.session.rollback()


def _ip_country_blocked(ip):
    """Return True if ip's country is in BLOCKED_COUNTRIES.
    Uses ip-api.com (free, no registration). Results cached in-memory for 1 hour.
    Fails open — returns False on any network error so a downed lookup never locks out users."""
    if not ip:
        return False
    try:
        blocked = current_app.config.get('BLOCKED_COUNTRIES', '')
        if not blocked:
            return False
        countries = {c.strip().upper() for c in blocked.split(',') if c.strip()}
        if not countries:
            return False

        now = time.time()
        with _geoip_lock:
            entry = _geoip_cache.get(ip)
            if entry and entry[1] > now:
                return entry[0] in countries

        import urllib.request, json as _json
        url = f'http://ip-api.com/json/{ip}?fields=countryCode'
        with urllib.request.urlopen(url, timeout=2) as resp:  # nosec B310 -- hardcoded ip-api.com host, only the query param varies
            data = _json.loads(resp.read())
        country = (data.get('countryCode') or '').upper()

        with _geoip_lock:
            _geoip_cache[ip] = (country, now + 3600)
            if random.randint(1, _GEOIP_SWEEP_PROBABILITY) == 1:
                _sweep_stale_geoip_entries()

        return country in countries
    except Exception:
        return False


def _login_rate_exceeded():
    """Side-effect fired when the login rate limiter trips — permanently bans the source IP."""
    _auto_ban_ip(_client_ip())


def _log_activity(user_id, activity_type, details=None, caller_log_id=None):
    """Record a UserActivity row. Best-effort — never raise on failure.

    Thin, request-aware wrapper around the shared
    anetbbs.core.activity_log.log_activity() (which has no `request`
    dependency, so it can also be called from the asyncio terminal
    session code — see Session._log_activity()). `caller_log_id`
    defaults to whatever login session is active in flask_session
    (stashed by the login route below), so every other existing call
    site here (register, password reset, etc.) gets correlated to the
    active session automatically without passing it explicitly.
    """
    from ..core.activity_log import log_activity
    log_activity(
        user_id, activity_type, details,
        ip_address=_client_ip(),
        user_agent=request.headers.get('User-Agent') or '',
        service='web',
        caller_log_id=caller_log_id if caller_log_id is not None
                     else flask_session.get('caller_log_id'))

auth_bp = Blueprint('auth', __name__, url_prefix='/auth')


def _password_recovery_origin():
    """Return a configured origin, independently of all request headers."""
    raw = current_app.config.get('PUBLIC_BASE_URL') or ''
    if not raw:
        domain = current_app.config.get('BBS_DOMAIN') or ''
        raw = domain if '://' in domain else f'https://{domain}' if domain else ''
    if not isinstance(raw, str) or not raw:
        raise ValueError('Set PUBLIC_BASE_URL or BBS_DOMAIN for password recovery')
    # urlsplit strips some control characters; reject them before parsing.
    if any(c.isspace() or ord(c) < 32 for c in raw) or '\\' in raw:
        raise ValueError('Password recovery origin contains invalid characters')
    try:
        parts = urlsplit(raw)
        port = parts.port
        if (parts.scheme not in ('http', 'https') or not parts.hostname
                or parts.username is not None or parts.password is not None
                or parts.path not in ('', '/') or '?' in raw or '#' in raw
                or (port is not None and not 0 < port <= 65535)):
            raise ValueError
        host = parts.hostname
        if ':' in host:
            host = str(ipaddress.IPv6Address(host))
        else:
            # Built-in IDNA2003 maps e.g. faß to fass, a different DNS
            # origin. Use browsers' non-transitional UTS46 identity.
            host = idna.encode(host, uts46=True, std3_rules=True,
                               transitional=False).decode('ascii').lower()
    except (ValueError, UnicodeError):
        raise ValueError('Password recovery requires a valid HTTP(S) origin') from None
    if ':' in host:  # Preserve IPv6 authority brackets.
        host = f'[{host}]'
    authority = host + (f':{port}' if port is not None else '')
    return f'{parts.scheme}://{authority}'


@auth_bp.before_request
def _check_password_recovery_host():
    """Reject alternate hosts only on the sensitive recovery endpoints."""
    if request.endpoint not in {
            'auth.forgot_password', 'auth.security_question_verify',
            'auth.reset_password'}:
        return
    try:
        origin = urlsplit(_password_recovery_origin())
    except ValueError as exc:
        if request.endpoint == 'auth.forgot_password':
            # Keep the generic response independent of account existence.
            # Token issuance below fails closed when no origin is configured.
            return
        current_app.logger.error('Password recovery unavailable: %s', exc)
        abort(503)
    try:
        host = request.host
        supplied = urlsplit('http://' + host)
        supplied_host = supplied.hostname or ''
        if ':' in supplied_host:
            supplied_host = str(ipaddress.IPv6Address(supplied_host))
        default_port = 443 if origin.scheme == 'https' else 80
        matches = (supplied_host == origin.hostname
                   and (supplied.port if supplied.port is not None else default_port)
                   == (origin.port if origin.port is not None else default_port)
                   and supplied.username is None and supplied.password is None
                   and not (supplied.path or supplied.query or supplied.fragment)
                   and not any(c.isspace() or ord(c) < 32 for c in host)
                   and '\\' not in host)
    except ValueError:
        matches = False
    if not matches:
        abort(400, description='Use the configured public host for password recovery.')

# Real gap found in a security/performance audit: login()'s check used
# to be `if user is None or not user.check_password(...)`. Python's
# `or` short-circuits, so a NONEXISTENT username never reached
# check_password() at all -- a login for a real username with a wrong
# password took as long as the (deliberately slow) hash verification,
# while a nonexistent username returned almost instantly. Both cases
# already show the same generic "Invalid username or password"
# message, but the response TIMING itself is a distinguishable
# username-enumeration side channel regardless. Always running a real
# hash verification -- against this fixed dummy hash when there's no
# real user to check against -- makes the two cases statistically
# indistinguishable by timing. Computed once at import time (not per
# request) so a flood of login attempts against nonexistent usernames
# doesn't ALSO pay the cost of re-hashing this dummy value every time.
_DUMMY_PASSWORD_HASH = generate_password_hash('not-a-real-password-timing-normalization')

# Registration rate limit — at most this many attempts per IP per window.
REGISTER_LIMIT_COUNT = 3
REGISTER_LIMIT_WINDOW_MINUTES = 60

# Password-reset token TTL.
PASSWORD_RESET_TTL_HOURS = 2
PASSWORD_RESET_COOLDOWN = timedelta(minutes=5)


class AuthForm(FlaskForm):
    """Translate bound form text for each request, never at import time."""
    class Meta(FlaskForm.Meta):
        def get_translations(self, form):
            return FormTranslations()

    _label_keys = {
        'Username': 'auth.username',
        'Email': 'auth.email',
        'Password': 'auth.password',
        'Confirm Password': 'auth.confirm_password',
        'Login': 'auth.login',
        'Register': 'auth.register',
        'Invite Code': 'auth.invite_code',
        'Username or Email': 'auth.username_or_email',
        'Send Reset Link': 'auth.send_reset_link',
        'New Password': 'auth.new_password',
        'Set Password': 'auth.set_password',
    }
    _message_keys = {
        'Username must be between 3 and 80 characters': 'validation.username_length',
        'Username must start with a letter or digit, and only use letters, digits, spaces, dot, apostrophe, hyphen, or underscore.': 'validation.username_characters',
        'Password must be at least 6 characters': 'validation.password_length',
        'Passwords must match': 'validation.passwords_match',
        'Invalid email address.': 'validation.email',
    }

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        for field in self:
            default = field.label.text
            if default in self._label_keys:
                field.label.text = _t(self._label_keys[default], default)
            # WTForms reuses the class-level validator instances. Copy before
            # translating their custom messages so another request's language
            # cannot leak into this form.
            field.validators = [copy(validator) for validator in field.validators]
            for validator in field.validators:
                default = getattr(validator, 'message', None)
                if default in self._message_keys:
                    validator.message = _t(self._message_keys[default], default)
        for number in range(1, 4):
            question = getattr(self, f'question_{number}', None)
            answer = getattr(self, f'answer_{number}', None)
            if question is not None:
                question.label.text = _t('auth.security_question_number',
                                         'Security Question {number}', number=number)
            if answer is not None:
                answer.label.text = _t('auth.answer_number', 'Answer {number}', number=number)


class LoginForm(AuthForm):
    """Login form"""
    username = StringField('Username', validators=[DataRequired(), Length(min=3, max=80)])
    password = PasswordField('Password', validators=[DataRequired()])
    submit = SubmitField('Login')


class RegisterForm(AuthForm):
    """Registration form"""
    username = StringField('Username', validators=[
        DataRequired(),
        Length(min=3, max=80, message='Username must be between 3 and 80 characters'),
        # Real gap found in a full access-control audit: this had no
        # character restriction at all, unlike terminal registration's
        # equivalent (core/session.py's handle_registration(), which
        # has always required this exact charset) -- a web-registered
        # username containing '/'/'..'/CR/LF could break path
        # construction (features/anetcraft.py's save-file path,
        # separately fixed) or field-injection into DOS door dropfiles
        # (games/dropfile.py) and DOSBox/dosemu autoexec generation
        # (games/door_runner.py).
        Regexp(r"^[A-Za-z0-9][A-Za-z0-9 ._'\-]{1,79}$",
              message="Username must start with a letter or digit, and only "
                      "use letters, digits, spaces, dot, apostrophe, hyphen, "
                      "or underscore.")
    ])
    email = StringField('Email', validators=[DataRequired(), Email()])
    password = PasswordField('Password', validators=[
        DataRequired(),
        Length(min=6, message='Password must be at least 6 characters')
    ])
    password2 = PasswordField('Confirm Password', validators=[
        DataRequired(),
        EqualTo('password', message='Passwords must match')
    ])
    # Real gap reported live (2026-09-25): these used to be unconditionally
    # DataRequired -- every registration was forced through 3 personal
    # security questions with no way for a sysop to turn that off. Left
    # un-required at the class level; __init__ below adds DataRequired
    # back only when PasswordRecoverySettings.security_questions_enabled
    # is on (and active questions actually exist to choose from) --
    # register()/the template both also check security_questions_enabled
    # to hide the fields entirely rather than just leaving them optional
    # and confusing.
    question_1 = SelectField('Security Question 1', validators=[])
    answer_1   = StringField('Answer 1', validators=[Length(min=0, max=200)])
    question_2 = SelectField('Security Question 2', validators=[])
    answer_2   = StringField('Answer 2', validators=[Length(min=0, max=200)])
    question_3 = SelectField('Security Question 3', validators=[])
    answer_3   = StringField('Answer 3', validators=[Length(min=0, max=200)])
    # Optional invite code -- see REGISTRATION_INVITE_CODE's own comment
    # in config.py. Left un-required at the class level like the security
    # questions above; the template only shows the field at all when a
    # code is actually configured.
    invite_code = StringField('Invite Code', validators=[Length(min=0, max=80)])
    submit = SubmitField('Register')

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        choices = [(q, q) for q in _active_security_questions()]
        self.security_questions_enabled = bool(choices) and _security_questions_enabled()
        # SelectField.pre_validate() checks submitted data against
        # .choices unconditionally -- NOT gated on DataRequired -- so
        # when the feature is off (fields are left un-submitted, see
        # the template's {% if %} guard) an empty POST value ('') must
        # itself be a valid choice, or validation fails with "Not a
        # valid choice" even though the field isn't required anymore.
        if self.security_questions_enabled:
            self.question_1.choices = choices
            self.question_2.choices = choices
            self.question_3.choices = choices
            for q_field, a_field in (
                (self.question_1, self.answer_1),
                (self.question_2, self.answer_2),
                (self.question_3, self.answer_3),
            ):
                q_field.validators = [DataRequired()]
                a_field.validators = [DataRequired(), Length(min=2, max=200)]
        else:
            # A SelectField with nothing submitted for it processes to
            # .data = None (process_formdata() no-ops on an empty
            # valuelist), not '' -- so choices=[('', '')] alone still
            # fails pre_validate's `self.data == v` scan (None != '').
            # Pin .data explicitly rather than relying on what an
            # absent field happens to process to.
            self.question_1.choices = [('', '')]
            self.question_2.choices = [('', '')]
            self.question_3.choices = [('', '')]
            self.question_1.data = ''
            self.question_2.data = ''
            self.question_3.data = ''

    def validate_username(self, field):
        if User.query.filter(
            db.func.lower(User.username) == field.data.lower()
        ).first():
            raise ValidationError(_t('validation.username_taken', 'Username already taken. Please choose a different one.'))
        # A new username can't match another account's display or real
        # name either (both are used to deliver network mail).
        # Generic role names (see RESERVED_NAMES) are allowed only for the
        # very first account, which becomes the sysop.
        from ..messaging.recipients import name_conflict
        if name_conflict(field.data, None) and User.query.first() is not None:
            raise ValidationError(_t('validation.username_taken', 'Username already taken. Please choose a different one.'))

    def validate_email(self, field):
        if User.query.filter(
            db.func.lower(User.email) == field.data.lower()
        ).first():
            raise ValidationError(_t('validation.email_registered', 'Email already registered. Please use a different one.'))

    def validate_invite_code(self, field):
        required = current_app.config.get('REGISTRATION_INVITE_CODE', '')
        if required and not hmac.compare_digest(
                (field.data or '').encode('utf-8', 'replace'),
                required.encode('utf-8', 'replace')):   # constant time (audit L-17)
            raise ValidationError(_t('validation.invite_code', 'Incorrect invite code.'))

    def validate_question_2(self, field):
        if field.data and field.data == self.question_1.data:
            raise ValidationError(_t('validation.different_question', 'Please choose a different question.'))

    def validate_question_3(self, field):
        if field.data and (field.data == self.question_1.data
                           or field.data == self.question_2.data):
            raise ValidationError(_t('validation.different_question', 'Please choose a different question.'))


@rate_limit('login',
           limit=lambda: AutoBanConfig.get().attempt_limit,
           window=lambda: AutoBanConfig.get().window_seconds,
           on_exceed=_login_rate_exceeded)
def _check_login_rate_limit():
    """Charge the login quota only for a validated credential submission."""


@auth_bp.route('/login', methods=['GET', 'POST'])
def login():
    """Login page"""
    if current_user.is_authenticated:
        return redirect(url_for('main.index'))

    ip = _client_ip()
    # IP ban check — refuse the login attempt entirely.
    if _ip_is_banned(ip):
        flash(_t('auth.ip_banned', 'Your IP has been banned. Contact the sysop if you believe this is a mistake.'), 'danger')
        abort(403)
    # Country block check.
    if _ip_country_blocked(ip):
        flash(_t('auth.region_blocked', 'Access from your region is not permitted.'), 'danger')
        abort(403)

    form = LoginForm()
    if form.validate_on_submit():
        _check_login_rate_limit()
        user = User.query.filter(
            db.func.lower(User.username) == form.username.data.lower()
        ).first()

        if user is None:
            # Always run a real hash verification -- see
            # _DUMMY_PASSWORD_HASH's own comment above -- so this path
            # takes statistically the same time as a real username
            # with a wrong password, not a short-circuited instant return.
            check_password_hash(_DUMMY_PASSWORD_HASH, form.password.data)
            flash(_t('auth.invalid_credentials', 'Invalid username or password'), 'danger')
            return redirect(url_for('auth.login'))
        if not user.check_password(form.password.data):
            flash(_t('auth.invalid_credentials', 'Invalid username or password'), 'danger')
            return redirect(url_for('auth.login'))

        # Login bookkeeping commits and expires this ORM object. Do not
        # adopt a generation created by a concurrent password reset when
        # login_user later reloads it.
        verified_auth_version = user.auth_version

        if not user.is_active:
            flash(_t('auth.account_deactivated', 'Your account has been deactivated. Please contact an administrator.'), 'warning')
            return redirect(url_for('auth.login'))

        if getattr(user, 'is_locked', False):
            flash(_t('auth.account_locked', 'This account is locked. Contact the sysop.'), 'danger')
            return redirect(url_for('auth.login'))

        # Block unverified accounts.
        if not getattr(user, 'is_verified', True) and not user.is_admin:
            from ..mailer import email_verify_enabled
            if (current_app.config.get('NUV_ENABLED')
                    and getattr(user, 'email_verified', False)):
                flash(_t('auth.approval_pending', 'Your account is awaiting sysop approval. '
                         'Try again later.'), 'warning')
            elif current_app.config.get('REGISTRATION_REQUIRE_VERIFIED_EMAIL') or email_verify_enabled():
                flash(_t('auth.verify_before_login', 'Please verify your email address before logging in. '
                         'Check your inbox for the verification link.'), 'warning')
            elif current_app.config.get('NUV_ENABLED'):
                flash(_t('auth.approval_pending', 'Your account is awaiting sysop approval. '
                         'Try again later.'), 'warning')
            else:
                flash(_t('auth.account_unverified', 'Your account has not been verified. Contact the sysop.'), 'warning')
            return redirect(url_for('auth.login'))
        
        # Update login information
        user.update_login()

        if user.auth_version != verified_auth_version:
            logout_user()
            flash('Invalid username or password', 'danger')
            return redirect(url_for('auth.login'))

        login_user(user, remember=True)
        flask_session['language'] = user.language or 'en'
        # Caller log row — best effort, never block the login. Created
        # BEFORE _log_activity('login') and its id stashed in
        # flask_session so every UserActivity event logged for the rest
        # of this login (here and at every other _log_activity() call
        # site: register, password reset, etc.) correlates back to this
        # session for the admin drill-down view.
        try:
            from ..models import CallerLog
            _cl = CallerLog(
                user_id=user.id, username=user.username,
                service='web', ip_address=_client_ip())
            db.session.add(_cl)
            db.session.commit()
            flask_session['caller_log_id'] = _cl.id
            try:
                from ..echomail.interbbs_sync import post_lastcaller_to_interbbs
                post_lastcaller_to_interbbs(_cl)
            except Exception:
                pass
            try:
                from ..echomail.fsxnet_sync import post_lastcall_to_fsxnet
                post_lastcall_to_fsxnet(user, 'web')
            except Exception:
                pass
        except Exception:
            db.session.rollback()
        _log_activity(user.id, 'login')
        try:
            from ..features.webhooks import fire
            fire('login', {'user': user.username, 'service': 'web'})
        except Exception:
            pass
        # Real-time "X just logged in" alert for every other online user
        # (terminal and web) -- see models.PresenceEvent's docstring.
        try:
            from ..models import PresenceEvent
            db.session.add(PresenceEvent(
                user_id=user.id, username=user.username,
                kind='login', protocol='web'))
            db.session.commit()
        except Exception:
            db.session.rollback()
        # Random MOTD pick.
        try:
            from ..models import MotdEntry
            import random
            pool = MotdEntry.query.filter_by(is_active=True).all()
            if pool:
                weighted = []
                for m in pool:
                    weighted.extend([m.text] * max(1, m.weight or 1))
                flash(f'☆ {random.choice(weighted)}', 'info')
        except Exception:
            pass
        # Achievement check — runs all rules and flashes any new awards.
        try:
            from ..features.achievements import check_for_user
            for code in check_for_user(user):
                flash(_t('auth.achievement_unlocked', '🏆 New achievement unlocked: {code}', code=code), 'success')
        except Exception:
            db.session.rollback()
        flash(_t('auth.welcome_back', 'Welcome back, {username}!', username=user.username), 'success')
        
        # Redirect to next page or home
        # Validate the post-login redirect target to prevent open-redirects.
        # Reject anything that isn't a same-origin local path: must start with
        # '/', must NOT start with '//' (protocol-relative URL: //evil.com),
        # must NOT start with '/\\' (Windows-path-like trick), and the parsed
        # URL must have an empty netloc (no host, no scheme).
        #
        # Real bug found live 2026-09-29: the login FORM posts to a plain
        # /login with no query string (see templates/auth/login.html), so
        # a `next` that arrived on the initial GET (e.g. Flask-Login's own
        # @login_required redirect, ?next=/terminal/) only ever reached
        # request.args on THAT GET -- by the time the form is actually
        # submitted, it's a POST with an empty query string, and
        # request.args.get('next') is always '' regardless of where the
        # visitor was originally headed. Every @login_required page on the
        # site silently dumped a not-yet-logged-in visitor back on the
        # home page after login instead of where they were trying to go.
        # Fixed by also carrying `next` through as a hidden form field
        # (added in the same template) and checking request.form here too.
        next_page = request.args.get('next') or request.form.get('next') or ''
        from urllib.parse import urlparse
        parsed = urlparse(next_page)
        is_safe = (
            next_page.startswith('/')
            and not next_page.startswith('//')
            and not next_page.startswith('/\\')
            and not parsed.netloc
            and not parsed.scheme
        )
        if not is_safe:
            next_page = url_for('main.index')
        
        return redirect(next_page)
    
    return render_template('auth/login.html', form=form)


@auth_bp.route('/register', methods=['GET', 'POST'])
def register():
    """Registration page — rate-limited per IP."""
    if current_user.is_authenticated:
        return redirect(url_for('main.index'))

    if not current_app.config.get('REGISTRATION_OPEN', True):
        flash(_t('auth.registration_closed', 'New account registration is currently closed.'), 'warning')
        return redirect(url_for('auth.login'))

    ip = _client_ip()
    if _ip_is_banned(ip):
        flash(_t('auth.registration_ip_blocked', 'Registrations from your IP are not permitted.'), 'danger')
        return redirect(url_for('auth.login'))
    if _ip_country_blocked(ip):
        flash(_t('auth.registration_region_blocked', 'Registrations from your region are not permitted.'), 'danger')
        return redirect(url_for('auth.login'))
    form = RegisterForm()

    # Rate limit BEFORE form validation so even invalid payloads count.
    if request.method == 'POST':
        window_start = datetime.utcnow() - timedelta(
            minutes=REGISTER_LIMIT_WINDOW_MINUTES)
        recent = RegistrationAttempt.query.filter(
            RegistrationAttempt.ip_address == ip,
            RegistrationAttempt.created_at >= window_start,
        ).count()
        if recent >= REGISTER_LIMIT_COUNT:
            db.session.add(RegistrationAttempt(
                ip_address=ip,
                username_attempted=request.form.get('username', '')[:80],
                success=False,
                error_reason='rate_limited',
                user_agent=(request.headers.get('User-Agent') or '')[:255],
            ))
            db.session.commit()
            flash(
                _t('auth.registration_rate_limited', 'Too many registration attempts from this IP — please wait '
                   '{minutes} minutes and try again.', minutes=REGISTER_LIMIT_WINDOW_MINUTES),
                'danger')
            return render_template('auth/register.html', form=form)

    if form.validate_on_submit():
        # Determine whether the new account should start unverified.
        from ..mailer import email_verify_enabled as _ev_enabled
        nuv_on = bool(current_app.config.get('NUV_ENABLED'))
        ev_on = _ev_enabled()
        verification_origin = None
        if current_app.config.get('REGISTRATION_REQUIRE_VERIFIED_EMAIL'):
            verification_origin = _strict_verification_origin()
            if nuv_on or not ev_on or not verification_origin:
                flash(_t('auth.registration_verification_unavailable',
                         'Email verification is temporarily unavailable. Please try again later.'), 'warning')
                return render_template('auth/register.html', form=form), 503
        start_unverified = nuv_on or ev_on
        user = User(
            username=form.username.data,
            email=form.email.data,
            language=current_language(),
            is_verified=(not start_unverified),
        )
        user.set_password(form.password.data)
        user.ensure_auth_version()  # revocable sessions (audit M-6)
        db.session.add(user)
        db.session.add(RegistrationAttempt(
            ip_address=ip,
            username_attempted=form.username.data[:80],
            success=True,
            user_agent=(request.headers.get('User-Agent') or '')[:255],
        ))
        # Real gap found in a full auth-security audit: no try/except
        # existed around this flush -- validate_username()/
        # validate_email() above already pre-check for a collision, but
        # on a genuine race (two concurrent registrations of the same
        # username/email, both passing that pre-check before either
        # commits) the flush here raised an unhandled IntegrityError,
        # surfacing as a raw 500 instead of a friendly "already taken"
        # message. Same fix already made for the identical gap in
        # core/user_manager.py's create_user() (the terminal
        # registration path).
        try:
            db.session.flush()   # get user.id before saving answers
        except IntegrityError as exc:
            db.session.rollback()
            if 'username' in str(exc.orig).lower():
                flash(_t('auth.username_taken', 'That username is already taken.'), 'danger')
            else:
                flash(_t('auth.email_registered', 'That email address is already registered.'), 'danger')
            return render_template('auth/register.html', form=form)

        # Save security questions chosen during registration
        for i, (q_field, a_field) in enumerate([
            (form.question_1, form.answer_1),
            (form.question_2, form.answer_2),
            (form.question_3, form.answer_3),
        ], 1):
            q = (q_field.data or '').strip()
            a = (a_field.data or '').strip()
            if q and a and q in _active_security_questions():
                db.session.add(UserSecurityAnswer(
                    user_id=user.id,
                    question=q,
                    answer_hash=UserSecurityAnswer.hash_answer(a),
                ))

        db.session.commit()
        _log_activity(user.id, 'register')

        try:
            from ..features.social_queue import maybe_queue_user_milestone
            maybe_queue_user_milestone(User.query.count())
        except Exception:
            current_app.logger.exception('maybe_queue_user_milestone failed')

        if nuv_on:
            # NUV needs an actual sysop click to resolve -- unlike email
            # verification (self-service, user clicks their own emailed
            # link, is_verified flips with zero admin involvement), an
            # NUV-gated account just sits in the queue until someone
            # goes looking for it under Admin -> Pending Users.
            from ..features.notify import notify_admins
            notify_admins(
                'nuv_pending',
                title=f'New user pending approval: {user.username}',
                body=f'{user.username} ({user.email}) registered and is '
                     f'waiting for NUV sysop approval.',
                target_url='/admin/pending-users')

        # Email verification path — send link and redirect to "check your email" page.
        if ev_on:
            from ..mailer import send_verification_email
            token = secrets.token_urlsafe(32)
            db.session.add(EmailVerifyToken(
                user_id=user.id,
                token=token,
                expires_at=datetime.utcnow() + timedelta(hours=24),
            ))
            db.session.commit()
            verify_url = _email_verification_url(token, verification_origin)
            ok, err = send_verification_email(user, verify_url)
            if not ok:
                current_app.logger.warning(
                    'Verification email send failed for %s: %s', user.username, err)
            return render_template('auth/verify_sent.html', email=user.email)

        if start_unverified:
            # Real access-control gap found in a full audit: with NUV_ENABLED
            # on and email verification off, execution used to fall straight
            # through to login_user() below -- logging the brand-new,
            # still-unverified account in immediately and completely
            # bypassing the sysop-approval queue this whole code path exists
            # to enforce. login()'s own is_verified check (above) only ever
            # runs on a LATER, separate login -- never here.
            return render_template('auth/pending_approval.html', username=user.username)

        flash(_t('auth.account_created', 'Account created successfully! Welcome, {username}!', username=user.username), 'success')

        # Real gap found live (2026-09-01, reported by Jerry): a user
        # who registers straight into a session (no NUV/email
        # verification gate) never passes through login() above, so
        # this was the ONE path into the site that skipped
        # user.update_login() and the CallerLog write entirely --
        # login_count/last_login stayed stuck at their defaults
        # (0/never) and the admin caller log showed nothing for that
        # user's very first session, no matter how long they stayed
        # online, until (if ever) they logged out and back in through
        # the real login() route. Mirrors login()'s own identical
        # block so a brand-new account is tracked from its first
        # session, not just its second.
        user.update_login()
        login_user(user, remember=True)
        flask_session['language'] = user.language or 'en'
        try:
            from ..models import CallerLog
            _cl = CallerLog(
                user_id=user.id, username=user.username,
                service='web', ip_address=_client_ip())
            db.session.add(_cl)
            db.session.commit()
            flask_session['caller_log_id'] = _cl.id
            try:
                from ..echomail.interbbs_sync import post_lastcaller_to_interbbs
                post_lastcaller_to_interbbs(_cl)
            except Exception:
                pass
            try:
                from ..echomail.fsxnet_sync import post_lastcall_to_fsxnet
                post_lastcall_to_fsxnet(user, 'web')
            except Exception:
                pass
        except Exception:
            db.session.rollback()
        _log_activity(user.id, 'login')
        try:
            from ..features.webhooks import fire
            fire('login', {'user': user.username, 'service': 'web'})
        except Exception:
            pass

        # Real-time "X just logged in" alert for every other online user
        # (terminal and web) -- see models.PresenceEvent's docstring. This
        # block is separate from login()'s identical one: a brand-new
        # account that registers straight into a session (no NUV/email
        # verification gate) never passes through login(), so without this
        # a new-user registration silently never notified anyone -- the
        # real gap reported live (2026-08-27).
        try:
            from ..models import PresenceEvent
            db.session.add(PresenceEvent(
                user_id=user.id, username=user.username,
                kind='login', protocol='web'))
            db.session.commit()
        except Exception:
            db.session.rollback()

        # Welcome PM from the sysop. Best-effort, never blocks registration.
        try:
            from ..models import User as _U, PrivateMessage as _PM
            sysop = _U.query.filter_by(is_admin=True).order_by(_U.id).first()
            if sysop and sysop.id != user.id:
                bbs_name = current_app.config.get('BBS_NAME', 'this BBS')
                content = (
                    f"Welcome to {bbs_name}, {user.username}!\n\n"
                    "Take the 60-second tour: /tour\n\n"
                    "A few places to check out first:\n"
                    "  • Tools → Statistics — see what's happening\n"
                    "  • Tools → Bulletins — the sysop's news\n"
                    "  • Tools → Calendar — upcoming events\n"
                    "  • Chat → MRC / IRC — real-time chat with users\n"
                    "  • Game Center — door games + built-ins\n"
                    "  • Profile → Edit — set up your tagline + AKAs\n\n"
                    "Need anything? Reply to this message and I'll see it. — Sysop")
                db.session.add(_PM(
                    sender_id=sysop.id,
                    recipient_id=user.id,
                    subject=f'Welcome to {bbs_name}!',
                    body=content,
                    created_at=datetime.utcnow()))
                db.session.commit()
        except Exception:
            db.session.rollback()
        return redirect(url_for('main.index'))

    if request.method == 'POST':
        # Validation failed — record the failed attempt for rate-limit accounting
        db.session.add(RegistrationAttempt(
            ip_address=ip,
            username_attempted=request.form.get('username', '')[:80],
            success=False,
            error_reason='validation_failed',
            user_agent=(request.headers.get('User-Agent') or '')[:255],
        ))
        db.session.commit()

    return render_template('auth/register.html', form=form)


@auth_bp.route('/logout', methods=['GET', 'POST'])
@login_required
def logout():
    """Logout the current user. Only a POST (CSRF-protected) logs out;
    a GET -- an old bookmark, or another site's <img> -- just shows a
    confirm button (audit M-6/A-14)."""
    if request.method == 'GET':
        from flask import render_template_string
        return render_template_string(
            '{% extends "base.html" %}{% block content %}'
            '<div class="container py-4"><form method="post" action="{{ url_for(\'auth.logout\') }}" data-logout-form>'
            '<input type="hidden" name="csrf_token" value="{{ csrf_token() }}">'
            '<button class="btn btn-primary" type="submit">{{ t("nav.logout", "Logout") }}</button>'
            '</form></div>{% endblock %}')
    if request.form.get('everywhere'):
        # "Log out everywhere": revoke every session and remember cookie.
        current_user.revoke_sessions()
        db.session.commit()
    uid = current_user.id
    uname = current_user.username
    flask_session['language'] = current_language()
    # Fix for a real bug found live: CallerLog.duration_seconds was
    # declared on the model and shown in two admin templates but never
    # written anywhere -- every row showed 0s. Written here, before
    # popping the correlation id, using the same flask_session-stashed
    # CallerLog.id the login route above set.
    try:
        _cl_id = flask_session.get('caller_log_id')
        if _cl_id:
            from ..models import CallerLog
            _cl = CallerLog.query.get(_cl_id)
            if _cl is not None:
                _cl.duration_seconds = int(
                    (datetime.utcnow() - _cl.started_at).total_seconds())
                db.session.commit()
    except Exception:
        db.session.rollback()
    # Delete this browser session's presence row -- now that UserSession
    # supports multiple rows per user (session_key, see model docstring),
    # leaving it around after logout would just be a permanently stale
    # row instead of self-overwriting on the next login the way the old
    # unique=True design implicitly did.
    try:
        _sk = flask_session.get('presence_session_key')
        if _sk:
            from ..models import UserSession
            UserSession.query.filter_by(session_key=_sk).delete()
            db.session.commit()
    except Exception:
        db.session.rollback()
    # Socket.IO retains the handshake cookie. Deleting presence and clearing
    # this HTTP cookie alone cannot close its already-open, possibly idle TCP.
    from ..web_app import socketio
    socketio.revoke_web_session(uid, flask_session.get('presence_session_key'))
    # Real-time "X just logged out" alert -- see models.PresenceEvent's
    # docstring. Recorded before logout_user() invalidates current_user,
    # using the uid/uname already captured above for the same reason.
    try:
        from ..models import PresenceEvent
        db.session.add(PresenceEvent(
            user_id=uid, username=uname, kind='logout', protocol='web'))
        db.session.commit()
    except Exception:
        db.session.rollback()
    logout_user()
    _log_activity(uid, 'logout')
    flask_session.pop('caller_log_id', None)
    flask_session.pop('presence_session_key', None)
    flash(_t('auth.logged_out', 'You have been logged out.'), 'info')
    return redirect(url_for('main.index'))


# ---------------------------------------------------------------------------
# Password reset flow
# ---------------------------------------------------------------------------

class ForgotPasswordForm(AuthForm):
    """Step 1: user submits their email/username; we issue a token."""
    identifier = StringField('Username or Email', validators=[
        DataRequired(), Length(min=3, max=120)])
    submit = SubmitField('Send Reset Link')


class ResetPasswordForm(AuthForm):
    """Step 2: user submits a new password along with the token."""
    password = PasswordField('New Password', validators=[
        DataRequired(), Length(min=6)])
    password2 = PasswordField('Confirm Password', validators=[
        DataRequired(), EqualTo('password', message='Passwords must match')])
    submit = SubmitField('Set Password')


@auth_bp.route('/forgot', methods=['GET', 'POST'])
@rate_limit('forgot_password', limit=10, window=300)
def forgot_password():
    """Request a password-reset token by username or email.

    If the account has security questions, the user is redirected to the
    self-service verify page.  Otherwise the token is logged to the journal
    and the sysop passes the link out-of-band.

    SECURITY: found in a full auth-security audit -- this used to redirect
    to the security-question verify page ONLY when a real, active account
    with security answers matched, and fall through to a generic "if that
    account exists" message otherwise. Since registration requires 3
    security questions, that redirect target was itself a reliable
    username/email enumeration oracle for almost every real account. Now
    EVERY submission with a syntactically plausible identifier redirects
    to the SAME verify page -- a nonexistent account (or one with no
    security questions on file) gets a random DECOY question that can
    never be answered correctly, indistinguishable from the real flow by
    redirect target or page content. An account that genuinely has no
    security questions still gets its real reset token issued/emailed in
    the background here, same as before -- only the visible page changes.

    SECURITY (round 2): a RESIDUAL timing oracle remained even after the
    above -- the "no security questions on file" branch did a real DB
    insert + commit + (when SMTP is configured) a synchronous email
    send before responding, while the "no such account" and "has
    security questions" branches did none of that. An attacker timing
    responses could still distinguish "real account with no security
    questions" from the other two cases purely by latency, even though
    the redirect target and page content were already identical. The
    email send -- real network I/O to a remote mail server, by far the
    slowest and most attacker-measurable part of this branch's cost,
    and unboundedly so against a greylisting server -- is now
    backgrounded (same fire-and-forget pattern already used for
    poll_now()/poll_binkp_node() elsewhere in this codebase). The
    token generation + DB write stay synchronous: a local SQLite
    commit is fast and low-variance enough that it isn't a
    meaningfully exploitable signal on its own, and keeping it
    synchronous avoids changing this route's "token is issued by the
    time the response comes back" contract that other code (and
    tests) depend on.
    """
    if current_user.is_authenticated:
        return redirect(url_for('main.index'))

    form = ForgotPasswordForm()
    if form.validate_on_submit():
        ident = form.identifier.data.strip()
        user = (User.query.filter(db.func.lower(User.username) == ident.lower()).first()
                or User.query.filter_by(email=ident).first())

        real_answers = list(user.security_answers) if (user and user.is_active) else []
        questions_enabled = _security_questions_enabled()

        # Real gap reported live (2026-09-25): a sysop can now turn the
        # security-question step off entirely (repeated complaints that
        # it felt too personal, now that SMTP-based recovery is a real
        # alternative). With it off, EVERY matching active account goes
        # through the same "issue + email/log a reset token" path the
        # "no security questions on file" branch already used below
        # (same anti-enumeration/timing posture: synchronous fast local
        # DB write, backgrounded slow SMTP send -- see the SECURITY
        # round-2 docstring above for why that split is the accepted
        # line), and the question/verify step is skipped altogether
        # rather than shown with a decoy.
        if (not questions_enabled) or (user and user.is_active and not real_answers):
            if user and user.is_active:
                _issue_reset_token_and_notify(user)

            if not questions_enabled:
                return render_template('auth/forgot_password_sent.html')

        if questions_enabled:
            nonce = secrets.token_urlsafe(24)
            flask_session['sq_nonce'] = nonce
            flask_session['sq_attempts'] = 0
            if real_answers:
                # Deterministic per account (audit M-7): re-submitting
                # /forgot always shows the same question, exactly like the
                # decoy below, so the two can't be told apart.
                import hashlib
                ordered = sorted(real_answers, key=lambda a: a.id)
                key = (current_app.config.get('SECRET_KEY') or '').encode()
                digest = hmac.new(key, f'sq:{user.id}'.encode(), hashlib.sha256).hexdigest()
                chosen = ordered[int(digest, 16) % len(ordered)]
                flask_session['sq_user_id'] = user.id
                flask_session['sq_answer_id'] = chosen.id
                flask_session.pop('sq_decoy_question', None)
            else:
                # No real account/question to bind to -- a fixed-pool decoy
                # question that can never be answered correctly. Deterministic
                # per identifier (not re-randomized on every submit) so a
                # user who mistypes and resubmits sees a consistent question,
                # same as the real flow always shows the same chosen question.
                active_questions = _active_security_questions()
                import hashlib
                idx = int(hashlib.sha256(ident.encode('utf-8', errors='replace'))
                          .hexdigest(), 16) % max(1, len(active_questions))
                flask_session['sq_user_id'] = None
                flask_session['sq_answer_id'] = None
                flask_session['sq_decoy_question'] = (
                    active_questions[idx] if active_questions
                    else 'What was the name of your first pet?')
            return redirect(url_for('auth.security_question_verify'))

    return render_template('auth/forgot_password.html', form=form)


def _issue_reset_token_and_notify(user):
    """Issues a fresh PasswordResetToken for `user` and emails it (if
    SMTP is configured) or logs the link for the sysop to relay by
    hand. Factored out of forgot_password() since it's now needed both
    for "no security questions on file" (questions feature on) and
    "every matching account" (questions feature off) -- see the
    SECURITY docstrings on forgot_password() for the timing/enumeration
    reasoning this preserves: the DB write here stays synchronous, only
    the SMTP send is backgrounded."""
    try:
        origin = _password_recovery_origin()
    except ValueError as exc:
        current_app.logger.error('Password recovery unavailable: %s', exc)
        return
    # Per-account cooldown: the route's per-IP limit alone let several
    # addresses fill one person's inbox. Same page either way, so the
    # cooldown reveals nothing about the account.
    recent = PasswordResetToken.query.filter(
        PasswordResetToken.user_id == user.id,
        PasswordResetToken.used_at.is_(None),
        PasswordResetToken.created_at >= datetime.utcnow() - PASSWORD_RESET_COOLDOWN).first()
    if recent is not None:
        current_app.logger.info('Password reset for %s skipped: one was sent %s',
                                user.username, recent.created_at)
        return
    token = secrets.token_urlsafe(32)
    db.session.add(PasswordResetToken(
        user_id=user.id,
        token=token,
        auth_version=user.auth_version,
        expires_at=datetime.utcnow() + timedelta(hours=PASSWORD_RESET_TTL_HOURS),
        requested_ip=_client_ip(),
    ))
    db.session.commit()
    reset_url = origin + url_for('auth.reset_password', token=token, _external=False)
    from ..mailer import smtp_enabled, send_password_reset_email
    if smtp_enabled():
        # Re-query by ID inside the thread's own app context rather
        # than passing the live `user` ORM object across threads --
        # it's bound to this request's scoped session, which gets torn
        # down once this request ends, matching the same
        # pass-an-ID-not-a-live-object pattern already used by
        # poll_network_now()/poll_binkp_node() elsewhere in this
        # codebase for the exact same reason.
        app = current_app._get_current_object()
        user_id = user.id

        def _send_reset_email(app, user_id, reset_url):
            with app.app_context():
                u = User.query.get(user_id)
                if u:
                    send_password_reset_email(u, reset_url)

        threading.Thread(target=_send_reset_email,
                         args=(app, user_id, reset_url),
                         daemon=True).start()
    else:
        current_app.logger.info(
            'Password reset requested for user %s — reset URL: %s',
            user.username, reset_url)
    _log_activity(user.id, 'password_reset_requested')


SQ_MAX_FAILURES = 5
SQ_LOCKOUT = timedelta(hours=1)


def _sq_account_locked(user):
    return bool(user is not None and user.sq_locked_until
                and user.sq_locked_until > datetime.utcnow())


def _sq_record_failure(user):
    """Count a wrong security answer on the account itself (audit M-1).
    After SQ_MAX_FAILURES the account's question step locks for
    SQ_LOCKOUT, regardless of session, cookie, or client IP, and the
    account holder is told."""
    if user is None:
        return
    user.sq_failed_count = (user.sq_failed_count or 0) + 1
    if user.sq_failed_count >= SQ_MAX_FAILURES:
        user.sq_failed_count = 0
        user.sq_locked_until = datetime.utcnow() + SQ_LOCKOUT
        db.session.commit()
        _log_activity(user.id, 'security_question_lockout')
        try:
            from ..features.notify import notify
            notify(user.id, 'security',
                   title='Password recovery locked',
                   body=('Several wrong answers were given to your security '
                         'question. Recovery by security question is paused '
                         'for an hour. If this was not you, consider changing '
                         'your password and security answers.'))
        except Exception:
            current_app.logger.exception('security-question lockout notice failed')
        _email_lockout_notice_async(user.email)
    else:
        db.session.commit()


def _email_lockout_notice_async(address):
    if not address:
        return
    import threading
    app = current_app._get_current_object()

    def _send():
        try:
            with app.app_context():
                from ..mailer import smtp_enabled, send_email
                if smtp_enabled():
                    send_email(address, 'Password recovery temporarily locked',
                               'Several wrong answers were given to your '
                               'security question, so recovery by security '
                               'question is paused for an hour. If this was '
                               'not you, consider changing your password and '
                               'security answers.')
        except Exception:
            app.logger.exception('security-question lockout email failed')
    threading.Thread(target=_send, daemon=True, name='sq-lockout-mail').start()


def _clear_sq_session():
    for key in ('sq_nonce', 'sq_user_id', 'sq_answer_id', 'sq_decoy_question',
               'sq_attempts'):
        flask_session.pop(key, None)


@auth_bp.route('/forgot/verify', methods=['GET', 'POST'])
@rate_limit('security_question_verify', limit=10, window=300)
def security_question_verify():
    """Self-service password recovery via security question.

    SECURITY: found in a full auth-security audit -- no rate limit or
    attempt cap existed, and session state was never cleared on a wrong
    guess, so the SAME question could be brute-forced indefinitely in
    one browser session with no throttle beyond typing speed. Now caps
    at 5 guesses per /forgot session (tracked in flask_session, reset by
    a fresh /forgot submission) on top of the route-level rate limit,
    and also handles the decoy-question case forgot_password() sets up
    for a nonexistent/answerless account -- see that function's own
    docstring for why.
    """
    if current_user.is_authenticated:
        return redirect(url_for('main.index'))

    # Defense in depth: a sysop can disable this step entirely
    # (PasswordRecoverySettings). forgot_password() itself never sends
    # anyone here once that's off, but a stale bookmark/session from
    # before it was turned off shouldn't still work.
    if not _security_questions_enabled():
        _clear_sq_session()
        return redirect(url_for('auth.forgot_password'))

    nonce = flask_session.get('sq_nonce')
    if not nonce:
        flash(_t('auth.session_expired', 'Session expired. Please try again.'), 'warning')
        return redirect(url_for('auth.forgot_password'))

    user_id = flask_session.get('sq_user_id')
    answer_id = flask_session.get('sq_answer_id')
    decoy_question = flask_session.get('sq_decoy_question')

    qa = None
    if user_id and answer_id:
        qa = UserSecurityAnswer.query.get(answer_id)
        if qa is None or qa.user_id != user_id:
            _clear_sq_session()
            flash(_t('auth.session_expired', 'Session expired. Please try again.'), 'warning')
            return redirect(url_for('auth.forgot_password'))
        question = qa.question
    elif decoy_question:
        question = decoy_question
    else:
        _clear_sq_session()
        flash(_t('auth.session_expired', 'Session expired. Please try again.'), 'warning')
        return redirect(url_for('auth.forgot_password'))

    error = None
    if request.method == 'POST':
        attempts = flask_session.get('sq_attempts', 0) + 1
        flask_session['sq_attempts'] = attempts
        if attempts > 5:
            _clear_sq_session()
            flash(_t('auth.too_many_attempts', 'Too many attempts. Please start over.'), 'danger')
            return redirect(url_for('auth.forgot_password'))

        raw = request.form.get('answer', '').strip()
        account = db.session.get(User, user_id) if user_id else None
        locked = _sq_account_locked(account)
        if not raw:
            error = _t('auth.answer_required', 'Please enter your answer.')
        elif locked:
            # Audit M-1: while the account is locked, answers are not
            # checked at all. Same response and same hashing cost as a
            # wrong answer, so a lock doesn't reveal that the account
            # exists.
            check_password_hash(_DUMMY_PASSWORD_HASH, raw)
            error = _t('auth.incorrect_answer', 'Incorrect answer. Please try again.')
        elif qa is not None and qa.check_answer(raw):
            # Correct — issue reset token and send user straight to reset page
            _clear_sq_session()
            user = db.session.get(User, user_id)
            if user is not None:
                user.sq_failed_count = 0
                user.sq_locked_until = None
            if user is None:
                flash(_t('auth.session_expired', 'Session expired. Please try again.'), 'warning')
                return redirect(url_for('auth.forgot_password'))
            token = secrets.token_urlsafe(32)
            db.session.add(PasswordResetToken(
                user_id=user_id,
                token=token,
                auth_version=user.auth_version,
                expires_at=datetime.utcnow() + timedelta(hours=PASSWORD_RESET_TTL_HOURS),
                requested_ip=_client_ip(),
            ))
            db.session.commit()
            _log_activity(user_id, 'password_reset_via_security_question')
            return redirect(url_for('auth.reset_password', token=token))
        else:
            # Decoy questions (qa is None) always land here -- there is
            # no correct answer, by design. Still run a real hash
            # verification (see _DUMMY_PASSWORD_HASH's own comment) so
            # this branch costs the same as a real qa with a wrong
            # answer, instead of a short-circuited instant return.
            if qa is None:
                check_password_hash(_DUMMY_PASSWORD_HASH, raw)
            else:
                _sq_record_failure(account)
            error = _t('auth.incorrect_answer', 'Incorrect answer. Please try again.')

    return render_template('auth/security_question_verify.html',
                           question=question, error=error)


@auth_bp.route('/reset/<token>', methods=['GET', 'POST'])
def reset_password(token):
    """Apply a password-reset token and let the user set a new password."""
    if current_user.is_authenticated:
        return redirect(url_for('main.index'))

    rt = PasswordResetToken.query.filter_by(token=token).first()
    if rt is None or not rt.is_valid:
        flash(_t('auth.invalid_reset_link', 'Reset link is invalid or has expired.'), 'danger')
        return redirect(url_for('auth.forgot_password'))

    form = ResetPasswordForm()
    if form.validate_on_submit():
        if not rt.apply_password(form.password.data):
            db.session.rollback()
            flash(_t('auth.invalid_reset_link', 'Reset link is invalid or has expired.'), 'danger')
            return redirect(url_for('auth.forgot_password'))
        db.session.commit()
        _log_activity(rt.user.id, 'password_reset_applied')
        flash(_t('auth.password_updated', 'Password updated. You can log in now.'), 'success')
        return redirect(url_for('auth.login'))

    return render_template('auth/reset_password.html', form=form, token=token)


# ---------------------------------------------------------------------------
# Email verification
# ---------------------------------------------------------------------------

def _strict_verification_origin():
    """Use the same canonical origin as account recovery, with HTTPS required."""
    try:
        origin = _password_recovery_origin()
    except ValueError:
        return None
    return origin if origin.startswith('https://') else None


def _email_verification_url(token, origin):
    # Configured origin first (audit L-13): a forged Host header must not
    # pick where the emailed link points. The request host is used only
    # when the sysop has configured neither PUBLIC_BASE_URL nor BBS_DOMAIN.
    if not origin:
        try:
            origin = _password_recovery_origin()
        except ValueError:
            origin = None
    if origin:
        return origin.rstrip('/') + url_for('auth.verify_email', token=token, _external=False)
    return url_for('auth.verify_email', token=token, _external=True)


@auth_bp.route('/verify/<token>')
def verify_email(token):
    """Click-through email verification link."""
    vt = EmailVerifyToken.query.filter_by(token=token).first()
    if vt is None or not vt.is_valid:
        flash(_t('auth.invalid_verification_link', 'Verification link is invalid or has expired. '
                 'Contact the sysop or try registering again.'), 'danger')
        return redirect(url_for('auth.login'))

    user = vt.user
    require_password = current_app.config.get('REGISTRATION_REQUIRE_VERIFIED_EMAIL')
    if require_password and (not user.is_active or user.is_locked):
        return redirect(url_for('auth.login'))
    vt.used_at = datetime.utcnow()
    user.email_verified = True
    if current_app.config.get('NUV_ENABLED') and not user.is_verified:
        # Sysop approval is a separate gate: verifying the address must
        # not approve the account (or log it in).
        db.session.commit()
        _log_activity(user.id, 'email_verified')
        flash(_t('auth.email_verified_awaiting_approval',
                 'Email verified. Your account is now waiting for sysop approval.'), 'success')
        return redirect(url_for('auth.login'))
    user.is_verified = True
    db.session.commit()
    _log_activity(user.id, 'email_verified')
    if require_password:
        flash(_t('auth.email_verified_sign_in',
                 'Email verified. You can now sign in with your password.'), 'success')
        return redirect(url_for('auth.login'))
    login_user(user, remember=True)
    flask_session['language'] = user.language or 'en'
    return render_template('auth/verified.html', username=user.username)


@auth_bp.route('/verify/resend', methods=['GET', 'POST'])
@rate_limit('resend_verification', limit=10, window=300)
def resend_verification():
    """Let an unverified user request a new verification email."""
    if current_user.is_authenticated:
        return redirect(url_for('main.index'))

    error = None
    if request.method == 'POST':
        identifier = request.form.get('identifier', '').strip()
        pw = request.form.get('password', '')
        user = (User.query.filter(
                    db.func.lower(User.username) == identifier.lower()).first()
                or User.query.filter(
                    db.func.lower(User.email) == identifier.lower()).first())
        if user is None:
            # Always run a real hash verification -- see
            # _DUMMY_PASSWORD_HASH's own comment above -- so a
            # nonexistent identifier takes statistically the same time
            # as a real one with a wrong password, closing the
            # enumeration timing oracle login() already closes.
            check_password_hash(_DUMMY_PASSWORD_HASH, pw)
        elif user.check_password(pw) and not user.is_verified:
            from ..mailer import send_verification_email, email_verify_enabled
            if user.email_verified:
                flash(_t('auth.approval_pending', 'Your account is awaiting sysop approval. '
                         'Try again later.'), 'warning')
                return redirect(url_for('auth.login'))
            if not email_verify_enabled():
                flash(_t('auth.verification_disabled', 'Email verification is not enabled. Contact the sysop.'), 'warning')
                return redirect(url_for('auth.login'))
            verification_origin = None
            if current_app.config.get('REGISTRATION_REQUIRE_VERIFIED_EMAIL'):
                verification_origin = _strict_verification_origin()
                if current_app.config.get('NUV_ENABLED') or not verification_origin:
                    flash(_t('auth.registration_verification_unavailable',
                             'Email verification is temporarily unavailable. Please try again later.'), 'warning')
                    return redirect(url_for('auth.login'))
            token = secrets.token_urlsafe(32)
            db.session.add(EmailVerifyToken(
                user_id=user.id,
                token=token,
                expires_at=datetime.utcnow() + timedelta(hours=24),
            ))
            db.session.commit()
            verify_url = _email_verification_url(token, verification_origin)
            send_verification_email(user, verify_url)
            return render_template('auth/verify_sent.html', email=user.email)
        error = _t('auth.invalid_or_verified', 'Invalid credentials or account already verified.')

    return render_template('auth/resend_verification.html', error=error)
