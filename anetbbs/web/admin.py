"""
Admin panel blueprint
"""
import sys
import os
import json
import re
import shlex
from datetime import datetime, timedelta
from time import monotonic
from flask import Blueprint, render_template, redirect, url_for, flash, request, abort, current_app
from flask_login import login_required, current_user
from wtforms import StringField, TextAreaField, SubmitField, BooleanField, PasswordField, IntegerField
from wtforms.validators import (DataRequired, Length, Optional, ValidationError,
                                NumberRange, Regexp)
from flask_wtf import FlaskForm
import sqlalchemy as sa

from sqlalchemy.exc import IntegrityError

from ..features.i18n import translate
from .validators import PermissiveEmail as Email
from ..models import (db, User, Board, Post, Message, Theme, UserSession,
                       UserActivity, RegistrationAttempt, PasswordResetToken,
                       UserField, UserFieldValue,
                       BuiltinFieldConfig, BUILTIN_FIELDS, get_builtin_field_config)

admin_bp = Blueprint('admin', __name__, url_prefix='/admin')

# Standardized on abort(403) along with every other admin blueprint (see
# access_control.py) -- this used to flash + redirect to the dashboard
# instead, the one outlier among 21 near-identical local implementations.
from .access_control import require_admin as admin_required


def _user_delete_blocked_message(username):
    """Explain the safe hard-delete path when history prevents ORM deletion."""
    username_arg = shlex.quote(username)
    return (f'Could not delete {username}: related account history must be '
            'removed explicitly. From the ANetBBS install directory, first '
            f'preview it with `python -m tools.delete_user_and_related_data {username_arg}`. '
            'Review the rows carefully; add `--apply` only if you intend to '
            'permanently remove that account and its related records. '
            'Ban/Deactivate keeps the history and disables the account.')


def _detach_messages(user_id):
    """Unlink the account from private messages first (kept for review;
    see messaging/recipients.detach_user_from_messages)."""
    from ..messaging.recipients import detach_user_from_messages
    return detach_user_from_messages(db.session.connection(), user_id)


def _try_delete_user(user):
    """Delete only accounts with no dependent history; never leak an SQL 500."""
    try:
        _detach_messages(user.id)
        db.session.delete(user)
        db.session.commit()
        return True
    except IntegrityError:
        db.session.rollback()
        return False


# Columns that record which sysop *acted* on someone else's row. Purging
# that sysop must keep the row (it belongs to another user) and only
# clear the reference; deleting it erased other users' review history.
_NULLIFY_USER_REFS = {('file_queue', 'reviewed_by_id')}


def _user_fk_columns(conn):
    """Find every schema column with an FK to users.id, except the
    message-party columns that deletion unlinks instead of deleting
    (fresh installs declare those FKs, upgraded ones don't)."""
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


def _user_related_row_counts(user_id):
    """Return a schema-derived preview of rows directly owned by a user."""
    conn = db.session.connection()
    refs = _user_fk_columns(conn)
    metadata = sa.MetaData()
    rows = []
    for table_name, column_name in refs:
        if (table_name, column_name) in _NULLIFY_USER_REFS:
            continue  # only the reference is cleared, nothing is deleted
        table = sa.Table(table_name, metadata, autoload_with=conn)
        count = conn.execute(
            sa.select(sa.func.count()).select_from(table).where(
                table.c[column_name] == user_id)).scalar_one()
        if count:
            rows.append((table_name, column_name, int(count)))
    return rows


def _purge_user_and_related_rows(user_id):
    """Delete a user's FK-linked rows and account in one DB transaction.

    The caller requires an exact-username confirmation first. If another
    table depends on these records without a direct user FK, the database
    rejects the operation and the transaction rolls back atomically.
    """
    conn = db.session.connection()
    refs = _user_fk_columns(conn)
    metadata = sa.MetaData()
    deleted = 0
    try:
        _detach_messages(user_id)
        for table_name, column_name in refs:
            table = sa.Table(table_name, metadata, autoload_with=conn)
            if (table_name, column_name) in _NULLIFY_USER_REFS:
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


# ---- Forms ----

class AddUserForm(FlaskForm):
    username = StringField('Username', validators=[DataRequired(), Length(min=3, max=80)])
    email = StringField('Email', validators=[DataRequired(), Email()])
    password = PasswordField('Password', validators=[DataRequired(), Length(min=6)])
    is_admin = BooleanField('Admin')
    submit = SubmitField('Add User')

    def validate_username(self, field):
        if User.query.filter(
                db.func.lower(User.username) == field.data.lower()).first():
            raise ValidationError('Username already taken.')

    def validate_email(self, field):
        if User.query.filter_by(email=field.data).first():
            raise ValidationError('Email already registered.')


class EditUserForm(FlaskForm):
    username = StringField('Username', validators=[DataRequired(), Length(min=3, max=80)])
    email = StringField('Email', validators=[DataRequired(), Email()])
    is_admin = BooleanField('Admin')
    is_active = BooleanField('Active')
    new_password = PasswordField('New Password (leave blank to keep current)', validators=[Optional(), Length(min=6)])
    submit = SubmitField('Update User')


class BoardForm(FlaskForm):
    name = StringField('Name', validators=[DataRequired(), Length(max=100)])
    description = TextAreaField('Description')
    category = StringField('Category / sub-conference (e.g. General, Tech)',
                           validators=[Length(max=80)])
    order = StringField('Order', validators=[DataRequired()])
    min_access_level = IntegerField(
        'Min Read Level (0=all, 10=registered, 50=VIP, 100=sysop)',
        validators=[Optional(), NumberRange(min=0, max=255)], default=10)
    min_write_level = IntegerField(
        'Min Write Level (blank = same as read level)',
        validators=[Optional(), NumberRange(min=0, max=255)], default=None)
    is_active = BooleanField('Active', default=True)
    submit = SubmitField('Save Board')


class BulletinForm(FlaskForm):
    title = StringField('Title', validators=[DataRequired(), Length(max=200)])
    content = TextAreaField('Content', validators=[DataRequired()])
    is_pinned = BooleanField('Pinned')
    expires_at = StringField('Expires At (Eastern time, YYYY-MM-DD HH:MM, leave blank for no expiry)', validators=[Optional()])
    submit = SubmitField('Save Bulletin')


class ThemeForm(FlaskForm):
    name = StringField('Name (slug)', validators=[DataRequired(), Length(max=50)])
    display_name = StringField('Display Name', validators=[DataRequired(), Length(max=100)])
    description = TextAreaField('Description')
    css_variables = TextAreaField('CSS Variables (JSON)', validators=[DataRequired()])
    is_default = BooleanField('Default Theme')
    is_active = BooleanField('Active', default=True)
    submit = SubmitField('Save Theme')


# ---- Routes ----

@admin_bp.route('/')
@login_required
@admin_required
def dashboard():
    """Admin dashboard"""
    five_min_ago = datetime.utcnow() - timedelta(minutes=5)
    thirty_days_ago = datetime.utcnow() - timedelta(days=30)
    one_day_ago = datetime.utcnow() - timedelta(days=1)

    # File queue + caller log are optional — guard imports so a partial DB
    # migration doesn't 500 the dashboard.
    pending_files = 0
    recent_callers = []
    try:
        from ..models import FileQueueEntry
        pending_files = FileQueueEntry.query.filter_by(status='pending').count()
    except Exception:
        db.session.rollback()
    try:
        from ..models import CallerLog
        from ..features.lastcallers import exclude_hidden_accounts
        recent_callers = (exclude_hidden_accounts(CallerLog.query)
                          .order_by(CallerLog.started_at.desc())
                          .limit(5).all())
    except Exception:
        db.session.rollback()

    stats = {
        'total_users': User.query.count(),
        'active_users': User.query.filter(User.last_login >= thirty_days_ago).count(),
        'total_posts': Post.query.count(),
        'total_boards': Board.query.count(),
        'total_messages': Message.query.count(),
        # Distinct users, not raw UserSession rows -- one person connected
        # via both web and SSH at once must still count as 1 here, not 2
        # (see models.UserSession's docstring for why multiple rows per
        # user are now possible).
        'online_users': (db.session.query(UserSession.user_id)
                         .filter(UserSession.last_seen >= five_min_ago)
                         .distinct().count()),
        'new_users_24h': User.query.filter(User.created_at >= one_day_ago).count(),
        'new_posts_24h': Post.query.filter(Post.created_at >= one_day_ago).count(),
        'pending_files': pending_files,
    }

    recent_users = User.query.order_by(User.created_at.desc()).limit(10).all()
    recent_logins = User.query.filter(User.last_login.isnot(None)).order_by(User.last_login.desc()).limit(10).all()
    online_sessions = UserSession.query.filter(UserSession.last_seen >= five_min_ago).all()

    # Recent scheduled-event firings — last 5 across all enabled events.
    # Surfaces TW2 maint / VACUUM / log rotate / anything else the
    # scheduler is running so the sysop notices failures without
    # navigating to /admin/events/. Guard the import + query: a missing
    # table on a fresh-from-.43-or-earlier install shouldn't 500 the
    # dashboard.
    recent_events = []
    try:
        from ..models import ScheduledEvent
        recent_events = (ScheduledEvent.query
                         .filter(ScheduledEvent.last_run_at.isnot(None))
                         .order_by(ScheduledEvent.last_run_at.desc())
                         .limit(5).all())
        # Pre-format the relative age so the template stays dumb.
        for ev in recent_events:
            delta = datetime.utcnow() - ev.last_run_at
            if delta < timedelta(minutes=1):
                ev.relative_age = 'just now'
            elif delta < timedelta(hours=1):
                ev.relative_age = f'{int(delta.total_seconds() // 60)}m ago'
            elif delta < timedelta(days=1):
                ev.relative_age = f'{int(delta.total_seconds() // 3600)}h ago'
            else:
                ev.relative_age = f'{delta.days}d ago'
    except Exception:
        db.session.rollback()
        recent_events = []

    import flask
    system_info = {
        'python_version': sys.version.split()[0],
        'flask_version': flask.__version__,
        'db_type': 'SQLite' if 'sqlite' in str(db.engine.url) else 'PostgreSQL',
    }

    # "Last upgraded" = mtime of the VERSION file in the install root.
    # update.sh rewrites VERSION on every upgrade (auto-update wrapper +
    # manual `bash update.sh` both refresh it), so its mtime is a good
    # proxy for "when did this install last receive a patch." Falls
    # back to None on permission errors or fresh-installs-from-checkout.
    try:
        install_root = current_app.config.get('INSTALL_DIR') or os.path.dirname(
            os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
        ver_mtime = os.path.getmtime(os.path.join(install_root, 'VERSION'))
        upgraded_at = datetime.utcfromtimestamp(ver_mtime)
        delta = datetime.utcnow() - upgraded_at
        if delta.total_seconds() < 60:
            relative = 'just now'
        elif delta < timedelta(hours=1):
            relative = f'{int(delta.total_seconds() // 60)} min ago'
        elif delta < timedelta(days=1):
            relative = f'{int(delta.total_seconds() // 3600)}h ago'
        else:
            relative = f'{delta.days}d ago'
        from ..core.tz import fmt_eastern
        system_info['last_upgraded_at'] = fmt_eastern(upgraded_at, '%Y-%m-%d %H:%M %Z')
        system_info['last_upgraded_relative'] = relative
    except OSError:
        system_info['last_upgraded_at'] = None
        system_info['last_upgraded_relative'] = None

    # "What's new" panel — pull the current VERSION's section out of
    # RELEASE.md so sysops see what changed when they upgrade. Pure best-
    # effort: a missing/unreadable RELEASE.md just hides the panel.
    whats_new = _extract_release_notes_for(current_app.config)

    # "Update available" banner — peek at the cached upstream-check the
    # /admin/upgrades/ page uses. If an upgrade is waiting, the dashboard
    # surfaces it without making the sysop go look. Reuses the in-process
    # 30s TTL cache so this doesn't add a network round-trip per page load.
    update_banner = None
    try:
        from .upgrades import _fetch_upstream, _version_newer
        from ..version import VERSION
        upstream, err = _fetch_upstream(current_app.config, force=False)
        if upstream and not err and _version_newer(upstream.get('version', ''), VERSION):
            update_banner = {
                'current': VERSION,
                'available': upstream.get('version'),
                'size_mb': round((upstream.get('size') or 0) / 1024 / 1024, 1),
            }
    except Exception:
        # Network hiccup or upgrades module not imported — never block
        # the dashboard for a banner that's nice-to-have.
        update_banner = None

    return render_template('admin/dashboard.html',
                           stats=stats,
                           recent_users=recent_users,
                           recent_logins=recent_logins,
                           online_sessions=online_sessions,
                           recent_callers=recent_callers,
                           system_info=system_info,
                           whats_new=whats_new,
                           update_banner=update_banner,
                           recent_events=recent_events)


# Category hub pages — the Admin navbar dropdown only lists these 7
# entries (+ Dashboard). Each hub renders a card grid of the tools that
# used to be flat items in one 58-long dropdown. Grouping here is nav-
# only: none of the linked endpoints or URLs changed, so nothing else
# (bookmarks, docs, other links) needs updating.
ADMIN_HUB_SECTIONS = {
    'users': {
        'title': 'User Management',
        'icon': 'bi-people',
        'tools': [
            ('admin.users', 'Users', 'bi-people', 'All registered accounts'),
            ('admin.newuser_questions', 'New User Questions', 'bi-question-circle', 'NUV custom sign-up questions'),
            ('admin.pending_users', 'Pending Users (NUV)', 'bi-person-check', 'Accounts awaiting validation'),
            ('admin.password_resets', 'Password Resets', 'bi-key', 'Outstanding reset requests'),
            ('admin.inactive_users', 'Inactive Users', 'bi-person-dash', 'Accounts with no recent activity'),
            ('admin.time_budgets', 'Time Budgets', 'bi-clock', 'Per-user daily time allowances'),
            ('admin.registration_attempts', 'Registration Attempts', 'bi-clipboard-data', 'Signup attempt log'),
            ('admin.ip_bans', 'IP Bans', 'bi-ban', 'Blocked addresses'),
            ('admin.ip_whitelist', 'IP Whitelist', 'bi-shield-check', 'Always-allowed addresses'),
            ('admin.chat_bans', 'Chat Bans', 'bi-chat-square-x', 'Users muted from chat'),
            ('control.index', 'NodeSpy (kick users)', 'bi-binoculars', 'Live node monitor / disconnect', 'nodespy'),
        ],
    },
    'messages': {
        'title': 'Message System',
        'icon': 'bi-chat-left-text',
        'tools': [
            ('admin.boards', 'Boards', 'bi-collection', 'Message board / conference list'),
            ('admin.bulletins', 'Bulletins', 'bi-megaphone', 'System announcements'),
            ('file_bulletins_admin.index', 'File Bulletins', 'bi-file-earmark-text', '.txt/.asc/.ans bulletin files'),
            ('admin.motd_admin', 'MOTD Pool', 'bi-card-text', 'Message-of-the-day rotation'),
            ('admin.taglines_admin', 'Taglines', 'bi-chat-quote', 'Shared tagline pool for message composing'),
            ('admin.broadcast', 'Broadcast', 'bi-broadcast', 'Send a message to all online users'),
            ('echomail_admin.dashboard', 'Echomail', 'bi-envelope-arrow-up', 'FidoNet-style echomail networks'),
            ('fsxnet_admin.index', 'fsxNet IBOL/IBLC', 'bi-diagram-3-fill', 'Real wire-format InterBBS Oneliners + Last Callers over FSX_DAT'),
            ('admin.default_echos', 'Default Echo Subs', 'bi-envelope-check', 'Auto-subscribe new users to echoes'),
            ('admin.word_filter', 'Word Filter', 'bi-filter-circle', 'Blocked words/phrases'),
            ('admin.pages', 'Sysop Pages', 'bi-bell', 'Users paging the sysop'),
            ('admin.newsletter', 'Newsletter', 'bi-newspaper', 'Email newsletter to users'),
        ],
    },
    'files': {
        'title': 'File System',
        'icon': 'bi-folder',
        'tools': [
            ('admin.file_areas_admin', 'File Areas', 'bi-folder2-open', 'Upload/download areas'),
            ('admin.file_echo_subs', 'File-Echo Subs', 'bi-arrow-left-right', 'File-echo distribution subscriptions'),
            ('file_queue.index', 'File Queue', 'bi-shield-check', 'Uploads pending approval/scan'),
            ('admin.tic_log', 'TIC Log', 'bi-truck', 'FidoNet file-echo transfer log'),
            ('admin.file_quotas', 'Download Quotas', 'bi-cloud-download', 'Daily download limits by access level'),
        ],
    },
    'content': {
        'title': 'Content & Presentation',
        'icon': 'bi-palette',
        'tools': [
            ('admin.themes', 'Themes', 'bi-palette', 'Site color themes'),
            ('admin.theme_builder', 'Theme Builder', 'bi-brush', 'Design a new theme'),
            ('menu_admin.list_menus', 'BBS Menus', 'bi-list-nested', 'Terminal menu tree'),
            ('ansi_editor.index', 'ANSI Editor', 'bi-image', 'Edit ANSI/ASCII art screens'),
            ('wall_admin.index', 'Graffiti Wall', 'bi-pencil-square', 'Public ASCII wall moderation'),
            ('lastcallers_admin.index', 'Last Callers', 'bi-people', 'Recent-caller list + InterBBS sharing'),
            ('gallery_admin.index', 'Galleries', 'bi-images', 'Image gallery moderation'),
            ('rss_admin.index', 'RSS Feeds', 'bi-rss-fill', 'Syndicated feed sources'),
            ('games_admin.dashboard', 'Door Games', 'bi-controller', 'Door game configuration'),
            ('social_admin.index', 'Social Posting Queue', 'bi-share-fill', 'Review/approve Bluesky + Mastodon drafts'),
        ],
    },
    'network': {
        'title': 'Network',
        'icon': 'bi-diagram-3',
        'tools': [
            # 'Hub Management' only shown when REGISTRY_MODE_ENABLED --
            # see hub() below, which filters it out otherwise (the
            # blueprint itself 404s on non-hub installs since the QWK/
            # federation hub gating fix, so a card linking to it would
            # be a dead link everywhere except the actual hub).
            ('hub_admin.index', 'Hub Management', 'bi-broadcast', 'Echomail hub connections'),
            ('admin.registry_index', 'Federation Registry', 'bi-diagram-3', 'Known federated BBSes'),
            ('admin.registry_self', 'Register with Hub', 'bi-broadcast-pin',
             'Register this BBS with a federation hub (e.g. bbs.a-net.fyi)'),
            ('peers_health.index', 'Peer Health', 'bi-broadcast', 'Peer connectivity status'),
            ('admin.irc_presets', 'IRC Server Presets', 'bi-chat-dots', 'Saved IRC server list'),
            ('admin.dialout_admin', 'Dial-Out Directory', 'bi-telephone-outbound', 'Legacy dial-out numbers'),
        ],
    },
    'system': {
        'title': 'System & Sysop Tools',
        'icon': 'bi-tools',
        'tools': [
            ('admin.setup_wizard', 'Setup Wizard', 'bi-magic', 'Initial BBS configuration'),
            ('admin.caller_log', 'Caller Log', 'bi-clock-history', 'Connection history'),
            ('admin.checklist', 'Launch Checklist', 'bi-check2-square', 'Pre-launch readiness checklist'),
            ('main.tutorial', 'Sysop Tutorial', 'bi-mortarboard', 'Guided sysop walkthrough'),
            ('control.index', 'Control Panel', 'bi-sliders', 'Live node control'),
            ('pulse.index', 'ANetBBS Pulse', 'bi-phone', 'Read-only mobile status dashboard'),
            ('upgrades_admin.index', 'Check for Updates', 'bi-arrow-up-circle', 'ANetBBS version updates'),
            ('addons.index', 'Add-ons', 'bi-puzzle', 'Optional installable extras (ANetBBS Console, Lightbar Door Menus, Enhanced Client, fonts)'),
            ('preflight.index', 'Preflight Checklist', 'bi-clipboard2-check', 'Pre-update sanity checks'),
            ('events_admin.index', 'Scheduled Events', 'bi-calendar2-event', 'Cron-style maintenance jobs'),
            ('security_admin.index', 'Security Updates', 'bi-shield-check', 'OS package security patches'),
            ('door_errors.index', 'Door Errors', 'bi-bug', 'Door game crash log'),
            ('backups_admin.index', 'Pre-update Backups', 'bi-clock-history', 'Automatic backup snapshots'),
            ('admin.connection_test', 'Connection Test', 'bi-plug', 'Telnet/SSH/RLogin diagnostics'),
            ('admin.console', 'Sysop Console', 'bi-terminal', 'Server console access'),
            ('admin.virus_scan_admin', 'Bulk Virus Scan', 'bi-shield-exclamation', 'Scan uploaded files'),
            ('admin.activity', 'Activity Log', 'bi-list-check', 'System activity feed'),
            ('admin.db_backup', 'DB Backup', 'bi-database-down', 'Manual database backup'),
            ('login_modules_admin.index', 'Logon/Logoff Modules', 'bi-lightning', 'Custom logon/logoff scripts'),
        ],
    },
    'settings': {
        'title': 'Settings',
        'icon': 'bi-gear',
        'tools': [
            ('admin.settings', 'Settings', 'bi-gear', 'Core BBS configuration'),
            ('admin.smtp_settings', 'SMTP / Email', 'bi-envelope-at', 'Outgoing mail server'),
            ('admin.mail_settings', 'Internet Mail', 'bi-envelope-at', 'Internet Mail feature, domain, access policy and quotas'),
            ('admin.webhooks_admin', 'Webhooks', 'bi-link-45deg', 'Outbound event webhooks'),
            ('admin.translations', 'Translations', 'bi-translate', 'Menu/web-UI text overrides by language'),
        ],
    },
}


@admin_bp.route('/hub/<section>')
@login_required
@admin_required
def hub(section):
    """Category landing page for the Admin navbar dropdown.

    Replaces the old single flat dropdown (58 items) with a short list
    of categories; each category page shows its tools as cards.
    """
    cfg = ADMIN_HUB_SECTIONS.get(section)
    if not cfg:
        abort(404)
    if section == 'network' and not current_app.config.get('REGISTRY_MODE_ENABLED'):
        # hub_admin_bp 404s its entire blueprint on non-hub installs
        # (see the QWK/federation hub gating fix) -- don't show a card
        # that's a dead link everywhere except the actual hub.
        cfg = dict(cfg)
        cfg['tools'] = [t for t in cfg['tools'] if t[0] != 'hub_admin.index']
    return render_template('admin/hub.html', section=section, cfg=cfg)


def _extract_release_notes_for(cfg):
    """Find the section of RELEASE.md that names the running VERSION.

    RELEASE.md sections look like:
        # ANetBBS v1.0a2.42 — alpha 2
        ...
        ## Changes since v1.0a2.41
        ...
        ## Changes since v1.0a2.40

    We grab everything from the first section header that mentions the
    running VERSION down to the next header that mentions a different
    version (so the panel shows the "what landed in this build" delta,
    not the entire history). Returns markdown ready to be rendered, or
    None to hide the panel.
    """
    try:
        from ..version import VERSION
    except Exception:
        return None
    import os, re
    install_root = cfg.get('INSTALL_DIR') or os.path.dirname(
        os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
    path = os.path.join(install_root, 'RELEASE.md')
    try:
        with open(path, 'r', encoding='utf-8') as f:
            text = f.read()
    except OSError:
        return None
    # Find the first occurrence of "vX.YaZ.NN" matching VERSION; grab
    # from the line it lives on through to the next header that
    # references a DIFFERENT version, or end-of-file.
    ver_pat = re.escape(VERSION)
    m = re.search(rf'^[#\s]*[^\n]*{ver_pat}[^\n]*$', text, re.MULTILINE)
    if not m:
        return None
    start = m.start()
    # Anchor the closing boundary at the next version header line that
    # doesn't mention our current version -- either the beta/alpha form
    # (v1.0aZ.NN) or the stable form (v1.0.Z, since the v1.0.0
    # milestone).
    rest = text[m.end():]
    end_m = re.search(r'\n#{1,3} .*v\d+\.\d+(?:[ab]\d+\.\d+|\.\d+)', rest)
    if end_m:
        end = m.end() + end_m.start()
    else:
        end = len(text)
    return text[start:end].strip()


@admin_bp.route('/users')
@login_required
@admin_required
def users():
    """User management list"""
    page = request.args.get('page', 1, type=int)
    search = request.args.get('search', '')

    query = User.query
    if search:
        query = query.filter(
            (User.username.ilike(f'%{search}%')) | (User.email.ilike(f'%{search}%'))
        )

    pagination = query.order_by(User.created_at.desc()).paginate(page=page, per_page=20, error_out=False)

    return render_template('admin/users.html', users=pagination.items, pagination=pagination, search=search)


@admin_bp.route('/users/add', methods=['GET', 'POST'])
@login_required
@admin_required
def add_user():
    """Add new user"""
    form = AddUserForm()
    if form.validate_on_submit():
        user = User(
            username=form.username.data,
            email=form.email.data,
            is_admin=form.is_admin.data
        )
        user.set_password(form.password.data)
        user.ensure_auth_version()  # revocable sessions (audit M-6)
        db.session.add(user)
        db.session.commit()
        flash(f'User {user.username} created successfully!', 'success')
        return redirect(url_for('admin.users'))
    return render_template('admin/user_form.html', form=form, title='Add User')


@admin_bp.route('/users/<int:user_id>/edit', methods=['GET', 'POST'])
@login_required
@admin_required
def edit_user(user_id):
    """Edit user"""
    user = User.query.get_or_404(user_id)
    form = EditUserForm(obj=user)

    if form.validate_on_submit():
        # Check username uniqueness
        existing = User.query.filter(
            db.func.lower(User.username) == form.username.data.lower()).first()
        if existing and existing.id != user.id:
            flash('Username already taken.', 'danger')
            return render_template('admin/user_form.html', form=form, title='Edit User', user=user)

        # Check email uniqueness
        existing = User.query.filter_by(email=form.email.data).first()
        if existing and existing.id != user.id:
            flash('Email already registered.', 'danger')
            return render_template('admin/user_form.html', form=form, title='Edit User', user=user)

        user.username = form.username.data
        if (form.email.data or '').lower() != (user.email or '').lower():
            user.cancel_emailed_links()
        user.email = form.email.data
        # Real gap found in a security/performance audit: unlike
        # delete_user()/toggle_ban() below, this route had no self-
        # guard at all -- an admin editing their OWN account here
        # could unwittingly strip their own admin flag or deactivate
        # themselves via this form (e.g. a stray unchecked checkbox on
        # submit), with no other admin necessarily around to undo it.
        # Everything else on the form still applies to your own
        # account as normal; only these two self-demoting fields are
        # refused when the target is the account making the request.
        if user.id == current_user.id:
            if form.is_admin.data != user.is_admin or form.is_active.data != user.is_active:
                flash('Your own admin/active status cannot be changed from '
                     'this form — ask another admin, or use a different '
                     'account.', 'warning')
        else:
            user.is_admin = form.is_admin.data
            user.is_active = form.is_active.data

        if form.new_password.data:
            user.set_password(form.new_password.data)

        db.session.commit()
        flash(f'User {user.username} updated successfully!', 'success')
        return redirect(url_for('admin.users'))
    elif request.method == 'GET':
        form.username.data = user.username
        form.email.data = user.email
        form.is_admin.data = user.is_admin
        form.is_active.data = user.is_active

    return render_template('admin/user_form.html', form=form, title='Edit User', user=user)


@admin_bp.route('/users/<int:user_id>/delete', methods=['GET', 'POST'])
@login_required
@admin_required
def delete_user(user_id):
    """Delete user"""
    user = User.query.get_or_404(user_id)

    if user.id == current_user.id:
        flash('You cannot delete your own account.', 'danger')
        return redirect(url_for('admin.users'))

    if request.method == 'POST':
        username = user.username
        if request.form.get('delete_mode') == 'purge':
            if request.form.get('confirm_username', '').strip() != username:
                flash('The confirmation username did not match; nothing was deleted.',
                      'danger')
                return redirect(url_for('admin.delete_user', user_id=user.id))
            try:
                row_count = _purge_user_and_related_rows(user.id)
                flash(f'Permanently deleted {username} and {row_count} related '
                      'record(s).', 'success')
            except Exception:
                current_app.logger.exception(
                    'Account purge failed for user id %s; transaction rolled back',
                    user.id)
                db.session.rollback()
                flash(f'Could not purge {username}; the database rejected the '
                      'operation and rolled it back. No partial deletion was '
                      'committed. Use the documented command-line dry run to '
                      'inspect remaining references.', 'danger')
            return redirect(url_for('admin.users'))
        # Real live bug reported by Jerry (2026-09-01): "Internal Server
        # Error... I just tried to delete a user and got this." Root
        # cause: User has 50+ NOT NULL foreign keys pointing at it
        # across the schema (GameSession.user_id, PrivateMessage.
        # sender_id, etc.) with no cascade configured on most of them --
        # SQLAlchemy's default behavior on parent delete is to try to
        # NULL each child's FK column, which a NOT NULL column
        # naturally rejects at the database level, surfacing as an
        # unhandled IntegrityError -> raw 500 for ANY user with real
        # activity (a fresh, never-used account has nothing to collide
        # with, which is why this was easy to miss testing). A full,
        # correct fix means deciding real per-table data-retention
        # semantics (should a user's PMs survive for the other party?
        # should their posts get reassigned to a "deleted user"
        # placeholder or removed?) -- a genuine design decision, not
        # something to guess at under a live-bug banner. This closes
        # the crash itself: catch the failure, roll back cleanly, and
        # point the sysop at the existing, already-working alternative
        # (ban/deactivate) instead of a raw error page.
        if _try_delete_user(user):
            flash(f'User {username} deleted.', 'success')
        else:
            flash(_user_delete_blocked_message(username), 'danger')
        return redirect(url_for('admin.users'))

    related_rows = None
    inspect_error = None
    try:
        related_rows = _user_related_row_counts(user.id)
    except Exception:
        db.session.rollback()
        inspect_error = ('Related records could not be counted. The ordinary '
                         'delete will preserve the account if history blocks it.')
    return render_template('admin/confirm_delete.html',
                           item=user,
                           item_type='user',
                           item_name=user.username,
                           related_rows=related_rows,
                           inspect_error=inspect_error)


@admin_bp.route('/users/<int:user_id>/toggle-ban', methods=['POST'])
@login_required
@admin_required
def toggle_ban(user_id):
    """Toggle user ban status"""
    user = User.query.get_or_404(user_id)

    if user.id == current_user.id:
        flash('You cannot ban yourself.', 'danger')
        return redirect(url_for('admin.users'))

    user.is_active = not user.is_active
    db.session.commit()

    status = 'unbanned' if user.is_active else 'banned'
    flash(f'User {user.username} has been {status}.', 'success')
    return redirect(url_for('admin.users'))


@admin_bp.route('/users/bulk', methods=['POST'])
@login_required
@admin_required
def bulk_users():
    """Bulk user actions"""
    action = request.form.get('action')
    user_ids = request.form.getlist('user_ids')

    if not user_ids:
        flash('No users selected.', 'warning')
        return redirect(url_for('admin.users'))

    users = User.query.filter(User.id.in_(user_ids)).all()
    # Filter out current user
    users = [u for u in users if u.id != current_user.id]

    if action == 'delete':
        # Same IntegrityError-on-NOT-NULL-FK gap as delete_user() above
        # -- per-user commit so one blocked account (real activity data)
        # doesn't also roll back the deletion of every OTHER selected
        # user who happened to be safely deletable.
        deleted = 0
        blocked = []
        for user in users:
            try:
                _detach_messages(user.id)
                db.session.delete(user)
                db.session.commit()
                deleted += 1
            except IntegrityError:
                db.session.rollback()
                blocked.append(user.username)
        if deleted:
            flash(f'Deleted {deleted} user(s).', 'success')
        for username in blocked:
            flash(_user_delete_blocked_message(username), 'danger')
    elif action == 'ban':
        for user in users:
            user.is_active = False
        db.session.commit()
        flash(f'Banned {len(users)} users.', 'success')
    elif action == 'unban':
        for user in users:
            user.is_active = True
        db.session.commit()
        flash(f'Unbanned {len(users)} users.', 'success')

    return redirect(url_for('admin.users'))


@admin_bp.route('/boards')
@login_required
@admin_required
def boards():
    """Board management"""
    boards = Board.query.order_by(Board.order).all()
    board_stats = {b.id: Post.query.filter_by(board_id=b.id).count() for b in boards}
    return render_template('admin/boards.html', boards=boards, board_stats=board_stats)


@admin_bp.route('/boards/add', methods=['GET', 'POST'])
@login_required
@admin_required
def add_board():
    """Add board"""
    form = BoardForm()
    if form.validate_on_submit():
        board = Board(
            name=form.name.data,
            description=form.description.data,
            category=(form.category.data or '').strip(),
            order=int(form.order.data),
            min_access_level=(form.min_access_level.data
                               if form.min_access_level.data is not None else 10),
            min_write_level=form.min_write_level.data,
            is_active=form.is_active.data
        )
        db.session.add(board)
        db.session.commit()
        flash(f'Board "{board.name}" created!', 'success')
        return redirect(url_for('admin.boards'))
    return render_template('admin/board_form.html', form=form, title='Add Board')


@admin_bp.route('/boards/<int:board_id>/edit', methods=['GET', 'POST'])
@login_required
@admin_required
def edit_board(board_id):
    """Edit board"""
    board = Board.query.get_or_404(board_id)
    form = BoardForm(obj=board)

    if form.validate_on_submit():
        board.name = form.name.data
        board.description = form.description.data
        board.category = (form.category.data or '').strip()
        board.order = int(form.order.data)
        board.min_access_level = (form.min_access_level.data
                                   if form.min_access_level.data is not None else 10)
        board.min_write_level = form.min_write_level.data
        board.is_active = form.is_active.data
        db.session.commit()
        flash(f'Board "{board.name}" updated!', 'success')
        return redirect(url_for('admin.boards'))
    elif request.method == 'GET':
        form.name.data = board.name
        form.description.data = board.description
        form.category.data = board.category or ''
        form.order.data = str(board.order)
        form.min_access_level.data = board.min_access_level if board.min_access_level is not None else 10
        form.min_write_level.data = board.min_write_level
        form.is_active.data = board.is_active

    return render_template('admin/board_form.html', form=form, title='Edit Board', board=board)


@admin_bp.route('/boards/<int:board_id>/delete', methods=['GET', 'POST'])
@login_required
@admin_required
def delete_board(board_id):
    """Delete board"""
    board = Board.query.get_or_404(board_id)
    post_count = Post.query.filter_by(board_id=board_id).count()

    if request.method == 'POST':
        db.session.delete(board)
        db.session.commit()
        flash(f'Board "{board.name}" deleted.', 'success')
        return redirect(url_for('admin.boards'))

    return render_template('admin/confirm_delete.html',
                           item=board,
                           item_type='board',
                           item_name=board.name,
                           warning=f'This board contains {post_count} posts which will also be deleted.')


@admin_bp.route('/boards/<int:board_id>/moderators', methods=['GET', 'POST'])
@login_required
@admin_required
def board_moderators(board_id):
    """Assign or revoke moderators on a single board."""
    from ..models import BoardModerator
    board = Board.query.get_or_404(board_id)

    if request.method == 'POST':
        action = request.form.get('action')
        if action == 'add':
            uname = (request.form.get('username') or '').strip()
            u = User.query.filter(db.func.lower(User.username) == uname.lower()).first()  # exact (audit M-2)
            if not u:
                flash('User not found.', 'danger')
            elif BoardModerator.query.filter_by(board_id=board.id,
                                                user_id=u.id).first():
                flash('Already a moderator.', 'info')
            else:
                db.session.add(BoardModerator(board_id=board.id,
                                              user_id=u.id))
                db.session.commit()
                flash(f'{u.username} added as moderator.', 'success')
        elif action == 'remove':
            mod_id = request.form.get('mod_id')
            row = BoardModerator.query.get(mod_id)
            if row and row.board_id == board.id:
                db.session.delete(row); db.session.commit()
                flash('Moderator removed.', 'success')
        return redirect(url_for('admin.board_moderators', board_id=board.id))

    mods = BoardModerator.query.filter_by(board_id=board.id).all()
    return render_template('admin/board_moderators.html',
                           board=board, mods=mods)


@admin_bp.route('/boards/<int:board_id>/move/<direction>', methods=['POST'])
@login_required
@admin_required
def move_board(board_id, direction):
    """Move board up or down in order"""
    Board.query.get_or_404(board_id)
    boards = Board.query.order_by(Board.order).all()
    idx = next((i for i, b in enumerate(boards) if b.id == board_id), None)

    if direction == 'up' and idx is not None and idx > 0:
        boards[idx].order, boards[idx-1].order = boards[idx-1].order, boards[idx].order
    elif direction == 'down' and idx is not None and idx < len(boards) - 1:
        boards[idx].order, boards[idx+1].order = boards[idx+1].order, boards[idx].order

    db.session.commit()
    return redirect(url_for('admin.boards'))


@admin_bp.route('/bulletins')
@login_required
@admin_required
def bulletins():
    """Bulletin management"""
    messages = Message.query.order_by(Message.is_pinned.desc(), Message.created_at.desc()).all()
    return render_template('admin/bulletins.html', messages=messages)


@admin_bp.route('/bulletins/add', methods=['GET', 'POST'])
@login_required
@admin_required
def add_bulletin():
    """Add bulletin"""
    form = BulletinForm()
    if form.validate_on_submit():
        expires_at = None
        if form.expires_at.data:
            try:
                # Field label says "(Eastern time)" -- parse it as
                # such, not as UTC, matching edit_bulletin() above.
                from ..core.tz import from_eastern_input
                expires_at = from_eastern_input(form.expires_at.data, '%Y-%m-%d %H:%M')
            except ValueError:
                flash('Invalid date format. Use YYYY-MM-DD HH:MM', 'danger')
                return render_template('admin/bulletin_form.html', form=form, title='Add Bulletin')

        message = Message(
            author_id=current_user.id,
            title=form.title.data,
            content=form.content.data,
            is_pinned=form.is_pinned.data,
            expires_at=expires_at
        )
        db.session.add(message)
        db.session.commit()
        try:
            from ..features.webhooks import fire
            fire('bulletin', {'user': current_user.username, 'title': message.title,
                              'content': message.content})
        except Exception:
            pass
        flash('Bulletin created!', 'success')
        return redirect(url_for('admin.bulletins'))
    return render_template('admin/bulletin_form.html', form=form, title='Add Bulletin')


@admin_bp.route('/bulletins/<int:bulletin_id>/edit', methods=['GET', 'POST'])
@login_required
@admin_required
def edit_bulletin(bulletin_id):
    """Edit bulletin"""
    message = Message.query.get_or_404(bulletin_id)
    form = BulletinForm(obj=message)

    from ..core.tz import fmt_eastern, from_eastern_input

    if form.validate_on_submit():
        expires_at = None
        if form.expires_at.data:
            try:
                # Sysop is editing a field that was pre-filled in
                # Eastern (below) -- must parse it back as Eastern too,
                # not as if it were still UTC, or the stored value
                # silently shifts by the UTC offset on every edit.
                expires_at = from_eastern_input(form.expires_at.data, '%Y-%m-%d %H:%M')
            except ValueError:
                flash('Invalid date format. Use YYYY-MM-DD HH:MM', 'danger')
                return render_template('admin/bulletin_form.html', form=form, title='Edit Bulletin', message=message)

        message.title = form.title.data
        message.content = form.content.data
        message.is_pinned = form.is_pinned.data
        message.expires_at = expires_at
        db.session.commit()
        flash('Bulletin updated!', 'success')
        return redirect(url_for('admin.bulletins'))
    elif request.method == 'GET':
        form.title.data = message.title
        form.content.data = message.content
        form.is_pinned.data = message.is_pinned
        if message.expires_at:
            form.expires_at.data = fmt_eastern(message.expires_at, '%Y-%m-%d %H:%M')

    return render_template('admin/bulletin_form.html', form=form, title='Edit Bulletin', message=message)


@admin_bp.route('/bulletins/<int:bulletin_id>/delete', methods=['GET', 'POST'])
@login_required
@admin_required
def delete_bulletin(bulletin_id):
    """Delete bulletin"""
    message = Message.query.get_or_404(bulletin_id)

    if request.method == 'POST':
        db.session.delete(message)
        db.session.commit()
        flash('Bulletin deleted.', 'success')
        return redirect(url_for('admin.bulletins'))

    return render_template('admin/confirm_delete.html',
                           item=message,
                           item_type='bulletin',
                           item_name=message.title)


@admin_bp.route('/bulletins/<int:bulletin_id>/toggle-pin', methods=['POST'])
@login_required
@admin_required
def toggle_pin(bulletin_id):
    """Toggle bulletin pin status"""
    message = Message.query.get_or_404(bulletin_id)
    message.is_pinned = not message.is_pinned
    db.session.commit()
    status = 'pinned' if message.is_pinned else 'unpinned'
    flash(f'Bulletin {status}.', 'success')
    return redirect(url_for('admin.bulletins'))


@admin_bp.route('/themes')
@login_required
@admin_required
def themes():
    """Theme management"""
    themes = Theme.query.order_by(Theme.name).all()
    return render_template('admin/themes.html', themes=themes)


# ── Federation registry admin ────────────────────────────────────────
# Only useful on the BBS designated as the federation hub
# (REGISTRY_MODE_ENABLED=true). On peer installs these views render an
# explanatory "not a hub" message instead of empty tables.

@admin_bp.route('/registry/')
@login_required
@admin_required
def registry_index():
    """List every registered ANetBBS peer with its current state.
    Sysop uses this to approve / reject / edit / delete entries that
    flow in via /registry/api/v1/register.
    """
    from ..models import RegistryEntry
    is_hub = bool(current_app.config.get('REGISTRY_MODE_ENABLED'))
    rows = (RegistryEntry.query
            .order_by(RegistryEntry.is_listed.desc(),
                      RegistryEntry.is_approved.desc(),
                      RegistryEntry.registered_at.desc())
            .all()) if is_hub else []
    probe_settings = {
        'heartbeat_stale_hours': current_app.config.get('REGISTRY_HEARTBEAT_STALE_HOURS', 72),
        'probe_interval_sec': current_app.config.get('REGISTRY_PROBE_INTERVAL_SEC', 3600),
        'probe_failure_threshold': current_app.config.get('REGISTRY_PROBE_FAILURE_THRESHOLD', 72),
    }
    return render_template('admin/registry.html', rows=rows, is_hub=is_hub,
                           probe_settings=probe_settings)


@admin_bp.route('/registry/probe-settings', methods=['POST'])
@login_required
@admin_required
def registry_probe_settings():
    """Persist the probe/staleness tunables a sysop reported having to
    "always go back in and re-list sites" over — previously .env-only
    and undiscoverable from the admin UI. Also pushes into the live
    running config so probe.py's _loop() (which now re-reads these
    every pass, see anetbbs/msp/probe.py) picks them up on the very
    next probe cycle with no service restart needed."""
    def _positive_int(name, minimum=1):
        raw = (request.form.get(name) or '').strip()
        try:
            val = int(raw)
        except ValueError:
            return None
        return val if val >= minimum else None

    stale_hours = _positive_int('heartbeat_stale_hours')
    interval_sec = _positive_int('probe_interval_sec', minimum=60)
    fail_threshold = _positive_int('probe_failure_threshold')

    if stale_hours is None or interval_sec is None or fail_threshold is None:
        flash('Registry probe settings not saved — all three fields must '
              'be positive whole numbers (interval at least 60 seconds).',
              'danger')
        return redirect(url_for('admin.registry_index'))

    env_updates = {
        'REGISTRY_HEARTBEAT_STALE_HOURS': str(stale_hours),
        'REGISTRY_PROBE_INTERVAL_SEC': str(interval_sec),
        'REGISTRY_PROBE_FAILURE_THRESHOLD': str(fail_threshold),
    }
    try:
        _write_env_keys(_env_path(), env_updates)
        current_app.config['REGISTRY_HEARTBEAT_STALE_HOURS'] = stale_hours
        current_app.config['REGISTRY_PROBE_INTERVAL_SEC'] = interval_sec
        current_app.config['REGISTRY_PROBE_FAILURE_THRESHOLD'] = fail_threshold
        flash('Registry probe settings saved — takes effect on the next '
              'probe cycle, no restart needed.', 'success')
    except Exception as exc:
        flash(f'Registry probe settings update failed: {exc}', 'warning')
    return redirect(url_for('admin.registry_index'))


@admin_bp.route('/registry/<int:entry_id>/approve', methods=['POST'])
@login_required
@admin_required
def registry_approve(entry_id):
    from ..models import db, RegistryEntry
    e = RegistryEntry.query.get_or_404(entry_id)
    if not e.is_verified:
        flash(f'{e.host}: cannot approve — registrant has not '
              f'verified their contact email yet.', 'warning')
        return redirect(url_for('admin.registry_index'))
    e.is_approved = True
    e.is_listed = True
    db.session.commit()
    flash(f'Approved + listed {e.host}.', 'success')
    return redirect(url_for('admin.registry_index'))


@admin_bp.route('/registry/<int:entry_id>/reject', methods=['POST'])
@login_required
@admin_required
def registry_reject(entry_id):
    from ..models import db, RegistryEntry
    e = RegistryEntry.query.get_or_404(entry_id)
    e.is_approved = False
    e.is_listed = False
    db.session.commit()
    flash(f'Rejected (delisted) {e.host}. Row kept — delete '
          f'separately if you want it gone for good.', 'info')
    return redirect(url_for('admin.registry_index'))


@admin_bp.route('/registry/<int:entry_id>/delete', methods=['POST'])
@login_required
@admin_required
def registry_delete(entry_id):
    from ..models import db, RegistryEntry
    e = RegistryEntry.query.get_or_404(entry_id)
    host = e.host
    db.session.delete(e)
    db.session.commit()
    flash(f'Deleted {host}. They can re-register with a fresh token.',
          'success')
    return redirect(url_for('admin.registry_index'))


@admin_bp.route('/registry/self')
@login_required
@admin_required
def registry_self():
    """Status of THIS BBS's self-registration against the upstream hub.
    Shows the last register/heartbeat response so the sysop can copy
    the verify URL or see why we're not listed."""
    from ..msp.registry_client import _load_state, _our_metadata
    state = _load_state(current_app)
    meta = _our_metadata(current_app)
    return render_template('admin/registry_self.html',
                           state=state,
                           meta=meta,
                           enabled=current_app.config.get('REGISTRY_SELF_REGISTER'),
                           hub=current_app.config.get('REGISTRY_URL'))


@admin_bp.route('/registry/self/register-now', methods=['POST'])
@login_required
@admin_required
def registry_self_register_now():
    """Force a self-register against the hub right now (useful after
    changing SYSOP_EMAIL or BBS metadata so the new info propagates
    without waiting for the daily heartbeat)."""
    from ..msp.registry_client import _tick
    try:
        result = _tick(current_app._get_current_object())
        if result.get('ok'):
            flash('Self-registration tick triggered. Check the status below '
                  'for the hub response.', 'success')
        else:
            flash(f'Self-registration did not go through: '
                  f'{result.get("reason", "unknown error")}', 'warning')
    except Exception as exc:
        flash(f'Self-registration failed: {exc}', 'danger')
    return redirect(url_for('admin.registry_self'))


@admin_bp.route('/registry/<int:entry_id>/edit', methods=['POST'])
@login_required
@admin_required
def registry_edit(entry_id):
    """Sysop edits the soft-metadata fields. host + contact_email +
    verification state are immutable from here — fixing those requires
    a delete + re-register (intentional to prevent sysop typos from
    masquerading as ownership transfers)."""
    from ..models import db, RegistryEntry
    e = RegistryEntry.query.get_or_404(entry_id)
    e.name = (request.form.get('name') or e.name).strip()
    e.sysop = (request.form.get('sysop') or '').strip()
    e.location = (request.form.get('location') or '').strip()
    e.software = (request.form.get('software') or 'ANetBBS').strip()
    e.software_version = (request.form.get('software_version') or '').strip()
    e.notes = (request.form.get('notes') or '').strip()
    try:
        e.msp_port = int(request.form.get('msp_port', e.msp_port))
        e.systat_port = int(request.form.get('systat_port', e.systat_port))
    except (TypeError, ValueError):
        flash('Ports must be integers.', 'danger')
        return redirect(url_for('admin.registry_index'))
    db.session.commit()
    flash(f'Updated {e.host}.', 'success')
    return redirect(url_for('admin.registry_index'))


@admin_bp.route('/themes/add', methods=['GET', 'POST'])
@login_required
@admin_required
def add_theme():
    """Add theme"""
    form = ThemeForm()
    if form.validate_on_submit():
        # Validate JSON
        try:
            json.loads(form.css_variables.data)
        except json.JSONDecodeError:
            flash('CSS Variables must be valid JSON.', 'danger')
            return render_template('admin/theme_form.html', form=form, title='Add Theme')

        if form.is_default.data:
            Theme.query.update({'is_default': False}, synchronize_session='fetch')

        theme = Theme(
            name=form.name.data,
            display_name=form.display_name.data,
            description=form.description.data,
            css_variables=form.css_variables.data,
            is_default=form.is_default.data,
            is_active=form.is_active.data
        )
        db.session.add(theme)
        db.session.commit()
        flash('Theme created!', 'success')
        return redirect(url_for('admin.themes'))
    return render_template('admin/theme_form.html', form=form, title='Add Theme')


@admin_bp.route('/themes/<int:theme_id>/edit', methods=['GET', 'POST'])
@login_required
@admin_required
def edit_theme(theme_id):
    """Edit theme"""
    theme = Theme.query.get_or_404(theme_id)
    form = ThemeForm(obj=theme)

    if form.validate_on_submit():
        try:
            json.loads(form.css_variables.data)
        except json.JSONDecodeError:
            flash('CSS Variables must be valid JSON.', 'danger')
            return render_template('admin/theme_form.html', form=form, title='Edit Theme', theme=theme)

        if form.is_default.data and not theme.is_default:
            Theme.query.update({'is_default': False}, synchronize_session='fetch')

        theme.name = form.name.data
        theme.display_name = form.display_name.data
        theme.description = form.description.data
        theme.css_variables = form.css_variables.data
        theme.is_default = form.is_default.data
        theme.is_active = form.is_active.data
        db.session.commit()
        flash('Theme updated!', 'success')
        return redirect(url_for('admin.themes'))
    elif request.method == 'GET':
        form.name.data = theme.name
        form.display_name.data = theme.display_name
        form.description.data = theme.description
        form.css_variables.data = theme.css_variables
        form.is_default.data = theme.is_default
        form.is_active.data = theme.is_active

    return render_template('admin/theme_form.html', form=form, title='Edit Theme', theme=theme)


@admin_bp.route('/themes/<int:theme_id>/toggle-active', methods=['POST'])
@login_required
@admin_required
def toggle_theme_active(theme_id):
    """Toggle theme active status"""
    theme = Theme.query.get_or_404(theme_id)
    theme.is_active = not theme.is_active
    db.session.commit()
    status = 'activated' if theme.is_active else 'deactivated'
    flash(f'Theme {status}.', 'success')
    return redirect(url_for('admin.themes'))


@admin_bp.route('/themes/<int:theme_id>/delete', methods=['POST'])
@login_required
@admin_required
def delete_theme(theme_id):
    """Delete a theme — refuses if it is the default."""
    from ..models import User as _User
    theme = Theme.query.get_or_404(theme_id)
    if theme.is_default:
        flash('Cannot delete the default theme. Set another theme as default first.', 'danger')
        return redirect(url_for('admin.themes'))
    # Null out any user references so the FK doesn't block the delete
    _User.query.filter_by(theme_id=theme_id).update({'theme_id': None}, synchronize_session='fetch')
    db.session.delete(theme)
    db.session.commit()
    flash(f'Theme "{theme.display_name}" deleted.', 'success')
    return redirect(url_for('admin.themes'))


EDITABLE_SETTINGS = [
    # (key, label, type, requires_restart)
    ('BBS_NAME', 'BBS Name', 'text', False),
    ('BBS_DESCRIPTION', 'BBS Description', 'text', False),
    ('BBS_LOCATION', 'Location (city, state/region, country)', 'text', False),
    ('BBS_DOMAIN', 'Public domain (e.g. bbs.example.com)', 'text', False),
    ('BBS_NODES', 'Number of nodes (1-100)', 'text', True),
    ('PERSONAL_PAGES_ENABLED', 'Personal Web Pages (true/false)', 'text', True),
    ('PUBLIC_WATCH_ENABLED', 'Public "Watch It Live" page — no login required to view (true/false)', 'text', False),
    ('SOCIAL_POSTING_ENABLED', 'Auto-social-posting queue — queues Bluesky/Mastodon drafts for sysop approval (true/false)', 'text', False),
    ('NUV_ENABLED', 'New User Verification — sysop approves new users (true/false)', 'text', True),
    ('RATIO_MIN', 'File ratio min (0.05 = 5%, 0 = off)', 'text', False),
    ('FILE_MOD_QUEUE_ENABLED', 'File upload moderation queue — quarantine non-admin uploads pending approval (true/false)', 'text', False),
    ('DOCS_PUBLIC_ENABLED', 'Docs browser public — off restricts /docs/ to admins only (true/false)', 'text', False),
    ('REGISTRATION_OPEN', 'New account registration open (true/false)', 'text', False),
    ('REGISTRATION_INVITE_CODE', 'Registration invite code — blank = none required', 'text', False),
    ('WHOS_ONLINE_SHOW_IP', 'Who\'s Online shows IP to admins — off hides from everyone (true/false)', 'text', False),
    ('IDLE_TIMEOUT_SECONDS', 'Terminal idle timeout (sec, 0 = never)', 'text', True),
    ('AFK_WARNING_SECONDS', 'AFK warning + screensaver before idle timeout (sec, 0 = off)', 'text', True),
    ('BOT_GATE_TIMEOUT', 'Bot-gate timeout (sec) — pre-login challenge wait', 'text', True),
    ('CLAMSCAN_TIMEOUT', 'ClamAV scan timeout (sec) per file', 'text', False),
    ('LOG_LEVEL', 'Log Level (DEBUG/INFO/WARNING/ERROR)', 'text', False),
    ('TELNET_ENABLED', 'Telnet Enabled (true/false)', 'text', True),
    ('TELNET_PORT', 'Telnet Port', 'text', True),
    ('WEB_TERMINAL_MODE', 'ANetTerm mode', 'select', True),
    ('SSH_ENABLED', 'SSH Enabled (true/false)', 'text', True),
    ('SSH_PORT', 'SSH Port', 'text', True),
    ('RLOGIN_ENABLED', 'rlogin Enabled (true/false)', 'text', True),
    ('RLOGIN_PORT', 'rlogin Port', 'text', True),
    ('PETSCII40_ENABLED', 'PETSCII 40-Column Enabled — Commodore 64/128 terminal support (true/false)', 'text', True),
    ('PETSCII40_PORT', 'PETSCII 40-Column Port', 'text', True),
    ('PETSCII80_ENABLED', 'PETSCII 80-Column Enabled — Commodore 128 80-col terminal support (true/false)', 'text', True),
    ('PETSCII80_PORT', 'PETSCII 80-Column Port', 'text', True),
    ('FTP_ENABLED', 'FTP Enabled (true/false)', 'text', True),
    ('FTP_PORT', 'FTP Port (21 needs CAP_NET_BIND_SERVICE)', 'text', True),
    ('FTP_ANON_ENABLED', 'FTP Anonymous Login (true/false)', 'text', True),
    ('FTP_PASV_PORTS', 'FTP Passive Port Range (e.g. 40000-40050)', 'text', True),
    ('FTP_TLS_CERTFILE', 'FTP TLS Cert path (blank = plain FTP)', 'text', True),
    ('FTP_TLS_KEYFILE', 'FTP TLS Key path (blank = plain FTP)', 'text', True),
    ('FTP_ROOT_DIR', 'FTP Root Dir (symlink tree)', 'text', True),
    ('FTP_BANNER', 'FTP Connect Banner', 'text', True),
    ('GAMES_ENABLED', 'Door Games Enabled (true/false)', 'text', False),
    ('GAMES_MAX_NODES', 'Door Games Max Nodes', 'text', False),
    ('DOSBOX_PATH', 'DOSBox path', 'text', False),
    ('NODEJS_PATH', 'Node.js path', 'text', False),
    ('MYSTIC_PYTHON_PATH', 'Mystic Python path', 'text', False),
    ('MYSTIC_BBS_PATH', 'Mystic BBS path', 'text', False),
    ('ECHOMAIL_ENABLED', 'Echomail Enabled (true/false)', 'text', False),
    ('ECHOMAIL_POLL_ENABLED', 'Echomail Auto-Poll (true/false)', 'text', False),
    ('MRC_BRIDGE_HOST', 'MRC Bridge Host', 'text', False),
    ('MRC_BRIDGE_PORT', 'MRC Bridge Port', 'text', False),
    ('MRC_BRIDGE_WS_PATH', 'MRC Bridge WS Path', 'text', False),
    ('MSP_ENABLED', 'MSP Enabled — inter-BBS instant messages (true/false)', 'text', True),
    ('MSP_PORT', 'MSP Port (default 18, needs CAP_NET_BIND_SERVICE)', 'text', True),
    ('SMTP_LISTEN_HOST', 'Internet Mail listen host (its own systemd unit, no enable flag here — see Internet Mail Settings)', 'text', True),
    ('SMTP_LISTEN_PORT', 'Internet Mail listen port (default 25, needs CAP_NET_BIND_SERVICE)', 'text', True),
    ('SMTP_MAX_CONNECTIONS', 'Internet Mail max concurrent inbound connections', 'text', True),
    ('SMTP_DNSBL_ZONES', 'Internet Mail DNSBL zones, comma-separated (blank = no DNSBL check)', 'text', True),
    ('TERMINAL_MATRIX_ENABLED', 'Terminal pre-login Matrix splash — connection-options banner before login (true/false)', 'text', True),
    ('WEB_MATRIX_ENABLED', 'Web pre-login Matrix landing page — connection-options page before the home page, logged-out visitors only (true/false)', 'text', False),
    ('BLOCKED_COUNTRIES', 'Blocked countries — comma-separated ISO codes (e.g. CN,RU,KP), blank = disabled (uses ip-api.com, no registration)', 'text', False),
    ('WIKI_MIN_POSTS', 'Wiki edit gate — minimum post count (0 = no gate)', 'text', False),
    ('WIKI_MIN_DAYS', 'Wiki edit gate — minimum account age in days (0 = no gate)', 'text', False),
    ('CASINO_BLACKJACK_START', 'Casino Blackjack — weekly starting balance (default 500)', 'text', False),
    ('CASINO_SLOTS_START', 'Casino Slots — weekly starting balance (default 200)', 'text', False),
    ('CASINO_VIDEOPOKER_START', 'Casino Video Poker — weekly starting balance (default 200)', 'text', False),
    ('CASINO_HOLDEM_START', "Casino Hold'em — weekly starting balance (default 1000)", 'text', False),
    ('QWK_HUB_ID', 'QWK Hub ID — short ID for this BBS as a QWK hub (e.g. ANET, max 8 chars). Nodes download <HUB_ID>.QWK.', 'text', False),
    ('QWK_HUB_NAME', 'QWK Hub Network Name — name of the QWK network this hub serves (e.g. ANetBBS Network)', 'text', False),
]


def _read_env_file(env_path):
    """Parse a simple KEY=VALUE .env file into a dict (preserving order)."""
    out = {}
    if not os.path.exists(env_path):
        return out
    try:
        with open(env_path, 'r') as f:
            for line in f:
                stripped = line.strip()
                if not stripped or stripped.startswith('#') or '=' not in stripped:
                    continue
                k, _, v = stripped.partition('=')
                out[k.strip()] = v.strip()
    except OSError:
        pass
    return out


def _coerce_like(current, raw):
    """Live-config value for a settings-page string (audit N-5): the form
    posts text, and a raw 'false' left in config is truthy everywhere the
    setting is read as a bool. Match the type the running config uses."""
    if isinstance(current, bool):
        return str(raw).strip().lower() in ('1', 'true', 'yes', 'on')
    if isinstance(current, int):
        try:
            return int(str(raw).strip())
        except (TypeError, ValueError):
            return current
    return raw


def _write_env_keys(env_path, updates):
    """Update specific KEY=VALUE pairs in an .env file, preserving existing
    lines (comments + blanks + unrelated keys) and order. Adds missing keys
    at the bottom."""
    # Audit H-1/L-1: a value containing CR/LF/NUL would add extra KEY=
    # lines (e.g. a forged REGISTRY_URL); keys must be plain identifiers.
    for k, v in updates.items():
        if not re.fullmatch(r'[A-Za-z_][A-Za-z0-9_]*', str(k)):
            raise ValueError(f'invalid .env key: {k!r}')
        if any(c in str(v) for c in ('\r', '\n', '\x00')):
            raise ValueError(f'invalid characters in value for {k}')
    existing_lines = []
    if os.path.exists(env_path):
        with open(env_path, 'r') as f:
            existing_lines = f.readlines()

    seen = set()
    new_lines = []
    for line in existing_lines:
        stripped = line.strip()
        if stripped and not stripped.startswith('#') and '=' in stripped:
            k = stripped.split('=', 1)[0].strip()
            if k in updates:
                new_lines.append(f'{k}={updates[k]}\n')
                seen.add(k)
                continue
        new_lines.append(line)

    for k, v in updates.items():
        if k not in seen:
            new_lines.append(f'{k}={v}\n')

    # Write atomically
    # Created 0600 (never umask-readable) and atomically swapped in.
    tmp = env_path + '.new'
    try:
        os.unlink(tmp)
    except FileNotFoundError:
        pass
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    with open(fd, 'w') as f:
        f.writelines(new_lines)
    os.replace(tmp, env_path)


def _env_path():
    from .env_file import env_path
    return env_path()


def _tail_lines(path, count, window_bytes=262144):
    """Return the last `count` lines of the file at `path`, reading at
    most `window_bytes` from disk regardless of the file's real size.

    Real OOM found live (2026-08-28, Jerry's dev laptop repeatedly
    freezing/OOM-killed): both callers used to do `f.readlines()[-N:]`,
    which reads the ENTIRE file before slicing -- fine on a fresh
    install, but a log with no rotation can grow unbounded (bbs.log
    reached 6.1GB / 80M+ lines live). Reading that into a Python list of
    per-line string objects costs far more than the file's raw size
    (CPython's per-object overhead across tens of millions of small
    strings), landing squarely in the 11-12GB range the kernel's OOM
    killer reported. Seeking near the end and reading a small, fixed-
    size window instead keeps memory bounded no matter how large the
    file is. The default 256KB is generous headroom for 100 lines even
    at bbs.log's own measured ~76 bytes/line average.
    """
    with open(path, 'rb') as f:
        f.seek(0, os.SEEK_END)
        size = f.tell()
        window = min(size, window_bytes)
        f.seek(size - window)
        chunk = f.read().decode('utf-8', errors='replace')
    return chunk.splitlines(keepends=True)[-count:]


@admin_bp.route('/settings', methods=['GET', 'POST'])
@login_required
@admin_required
def settings():
    """System settings view AND editor — POST writes back to .env."""
    from flask import current_app, request, flash, redirect, url_for
    from ..web_terminal_policy import MODES, web_terminal_mode, local_destination
    from dotenv import dotenv_values

    env_path = os.path.abspath(_env_path())
    needs_restart = False

    if request.method == 'POST':
        updates = {}
        if ('WEB_TERMINAL_MODE' in request.form
                and request.form['WEB_TERMINAL_MODE'] not in MODES):
            flash(translate('terminal.mode.invalid', 'Choose a valid ANetTerm mode.'), 'danger')
            return redirect(url_for('admin.settings'))
        for key, _, _, restart_flag in EDITABLE_SETTINGS:
            new_val = request.form.get(key, '')
            if new_val:
                updates[key] = new_val
                if restart_flag and key != 'WEB_TERMINAL_MODE':
                    needs_restart = True

        # InterBBS score-sharing fairness lock: different installs can
        # configure different CASINO_*_START values, so a "peak
        # balance" score isn't earned under identical odds on two
        # different BBSes. If a sysop genuinely changes one of the
        # four casino starting balances away from what's currently
        # saved (not just re-submitting the same value) while score
        # sharing is on, turn score sharing back off in the same
        # write rather than silently letting the numbers drift out of
        # sync with other participating installs.
        casino_fairness_broken = False
        if current_app.config.get('GAMES_INTERBBS_ENABLED'):
            from ..echomail.interbbs_sync import CASINO_INTERBBS_STANDARD_STARTS
            current_env = _read_env_file(env_path)
            for casino_key in CASINO_INTERBBS_STANDARD_STARTS:
                if casino_key not in updates:
                    continue
                current_val = current_env.get(
                    casino_key, str(current_app.config.get(casino_key, '')))
                if str(updates[casino_key]).strip() != str(current_val).strip():
                    casino_fairness_broken = True
                    break
        if casino_fairness_broken:
            updates['GAMES_INTERBBS_ENABLED'] = 'false'

        if updates:
            try:
                _write_env_keys(env_path, updates)
                # Update live config too (for non-restart-required keys)
                for k, v in updates.items():
                    # Every web worker must switch together, and existing TCP
                    # sessions must end at that boundary. Persist now; read the
                    # new policy only when the web processes restart.
                    if k == 'WEB_TERMINAL_MODE':
                        continue
                    if k in current_app.config:
                        current_app.config[k] = _coerce_like(current_app.config[k], v)
                if casino_fairness_broken:
                    # GAMES_INTERBBS_ENABLED is a real boolean everywhere
                    # else it's read (games_interbbs_admin.py sets it
                    # with a real True/False) -- the generic per-key
                    # sync loop just above writes the raw string 'false'
                    # instead, which is truthy in Python and would leave
                    # the feature looking still-enabled in the running
                    # process until the next restart. Fix up explicitly,
                    # after the generic loop so it isn't clobbered back.
                    current_app.config['GAMES_INTERBBS_ENABLED'] = False
                    flash('InterBBS score sharing was turned off because a casino '
                          'starting balance changed — re-enable it from Admin -> '
                          'Games -> InterBBS Scores once you\'re ready, which will '
                          'reset these back to the shared standard values.', 'warning')
                if 'WEB_TERMINAL_MODE' in updates:
                    flash(translate('terminal.mode.restart_notice',
                        'ANetTerm settings saved. Restart all web processes or workers '
                        'to apply the mode. Existing ANetTerm connections will close.'), 'warning')
                if needs_restart:
                    # Telnet/SSH/rlogin/PETSCII all run in the single
                    # combined anetbbs.service process (main.py's
                    # run_all() starts every enabled listener in one
                    # asyncio loop) -- there is no anetbbs-rlogin.service
                    # unit at all, and the split anetbbs-telnet.service/
                    # anetbbs-ssh.service units are a legacy/optional
                    # deploy artifact most installs don't actually run.
                    # Telling every sysop to restart 4 services (one of
                    # which doesn't exist) was just wrong for the
                    # documented/default setup.
                    from ..runtime import restart_command
                    flash('Settings saved. Some changes require a service '
                          'restart: ' + restart_command('anetbbs'), 'warning')
                elif 'WEB_TERMINAL_MODE' not in updates:
                    flash('Settings saved.', 'success')
            except Exception as exc:
                flash(f'Failed to save settings: {exc}', 'danger')
        return redirect(url_for('admin.settings'))

    # Read last 100 lines of log file -- see _tail_lines()'s own
    # docstring for the real OOM this avoids.
    log_lines = []
    log_file = current_app.config.get('LOG_FILE', '')
    if log_file and os.path.exists(log_file):
        try:
            log_lines = _tail_lines(log_file, 100)
        except Exception:
            log_lines = ['Could not read log file.']

    # Mask database URI
    db_uri = str(db.engine.url)
    if '@' in db_uri:
        parts = db_uri.split('@')
        db_uri = '***@' + parts[-1]

    # Read CURRENT values from the .env file (so the form shows what's persisted)
    env_values = _read_env_file(env_path)
    labels = {
        'off': translate('terminal.mode.off', 'Disabled'),
        'local': translate('terminal.mode.local', 'This BBS only'),
        'external': translate('terminal.mode.external', 'This BBS and external servers'),
    }
    effective_mode = web_terminal_mode(current_app.config)
    # Match startup's dotenv quoting/interpolation for this policy; the generic
    # raw-value editor otherwise preserves quotes literally for display.
    saved_config = dict(current_app.config)
    saved_config.update({key: value for key, value in dotenv_values(env_path).items()
                         if value is not None})
    saved_mode = web_terminal_mode(saved_config)
    local_host, local_port = local_destination(current_app.config)
    terminal_policy = {
        'saved_mode': saved_mode, 'effective_mode': effective_mode,
        'saved_label': labels[saved_mode], 'effective_label': labels[effective_mode],
        'pending_restart': saved_mode != effective_mode,
        'local_host': local_host, 'local_port': local_port,
    }
    editable = []
    for key, label, kind, restart_flag in EDITABLE_SETTINGS:
        editable.append({
            'key': key,
            'label': translate('terminal.mode.label', label) if key == 'WEB_TERMINAL_MODE' else label,
            'kind': kind,
            'requires_restart': restart_flag,
            'value': saved_mode if key == 'WEB_TERMINAL_MODE' else env_values.get(key, current_app.config.get(key, '')),
            'options': list(labels.items()) if key == 'WEB_TERMINAL_MODE' else [],
        })

    config_info = {
        'BBS_NAME': current_app.config.get('BBS_NAME'),
        'BBS_DESCRIPTION': current_app.config.get('BBS_DESCRIPTION'),
        'DATA_DIR': current_app.config.get('DATA_DIR'),
        'UPLOADS_DIR': current_app.config.get('UPLOADS_DIR'),
        'AVATARS_DIR': current_app.config.get('AVATARS_DIR'),
        'LOG_LEVEL': current_app.config.get('LOG_LEVEL'),
        'DB_URI': db_uri,
        'DEBUG': current_app.config.get('DEBUG'),
        'TESTING': current_app.config.get('TESTING'),
        'UPLOAD_MAX_SIZE': current_app.config.get('UPLOAD_MAX_SIZE'),
        'AVATAR_MAX_SIZE': current_app.config.get('AVATAR_MAX_SIZE'),
        'ENV_FILE': env_path,
    }

    return render_template('admin/settings.html',
                           config_info=config_info,
                           log_lines=log_lines,
                           terminal_policy=terminal_policy,
                           editable=editable)


@admin_bp.route('/activity')
@login_required
@admin_required
def activity():
    """User activity audit log — paginated, filterable.

    Filters:
        ?type=login     show only one activity_type
        ?user=<id>      show only one user
        ?ip=<ip>        show only one IP
    """
    page = max(1, int(request.args.get('page', 1) or 1))
    per_page = 100
    q = UserActivity.query

    activity_type = request.args.get('type', '').strip()
    if activity_type:
        q = q.filter(UserActivity.activity_type == activity_type)

    user_filter = request.args.get('user', '').strip()
    if user_filter.isdigit():
        q = q.filter(UserActivity.user_id == int(user_filter))

    ip_filter = request.args.get('ip', '').strip()
    if ip_filter:
        q = q.filter(UserActivity.ip_address == ip_filter)

    pagination = (q.order_by(UserActivity.created_at.desc())
                   .paginate(page=page, per_page=per_page, error_out=False))

    distinct_types = (db.session.query(UserActivity.activity_type)
                      .distinct().order_by(UserActivity.activity_type).all())
    return render_template('admin/activity.html',
                           pagination=pagination,
                           distinct_types=[t[0] for t in distinct_types],
                           current_type=activity_type,
                           current_user_filter=user_filter,
                           current_ip=ip_filter)


@admin_bp.route('/registration-attempts')
@login_required
@admin_required
def registration_attempts():
    """Sysop-visible log of registration attempts (success + failure)."""
    page = max(1, int(request.args.get('page', 1) or 1))
    per_page = 100
    pagination = (RegistrationAttempt.query
                  .order_by(RegistrationAttempt.created_at.desc())
                  .paginate(page=page, per_page=per_page, error_out=False))
    return render_template('admin/registration_attempts.html',
                           pagination=pagination)


@admin_bp.route('/chat-bans', methods=['GET', 'POST'])
@login_required
@admin_required
def chat_bans():
    """List + create MRC chat bans (kick/ban users from rooms with optional expiry)."""
    from ..models import ChatBan
    from datetime import timedelta as _td

    if request.method == 'POST':
        action = request.form.get('action')
        if action == 'add':
            user_id = request.form.get('user_id', type=int)
            target = User.query.get(user_id)
            if target is None:
                flash('User not found.', 'danger')
                return redirect(url_for('admin.chat_bans'))
            room = (request.form.get('room') or '').strip() or None
            reason = (request.form.get('reason') or '').strip()
            duration_h = request.form.get('duration_hours', type=int)
            expires = (datetime.utcnow() + _td(hours=duration_h)
                       if duration_h else None)
            db.session.add(ChatBan(
                user_id=target.id, room=room, reason=reason or None,
                issued_by_id=current_user.id, expires_at=expires))
            db.session.commit()
            flash(f'Banned {target.username} from {room or "all rooms"}.', 'success')
        elif action == 'remove':
            ban_id = request.form.get('ban_id', type=int)
            b = ChatBan.query.get(ban_id)
            if b is not None:
                db.session.delete(b)
                db.session.commit()
                flash('Ban lifted.', 'success')
        return redirect(url_for('admin.chat_bans'))

    # Auto-clean expired bans on page render — natural moment since the
    # admin is checking enforcement state. Permanent (NULL expires_at) and
    # not-yet-expired bans are kept.
    cutoff = datetime.utcnow()
    expired = (ChatBan.query
               .filter(ChatBan.expires_at.isnot(None))
               .filter(ChatBan.expires_at <= cutoff)
               .all())
    if expired:
        for b in expired:
            db.session.delete(b)
        db.session.commit()

    bans = ChatBan.query.order_by(ChatBan.created_at.desc()).all()
    users = User.query.order_by(User.username).all()
    return render_template('admin/chat_bans.html', bans=bans, users=users)


@admin_bp.route('/default-echos', methods=['GET', 'POST'])
@login_required
@admin_required
def default_echos():
    """Sysop sets which echo areas auto-subscribe for new users.

    Implementation: we just toggle EchoArea.is_subscribed at the global level —
    new echo messages from those areas are received from the network. Per-user
    subscription is a future refinement once the user_echo_subscriptions
    table is added; for now this is the global default."""
    from ..models import EchoArea, EchomailNetwork

    if request.method == 'POST':
        # Form posts a list of area_ids that should be subscribed.
        wanted = set(request.form.getlist('area_id', type=int))
        all_areas = EchoArea.query.all()
        changed = 0
        for a in all_areas:
            new_state = a.id in wanted
            if a.is_subscribed != new_state:
                a.is_subscribed = new_state
                changed += 1
        db.session.commit()
        flash(f'Updated {changed} echo area subscription(s).', 'success')
        return redirect(url_for('admin.default_echos'))

    networks = EchomailNetwork.query.filter_by(is_active=True).all()
    by_network = {n.id: list(n.areas.order_by('tag').all()) for n in networks}
    return render_template('admin/default_echos.html',
                           networks=networks, by_network=by_network)


@admin_bp.route('/tic-log')
@login_required
@admin_required
def tic_log():
    """Sysop view of inbound TIC processing — successes, errors, current state."""
    from ..models import TicFile
    page = max(1, int(request.args.get('page', 1) or 1))
    pagination = (TicFile.query
                  .order_by(TicFile.received_at.desc())
                  .paginate(page=page, per_page=50, error_out=False))
    return render_template('admin/tic_log.html', pagination=pagination)


@admin_bp.route('/tic-log/rescan', methods=['POST'])
@login_required
@admin_required
def tic_rescan():
    """Manually re-run the TIC inbound scan right now, instead of only
    ever happening as a side effect of a BinkP session completing.

    Real gap found live: there was previously no way to trigger this
    outside of an actual poll/inbound connection -- a sysop diagnosing
    a stuck TIC (or one who just deployed a fix and wants to confirm it
    worked) had no button, only SSH + a one-off script. Same inbound_dir
    resolution binkp.py/binkp_server.py both already use.
    """
    from ..echomail.tic import scan_inbound
    inbound_dir = (os.environ.get('BINKP_INBOUND_DIR')
                  or os.path.join(current_app.config.get('DATA_DIR', 'data'),
                                  'binkp', 'inbound'))
    if not os.path.isdir(inbound_dir):
        flash(f'Inbound directory does not exist: {inbound_dir}', 'danger')
        return redirect(url_for('admin.tic_log'))
    try:
        n = scan_inbound(inbound_dir)
    except Exception as exc:
        current_app.logger.exception('Manual TIC rescan failed')
        flash(f'Rescan failed: {exc}', 'danger')
        return redirect(url_for('admin.tic_log'))
    if n:
        flash(f'Rescanned {inbound_dir} — processed {n} TIC file(s). '
              f'See below for status.', 'success')
    else:
        flash(f'Rescanned {inbound_dir} — no unprocessed .tic files found.',
              'info')
    return redirect(url_for('admin.tic_log'))


@admin_bp.route('/tic-log/clear-processed', methods=['POST'])
@login_required
@admin_required
def tic_clear_processed():
    """Delete files from inbound/processed/ older than a sysop-chosen
    number of days.

    process_tic() moves successfully-filed originals to processed/
    rather than deleting them (matches this project's usual
    keep-it-recoverable posture) -- but nothing ever cleans that
    directory up, so it grows unbounded forever on a busy TIC feed
    (confirmed live: a single 41MB file already sitting in it, another
    48MB one that would have joined it). Sysop-triggered only, with an
    explicit age threshold and a confirm prompt in the template --
    never auto-run, since a wrong auto-delete of sysop data is exactly
    the class of mistake this project works hard to avoid elsewhere.
    """
    try:
        days = int(request.form.get('days', '30'))
    except (TypeError, ValueError):
        days = 30
    days = max(1, days)

    inbound_dir = (os.environ.get('BINKP_INBOUND_DIR')
                  or os.path.join(current_app.config.get('DATA_DIR', 'data'),
                                  'binkp', 'inbound'))
    processed_dir = os.path.join(inbound_dir, 'processed')
    if not os.path.isdir(processed_dir):
        flash(f'No processed/ directory found at {processed_dir}', 'info')
        return redirect(url_for('admin.tic_log'))

    cutoff = datetime.utcnow() - timedelta(days=days)
    deleted = 0
    freed_bytes = 0
    for name in os.listdir(processed_dir):
        path = os.path.join(processed_dir, name)
        try:
            if not os.path.isfile(path):
                continue
            mtime = datetime.utcfromtimestamp(os.stat(path).st_mtime)
            if mtime < cutoff:
                freed_bytes += os.path.getsize(path)
                os.remove(path)
                deleted += 1
        except OSError as exc:
            current_app.logger.warning('Failed to remove %s: %s', path, exc)

    if deleted:
        freed_mb = freed_bytes / (1024 * 1024)
        flash(f'Deleted {deleted} file(s) older than {days} day(s), '
              f'freeing {freed_mb:.1f} MB.', 'success')
    else:
        flash(f'No files older than {days} day(s) found in {processed_dir}.',
              'info')
    return redirect(url_for('admin.tic_log'))


@admin_bp.route('/tic-log/<int:tic_id>')
@login_required
@admin_required
def tic_detail(tic_id):
    from ..models import TicFile
    tic = TicFile.query.get_or_404(tic_id)
    import json as _json
    seenby = _json.loads(tic.seenby) if tic.seenby else []
    path = _json.loads(tic.path) if tic.path else []
    return render_template('admin/tic_detail.html',
                           tic=tic, seenby=seenby, path=path)


@admin_bp.route('/hatch-log')
@login_required
@admin_required
def hatch_log():
    """Sysop view of outbound TIC/file-echo delivery -- the counterpart
    to tic_log() (inbound). Real gap: the Hub admin page's "TIC" tab only
    ever showed two aggregate counters (Pending/Failed) with no way to
    see WHICH file is queued for WHICH peer, when it was queued, or (once
    record_hatch_attempt_failure() started actually being called -- see
    tic.py) why a delivery attempt failed and how many times it's been
    retried. Sysop report: "need a tic out log for hub management."
    """
    from ..models import HatchQueue
    page = max(1, int(request.args.get('page', 1) or 1))
    status_filter = (request.args.get('status') or '').strip()
    q = HatchQueue.query
    if status_filter in ('pending', 'sent', 'failed'):
        q = q.filter_by(status=status_filter)
    pagination = (q.order_by(HatchQueue.queued_at.desc())
                  .paginate(page=page, per_page=50, error_out=False))
    return render_template('admin/hatch_log.html', pagination=pagination,
                           status_filter=status_filter)


def _resolve_storage_dir(storage_path, create_dir, tag):
    """Real gap: a sysop typing a Storage Path that doesn't exist on
    disk yet used to be saved silently -- uploads to that area would
    then fail at upload time with no earlier warning at all pointing
    back to the typo/unmade directory. Now checked at save time:
    returns True if `storage_path` is empty (no path configured is
    always fine — falls back to the auto-derived default elsewhere,
    see tic.py's process_tic()) or already exists as a real directory.
    If it doesn't exist, creates it (mkdir -p) when `create_dir` is
    True (the sysop checked "Create directory if missing"); otherwise
    flashes a warning explaining why nothing was saved and returns
    False without touching the filesystem.
    """
    import os as _os
    if not storage_path:
        return True
    if _os.path.isdir(storage_path):
        return True
    if _os.path.exists(storage_path):
        flash(f'"{storage_path}" exists but is not a directory — pick a '
              f'different path for {tag}.', 'danger')
        return False
    if not create_dir:
        flash(f'Directory "{storage_path}" does not exist for {tag}. '
              f'Check "Create directory if missing" and save again to '
              f'create it, or fix the path.', 'warning')
        return False
    try:
        _os.makedirs(storage_path, exist_ok=True)
        flash(f'Created directory "{storage_path}" for {tag}.', 'info')
        return True
    except OSError as exc:
        flash(f'Could not create "{storage_path}" for {tag}: {exc}', 'danger')
        return False


class FileAreaCategoryForm(FlaskForm):
    """Add/Edit file-area category form -- mirrors games_admin.py's own
    GameCategoryForm exactly."""
    name = StringField('Category Name', validators=[DataRequired(), Length(max=80)])
    slug = StringField('Slug (URL-safe)', validators=[
        DataRequired(), Length(max=80),
        Regexp(r'^[A-Za-z0-9_-]+$',
               message='Slug may only contain letters, numbers, hyphens, and underscores.')])
    sort_order = IntegerField('Sort Order', validators=[Optional()], default=0)
    as_submenu = BooleanField(
        'Show as a submenu section (instead of listing areas inline)',
        default=False)
    submit = SubmitField('Save Category')


@admin_bp.route('/file-areas', methods=['GET', 'POST'])
@login_required
@admin_required
def file_areas_admin():
    """List/edit file areas — sysop tool."""
    from ..models import FileArea, FileAreaCategory, EchomailNetwork

    if request.method == 'POST':
        action = request.form.get('action')
        if action == 'create':
            tag = (request.form.get('tag') or '').strip().upper()
            name = (request.form.get('name') or '').strip()
            description = (request.form.get('description') or '').strip() or None
            storage_path = (request.form.get('storage_path') or '').strip()
            net_id = request.form.get('network_id', type=int) or None
            category = (request.form.get('category') or 'other').strip() or 'other'
            create_dir = bool(request.form.get('create_storage_dir'))
            if not tag:
                flash('Tag required.', 'danger')
            elif FileArea.query.filter_by(tag=tag).first():
                flash(f'Area {tag} already exists.', 'warning')
            elif not _resolve_storage_dir(storage_path, create_dir, tag):
                pass  # _resolve_storage_dir already flashed why
            else:
                fa = FileArea(
                    tag=tag, name=name or tag,
                    description=description,
                    storage_path=storage_path or None,
                    network_id=net_id, category=category,
                    is_active=True, is_subscribed=True)
                db.session.add(fa)
                db.session.commit()
                flash(f'Created area {tag}.', 'success')
        elif action == 'update':
            fa = FileArea.query.get_or_404(request.form.get('area_id', type=int))
            fa.category = (request.form.get('category') or 'other').strip() or 'other'
            fa.name = (request.form.get('name') or fa.name).strip()
            new_storage_path = (request.form.get('storage_path') or '').strip()
            create_dir = bool(request.form.get('create_storage_dir'))
            if new_storage_path != (fa.storage_path or ''):
                if not new_storage_path or _resolve_storage_dir(
                        new_storage_path, create_dir, fa.tag):
                    fa.storage_path = new_storage_path or None
                # else: leave fa.storage_path unchanged -- _resolve_storage_dir
                # already flashed why the new value was rejected, and every
                # OTHER field on this same submit still gets applied below
                # rather than blocking the whole update over one bad path.
            fa.description = (request.form.get('description') or '').strip() or None
            fa.is_active = bool(request.form.get('is_active'))
            fa.is_subscribed = bool(request.form.get('is_subscribed'))
            fa.is_sysop_only = bool(request.form.get('is_sysop_only'))
            fa.upload_permission = (request.form.get('upload_permission')
                                    or fa.upload_permission)
            fa.password = (request.form.get('password') or '').strip() or None
            fa.is_nodelist_source = bool(request.form.get('is_nodelist_source'))
            fa.nodelist_domain = (request.form.get('nodelist_domain')
                                  or '').strip().lower() or None
            raw_mal = request.form.get('min_access_level', '').strip()
            fa.min_access_level = int(raw_mal) if raw_mal.isdigit() else 10
            raw_wl = request.form.get('min_write_level', '').strip()
            fa.min_write_level = int(raw_wl) if raw_wl.isdigit() else None
            fa.freq_enabled = bool(request.form.get('freq_enabled'))
            fa.freq_password = (request.form.get('freq_password') or '').strip() or None
            db.session.commit()
            flash(f'Updated {fa.tag}.', 'success')
        elif action == 'delete':
            fa = FileArea.query.get_or_404(request.form.get('area_id', type=int))
            tag = fa.tag
            db.session.delete(fa)
            db.session.commit()
            flash(f'Deleted {tag}.', 'success')
        return redirect(url_for('admin.file_areas_admin'))

    areas = FileArea.query.order_by(FileArea.sort_order, FileArea.tag).all()
    networks = EchomailNetwork.query.filter_by(is_active=True).all()
    categories = FileAreaCategory.query.order_by(
        FileAreaCategory.sort_order, FileAreaCategory.name).all()
    grouped = {}
    for fa in areas:
        grouped.setdefault(fa.category or 'other', []).append(fa)
    cat_names = {c.slug: c.name for c in categories}
    cat_as_submenu = {c.slug: bool(c.as_submenu) for c in categories}
    # Preserve first-seen order of categories as they appear among the
    # already sort_order-ordered areas, same convention games_admin.py's
    # own list_games() uses, so the admin list visually matches what a
    # caller actually sees browsing file areas.
    cat_order = []
    seen = set()
    for fa in areas:
        slug = fa.category or 'other'
        if slug not in seen:
            seen.add(slug)
            cat_order.append(slug)
    return render_template('admin/file_areas.html', areas=areas, networks=networks,
                           categories=categories, grouped=grouped, cat_names=cat_names,
                           cat_as_submenu=cat_as_submenu, cat_order=cat_order)


# ---------------------------------------------------------------------------
# File-area categories -- mirrors games_admin.py's own GameCategory CRUD +
# drag-and-drop reorder routes exactly (same model shape: name/slug/
# sort_order/as_submenu), added because file areas had no grouping concept
# at all until a sysop pointed out the gap.
# ---------------------------------------------------------------------------

@admin_bp.route('/file-areas/categories')
@login_required
@admin_required
def file_area_categories_admin():
    from ..models import FileAreaCategory
    cats = FileAreaCategory.query.order_by(
        FileAreaCategory.sort_order, FileAreaCategory.name).all()
    return render_template('admin/file_area_categories.html', categories=cats)


@admin_bp.route('/file-areas/categories/add', methods=['GET', 'POST'])
@login_required
@admin_required
def add_file_area_category():
    from ..models import FileAreaCategory
    form = FileAreaCategoryForm()
    if form.validate_on_submit():
        cat = FileAreaCategory(
            name=form.name.data,
            slug=form.slug.data,
            sort_order=form.sort_order.data or 0,
            as_submenu=form.as_submenu.data,
        )
        db.session.add(cat)
        db.session.commit()
        flash(f'Category "{cat.name}" added.', 'success')
        return redirect(url_for('admin.file_area_categories_admin'))
    return render_template('admin/file_area_category_form.html', form=form, category=None)


@admin_bp.route('/file-areas/categories/<int:cat_id>/edit', methods=['GET', 'POST'])
@login_required
@admin_required
def edit_file_area_category(cat_id):
    from ..models import FileAreaCategory
    cat = FileAreaCategory.query.get_or_404(cat_id)
    form = FileAreaCategoryForm(obj=cat)
    if form.validate_on_submit():
        cat.name = form.name.data
        cat.slug = form.slug.data
        cat.sort_order = form.sort_order.data or 0
        cat.as_submenu = form.as_submenu.data
        db.session.commit()
        flash(f'Category "{cat.name}" updated.', 'success')
        return redirect(url_for('admin.file_area_categories_admin'))
    return render_template('admin/file_area_category_form.html', form=form, category=cat)


@admin_bp.route('/file-areas/categories/<int:cat_id>/delete', methods=['POST'])
@login_required
@admin_required
def delete_file_area_category(cat_id):
    from ..models import FileAreaCategory
    cat = FileAreaCategory.query.get_or_404(cat_id)
    name = cat.name
    db.session.delete(cat)
    db.session.commit()
    flash(f'Category "{name}" deleted.', 'success')
    return redirect(url_for('admin.file_area_categories_admin'))


@admin_bp.route('/file-areas/categories/reorder', methods=['POST'])
@login_required
@admin_required
def reorder_file_area_categories():
    """Bulk reorder, posted by the admin categories page's drag-and-drop
    UI. Only as_submenu=True categories that currently show a numbered
    stand-in line at all (at least one visible active area) consume a
    slot in the sequence -- see games_admin.py's reorder_categories()
    for the full reasoning, identical here. Assigns a plain 1, 2, 3, ...
    run, not a gapped one -- a file-area category's number is a short
    navigational list label, not something hardcoded into per-area art."""
    from flask import jsonify
    from ..models import FileArea, FileAreaCategory
    payload = request.get_json(silent=True) or {}
    try:
        order = [int(cid) for cid in (payload.get('order') or [])]
    except (TypeError, ValueError):
        return jsonify({'ok': False, 'error': 'invalid order payload'}), 400
    if not order:
        return jsonify({'ok': False, 'error': 'empty order'}), 400
    cats_by_id = {c.id: c for c in FileAreaCategory.query.filter(
        FileAreaCategory.id.in_(order)).all()}
    active_cat_slugs = {fa.category for fa in FileArea.query.filter_by(is_active=True).all()}
    next_num = 0
    for cid in order:
        c = cats_by_id.get(cid)
        if c is None or not c.as_submenu or c.slug not in active_cat_slugs:
            continue
        next_num += 1
        c.sort_order = next_num
    db.session.commit()
    return jsonify({'ok': True})


@admin_bp.route('/file-areas/categories/renumber', methods=['POST'])
@login_required
@admin_required
def renumber_file_area_categories():
    """One-click clean 1, 2, 3, ... renumber for every as_submenu=True
    file-area category that currently shows a numbered line at all --
    mirrors games_admin.py's renumber_categories() exactly."""
    from ..models import FileArea, FileAreaCategory
    active_cat_slugs = {fa.category for fa in FileArea.query.filter_by(is_active=True).all()}
    cats = [c for c in FileAreaCategory.query.filter_by(as_submenu=True)
            .order_by(FileAreaCategory.sort_order, FileAreaCategory.name).all()
            if c.slug in active_cat_slugs]
    for i, c in enumerate(cats, start=1):
        c.sort_order = i
    db.session.commit()
    flash(f'Renumbered {len(cats)} submenu categor{"y" if len(cats) == 1 else "ies"}.',
         'success')
    return redirect(url_for('admin.file_area_categories_admin'))


@admin_bp.route('/file-areas/reorder', methods=['POST'])
@login_required
@admin_required
def reorder_file_areas():
    """Bulk reorder, posted by the admin file-areas list page's
    drag-and-drop UI -- same shape as games_admin.py's reorder_games():
    a JSON body `{"order": [area_id, ...]}` in the new desired order.
    Only touches areas actually present in `order`.

    For a non-submenu category's areas (or an area with no category),
    writes back gapped sort_order values (10, 20, 30, ...) so a sysop
    can insert a new area later between two existing ones without
    renumbering anything else.

    Real bug found alongside the identical one in games_admin.py's
    reorder_games()/renumber_games(): areas inside an as_submenu=True
    category used to get this same gapped treatment unconditionally,
    contradicting resolve_file_area_sort_order_collisions()'s
    (features/file_areas.py) every-boot policy of a clean 1/2/3/... run
    for exactly those areas. Grouped by category so a mixed drag still
    applies the right scheme to each area."""
    from flask import jsonify
    from ..models import FileArea, FileAreaCategory
    payload = request.get_json(silent=True) or {}
    try:
        order = [int(aid) for aid in (payload.get('order') or [])]
    except (TypeError, ValueError):
        return jsonify({'ok': False, 'error': 'invalid order payload'}), 400
    if not order:
        return jsonify({'ok': False, 'error': 'empty order'}), 400
    areas_by_id = {fa.id: fa for fa in FileArea.query.filter(FileArea.id.in_(order)).all()}
    submenu_cat_slugs = {c.slug for c in FileAreaCategory.query.filter_by(as_submenu=True).all()}
    groups = {}
    for aid in order:
        fa = areas_by_id.get(aid)
        if fa is None:
            continue
        groups.setdefault(fa.category or 'other', []).append(fa)
    for cat_slug, cat_areas in groups.items():
        if cat_slug in submenu_cat_slugs:
            for i, fa in enumerate(cat_areas, start=1):
                fa.sort_order = i
        else:
            for i, fa in enumerate(cat_areas, start=1):
                fa.sort_order = i * 10
    db.session.commit()
    return jsonify({'ok': True})


@admin_bp.route('/file-areas/renumber', methods=['POST'])
@login_required
@admin_required
def renumber_file_areas():
    """One-click clean renumber for ALL file areas (or, with a
    `category` form field, just one category's areas), in their
    current effective order -- mirrors games_admin.py's
    renumber_games() exactly, including the same per-category scoping
    so fixing one broken/colliding category doesn't reshuffle every
    other category's own numbers, and the same submenu-vs-inline split:
    a submenu category's areas get a clean 1/2/3/... run (matching
    resolve_file_area_sort_order_collisions()'s every-boot policy,
    features/file_areas.py); a non-submenu category's areas (or areas
    with no category) keep the gapped 10/20/30/... run. Found and fixed
    alongside the identical bug in games_admin.py's renumber_games() --
    this used to assign the gapped sequence unconditionally, so a sysop
    editing a submenu area's number to 1 and clicking Renumber saw it
    jump straight back to 10."""
    from ..models import FileArea, FileAreaCategory
    category = (request.form.get('category') or '').strip()
    submenu_cat_slugs = {c.slug for c in FileAreaCategory.query.filter_by(as_submenu=True).all()}
    q = FileArea.query
    if category:
        q = q.filter_by(category=category)
    areas = q.order_by(FileArea.sort_order, FileArea.tag).all()

    if category:
        groups = {category: areas}
    else:
        groups = {}
        for fa in areas:
            groups.setdefault(fa.category or 'other', []).append(fa)

    for cat_slug, cat_areas in groups.items():
        if cat_slug in submenu_cat_slugs:
            for i, fa in enumerate(cat_areas, start=1):
                fa.sort_order = i
        else:
            for i, fa in enumerate(cat_areas, start=1):
                fa.sort_order = i * 10
    db.session.commit()
    scope = f'"{category}"' if category else 'all'
    scheme = ('a clean 1/2/3/...' if category and category in submenu_cat_slugs
              else 'a clean 10/20/30/...')
    flash(f'Renumbered {len(areas)} area(s) in {scope} to {scheme} sequence.', 'success')
    return redirect(url_for('admin.file_areas_admin'))


@admin_bp.route('/file-areas/bulk', methods=['POST'])
@login_required
@admin_required
def file_areas_bulk():
    """Apply one action to every selected file area at once — previously
    sysops had to edit/delete areas one at a time. Mirrors the existing
    /users/bulk pattern. area_ids come from checkboxes tied to this form
    via HTML's form= attribute (each area still lives inside its own
    individual edit/delete <form>, so the checkboxes can't be direct
    children of this one without invalid nested <form> markup)."""
    from ..models import FileArea
    bulk_action = request.form.get('bulk_action')
    area_ids = request.form.getlist('area_ids', type=int)

    if not area_ids:
        flash('No file areas selected.', 'warning')
        return redirect(url_for('admin.file_areas_admin'))

    areas = FileArea.query.filter(FileArea.id.in_(area_ids)).all()

    if bulk_action == 'delete':
        count = len(areas)
        for fa in areas:
            db.session.delete(fa)
        db.session.commit()
        flash(f'Deleted {count} file area(s). Files on disk were NOT removed.', 'success')
    elif bulk_action == 'enable':
        for fa in areas:
            fa.is_active = True
        db.session.commit()
        flash(f'Enabled {len(areas)} file area(s).', 'success')
    elif bulk_action == 'disable':
        for fa in areas:
            fa.is_active = False
        db.session.commit()
        flash(f'Disabled {len(areas)} file area(s).', 'success')
    elif bulk_action == 'subscribe':
        for fa in areas:
            fa.is_subscribed = True
        db.session.commit()
        flash(f'Subscribed to {len(areas)} file area(s).', 'success')
    elif bulk_action == 'unsubscribe':
        for fa in areas:
            fa.is_subscribed = False
        db.session.commit()
        flash(f'Unsubscribed from {len(areas)} file area(s).', 'success')
    else:
        flash('Unknown bulk action.', 'danger')

    return redirect(url_for('admin.file_areas_admin'))


@admin_bp.route('/file-areas/networks/<int:network_id>/subscribe_all',
                methods=['POST'])
@login_required
@admin_required
def file_areas_subscribe_all(network_id):
    """Mark every FileArea on this network as locally subscribed AND queue
    FileFix `+TAG1 +TAG2 ...` for each known tag. Mystic does NOT honor
    `+ALL` as a magic keyword (it's interpreted as a literal area named
    "ALL"), so we enumerate the tags from our local FileArea rows. Run
    `Bulk Import` for FILEBONE first to populate the list."""
    from ..models import FileArea, EchomailNetwork
    network = EchomailNetwork.query.get_or_404(network_id)
    if network.network_type != 'binkp':
        flash('Subscribe-all only applies to BinkP networks.', 'warning')
        return redirect(url_for('admin.file_areas_admin'))
    tags = [a.tag for a in
            FileArea.query.filter_by(network_id=network.id).all()]
    n_local = (FileArea.query.filter_by(network_id=network.id)
               .update({FileArea.is_subscribed: True},
                       synchronize_session=False))
    db.session.commit()
    if not tags:
        flash('No local file areas configured for this network. Use '
              '"Bulk Import" first to load a FILEBONE file.', 'warning')
        return redirect(url_for('admin.file_areas_admin'))
    from ..echomail.areafix import send_areafix_request
    nm_id = send_areafix_request(network, plus_tags=tags,
                                  robot_name='FileFix',
                                  subject='FileFix request')
    if nm_id:
        flash(f'Marked {n_local} local file areas subscribed; queued FileFix '
              f'request with {len(tags)} +TAG entries to '
              f'{network.hub_address} (netmail #{nm_id}).', 'success')
    else:
        flash(f'Marked {n_local} local file areas subscribed, but could not '
              f'queue FileFix request (no hub address or no password '
              f'configured).', 'warning')
    return redirect(url_for('admin.file_areas_admin'))


@admin_bp.route('/file-areas/networks/<int:network_id>/unsubscribe_all',
                methods=['POST'])
@login_required
@admin_required
def file_areas_unsubscribe_all(network_id):
    """Mark every FileArea on this network as locally unsubscribed AND queue
    FileFix `-TAG1 -TAG2 ...` for each known tag."""
    from ..models import FileArea, EchomailNetwork
    network = EchomailNetwork.query.get_or_404(network_id)
    if network.network_type != 'binkp':
        flash('Unsubscribe-all only applies to BinkP networks.', 'warning')
        return redirect(url_for('admin.file_areas_admin'))
    tags = [a.tag for a in
            FileArea.query.filter_by(network_id=network.id).all()]
    n_local = (FileArea.query.filter_by(network_id=network.id)
               .update({FileArea.is_subscribed: False},
                       synchronize_session=False))
    db.session.commit()
    if not tags:
        flash('No local file areas to unsubscribe from.', 'info')
        return redirect(url_for('admin.file_areas_admin'))
    from ..echomail.areafix import send_areafix_request
    nm_id = send_areafix_request(network, minus_tags=tags,
                                  robot_name='FileFix',
                                  subject='FileFix request')
    flash(f'Marked {n_local} local file areas unsubscribed; queued FileFix '
          f'request with {len(tags)} -TAG entries (netmail #{nm_id or "n/a"}).',
          'success')
    return redirect(url_for('admin.file_areas_admin'))


@admin_bp.route('/file-areas/bulk_import', methods=['GET', 'POST'])
@login_required
@admin_required
def file_areas_bulk_import():
    """Bulk-create FileArea rows from a FILEBONE-style backbone file or
    pasted echolist.

    Accepts both:
        TAG  Display Name
        TAG  - Display Name        (FidoNet backbone style)

    Lines starting with ; or # are skipped. Lines whose first token isn't
    a plausible area tag (alnum + ._-) are also skipped.
    """
    from ..models import FileArea, EchomailNetwork
    from ..web.echomail_admin import _parse_backbone

    networks = EchomailNetwork.query.filter_by(is_active=True).all()

    if request.method == 'POST':
        net_id = request.form.get('network_id', type=int) or None
        text = request.form.get('echolist') or ''
        upload = request.files.get('backbone_file')
        is_subscribed = bool(request.form.get('is_subscribed'))
        is_active = True
        storage_base = (request.form.get('storage_base') or '').strip()
        create_dirs = bool(request.form.get('create_storage_dirs'))
        if upload and upload.filename:
            raw = upload.read()
            try:
                text = (text + '\n' + raw.decode('utf-8')).strip()
            except UnicodeDecodeError:
                text = (text + '\n' + raw.decode('cp437', errors='replace')).strip()
        if not text.strip():
            flash('Paste an echolist or upload a backbone file.', 'warning')
            return redirect(url_for('admin.file_areas_bulk_import'))

        entries = _parse_backbone(text)
        imported = 0
        skipped = 0
        dir_failures = []
        for tag, name in entries:
            if FileArea.query.filter_by(tag=tag).first():
                skipped += 1
                continue
            # Real gap: bulk-imported areas never got a storage path at
            # all ("edit each area afterwards"). An optional base
            # directory lets a sysop set one for the whole batch in one
            # step, with the same missing-directory check the single-
            # area create/edit form uses -- an area whose computed
            # directory can't be made just imports with no storage path
            # instead of silently pointing at a non-existent path.
            area_storage_path = (os.path.join(storage_base, tag)
                                 if storage_base else None)
            if area_storage_path and not _resolve_storage_dir(
                    area_storage_path, create_dirs, tag):
                dir_failures.append(tag)
                area_storage_path = None
            fa = FileArea(
                tag=tag,
                name=name,
                description=None,
                network_id=net_id,
                is_active=is_active,
                is_subscribed=is_subscribed,
                upload_permission='users',
                storage_path=area_storage_path,
            )
            db.session.add(fa)
            imported += 1
        db.session.commit()
        msg = f'Imported {imported} file areas, skipped {skipped} duplicates.'
        if dir_failures:
            msg += (f' {len(dir_failures)} area(s) imported WITHOUT a storage '
                    f'path (directory could not be created/didn\'t exist): '
                    f'{", ".join(dir_failures[:10])}'
                    f'{"…" if len(dir_failures) > 10 else ""}')
        flash(msg, 'success' if not dir_failures else 'warning')
        return redirect(url_for('admin.file_areas_admin'))

    return render_template('admin/file_areas_bulk_import.html',
                           networks=networks)


@admin_bp.route('/checklist')
@login_required
@admin_required
def checklist():
    """First-launch sysop sanity checklist — what's configured vs. not.

    Each item is (label, ok, hint) — the template renders green/red
    checkmarks and the hint tells the sysop how to satisfy the check.
    Every check is wrapped so a stale schema can't 500 the page.
    """
    try:
        return _checklist_impl()
    except Exception as exc:
        import traceback as _tb
        try:
            db.session.rollback()
        except Exception:
            pass
        flash(f'Checklist error: {exc}', 'danger')
        return render_template('admin/setup_wizard_error.html',
                               error=str(exc),
                               traceback=_tb.format_exc())


def _checklist_impl():
    items = []

    def _safe(fn, default=False):
        try:
            return fn()
        except Exception:
            db.session.rollback()
            return default

    # 1. Admin password changed (no longer the seeded admin123).
    def _pw_check():
        seeded_admin = User.query.filter_by(username='admin').first()
        if seeded_admin and seeded_admin.check_password('admin123'):
            return False
        return True
    items.append((
        "Default admin password changed",
        _safe(_pw_check, True),
        'Edit the admin user (Admin → Users) and set a strong password.'))

    # 2. At least one non-default board exists.
    def _custom_board():
        default_names = {'General Discussion', 'Announcements',
                         'Technical Support', 'Off-Topic'}
        return Board.query.filter(
            ~Board.name.in_(default_names)).first() is not None
    items.append((
        "At least one custom board",
        _safe(_custom_board, False),
        'Admin → Boards → Add Board, name something specific to your community.'))

    # 3. At least one bulletin posted.
    items.append((
        "At least one bulletin posted",
        _safe(lambda: Message.query.first() is not None, False),
        'Admin → Bulletins → Add Bulletin to welcome new users.'))

    # 4. BBS_NAME is not the default.
    bbs_name = current_app.config.get('BBS_NAME', '')
    items.append((
        "BBS_NAME customized",
        bool(bbs_name) and bbs_name.lower() not in ('ANetBBS',
                                                    'my bbs', 'bbs'),
        'Edit .env and set BBS_NAME / BBS_DESCRIPTION.'))

    # 5. SECRET_KEY isn't the dev default.
    secret = current_app.config.get('SECRET_KEY', '')
    items.append((
        "SECRET_KEY set (production-ready)",
        bool(secret) and secret not in ('dev-secret', 'change-me',
                                        'secret', 'changeme'),
        'install.sh generates one. If you bypassed it, set SECRET_KEY in .env.'))

    # 6. At least one MOTD entry seeded.
    motd_count = 0
    try:
        from ..models import MotdEntry
        motd_count = MotdEntry.query.count()
    except Exception:
        db.session.rollback()
    items.append((
        "MOTD pool populated",
        motd_count > 0,
        'Admin → MOTD entries (or seed via DB).'))

    # 7. At least one theme is marked default.
    items.append((
        "Default theme picked",
        _safe(lambda: Theme.query.filter_by(is_default=True).first()
              is not None, False),
        'Admin → Themes; mark one as default.'))

    # 8. At least one file area exists.
    fa_count = 0
    try:
        from ..models import FileArea
        fa_count = FileArea.query.count()
    except Exception:
        db.session.rollback()
    items.append((
        "At least one file area",
        fa_count > 0,
        'Admin → File Areas → Add Area.'))

    completed = sum(1 for _, ok, _ in items if ok)
    return render_template('admin/checklist.html',
                           items=items,
                           completed=completed,
                           total=len(items))


@admin_bp.route('/bulletins/purge-expired', methods=['POST'])
@login_required
@admin_required
def purge_expired_bulletins():
    """Permanently delete expired bulletins."""
    now = datetime.utcnow()
    rows = Message.query.filter(Message.expires_at.isnot(None),
                                Message.expires_at < now).all()
    n = len(rows)
    for r in rows:
        db.session.delete(r)
    db.session.commit()
    flash(f'Purged {n} expired bulletin(s).', 'success')
    return redirect(url_for('admin.bulletins'))


@admin_bp.route('/ip-bans', methods=['GET', 'POST'])
@login_required
@admin_required
def ip_bans():
    from ..models import IpBan, AutoBanConfig
    auto_ban_cfg = AutoBanConfig.get()
    if request.method == 'POST':
        action = request.form.get('action')
        if action == 'add':
            cidr = (request.form.get('cidr') or '').strip()
            reason = (request.form.get('reason') or '').strip() or None
            ttl_days = request.form.get('ttl_days', type=int) or 0
            if not cidr:
                flash('CIDR required.', 'danger')
            elif IpBan.query.filter_by(cidr=cidr).first():
                flash('Already banned.', 'info')
            else:
                expires = (datetime.utcnow() + timedelta(days=ttl_days)) if ttl_days else None
                db.session.add(IpBan(cidr=cidr, reason=reason,
                                     banned_by_id=current_user.id,
                                     expires_at=expires))
                db.session.commit()
                flash(f'Banned {cidr}.', 'success')
        elif action == 'remove':
            bid = request.form.get('ban_id', type=int)
            row = IpBan.query.get(bid)
            if row:
                db.session.delete(row); db.session.commit()
                flash('Ban removed.', 'success')
        elif action == 'auto_ban_settings':
            auto_ban_cfg.enabled = bool(request.form.get('enabled'))
            attempt_limit = request.form.get('attempt_limit', type=int)
            window_minutes = request.form.get('window_minutes', type=int)
            ban_duration_hours = request.form.get('ban_duration_hours', type=int)
            if attempt_limit is None or attempt_limit < 1:
                flash('Attempt limit must be at least 1.', 'danger')
                return redirect(url_for('admin.ip_bans'))
            if window_minutes is None or window_minutes < 1:
                flash('Time window must be at least 1 minute.', 'danger')
                return redirect(url_for('admin.ip_bans'))
            if ban_duration_hours is None or ban_duration_hours < 0:
                flash('Ban duration must be 0 (permanent) or more.', 'danger')
                return redirect(url_for('admin.ip_bans'))
            auto_ban_cfg.attempt_limit = attempt_limit
            auto_ban_cfg.window_seconds = window_minutes * 60
            auto_ban_cfg.ban_duration_hours = ban_duration_hours
            db.session.commit()
            flash('Auto-ban settings saved.', 'success')
        return redirect(url_for('admin.ip_bans'))
    rows = IpBan.query.order_by(IpBan.created_at.desc()).all()
    return render_template('admin/ip_bans.html', rows=rows, auto_ban_cfg=auto_ban_cfg)


@admin_bp.route('/ip-whitelist', methods=['GET', 'POST'])
@login_required
@admin_required
def ip_whitelist():
    from ..models import IpWhitelist
    if request.method == 'POST':
        action = request.form.get('action')
        if action == 'add':
            cidr = (request.form.get('cidr') or '').strip()
            note = (request.form.get('note') or '').strip() or None
            if not cidr:
                flash('IP / CIDR required.', 'danger')
            elif IpWhitelist.query.filter_by(cidr=cidr).first():
                flash('Already whitelisted.', 'info')
            else:
                db.session.add(IpWhitelist(cidr=cidr, note=note,
                                           added_by_id=current_user.id))
                db.session.commit()
                flash(f'Whitelisted {cidr}.', 'success')
        elif action == 'remove':
            wid = request.form.get('whitelist_id', type=int)
            row = IpWhitelist.query.get(wid)
            if row:
                db.session.delete(row)
                db.session.commit()
                flash('Entry removed.', 'success')
        return redirect(url_for('admin.ip_whitelist'))
    rows = IpWhitelist.query.order_by(IpWhitelist.created_at.desc()).all()
    return render_template('admin/ip_whitelist.html', rows=rows)


@admin_bp.route('/users/<int:user_id>/manage', methods=['GET', 'POST'])
@login_required
@admin_required
def manage_user(user_id):
    """Detailed sysop user editor — access level, time budget, ratio,
    verification flag, lock state, plus private notes."""
    from ..models import (UserTimeBudget, FileRatio, UserNote, UserAccessFlags)
    user = User.query.get_or_404(user_id)
    budget = UserTimeBudget.query.filter_by(user_id=user.id).first()
    ratio = FileRatio.query.filter_by(user_id=user.id).first()
    access_flags = UserAccessFlags.query.filter_by(user_id=user.id).first()
    notes = (UserNote.query.filter_by(user_id=user.id)
             .order_by(UserNote.created_at.desc()).all())

    if request.method == 'POST':
        action = request.form.get('action')
        if action == 'save':
            new_email = (request.form.get('email') or user.email)[:120]
            if new_email.lower() != (user.email or '').lower():
                user.cancel_emailed_links()
            user.email = new_email
            user.display_name = (request.form.get('display_name') or '')[:100] or None
            try:
                _raw_al = request.form.get('access_level')
                user.access_level = int(_raw_al) if _raw_al not in (None, '') else 10
            except ValueError:
                pass
            # Real gap found in a security/performance audit: same
            # missing self-guard as edit_user() above -- an admin
            # editing their own account here could strip their own
            # admin flag, deactivate, or lock themselves out via this
            # form with no other admin necessarily around to undo it.
            # Same fix: refuse just these self-demoting fields when
            # the target is the account making the request, applying
            # everything else on the form as normal.
            _new_is_admin = bool(request.form.get('is_admin'))
            _new_is_active = bool(request.form.get('is_active'))
            _new_is_locked = bool(request.form.get('is_locked'))
            if user.id == current_user.id:
                if (_new_is_admin != user.is_admin
                        or _new_is_active != user.is_active
                        or _new_is_locked != user.is_locked):
                    flash('Your own admin/active/lock status cannot be '
                         'changed from this form — ask another admin, or '
                         'use a different account.', 'warning')
            else:
                user.is_admin = _new_is_admin
                user.is_active = _new_is_active
                user.is_locked = _new_is_locked
            user.is_verified = bool(request.form.get('is_verified'))
            _new_hide_lc = bool(request.form.get('hide_from_last_callers'))
            if _new_hide_lc != bool(user.hide_from_last_callers):
                user.hide_from_last_callers = _new_hide_lc
                current_app.logger.info(
                    'Admin %s %s Last Callers hiding for user %s',
                    current_user.username,
                    'enabled' if _new_hide_lc else 'disabled', user.username)
            # Time budget upsert
            try:
                tlim = int(request.form.get('time_limit_min') or 0)
                dlim = int(request.form.get('daily_limit_min') or 0)
                bank = int(request.form.get('bank_minutes') or 0)
                if budget is None:
                    budget = UserTimeBudget(user_id=user.id)
                    db.session.add(budget)
                budget.time_limit_min = tlim
                budget.daily_limit_min = dlim
                budget.bank_minutes = bank
            except ValueError:
                pass
            db.session.commit()
            flash(f'Saved {user.username}.', 'success')
        elif action == 'note':
            txt = (request.form.get('note') or '').strip()
            if txt:
                db.session.add(UserNote(
                    user_id=user.id,
                    author_id=current_user.id,
                    note=txt[:2000]))
                db.session.commit()
                flash('Note added.', 'success')
        elif action == 'note_delete':
            nid = request.form.get('note_id', type=int)
            n = UserNote.query.get(nid)
            if n and n.user_id == user.id:
                db.session.delete(n); db.session.commit()
                flash('Note deleted.', 'success')
        elif action == 'reset_password':
            new = (request.form.get('new_password') or '').strip()
            if len(new) >= 6:
                user.set_password(new)
                db.session.commit()
                flash(f'Password reset for {user.username}.', 'success')
            else:
                flash('Password too short.', 'danger')
        elif action == 'custom_fields':
            fields = UserField.query.all()
            for f in fields:
                val = (request.form.get(f'cf_{f.name}') or '').strip()
                ufv = (UserFieldValue.query
                       .filter_by(user_id=user.id, field_id=f.id).first())
                if val:
                    if ufv:
                        ufv.value = val[:2000]
                    else:
                        db.session.add(UserFieldValue(
                            user_id=user.id, field_id=f.id, value=val[:2000]))
                elif ufv:
                    db.session.delete(ufv)
            db.session.commit()
            flash('Custom fields saved.', 'success')
        elif action == 'access_flags':
            if access_flags is None:
                access_flags = UserAccessFlags(user_id=user.id)
                db.session.add(access_flags)
            access_flags.no_echomail = bool(request.form.get('no_echomail'))
            access_flags.no_mrc      = bool(request.form.get('no_mrc'))
            access_flags.no_irc      = bool(request.form.get('no_irc'))
            access_flags.no_games    = bool(request.form.get('no_games'))
            access_flags.no_qwk      = bool(request.form.get('no_qwk'))
            access_flags.no_files    = bool(request.form.get('no_files'))
            access_flags.updated_by  = current_user.username
            db.session.commit()
            flash(f'Access flags updated for {user.username}.', 'success')
        return redirect(url_for('admin.manage_user', user_id=user.id))

    custom_fields_list = UserField.query.order_by(UserField.sort_order, UserField.id).all()
    custom_values = {ufv.field_id: ufv.value
                     for ufv in UserFieldValue.query.filter_by(user_id=user.id).all()}
    flags_dict = {
        'no_echomail': bool(access_flags.no_echomail) if access_flags else False,
        'no_mrc':      bool(access_flags.no_mrc)      if access_flags else False,
        'no_irc':      bool(access_flags.no_irc)      if access_flags else False,
        'no_games':    bool(access_flags.no_games)    if access_flags else False,
        'no_qwk':      bool(access_flags.no_qwk)      if access_flags else False,
        'no_files':    bool(access_flags.no_files)    if access_flags else False,
    }
    return render_template('admin/edit_user.html',
                           user=user, budget=budget, ratio=ratio, notes=notes,
                           custom_fields_list=custom_fields_list,
                           custom_values=custom_values,
                           flags_dict=flags_dict)


@admin_bp.route('/pending-users')
@login_required
@admin_required
def pending_users():
    """List users awaiting NUV sysop approval."""
    rows = (User.query.filter_by(is_verified=False)
            .order_by(User.created_at.desc()).all())
    return render_template('admin/pending_users.html', rows=rows)


@admin_bp.route('/pending-users/<int:user_id>/<action>', methods=['POST'])
@login_required
@admin_required
def pending_user_action(user_id, action):
    user = User.query.get_or_404(user_id)
    if action == 'approve':
        user.is_verified = True
        db.session.commit()
        # Welcome PM
        try:
            from ..models import PrivateMessage
            sysop = current_user
            db.session.add(PrivateMessage(
                sender_id=sysop.id,
                recipient_id=user.id,
                subject='Welcome — your account has been approved',
                body='Your account has been approved. Welcome aboard!'))
            db.session.commit()
        except Exception:
            db.session.rollback()
        flash(f'Approved {user.username}.', 'success')
    elif action == 'reject':
        # Soft-reject: deactivate but keep the row for audit.
        user.is_active = False
        db.session.commit()
        flash(f'Rejected {user.username}.', 'warning')
    elif action == 'delete':
        username = user.username
        if user.id == current_user.id:
            flash('You cannot delete your own account.', 'danger')
        elif _try_delete_user(user):
            flash(f'Deleted {username}.', 'info')
        else:
            flash(_user_delete_blocked_message(username), 'danger')
    return redirect(url_for('admin.pending_users'))


@admin_bp.route('/inactive-users', methods=['GET', 'POST'])
@login_required
@admin_required
def inactive_users():
    """List users that haven't logged in for N days. Sysop can mass-PM
    them, soft-deactivate, or hard-delete (with confirmation)."""
    days = request.args.get('days', 90, type=int)
    if days < 1:
        days = 90
    cutoff = datetime.utcnow() - timedelta(days=days)
    rows = (User.query.filter(
                db.or_(User.last_login.is_(None),
                       User.last_login < cutoff))
            .filter(User.is_admin.is_(False))
            .filter(User.is_active.is_(True))
            .order_by(User.last_login.asc().nulls_first()).all())

    if request.method == 'POST':
        action = request.form.get('action')
        ids = request.form.getlist('user_id', type=int)
        n = 0
        if action == 'pm':
            from ..models import PrivateMessage
            body = (request.form.get('body') or '').strip()
            subject = (request.form.get('subject') or 'We miss you!').strip()
            if not body:
                flash('Body required.', 'danger')
                return redirect(url_for('admin.inactive_users', days=days))
            for uid in ids:
                db.session.add(PrivateMessage(
                    sender_id=current_user.id,
                    recipient_id=uid,
                    subject=subject[:200],
                    body=body))
                n += 1
            db.session.commit()
            flash(f'Sent {n} PM(s).', 'success')
        elif action == 'deactivate':
            for uid in ids:
                u = User.query.get(uid)
                if u and not u.is_admin:
                    u.is_active = False; n += 1
            db.session.commit()
            flash(f'Deactivated {n} user(s).', 'warning')
        elif action == 'delete':
            blocked = []
            for uid in ids:
                u = User.query.get(uid)
                if u and not u.is_admin:
                    username = u.username
                    if _try_delete_user(u):
                        n += 1
                    else:
                        blocked.append(username)
            if n:
                flash(f'Deleted {n} user(s).', 'info')
            for username in blocked:
                flash(_user_delete_blocked_message(username), 'danger')
        return redirect(url_for('admin.inactive_users', days=days))

    return render_template('admin/inactive_users.html', rows=rows, days=days)


@admin_bp.route('/newsletter', methods=['GET', 'POST'])
@login_required
@admin_required
def newsletter():
    """Compose + send a newsletter as PM to every active verified user."""
    from ..models import Newsletter, PrivateMessage
    if request.method == 'POST':
        subject = (request.form.get('subject') or '').strip()
        body = (request.form.get('body') or '').strip()
        if not subject or not body:
            flash('Subject and body required.', 'danger')
            return redirect(url_for('admin.newsletter'))
        nl = Newsletter(subject=subject[:200], body=body,
                        sent_by_id=current_user.id)
        db.session.add(nl); db.session.flush()
        recipients = (User.query.filter_by(is_active=True)
                      .filter(db.or_(User.is_verified.is_(True),
                                     User.is_verified.is_(None)))
                      .all())
        n = 0
        for u in recipients:
            db.session.add(PrivateMessage(
                sender_id=current_user.id,
                recipient_id=u.id,
                subject=f'[Newsletter] {subject}'[:200],
                body=body))
            n += 1
        from datetime import datetime as _dt
        nl.sent_at = _dt.utcnow()
        nl.recipients_count = n
        db.session.commit()
        flash(f'Newsletter sent to {n} user(s).', 'success')
        return redirect(url_for('admin.newsletter'))
    history = (Newsletter.query.order_by(Newsletter.created_at.desc())
               .limit(50).all())
    return render_template('admin/newsletter.html', history=history)


@admin_bp.route('/users/<int:user_id>/lock', methods=['POST'])
@login_required
@admin_required
def lock_user(user_id):
    user = User.query.get_or_404(user_id)
    # Same self-guard already applied to toggle_ban()/delete_user()/
    # edit_user()/manage_user() above -- web_app.py's load_user() treats
    # is_locked exactly like is_active (returns None, deauthenticating
    # the session on its very next request), so this button was the one
    # remaining way an admin could lock themselves out of the panel with
    # a single misclick and no other admin necessarily around to undo it.
    if user.id == current_user.id:
        flash('You cannot lock your own account.', 'danger')
        return redirect(url_for('admin.users'))
    user.is_locked = not bool(user.is_locked)
    db.session.commit()
    flash('User ' + ('locked.' if user.is_locked else 'unlocked.'), 'success')
    return redirect(url_for('admin.users'))


@admin_bp.route('/caller-log')
@login_required
@admin_required
def caller_log():
    """Pageable caller log with filters."""
    from ..models import CallerLog
    page = request.args.get('page', 1, type=int)
    user = (request.args.get('user') or '').strip()
    ip = (request.args.get('ip') or '').strip()
    service = (request.args.get('service') or '').strip()
    date_from = (request.args.get('date_from') or '').strip()
    date_to = (request.args.get('date_to') or '').strip()

    q = CallerLog.query
    if user:
        q = q.filter(CallerLog.username.ilike(f'%{user}%'))
    if ip:
        q = q.filter(CallerLog.ip_address.ilike(f'%{ip}%'))
    if service:
        q = q.filter(CallerLog.service == service)
    try:
        # date_from/date_to are calendar days as the sysop thinks of
        # them (Eastern) -- parse as Eastern local midnight, not UTC
        # midnight, or the day boundary is off by the UTC offset and
        # can include/exclude entries from the wrong day at the edges.
        from ..core.tz import from_eastern_input
        if date_from:
            q = q.filter(CallerLog.started_at >= from_eastern_input(date_from, '%Y-%m-%d'))
        if date_to:
            q = q.filter(CallerLog.started_at < from_eastern_input(date_to, '%Y-%m-%d') + timedelta(days=1))
    except ValueError:
        pass
    pagination = q.order_by(CallerLog.started_at.desc()).paginate(
        page=page, per_page=50, error_out=False)
    return render_template('admin/caller_log.html',
                           pagination=pagination,
                           user=user, ip=ip, service=service,
                           date_from=date_from, date_to=date_to)


@admin_bp.route('/caller-log/<int:caller_log_id>')
@login_required
@admin_required
def caller_log_detail(caller_log_id):
    """Per-session activity drill-down: everything a user did during
    one login, in order -- login, menu actions, doors played, chat
    sessions, logout. Requested directly by Jerry: 'you should be able
    to click on that name (for that session) and see exactly what they
    did.' UserActivity.caller_log_id (added alongside this route)
    correlates every event back to the CallerLog row clicked from."""
    from ..models import CallerLog, UserActivity
    cl = CallerLog.query.get_or_404(caller_log_id)
    events = (UserActivity.query
             .filter_by(caller_log_id=caller_log_id)
             .order_by(UserActivity.created_at.asc()).all())
    return render_template('admin/caller_log_detail.html', cl=cl, events=events)


@admin_bp.route('/broadcast', methods=['GET', 'POST'])
@login_required
@admin_required
def broadcast():
    """Sysop one-liner broadcast — pushed live to all socketio-connected users."""
    from ..models import SysopBroadcast
    from datetime import timedelta as _td

    if request.method == 'POST':
        text = (request.form.get('text') or '').strip()
        ttl = request.form.get('ttl_minutes', type=int) or 0
        if not text:
            flash('Empty broadcast.', 'warning')
            return redirect(url_for('admin.broadcast'))
        expires = (datetime.utcnow() + _td(minutes=ttl)) if ttl else None
        bcast = SysopBroadcast(sender_id=current_user.id, text=text,
                               expires_at=expires)
        db.session.add(bcast)
        db.session.commit()
        # Push live via socketio so web users see it immediately.
        try:
            from ..web_app import socketio
            socketio.emit('sysop_broadcast', {
                'id': bcast.id,
                'sender': current_user.username,
                'text': text,
                'when': bcast.created_at.isoformat() + 'Z',
            }, namespace='/')
        except Exception:
            pass
        flash('Broadcast sent.', 'success')
        return redirect(url_for('admin.broadcast'))

    recent = (SysopBroadcast.query
              .order_by(SysopBroadcast.created_at.desc())
              .limit(20).all())
    return render_template('admin/broadcast.html', recent=recent)


@admin_bp.route('/pages')
@login_required
@admin_required
def pages():
    """List sysop pages from telnet/SSH/rlogin users."""
    from ..models import SysopPage
    rows = (SysopPage.query
            .order_by(SysopPage.created_at.desc())
            .limit(200).all())
    return render_template('admin/pages.html', rows=rows)


@admin_bp.route('/pages/<int:page_id>/answer', methods=['POST'])
@login_required
@admin_required
def answer_page(page_id):
    from ..models import SysopPage
    p = SysopPage.query.get_or_404(page_id)
    p.answered = True
    p.answered_at = datetime.utcnow()
    db.session.commit()
    flash(f'Marked page #{page_id} as answered.', 'success')
    return redirect(url_for('admin.pages'))


@admin_bp.route('/pages/<int:page_id>/reply', methods=['POST'])
@login_required
@admin_required
def reply_page(page_id):
    """Send a one-line reply that will pop up in the paging user's
    telnet/SSH/rlogin session on their next menu loop."""
    from ..models import SysopPage
    from ..features.sysop_paging import push_message
    p = SysopPage.query.get_or_404(page_id)
    text = (request.form.get('reply') or '').strip()
    if not text:
        flash('Empty reply.', 'warning')
        return redirect(url_for('admin.pages'))
    push_message(p.user_id, current_user.username, text)
    p.answered = True
    p.answered_at = datetime.utcnow()
    db.session.commit()
    flash(f'Reply queued for {p.user.username if p.user else "user"}.', 'success')
    return redirect(url_for('admin.pages'))


@admin_bp.route('/file-echo-subs', methods=['GET', 'POST'])
@login_required
@admin_required
def file_echo_subs():
    """Manage FileEchoSubscription rows — which peers receive each file area."""
    from ..models import FileEchoSubscription, FileArea
    from ..echomail.routing import parse_address

    if request.method == 'POST':
        action = request.form.get('action')
        if action == 'add':
            file_area_id = request.form.get('file_area_id', type=int)
            peer = (request.form.get('peer_address') or '').strip()
            if not file_area_id or not parse_address(peer):
                flash('Provide a file area and a valid FTN peer address.', 'danger')
                return redirect(url_for('admin.file_echo_subs'))
            existing = FileEchoSubscription.query.filter_by(
                file_area_id=file_area_id, peer_address=peer).first()
            if existing:
                flash('Subscription already exists.', 'warning')
            else:
                db.session.add(FileEchoSubscription(
                    file_area_id=file_area_id, peer_address=peer,
                    is_active=True))
                db.session.commit()
                flash(f'Subscription added: {peer} → file area #{file_area_id}.',
                      'success')
        elif action == 'toggle':
            sub_id = request.form.get('sub_id', type=int)
            sub = FileEchoSubscription.query.get_or_404(sub_id)
            sub.is_active = not bool(sub.is_active)
            db.session.commit()
            flash('Subscription toggled.', 'success')
        elif action == 'delete':
            sub_id = request.form.get('sub_id', type=int)
            sub = FileEchoSubscription.query.get_or_404(sub_id)
            db.session.delete(sub)
            db.session.commit()
            flash('Subscription deleted.', 'success')
        return redirect(url_for('admin.file_echo_subs'))

    peer_filter = (request.args.get('peer_address') or '').strip()
    q = (FileEchoSubscription.query
        .join(FileArea, FileArea.id == FileEchoSubscription.file_area_id))
    if peer_filter:
        q = q.filter(FileEchoSubscription.peer_address == peer_filter)
    subs = q.order_by(FileArea.tag, FileEchoSubscription.peer_address).all()
    areas = FileArea.query.filter_by(is_active=True).order_by(FileArea.tag).all()
    return render_template('admin/file_echo_subs.html', subs=subs, areas=areas,
                           peer_filter=peer_filter)


@admin_bp.route('/users/<int:user_id>/notes', methods=['GET', 'POST'])
@login_required
@admin_required
def user_notes(user_id):
    """Sysop-only notes attached to a user account."""
    from ..models import UserNote
    target = User.query.get_or_404(user_id)
    if request.method == 'POST':
        action = request.form.get('action')
        if action == 'add':
            note = (request.form.get('note') or '').strip()
            if note:
                db.session.add(UserNote(
                    user_id=target.id, author_id=current_user.id, note=note))
                db.session.commit()
                flash('Note added.', 'success')
        elif action == 'delete':
            note_id = request.form.get('note_id', type=int)
            n = UserNote.query.get_or_404(note_id)
            if n.user_id != target.id:
                abort(400)
            db.session.delete(n)
            db.session.commit()
            flash('Note deleted.', 'success')
        return redirect(url_for('admin.user_notes', user_id=user_id))

    notes = (UserNote.query.filter_by(user_id=target.id)
             .order_by(UserNote.created_at.desc()).all())
    return render_template('admin/user_notes.html', target=target, notes=notes)


@admin_bp.route('/irc-presets', methods=['GET', 'POST'])
@login_required
@admin_required
def irc_presets():
    """CRUD for sysop-configured IRC server presets (shown in terminal IRC menu)."""
    from ..models import IrcPreset

    if request.method == 'POST':
        action = request.form.get('action')
        if action == 'add':
            p = IrcPreset(
                name=(request.form.get('name') or '').strip(),
                server=(request.form.get('server') or '').strip(),
                port=request.form.get('port', type=int) or 6667,
                use_ssl=bool(request.form.get('use_ssl')),
                default_nick=(request.form.get('default_nick') or '').strip() or None,
                channels=(request.form.get('channels') or '').strip() or None,
                is_active=bool(request.form.get('is_active')),
                order=request.form.get('order', type=int) or 0,
            )
            if not p.name or not p.server:
                flash('Name and server are required.', 'danger')
            else:
                db.session.add(p)
                db.session.commit()
                flash(f'Preset "{p.name}" created.', 'success')
        elif action == 'edit':
            p = IrcPreset.query.get_or_404(request.form.get('preset_id', type=int))
            p.name = (request.form.get('name') or p.name).strip()
            p.server = (request.form.get('server') or p.server).strip()
            p.port = request.form.get('port', type=int) or p.port
            p.use_ssl = bool(request.form.get('use_ssl'))
            p.default_nick = (request.form.get('default_nick') or '').strip() or None
            p.channels = (request.form.get('channels') or '').strip() or None
            p.is_active = bool(request.form.get('is_active'))
            p.order = request.form.get('order', type=int) or 0
            db.session.commit()
            flash(f'Preset "{p.name}" updated.', 'success')
        elif action == 'toggle':
            p = IrcPreset.query.get_or_404(request.form.get('preset_id', type=int))
            p.is_active = not p.is_active
            db.session.commit()
            flash('Toggled.', 'success')
        elif action == 'delete':
            p = IrcPreset.query.get_or_404(request.form.get('preset_id', type=int))
            db.session.delete(p)
            db.session.commit()
            flash('Deleted.', 'success')
        return redirect(url_for('admin.irc_presets'))

    presets = IrcPreset.query.order_by(IrcPreset.order, IrcPreset.name).all()
    return render_template('admin/irc_presets.html', presets=presets)


@admin_bp.route('/connection-test', methods=['GET', 'POST'])
@login_required
@admin_required
def connection_test():
    """Quick connectivity probe: test telnet/SSH/web/finger/IRC ports against
    a remote host. Useful for diagnosing 'is bbs.a-net.online up?' from the
    sysop dashboard."""
    import socket as _socket
    DEFAULT_HOST = 'bbs.a-net.online'
    DEFAULT_PROBES = [
        ('Web HTTP',  80,    'GET / HTTP/1.0\r\nHost: {host}\r\n\r\n'),
        ('Web HTTPS', 443,   None),  # SSL handshake only
        ('Telnet',    2233,  None),
        ('Telnet',    23,    None),
        ('SSH',       2234,  None),
        ('SSH',       22,    None),
        ('Rlogin',    513,   None),
        ('Finger',    79,    '\r\n'),
        ('IRC',       6667,  None),
        ('BinkP',     24554, None),
    ]

    host = DEFAULT_HOST
    results = []
    if request.method == 'POST':
        host = (request.form.get('host') or DEFAULT_HOST).strip()
        ports_arg = (request.form.get('ports') or '').strip()
        probes = []
        if ports_arg:
            # Custom port list, comma-sep with optional name: "Telnet:2233,IRC:6667"
            for spec in ports_arg.split(','):
                spec = spec.strip()
                if not spec:
                    continue
                if ':' in spec:
                    nm, _, p = spec.partition(':')
                    try:
                        probes.append((nm.strip() or 'TCP', int(p.strip()), None))
                    except ValueError:
                        continue
                else:
                    try:
                        probes.append(('TCP', int(spec), None))
                    except ValueError:
                        continue
        else:
            probes = DEFAULT_PROBES

        for label, port, banner in probes:
            entry = {'label': label, 'port': port, 'ok': False,
                     'ms': None, 'note': ''}
            try:
                t0 = datetime.utcnow()
                sock = _socket.create_connection((host, port), timeout=5)
                t1 = datetime.utcnow()
                entry['ms'] = int((t1 - t0).total_seconds() * 1000)
                # Optional banner read
                if banner:
                    try:
                        sock.sendall(banner.format(host=host).encode())
                    except OSError:
                        pass
                try:
                    sock.settimeout(2)
                    data = sock.recv(256)
                    if data:
                        entry['note'] = data[:120].decode('utf-8', errors='replace').replace('\r', '\\r').replace('\n', '\\n')
                except OSError:
                    pass
                sock.close()
                entry['ok'] = True
            except (OSError, _socket.gaierror) as exc:
                entry['note'] = str(exc)
            results.append(entry)

    return render_template('admin/connection_test.html',
                           host=host, results=results)


@admin_bp.route('/virus-scan', methods=['GET', 'POST'])
@login_required
@admin_required
def virus_scan_admin():
    """Run a bulk virus scan across all FileArea storage paths.

    Fully synchronous — runs inline in this POST request and returns the
    results directly (no background task, no persisted log table; a page
    refresh just re-scans from scratch). Stale docstring corrected in a
    security/performance audit; no behavior change."""
    from ..models import FileArea
    from ..features.virus_scan import scan_path
    import os as _os

    results = None
    if request.method == 'POST':
        results = []
        for area in FileArea.query.filter_by(is_active=True).all():
            if not area.storage_path or not _os.path.isdir(area.storage_path):
                continue
            for fname in _os.listdir(area.storage_path):
                if fname.startswith('.'):
                    continue
                full = _os.path.join(area.storage_path, fname)
                if not _os.path.isfile(full):
                    continue
                r = scan_path(full)
                results.append({
                    'area': area.tag,
                    'file': fname,
                    'infected': r.infected,
                    'sig': r.signature,
                    'msg': r.message,
                })
        # Quarantine: rename infected files with a .infected suffix so they
        # can't be downloaded but the sysop can still inspect them.
        quarantined = 0
        for r in results:
            if not r['infected']:
                continue
            try:
                area_row = FileArea.query.filter_by(tag=r['area']).first()
                if not area_row:
                    continue
                src = _os.path.join(area_row.storage_path, r['file'])
                dst = src + '.infected'
                if _os.path.isfile(src):
                    _os.rename(src, dst)
                    quarantined += 1
            except OSError:
                pass
        if quarantined:
            flash(f'Quarantined {quarantined} infected file(s).', 'warning')
        else:
            flash(f'Scanned {len(results)} files — no infections.', 'success')

    return render_template('admin/virus_scan.html', results=results)


@admin_bp.route('/dialout', methods=['GET', 'POST'])
@login_required
@admin_required
def dialout_admin():
    """CRUD for the dial-out BBS directory."""
    from ..models import DialoutDestination

    if request.method == 'POST':
        action = request.form.get('action')
        if action == 'add':
            d = DialoutDestination(
                name=(request.form.get('name') or '').strip(),
                hostname=(request.form.get('hostname') or '').strip(),
                port=request.form.get('port', type=int) or 23,
                protocol=(request.form.get('protocol') or 'telnet').strip(),
                description=(request.form.get('description') or '').strip() or None,
                sort_order=request.form.get('sort_order', type=int) or 100,
                is_active=bool(request.form.get('is_active')),
            )
            if not d.name or not d.hostname:
                flash('Name + hostname required.', 'danger')
            else:
                db.session.add(d); db.session.commit()
                flash(f'Added {d.name}.', 'success')
        elif action == 'toggle':
            d = DialoutDestination.query.get_or_404(
                request.form.get('dest_id', type=int))
            d.is_active = not bool(d.is_active); db.session.commit()
        elif action == 'delete':
            d = DialoutDestination.query.get_or_404(
                request.form.get('dest_id', type=int))
            db.session.delete(d); db.session.commit()
            flash('Deleted.', 'success')
        return redirect(url_for('admin.dialout_admin'))

    rows = (DialoutDestination.query
            .order_by(DialoutDestination.sort_order, DialoutDestination.name)
            .all())
    return render_template('admin/dialout.html', rows=rows)


@admin_bp.route('/motd', methods=['GET', 'POST'])
@login_required
@admin_required
def motd_admin():
    """Manage the random MOTD pool."""
    from ..models import MotdEntry
    if request.method == 'POST':
        action = request.form.get('action')
        if action == 'add':
            text = (request.form.get('text') or '').strip()
            weight = request.form.get('weight', type=int) or 1
            if text:
                db.session.add(MotdEntry(text=text, weight=weight, is_active=True))
                db.session.commit()
                flash('MOTD added.', 'success')
        elif action == 'toggle':
            m = MotdEntry.query.get_or_404(request.form.get('motd_id', type=int))
            m.is_active = not bool(m.is_active); db.session.commit()
        elif action == 'delete':
            m = MotdEntry.query.get_or_404(request.form.get('motd_id', type=int))
            db.session.delete(m); db.session.commit()
        return redirect(url_for('admin.motd_admin'))
    motds = MotdEntry.query.order_by(MotdEntry.created_at.desc()).all()
    return render_template('admin/motd.html', motds=motds)


@admin_bp.route('/translations', methods=['GET', 'POST'])
@login_required
@admin_required
def translations():
    """Manage MenuTranslation rows -- text overrides by (language, key),
    read by both the terminal menu engine and the web UI's t() Jinja
    global (see anetbbs/features/i18n.py and docs/17-development.md's
    "Translating a web template string" section for the full picture).
    Same web-admin-CRUD-over-a-small-table pattern as motd_admin()
    above; also reachable from anetbbs-cfg for console/SSH sysops."""
    from ..models import MenuTranslation
    if request.method == 'POST':
        action = request.form.get('action')
        if action == 'add':
            lang = (request.form.get('lang') or '').strip().lower()
            key = (request.form.get('key') or '').strip()
            text = (request.form.get('text') or '').strip()
            if lang and key and text:
                if MenuTranslation.query.filter_by(lang=lang, key=key).first():
                    flash(translate('admin.translations.duplicate',
                                    'A translation for {language}/{entry} already exists.',
                                    language=lang, entry=key), 'danger')
                else:
                    db.session.add(MenuTranslation(lang=lang, key=key, text=text))
                    db.session.commit()
                    flash(translate('admin.translations.added', 'Translation added.'), 'success')
        elif action == 'edit':
            row = MenuTranslation.query.get_or_404(request.form.get('row_id', type=int))
            new_text = (request.form.get('text') or '').strip()
            if new_text:
                row.text = new_text
                db.session.commit()
                flash(translate('admin.translations.saved', 'Translation updated.'), 'success')
        elif action == 'delete':
            row = MenuTranslation.query.get_or_404(request.form.get('row_id', type=int))
            db.session.delete(row)
            db.session.commit()
        return redirect(url_for('admin.translations'))
    rows = (MenuTranslation.query
           .order_by(MenuTranslation.lang, MenuTranslation.key).all())
    return render_template('admin/translations.html', rows=rows)


@admin_bp.route('/taglines', methods=['GET', 'POST'])
@login_required
@admin_required
def taglines_admin():
    """Manage the shared random-tagline pool. Distinct from a user's own
    fixed profile tagline (User.tagline, Profile > Edit) -- this is the
    opt-in-per-message pool offered while composing on the local boards,
    private messages, netmail, and echomail (terminal and web alike)."""
    from ..models import Tagline
    if request.method == 'POST':
        action = request.form.get('action')
        if action == 'add':
            text = (request.form.get('text') or '').strip()
            if text:
                db.session.add(Tagline(text=text[:200], is_active=True))
                db.session.commit()
                flash('Tagline added.', 'success')
        elif action == 'toggle':
            t = Tagline.query.get_or_404(request.form.get('tagline_id', type=int))
            t.is_active = not bool(t.is_active); db.session.commit()
        elif action == 'delete':
            t = Tagline.query.get_or_404(request.form.get('tagline_id', type=int))
            db.session.delete(t); db.session.commit()
        return redirect(url_for('admin.taglines_admin'))
    taglines = Tagline.query.order_by(Tagline.created_at.desc()).all()
    return render_template('admin/taglines.html', taglines=taglines)


@admin_bp.route('/callers')
@login_required
@admin_required
def callers_legacy():
    """Legacy alias — redirects to the filterable caller log."""
    return redirect(url_for('admin.caller_log'))


@admin_bp.route('/setup-wizard/check-hub', methods=['POST'])
@login_required
@admin_required
def setup_wizard_check_hub():
    """Probe the configured federation hub before the wizard submits.

    Lets the sysop see "yes, my outbound HTTPS to the hub works" /
    "no, your firewall is blocking it" before committing to
    registration. Pure read-only — does NOT send a register POST.
    """
    from flask import jsonify
    import requests
    hub = (current_app.config.get('REGISTRY_URL') or '').rstrip('/')
    if not hub:
        return jsonify({'hub': '', 'ok': False, 'detail': 'REGISTRY_URL not configured'})
    out = {'hub': hub, 'ok': False, 'detail': ''}
    try:
        r = requests.get(hub + '/anetbbs.lst', timeout=8,
                         headers={'User-Agent': 'ANetBBS/setup-wizard'})
        out['ok'] = (r.status_code == 200 and 'ANetBBS' in r.text[:512])
        out['detail'] = (f'HTTP {r.status_code}, {len(r.text)} bytes'
                         + ('' if out['ok'] else ' — body did not contain "ANetBBS"'))
    except Exception as exc:  # noqa: BLE001
        out['detail'] = f'{exc.__class__.__name__}: {exc}'
    return jsonify(out)


@admin_bp.route('/setup-wizard', methods=['GET', 'POST'])
@login_required
@admin_required
def setup_wizard():
    """First-run setup wizard — collects BBS name, sysop name, default theme,
    seed MOTDs, default echo subscriptions. Idempotent — safe to re-run.

    Outer try/except renders an error report instead of 500 so the sysop can
    see what went wrong on production."""
    try:
        return _setup_wizard_impl()
    except Exception as exc:
        import traceback as _tb
        try:
            db.session.rollback()
        except Exception:
            pass
        flash(f'Setup wizard error: {exc}', 'danger')
        return render_template('admin/setup_wizard_error.html',
                               error=str(exc),
                               traceback=_tb.format_exc())


def _setup_wizard_impl():
    from ..models import (MotdEntry, EchomailNetwork, EchoArea, BbsMenu,
                          DialoutDestination)
    # Ensure any tables added in newer versions exist before we query them.
    try:
        db.create_all()
    except Exception:
        db.session.rollback()
    if request.method == 'POST':
        # Persist a few core .env / DB settings.
        bbs_name = (request.form.get('bbs_name') or '').strip()
        sysop_name = (request.form.get('sysop_name') or '').strip()
        sysop_email = (request.form.get('sysop_email') or '').strip()
        bbs_location = (request.form.get('bbs_location') or '').strip()
        federation_register = request.form.get('federation_register') == 'on'
        seed_motds = request.form.getlist('motd')
        seed_dial = request.form.get('seed_dial') == 'on'

        # Real gap found in a pre-release audit: the wizard's BBS Name
        # field was captured from the form but never actually persisted
        # anywhere -- silently ignored regardless of federation
        # registration, unlike sysop_name/sysop_email/bbs_location below.
        if bbs_name:
            try:
                _write_env_keys(_env_path(), {'BBS_NAME': bbs_name})
                current_app.config['BBS_NAME'] = bbs_name
            except Exception as exc:
                flash(f'BBS name update failed: {exc}', 'warning')

        # Federation self-registration. The plumbing already exists for
        # daily heartbeats; this just persists the sysop's metadata to
        # .env and triggers an immediate registration tick. Failures
        # are non-fatal; a missing identity can also prevent the daily
        # thread from starting, so do not promise an automatic retry.
        if federation_register and sysop_email and sysop_name:
            env_updates = {
                'SYSOP_NAME': sysop_name,
                'SYSOP_EMAIL': sysop_email,
                'BBS_LOCATION': bbs_location,
                'REGISTRY_SELF_REGISTER': 'true',
            }
            try:
                _write_env_keys(_env_path(), env_updates)
                # Also push into the live config so the tick below uses
                # the new values without needing a restart.
                for k, v in env_updates.items():
                    current_app.config[k] = (v == 'true') if k == 'REGISTRY_SELF_REGISTER' else v
            except Exception as exc:
                flash(f'Federation .env update failed: {exc}', 'warning')
            try:
                from ..msp.registry_client import _tick as _registry_tick
                result = _registry_tick(current_app._get_current_object())
                if result.get('ok'):
                    flash(f'Federation registration sent — check {sysop_email} '
                          f'for the verification email from the hub.', 'success')
                else:
                    # Previously this showed the same "success" message
                    # regardless of what _tick() actually did -- including
                    # when REGISTRY_URL was blank and nothing was sent
                    # anywhere at all. Show the real reason instead.
                    flash(f'Saved sysop details, but federation registration '
                          f'did not go through: {result.get("reason", "unknown error")}. '
                          f'Resolve the reported problem, then retry from '
                          f'Admin → Network → Register with Hub.',
                          'warning')
            except Exception as exc:
                flash(f'Saved sysop details, but the immediate registration '
                      f'tick failed: {exc}. Resolve the reported problem, then '
                      f'retry from Admin → Network → Register with Hub.',
                      'info')

        # Each section is independent — one failure shouldn't abort the others.
        if seed_motds:
            try:
                for text in seed_motds:
                    t = (text or '').strip()
                    if t and not MotdEntry.query.filter_by(text=t).first():
                        db.session.add(MotdEntry(text=t, weight=1, is_active=True))
                db.session.commit()
            except Exception as exc:
                db.session.rollback()
                flash(f'MOTD seeding skipped: {exc}', 'warning')

        if seed_dial:
            try:
                from ..features.dialout import DEFAULT_DIRECTORY
                for n, h, p, proto in DEFAULT_DIRECTORY:
                    if not DialoutDestination.query.filter_by(hostname=h).first():
                        db.session.add(DialoutDestination(
                            name=n, hostname=h, port=p, protocol=proto,
                            is_active=True))
                db.session.commit()
            except Exception as exc:
                db.session.rollback()
                flash(f'Dial-out seeding skipped: {exc}', 'warning')

        if request.form.get('seed_ansi') == 'on':
            try:
                from ..models import AnsiArt as _AA
                from ..web.ansi_editor import render_ansi_text as _render
                for slug, name, grid in _build_ansi_samples():
                    if _AA.query.filter_by(slug=slug).first():
                        continue
                    db.session.add(_AA(
                        name=name, slug=slug,
                        width=grid['width'], height=grid['height'],
                        grid_json=json.dumps(grid),
                        ansi_text=_render(grid),
                        description='Seeded sample',
                        created_by_id=current_user.id))
                db.session.commit()
            except Exception as exc:
                db.session.rollback()
                flash(f'ANSI sample seeding skipped: {exc}', 'warning')

        flash('Setup wizard complete — keep configuring from the admin menu.',
              'success')
        return redirect(url_for('admin.dashboard'))

    # GET path: render the wizard with progress indicators.
    def _safe_count(q):
        try:
            return q()
        except Exception:
            db.session.rollback()
            return 0
    progress = {
        'has_admin':   _safe_count(lambda: User.query.filter_by(is_admin=True).count()) > 0,
        'has_motd':    _safe_count(lambda: MotdEntry.query.count()) > 0,
        'has_network': _safe_count(lambda: EchomailNetwork.query.filter_by(is_active=True).count()) > 0,
        'has_areas':   _safe_count(lambda: EchoArea.query.count()) > 0,
        'has_menus':   _safe_count(lambda: BbsMenu.query.count()) > 0,
        'has_dial':    _safe_count(lambda: DialoutDestination.query.count()) > 0,
    }
    return render_template('admin/setup_wizard.html', progress=progress)


def _build_ansi_samples():
    """Return [(slug, name, grid_dict), ...] sample art pieces."""
    # Defaults: light-grey-on-black canvas (palette 15 fg / 1 bg).
    def _empty(W=80, H=10):
        return {'width': W, 'height': H,
                'cells': [{'c': ' ', 'fg': 15, 'bg': 1} for _ in range(W * H)]}

    def _put(grid, row, col, char, fg=15, bg=1):
        if 0 <= row < grid['height'] and 0 <= col < grid['width']:
            grid['cells'][row * grid['width'] + col] = {
                'c': char, 'fg': fg, 'bg': bg}

    def _putstr(grid, row, col, s, fg=15, bg=1):
        for i, ch in enumerate(s):
            _put(grid, row, col + i, ch, fg, bg)

    samples = []

    # Welcome banner
    g1 = _empty(80, 8)
    for c in range(80):
        _put(g1, 0, c, '═', fg=11)
        _put(g1, 7, c, '═', fg=11)
    _put(g1, 0, 0, '╔', fg=11); _put(g1, 0, 79, '╗', fg=11)
    _put(g1, 7, 0, '╚', fg=11); _put(g1, 7, 79, '╝', fg=11)
    for r in range(1, 7):
        _put(g1, r, 0, '║', fg=11); _put(g1, r, 79, '║', fg=11)
    _putstr(g1, 2, 28, 'WELCOME TO ANetBBS', fg=8)
    _putstr(g1, 4, 24, 'A retro hangout, lovingly rebuilt', fg=15)
    _putstr(g1, 5, 30, '(press M for messages)', fg=14)
    samples.append(('sample-welcome', 'Sample · Welcome banner', g1))

    # Login splash
    g2 = _empty(80, 12)
    _putstr(g2, 1, 22, '─── ANetBBS · System Login ───', fg=10)
    _putstr(g2, 4, 8, 'Username: __________', fg=15)
    _putstr(g2, 6, 8, 'Password: __________', fg=15)
    _putstr(g2, 9, 12, 'New user? Press [N] to register.', fg=14)
    _putstr(g2, 10, 12, 'Forgot password? Press [F].', fg=14)
    samples.append(('sample-login', 'Sample · Login splash', g2))

    # Divider strip
    g3 = _empty(80, 1)
    for c in range(80):
        _put(g3, 0, c, '▄', fg=11)
    samples.append(('sample-divider', 'Sample · Divider strip', g3))

    # Goodbye
    g4 = _empty(80, 6)
    _putstr(g4, 1, 28, 'Thanks for calling — see ya!', fg=14)
    _putstr(g4, 3, 30, '(disconnecting in 3...)', fg=8)
    samples.append(('sample-goodbye', 'Sample · Goodbye screen', g4))

    return samples


@admin_bp.route('/newuser-questions', methods=['GET', 'POST'])
@login_required
@admin_required
def newuser_questions():
    """CRUD for newuser questionnaire prompts."""
    from ..models import NewUserQuestion
    if request.method == 'POST':
        action = request.form.get('action')
        if action == 'add':
            prompt = (request.form.get('prompt') or '').strip()
            if prompt:
                db.session.add(NewUserQuestion(
                    prompt=prompt[:280],
                    is_required=bool(request.form.get('is_required')),
                    sort_order=int(request.form.get('sort_order') or 0),
                    is_active=True))
                db.session.commit()
                flash('Question added.', 'success')
        elif action == 'toggle':
            qid = request.form.get('qid', type=int)
            q = NewUserQuestion.query.get(qid)
            if q:
                q.is_active = not bool(q.is_active)
                db.session.commit()
        elif action == 'delete':
            qid = request.form.get('qid', type=int)
            q = NewUserQuestion.query.get(qid)
            if q:
                db.session.delete(q); db.session.commit()
                flash('Question deleted.', 'success')
        return redirect(url_for('admin.newuser_questions'))
    rows = (NewUserQuestion.query
            .order_by(NewUserQuestion.sort_order,
                      NewUserQuestion.id).all())
    return render_template('admin/newuser_questions.html', rows=rows)


@admin_bp.route('/security-questions', methods=['GET', 'POST'])
@login_required
@admin_required
def security_questions():
    """CRUD for password-recovery security questions, plus the on/off
    switch for the whole feature. Real gap reported live (2026-09-25):
    these used to be a hardcoded list with no admin control at all --
    sysop had repeated user complaints they felt too personal, and
    wanted to turn the step off now that SMTP-based recovery (already
    configured -- see admin.smtp_settings) is a real alternative."""
    from ..models import SecurityQuestion, PasswordRecoverySettings, SmtpConfig
    settings = PasswordRecoverySettings.get()
    if request.method == 'POST':
        action = request.form.get('action')
        if action == 'toggle_enabled':
            settings.security_questions_enabled = not settings.security_questions_enabled
            db.session.commit()
            flash('Security-question recovery is now '
                 f'{"ON" if settings.security_questions_enabled else "OFF"}.',
                 'success')
        elif action == 'add':
            text = (request.form.get('text') or '').strip()
            if text:
                db.session.add(SecurityQuestion(
                    text=text[:300],
                    sort_order=int(request.form.get('sort_order') or 0),
                    is_active=True))
                db.session.commit()
                flash('Question added.', 'success')
        elif action == 'edit':
            qid = request.form.get('qid', type=int)
            text = (request.form.get('text') or '').strip()
            q = SecurityQuestion.query.get(qid)
            if q and text:
                q.text = text[:300]
                db.session.commit()
                flash('Question updated.', 'success')
        elif action == 'toggle':
            qid = request.form.get('qid', type=int)
            q = SecurityQuestion.query.get(qid)
            if q:
                q.is_active = not bool(q.is_active)
                db.session.commit()
        elif action == 'delete':
            qid = request.form.get('qid', type=int)
            q = SecurityQuestion.query.get(qid)
            if q:
                db.session.delete(q); db.session.commit()
                flash('Question deleted.', 'success')
        return redirect(url_for('admin.security_questions'))
    rows = (SecurityQuestion.query
            .order_by(SecurityQuestion.sort_order, SecurityQuestion.id).all())
    smtp = SmtpConfig.get()
    return render_template('admin/security_questions.html', rows=rows,
                           settings=settings, smtp=smtp)


@admin_bp.route('/file-quotas', methods=['GET', 'POST'])
@login_required
@admin_required
def file_quotas():
    """CRUD for FileQuotaTier rows -- daily download quota by access
    level (FR: Firehawke, 2026-07-24). See features/file_quota.py's
    module docstring for the "highest qualifying tier wins" rule."""
    from ..models import FileQuotaTier
    if request.method == 'POST':
        action = request.form.get('action')
        if action == 'add':
            level = request.form.get('min_access_level', type=int)
            quota_mb = request.form.get('quota_mb', type=float)
            if level is None or quota_mb is None or quota_mb <= 0:
                flash('Enter a valid access level and quota.', 'danger')
            elif FileQuotaTier.query.filter_by(min_access_level=level).first():
                flash(f'A tier for access level {level} already exists.', 'danger')
            else:
                db.session.add(FileQuotaTier(
                    min_access_level=level,
                    daily_quota_bytes=int(quota_mb * 1024 * 1024)))
                db.session.commit()
                flash('Quota tier added.', 'success')
        elif action == 'delete':
            tid = request.form.get('tier_id', type=int)
            t = FileQuotaTier.query.get(tid)
            if t:
                db.session.delete(t)
                db.session.commit()
                flash('Quota tier deleted.', 'success')
        return redirect(url_for('admin.file_quotas'))
    rows = (FileQuotaTier.query
            .order_by(FileQuotaTier.min_access_level.desc()).all())
    return render_template('admin/file_quotas.html', rows=rows)


@admin_bp.route('/time-budgets', methods=['GET', 'POST'])
@login_required
@admin_required
def time_budgets():
    """Sysop UI to set per-user time limits / time-bank balances.

    GET shows all users with their current budgets.
    POST upserts a budget for a single user.
    """
    from ..models import UserTimeBudget
    if request.method == 'POST':
        user_id = request.form.get('user_id', type=int)
        u = User.query.get(user_id) if user_id else None
        if not u:
            flash('User not found.', 'danger')
            return redirect(url_for('admin.time_budgets'))
        b = UserTimeBudget.query.filter_by(user_id=u.id).first()
        if not b:
            b = UserTimeBudget(user_id=u.id)
            db.session.add(b)
        b.time_limit_min = int(request.form.get('time_limit_min') or 0)
        b.daily_limit_min = int(request.form.get('daily_limit_min') or 0)
        b.bank_minutes = int(request.form.get('bank_minutes') or 0)
        db.session.commit()
        flash(f'Updated time budget for {u.username}.', 'success')
        return redirect(url_for('admin.time_budgets'))

    rows = (db.session.query(User, UserTimeBudget)
            .outerjoin(UserTimeBudget, UserTimeBudget.user_id == User.id)
            .order_by(User.username).all())
    return render_template('admin/time_budgets.html', rows=rows)


def _windows_snapshot_file():
    """A temporary file SQLite can open by name, deleted when closed.

    On Windows a NamedTemporaryFile is opened delete-on-close, and SQLite
    then can't open it by name ("unable to open database file"), so the
    database download always failed there. Open it without that, and
    delete it on close() instead."""
    import tempfile
    snapshot = tempfile.NamedTemporaryFile(
        mode='w+b', prefix='anetbbs-backup-', suffix='.db', delete=False)
    close = snapshot.close

    def close_and_delete():
        try:
            close()
        finally:
            try:
                os.unlink(snapshot.name)
            except OSError:
                pass
    snapshot.close = close_and_delete
    return snapshot


@admin_bp.route('/db-backup')
@login_required
@admin_required
def db_backup():
    """Download a verified SQLite snapshot, independent of the live DB/WAL."""
    from contextlib import closing
    import sqlite3
    import tempfile
    from flask import send_file as _send_file

    if db.engine.dialect.name != 'sqlite':
        flash('DB backup only supports SQLite installs.', 'warning')
        return redirect(url_for('admin.dashboard'))

    snapshot = None
    try:
        # Borrow the configured connection; its lifetime belongs to the
        # request's session (a second raw checkout can share it on StaticPool).
        source = db.session.connection().connection.driver_connection
        if source.in_transaction:
            # SQLite backup cannot progress on its own write transaction.
            raise sqlite3.OperationalError('Backup source has an active transaction')
        if os.name == 'nt':
            snapshot = _windows_snapshot_file()
        else:
            snapshot = tempfile.NamedTemporaryFile(
                mode='w+b', prefix='anetbbs-backup-', suffix='.db')
        with closing(sqlite3.connect(snapshot.name)) as destination:
            deadline = monotonic() + 5

            def check_backup_deadline(status, _remaining, _total):
                # CPython retries BUSY and LOCKED even after SQLite's busy timeout.
                if status != sqlite3.SQLITE_DONE and monotonic() >= deadline:
                    raise sqlite3.OperationalError('SQLite backup exceeded its retry deadline')

            # Keep a single lock wait shorter than the retry deadline.
            # Restore the request connection's setting before it returns to the pool.
            busy_timeout = source.execute('PRAGMA busy_timeout').fetchone()[0]
            source.execute('PRAGMA busy_timeout=100')
            try:
                source.backup(destination, progress=check_backup_deadline)
            finally:
                source.execute(f'PRAGMA busy_timeout={busy_timeout}')
            if destination.execute('PRAGMA integrity_check').fetchall() != [('ok',)]:
                raise sqlite3.DatabaseError('SQLite backup integrity check failed')

        # Close SQLite before streaming so any destination WAL is checkpointed.
        # The WSGI file wrapper closes/deletes the temporary file on completion
        # or client disconnect; passing a file object also avoids X-Sendfile.
        snapshot.seek(0)
        response = _send_file(
            snapshot, as_attachment=True,
            download_name=f'anetbbs-backup-{datetime.utcnow().strftime("%Y%m%d-%H%M")}.db',
            mimetype='application/octet-stream')
        response.content_length = os.fstat(snapshot.fileno()).st_size
        return response
    except Exception as exc:  # pylint: disable=broad-except
        if snapshot is not None:
            snapshot.close()
        current_app.logger.error('db_backup: SQLite snapshot failed: %s', exc)
        flash('Database backup failed. Please try again.', 'danger')
        return redirect(url_for('admin.dashboard'))


@admin_bp.route('/theme-builder', methods=['GET', 'POST'])
@login_required
@admin_required
def theme_builder():
    """In-browser theme designer — color pickers write to a Theme row."""
    from ..models import Theme as _Theme
    if request.method == 'POST':
        name = (request.form.get('name') or '').strip().lower().replace(' ', '-')
        display_name = (request.form.get('display_name') or '').strip()
        css_vars = {
            # Write the full set base.html knows about. Theme Builder gives
            # us 6 inputs; we derive a couple of *-dark / *-muted variants
            # by darkening the primary/text values.
            '--theme-primary':       request.form.get('primary',     '#00ff00'),
            '--theme-primary-dark':  request.form.get('primary',     '#00ff00'),
            '--theme-bg':            request.form.get('bg',          '#000000'),
            '--theme-bg-dark':       request.form.get('bg_dark',     '#111111'),
            '--theme-text':          request.form.get('text',        '#cccccc'),
            '--theme-text-muted':    request.form.get('text',        '#cccccc'),
            '--theme-accent':        request.form.get('accent',      '#ffff00'),
            '--theme-link':          request.form.get('link',        '#00ffff'),
            '--theme-card-bg':       request.form.get('bg_dark',     '#111111'),
            '--theme-input-bg':      request.form.get('bg_dark',     '#111111'),
            '--theme-input-focus':   request.form.get('bg',          '#000000'),
            '--theme-border':        request.form.get('primary',     '#00ff00'),
        }
        if not name or not display_name:
            flash('Name + display name required.', 'danger')
            return redirect(url_for('admin.theme_builder'))
        existing = _Theme.query.filter_by(name=name).first()
        if existing:
            existing.display_name = display_name
            existing.css_variables = json.dumps(css_vars)
            existing.is_active = True
            flash(f'Theme "{name}" updated.', 'success')
        else:
            db.session.add(_Theme(name=name, display_name=display_name,
                                  css_variables=json.dumps(css_vars),
                                  is_active=True))
            flash(f'Theme "{name}" created.', 'success')
        db.session.commit()
        return redirect(url_for('admin.theme_builder'))
    themes = _Theme.query.order_by(_Theme.display_name).all()
    return render_template('admin/theme_builder.html', themes=themes)


@admin_bp.route('/webhooks', methods=['GET', 'POST'])
@login_required
@admin_required
def webhooks_admin():
    from ..models import Webhook, Board
    if request.method == 'POST':
        action = request.form.get('action')
        if action == 'add':
            event = (request.form.get('event') or 'shout').strip()
            # board_id only means anything for 'post' -- ignore it for
            # every other event type so a stray form value (or a form
            # bug) can't silently scope a non-post webhook to nothing.
            board_id = request.form.get('board_id', type=int) if event == 'post' else None
            w = Webhook(
                name=(request.form.get('name') or '').strip(),
                url=(request.form.get('url') or '').strip(),
                event=event,
                method=(request.form.get('method') or 'POST').strip(),
                template=(request.form.get('template') or '').strip() or None,
                secret=(request.form.get('secret') or '').strip() or None,
                is_active=bool(request.form.get('is_active')),
                board_id=board_id or None)
            if not w.name or not w.url:
                flash('Name + URL required.', 'danger')
            else:
                db.session.add(w); db.session.commit()
                flash(f'Webhook "{w.name}" created.', 'success')
        elif action == 'toggle':
            w = Webhook.query.get_or_404(request.form.get('w_id', type=int))
            w.is_active = not bool(w.is_active); db.session.commit()
        elif action == 'delete':
            w = Webhook.query.get_or_404(request.form.get('w_id', type=int))
            db.session.delete(w); db.session.commit()
        return redirect(url_for('admin.webhooks_admin'))
    rows = Webhook.query.order_by(Webhook.event, Webhook.name).all()
    boards = Board.query.order_by(Board.name).all()
    return render_template('admin/webhooks.html', rows=rows, boards=boards)


def _windows_console_command(cmd, cmd_low):
    """Windows forms of the console's host commands (no uptime binary, no
    /var/log, no journal): the supervisor logs each program to
    logs\\<program>.log. None = not one of these; fall through."""
    if cmd_low == 'uptime':
        import time
        import psutil
        secs = int(time.time() - psutil.boot_time())
        days, rem = divmod(secs, 86400)
        return f'up {days} day(s), {rem // 3600:02d}:{rem % 3600 // 60:02d}\n'
    from ..winsvc import programs as _P
    names = sorted(_P.PROGRAMS) + ['service']
    if cmd_low.startswith('tail '):
        name = cmd[5:].strip()
        if name not in names:
            return 'tail: one of ' + ', '.join(names)
        try:
            return ''.join(_tail_lines(str(_P.log_dir() / f'{name}.log'), 50))
        except Exception as exc:
            return f'error: {exc}'
    if cmd_low.startswith('journalctl'):
        return 'journalctl: not on Windows; use tail <program>'
    if cmd_low in ('help', '?', ''):
        return ('Commands:\n'
                '  whoison           \u2014 currently-online users\n'
                '  uptime            \u2014 time since Windows started\n'
                '  tail <program>    \u2014 last 50 lines of ' + ', '.join(names) + '\n'
                '  help              \u2014 this list')
    return None


@admin_bp.route('/console', methods=['GET', 'POST'])
@login_required
@admin_required
def console():
    """Browser-based sysop console — pre-canned safe commands."""
    output = ''
    cmd = ''
    if request.method == 'POST':
        cmd = (request.form.get('cmd') or '').strip()
        output = _run_sysop_command(cmd)
    return render_template('admin/console.html', output=output, cmd=cmd)


def _run_sysop_command(cmd):
    """Allow-list of safe ops."""
    import subprocess as _sp
    # Real Low-severity gap found in a security/performance audit: the
    # prefix checks below match against cmd_low (stripped+lowercased),
    # but the fixed-offset slices (cmd[5:], cmd[len('journalctl '):])
    # used to index into the ORIGINAL, un-stripped `cmd` -- 2+ leading
    # whitespace characters (trivial to produce by pasting) shifted the
    # parsed argument out of alignment with the offset, chopping the
    # wrong characters off a syntactically valid, allow-listed command.
    # Stripping cmd itself once, up front, keeps every downstream
    # fixed-offset slice aligned with cmd_low.
    cmd = cmd.strip()
    cmd_low = cmd.lower()
    if cmd_low in ('whoison', 'who'):
        from ..models import UserSession as _US, User as _U
        from datetime import timedelta as _td
        cutoff = datetime.utcnow() - _td(minutes=5)
        rows = (_US.query.filter(_US.last_seen >= cutoff)
                .join(_U, _U.id == _US.user_id).all())
        if not rows:
            return 'No users online.'
        return '\n'.join(
            f"{r.user.username:<20} {r.page or '?':<25} {r.ip_address or ''}"
            for r in rows)
    if os.name == 'nt':
        win = _windows_console_command(cmd, cmd_low)
        if win is not None:
            return win
    if cmd_low in ('uptime',):
        try:
            r = _sp.run(['uptime'], capture_output=True, text=True, timeout=5)
            return r.stdout
        except Exception as exc:
            return f'error: {exc}'
    if cmd_low.startswith('tail '):
        path = cmd[5:].strip()
        if path not in ('/var/log/syslog', '/var/log/messages',
                        '/var/log/anetbbs.log',
                        '/tmp/anetbbs_dos_dosbox.log'):  # nosec B108 -- allowlist itself, not an unsafe write/read target
            return 'tail: only allowed paths: /var/log/syslog, /var/log/messages, /var/log/anetbbs.log, /tmp/anetbbs_dos_dosbox.log'
        try:
            # Same bounded-window helper as settings()'s log tail --
            # these are real system/app logs (syslog especially) that
            # can grow to many GB on a long-running box.
            return ''.join(_tail_lines(path, 50))
        except Exception as exc:
            return f'error: {exc}'
    from ..runtime import RUNTIME as _runtime
    if _runtime == 'rcd' and cmd_low.startswith('journalctl '):
        # FreeBSD: no journal; each service's output is its own log file.
        from .. import rcd as _rcd
        from .control import _read_journal_rcd
        unit = cmd[len('journalctl '):].strip()
        if unit.endswith('.service'):
            unit = unit[:-len('.service')]
        if unit not in _rcd.SERVICES:
            return 'journalctl: one of ' + ', '.join(sorted(_rcd.SERVICES))
        return _read_journal_rcd(unit, lines=50)
    if cmd_low.startswith('journalctl '):
        unit = cmd[len('journalctl '):].strip()
        if not unit.startswith('anetbbs'):
            return 'journalctl: only anetbbs* units allowed'
        try:
            r = _sp.run(['journalctl', '-u', unit, '-n', '50', '--no-pager'],
                        capture_output=True, text=True, timeout=10)
            return r.stdout or r.stderr
        except Exception as exc:
            return f'error: {exc}'
    if cmd_low == 'help' or cmd_low == '?' or not cmd_low:
        return ('Commands:\n'
                '  whoison           — currently-online users\n'
                '  uptime            — host uptime\n'
                '  tail <path>       — last 50 lines of an allow-listed log\n'
                '  journalctl <unit> — last 50 lines of an anetbbs service\'s log\n'
                '  help              — this list')
    return f'Unknown command: {cmd}\nType `help` for the list.'


@admin_bp.route('/word-filter', methods=['GET', 'POST'])
@login_required
@admin_required
def word_filter():
    """Manage profanity / word-filter list."""
    from ..models import WordFilter
    from ..features.word_filter import invalidate
    if request.method == 'POST':
        action = request.form.get('action')
        if action == 'add':
            pat = (request.form.get('pattern') or '').strip()
            rep = (request.form.get('replacement') or '****').strip() or '****'
            if pat:
                if not WordFilter.query.filter_by(pattern=pat).first():
                    db.session.add(WordFilter(pattern=pat, replacement=rep,
                                              is_active=True))
                    db.session.commit()
                    invalidate()
                    flash(f'Added filter "{pat}".', 'success')
        elif action == 'toggle':
            w = WordFilter.query.get_or_404(request.form.get('w_id', type=int))
            w.is_active = not bool(w.is_active); db.session.commit()
            invalidate()
        elif action == 'delete':
            w = WordFilter.query.get_or_404(request.form.get('w_id', type=int))
            db.session.delete(w); db.session.commit()
            invalidate()
        return redirect(url_for('admin.word_filter'))
    rows = WordFilter.query.order_by(WordFilter.pattern).all()
    return render_template('admin/word_filter.html', rows=rows)


@admin_bp.route('/password-resets')
@login_required
@admin_required
def password_resets():
    """List pending (unused, unexpired) password-reset tokens so the sysop
    can copy the URL and pass it to the user out-of-band (PM, chat, etc.)."""
    now = datetime.utcnow()
    pending = (PasswordResetToken.query
               .filter(PasswordResetToken.used_at.is_(None),
                       PasswordResetToken.expires_at > now)
               .order_by(PasswordResetToken.created_at.desc())
               .all())
    # Only links that would still work (a password change since issue
    # voids them), built from the configured public origin, the same
    # as the emailed link, never from the request's Host header.
    from .auth import _password_recovery_origin
    try:
        base = _password_recovery_origin()
    except ValueError as exc:
        base = None
        flash(f'Reset links cannot be shown: {exc}', 'warning')
    tokens_with_url = [
        {
            'token': rt,
            'reset_url': (base + url_for('auth.reset_password', token=rt.token))
                         if base else '',
        }
        for rt in pending if rt.is_valid
    ]
    return render_template('admin/password_resets.html',
                           tokens=tokens_with_url, now=now)


@admin_bp.route('/password-resets/<int:token_id>/revoke', methods=['POST'])
@login_required
@admin_required
def revoke_reset_token(token_id):
    """Invalidate a pending token (mark it used so it can't be clicked)."""
    rt = PasswordResetToken.query.get_or_404(token_id)
    rt.used_at = datetime.utcnow()
    db.session.commit()
    flash(f'Reset token for {rt.user.username} revoked.', 'success')
    return redirect(url_for('admin.password_resets'))


# ── Custom User Fields ────────────────────────────────────────────────────────

class UserFieldForm(FlaskForm):
    name        = StringField('Field Name (slug)', validators=[DataRequired(), Length(min=1, max=50)])
    label       = StringField('Display Label', validators=[DataRequired(), Length(min=1, max=100)])
    field_type  = StringField('Type (text/url/number/select/textarea)',
                               validators=[DataRequired(), Length(max=20)])
    choices     = TextAreaField('Choices (one per line, for select type)', validators=[Optional()])
    required    = BooleanField('Required field')
    show_in_profile = BooleanField('Show on public profile', default=True)
    sort_order  = IntegerField('Sort Order', default=0, validators=[Optional()])
    submit      = SubmitField('Save')


@admin_bp.route('/custom-fields')
@login_required
@admin_required
def custom_fields():
    fields = UserField.query.order_by(UserField.sort_order, UserField.id).all()
    builtin_config = get_builtin_field_config()
    return render_template('admin/custom_fields.html', fields=fields,
                           builtin_fields=BUILTIN_FIELDS,
                           builtin_config=builtin_config)


@admin_bp.route('/custom-fields/toggle-builtin/<field_name>', methods=['POST'])
@login_required
@admin_required
def toggle_builtin_field(field_name):
    valid = {name for name, _ in BUILTIN_FIELDS}
    if field_name not in valid:
        flash('Unknown field.', 'danger')
        return redirect(url_for('admin.custom_fields'))
    row = BuiltinFieldConfig.query.filter_by(field_name=field_name).first()
    if row is None:
        row = BuiltinFieldConfig(field_name=field_name, enabled=False)
        db.session.add(row)
    else:
        row.enabled = not row.enabled
    db.session.commit()
    return redirect(url_for('admin.custom_fields'))


@admin_bp.route('/custom-fields/add', methods=['GET', 'POST'])
@login_required
@admin_required
def add_custom_field():
    form = UserFieldForm()
    if form.validate_on_submit():
        # Slugify the name
        import re
        slug = re.sub(r'[^a-z0-9_]', '_', form.name.data.lower().strip())
        if UserField.query.filter_by(name=slug).first():
            flash('A field with that name already exists.', 'danger')
            return render_template('admin/custom_field_form.html', form=form, action='Add')
        choices_json = None
        if form.field_type.data == 'select' and form.choices.data:
            opts = [l.strip() for l in form.choices.data.splitlines() if l.strip()]
            choices_json = json.dumps(opts)
        f = UserField(
            name=slug,
            label=form.label.data.strip(),
            field_type=form.field_type.data.strip(),
            choices=choices_json,
            required=form.required.data,
            show_in_profile=form.show_in_profile.data,
            sort_order=form.sort_order.data or 0,
        )
        db.session.add(f)
        db.session.commit()
        flash(f'Custom field "{f.label}" created.', 'success')
        return redirect(url_for('admin.custom_fields'))
    return render_template('admin/custom_field_form.html', form=form, action='Add')


@admin_bp.route('/custom-fields/<int:field_id>/edit', methods=['GET', 'POST'])
@login_required
@admin_required
def edit_custom_field(field_id):
    f    = UserField.query.get_or_404(field_id)
    form = UserFieldForm(obj=f)
    if form.validate_on_submit():
        f.label          = form.label.data.strip()
        f.field_type     = form.field_type.data.strip()
        f.required       = form.required.data
        f.show_in_profile = form.show_in_profile.data
        f.sort_order     = form.sort_order.data or 0
        if form.field_type.data == 'select' and form.choices.data:
            opts = [l.strip() for l in form.choices.data.splitlines() if l.strip()]
            f.choices = json.dumps(opts)
        else:
            f.choices = None
        db.session.commit()
        flash(f'Custom field "{f.label}" updated.', 'success')
        return redirect(url_for('admin.custom_fields'))
    # Pre-fill choices textarea
    if f.choices:
        try:
            form.choices.data = '\n'.join(json.loads(f.choices))
        except Exception:
            pass
    return render_template('admin/custom_field_form.html', form=form, action='Edit', field=f)


@admin_bp.route('/custom-fields/<int:field_id>/delete', methods=['POST'])
@login_required
@admin_required
def delete_custom_field(field_id):
    f = UserField.query.get_or_404(field_id)
    label = f.label
    db.session.delete(f)
    db.session.commit()
    flash(f'Custom field "{label}" deleted.', 'success')
    return redirect(url_for('admin.custom_fields'))


@admin_bp.route('/custom-fields/<int:field_id>/move/<direction>', methods=['POST'])
@login_required
@admin_required
def move_custom_field(field_id, direction):
    f = UserField.query.get_or_404(field_id)
    f.sort_order = (f.sort_order or 0) + (-1 if direction == 'up' else 1)
    db.session.commit()
    return redirect(url_for('admin.custom_fields'))


# ---------------------------------------------------------------------------
# SMTP relay config
# ---------------------------------------------------------------------------

@admin_bp.route('/smtp', methods=['GET', 'POST'])
@login_required
@admin_required
def smtp_settings():
    """Configure the outbound SMTP relay for email verification and password resets."""
    from ..models import SmtpConfig
    cfg = SmtpConfig.get()

    if request.method == 'POST':
        action = request.form.get('action', 'save')

        if action == 'test':
            # Send a test email to the currently logged-in sysop.
            from ..mailer import send_email
            ok, err = send_email(
                current_user.email,
                'ANetBBS SMTP test',
                'This is a test message from your ANetBBS SMTP relay configuration.\n\nIf you received this, SMTP is working correctly.',
            )
            if ok:
                flash(f'Test email sent to {current_user.email}. Check your inbox!', 'success')
            else:
                flash(f'Test failed: {err}', 'danger')
            return redirect(url_for('admin.smtp_settings'))

        # Save settings
        cfg.enabled = bool(request.form.get('enabled'))
        cfg.email_verify_enabled = bool(request.form.get('email_verify_enabled'))
        cfg.host = request.form.get('host', '').strip()
        try:
            cfg.port = int(request.form.get('port', 587))
        except ValueError:
            cfg.port = 587
        cfg.username = request.form.get('username', '').strip()
        new_pw = request.form.get('password', '')
        if new_pw:
            cfg.password = new_pw
        cfg.from_address = request.form.get('from_address', '').strip()
        cfg.from_name = request.form.get('from_name', '').strip()
        cfg.use_tls = bool(request.form.get('use_tls'))
        cfg.use_ssl = bool(request.form.get('use_ssl'))
        db.session.commit()
        flash('SMTP settings saved.', 'success')
        return redirect(url_for('admin.smtp_settings'))

    return render_template('admin/smtp.html', cfg=cfg)


# ---------------------------------------------------------------------------
# Internet Mail (username@domain) config
# ---------------------------------------------------------------------------

@admin_bp.route('/mail', methods=['GET', 'POST'])
@login_required
@admin_required
def mail_settings():
    """Configure Internet Mail: the feature's own on/off switch,
    mail domain, minimum access level required to self-enable, and
    max message size. Outbound delivery reuses the relay configured
    at admin.smtp_settings -- this page doesn't duplicate that.

    No terminal-cfg-TUI editor for this -- matches SmtpConfig's own
    "web-admin-only is an accepted known gap" precedent (see
    cfg/sections/users.py's docstring), not an oversight.
    """
    from ..models import (MailConfig, MAILBOX_QUOTA_DEFAULT_BYTES, MAILBOX_QUOTA_MAX_BYTES,
                          MAX_ATTACHMENTS_DEFAULT, MAX_ATTACHMENTS_CEILING,
                          MAX_ATTACHMENT_BYTES_DEFAULT)
    cfg = MailConfig.get()

    if request.method == 'POST':
        cfg.enabled = bool(request.form.get('enabled'))
        cfg.domain = request.form.get('domain', '').strip()
        try:
            cfg.min_access_level = int(request.form.get('min_access_level', 100))
        except ValueError:
            cfg.min_access_level = 100
        try:
            mb = float(request.form.get('max_message_size_mb', 25))
            cfg.max_message_size = max(1, min(int(mb * 1024 * 1024), 50 * 1024 * 1024))  # 50 MB ceiling (audit M-9)
        except ValueError:
            cfg.max_message_size = 25 * 1024 * 1024
        # Abuse limits (F-05): recipients >= 1; outbound limits >= 0
        # (0 = no outbound). Unparseable input falls back to the default.
        for field, default, floor in (('max_recipients', 5, 1),
                                      ('outbound_per_hour', 10, 0),
                                      ('outbound_per_day', 50, 0)):
            try:
                setattr(cfg, field, max(floor, int(request.form.get(field, default))))
            except ValueError:
                setattr(cfg, field, default)
        # Storage limits: always finite. Out-of-range input is clamped;
        # unparseable input keeps the current value (never "unlimited").
        for field, floor, ceiling in (
                ('mailbox_quota_bytes', 1, MAILBOX_QUOTA_MAX_BYTES),
                ('max_attachments', 0, MAX_ATTACHMENTS_CEILING),
                ('max_attachment_bytes', 1, MAILBOX_QUOTA_MAX_BYTES)):
            raw_value = (request.form.get(field) or '').strip()
            if not raw_value:
                continue
            try:
                setattr(cfg, field, min(ceiling, max(floor, int(raw_value))))
            except ValueError:
                flash(f'Ignored invalid value for {field.replace("_", " ")}.', 'warning')
        db.session.commit()
        if cfg.mailbox_quota_bytes < cfg.max_message_size:
            flash('Note: the mailbox quota is smaller than the maximum message size, '
                  'so the largest allowed messages can never be delivered.', 'warning')
        flash('Internet Mail settings saved.', 'success')
        return redirect(url_for('admin.mail_settings'))

    from ..mailer import smtp_enabled
    return render_template('admin/mail.html', cfg=cfg, relay_configured=smtp_enabled(),
                           quota_default=MAILBOX_QUOTA_DEFAULT_BYTES,
                           quota_max=MAILBOX_QUOTA_MAX_BYTES,
                           attachments_default=MAX_ATTACHMENTS_DEFAULT,
                           attachments_ceiling=MAX_ATTACHMENTS_CEILING,
                           attachment_bytes_default=MAX_ATTACHMENT_BYTES_DEFAULT)
