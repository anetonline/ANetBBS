# anetbbs/web/profile.py
"""
User profile blueprint - enhanced with avatars, bio, themes
"""
from copy import deepcopy
import os
import uuid
from flask import session
from flask import Blueprint, render_template, redirect, url_for, flash, request, current_app, send_from_directory
from flask_login import login_required, current_user, login_user
from wtforms import StringField, PasswordField, SubmitField, TextAreaField, BooleanField, SelectField, DateField
from wtforms.validators import DataRequired, EqualTo, Length, Optional, ValidationError
from flask_wtf import FlaskForm
from flask_wtf.file import FileField as WTFFileField, FileAllowed
from werkzeug.utils import secure_filename
from datetime import datetime, timedelta

from .validators import PermissiveEmail as Email
from ..features.i18n import translate as _t, FormTranslations
from ..models import (db, User, Post, Theme, UserSession, UserSecurityAnswer,
                      SecurityQuestion, PasswordRecoverySettings, UserField,
                      UserFieldValue, get_builtin_field_config, UserSSHKey,
                      MailConfig)
from ..mail.policy import can_enable_mail, set_mail_optin


def _active_security_question_texts():
    """Same source of truth as web/auth.py's _active_security_questions()
    -- kept as a separate small helper here rather than a cross-module
    import to avoid a profile.py -> auth.py dependency for one query."""
    return [q.text for q in SecurityQuestion.query
            .filter_by(is_active=True)
            .order_by(SecurityQuestion.sort_order, SecurityQuestion.id)
            .all()]

profile_bp = Blueprint('profile', __name__, url_prefix='/profile')


def _localize_form(form, prefix='profile.field'):
    """Translate bound fields, keeping shared class-level validators intact."""
    for name, field in form._fields.items():
        if name == 'csrf_token':
            continue
        field.label.text = _t(f'{prefix}.{name}', field.label.text)
        if field.description:
            field.description = _t(f'profile.description.{name}', field.description)
        if isinstance(field, SelectField) and name not in ('theme_id', 'language'):
            field.choices = [(value, _t(f'profile.choice.{name}.{value}', label))
                             for value, label in field.choices]
        # Explicit messages bypass WTForms' gettext adapter. Validators are
        # otherwise shared between requests, so only update private copies.
        field.validators = deepcopy(field.validators)
        for validator in field.validators:
            if isinstance(validator, Email):
                validator.message = _t('profile.invalid_email', 'Invalid email address.')
            elif isinstance(validator, FileAllowed):
                validator.message = _t('profile.images_only', 'Images only!')
            elif isinstance(validator, Length) and validator.message:
                validator.message = _t('profile.password_min_length',
                                       'Password must be at least 6 characters')
            elif isinstance(validator, EqualTo) and validator.message:
                validator.message = _t('profile.passwords_must_match', 'Passwords must match')


def get_avatar_url(user):
    """Get the best available avatar URL for a user"""
    if user.avatar_upload:
        return url_for('profile.serve_avatar', filename=user.avatar_upload)
    if user.avatar_url:
        return user.avatar_url
    return None


def is_user_online(user):
    """Check if user is currently online (last seen within 5 minutes).

    Real bug found live: this used to fetch ANY one UserSession row for
    this user_id (no ordering) and check ITS last_seen -- fine back
    when user_id was unique=True and there was only ever one row, but
    with multiple rows now possible (see models.UserSession's
    docstring), an arbitrary/stale row could get picked over a
    genuinely-active one, reporting an online user as offline.
    Rewritten as an existence check scoped to the window itself, so it
    doesn't matter which (if any) row is fresh."""
    cutoff = datetime.utcnow() - timedelta(minutes=5)
    return UserSession.query.filter(
        UserSession.user_id == user.id,
        UserSession.last_seen >= cutoff).first() is not None


class UpdateProfileForm(FlaskForm):
    """Form for updating user profile"""
    display_name = StringField('Display Name', validators=[Optional(), Length(max=100)])
    email = StringField('Email', validators=[DataRequired(), Email()])
    bio = TextAreaField('Bio', validators=[Optional(), Length(max=500)])
    location = StringField('Location', validators=[Optional(), Length(max=100)])
    website = StringField('Website', validators=[Optional(), Length(max=255)])
    signature = TextAreaField('Forum Signature', validators=[Optional(), Length(max=200)])
    tagline = StringField('FTN Tagline', validators=[Optional(), Length(max=160)],
                          description="One-liner appended to outbound netmail/echomail.")
    real_name = StringField('Real Name', validators=[Optional(), Length(max=100)],
                            description=(
        "Some FTN networks/areas require your real name (not a handle) "
        "for echomail/netmail posting -- set it here so those areas are "
        "available to you. Optional otherwise."))
    date_of_birth = DateField('Date of Birth', validators=[Optional()])
    show_email = BooleanField('Show Email Publicly')
    # Required only when the email address changes (audit M-8): a hijacked
    # session must not be able to redirect password recovery.
    current_password = PasswordField('Current Password (needed to change email)',
                                     validators=[Optional()])
    email_enabled = BooleanField('Enable Internet Mail')
    email_local_part = StringField(
        'Mailbox name (optional)', validators=[Optional(), Length(max=64)],
        description="Your address will be <name>@<the BBS's mail domain>. "
                    "Leave blank to use your username.")
    public_watch_optout = BooleanField('Hide me from the public "Watch It Live" page',
                          description=(
        "That page (if the sysop has enabled it) shows a live list of who's "
        "online and roughly what they're doing to anyone on the internet, "
        "no login required -- unlike Who's Online, which only other logged-in "
        "users can see. Check this to leave yourself off it."))
    avatar_url = StringField('Avatar URL', validators=[Optional(), Length(max=500)])
    avatar_file = WTFFileField('Upload Avatar', validators=[Optional(), FileAllowed(['jpg', 'jpeg', 'png', 'gif', 'webp'], 'Images only!')])
    theme_id = SelectField('Theme', coerce=int, validators=[Optional()])
    language = SelectField('Language', validators=[Optional()])
    nav_position = SelectField('Nav Position', validators=[Optional()], choices=[
        ('left', 'Left'),
        ('top', 'Top'),
        ('right', 'Right'),
        ('bottom', 'Bottom'),
    ], description=(
        "Only affects the Command Deck theme's movable rail -- which "
        "screen edge it docks to. No effect on any other theme."))
    sixel_mode = SelectField('Sixel Graphics', validators=[Optional()], choices=[
        ('auto', 'Automatic (detect)'),
        ('forced_on', 'Always On'),
        ('forced_off', 'Always Off'),
    ], description=(
        "Automatic asks your terminal whether it supports sixel graphics -- "
        "most terminals answer honestly, but some (e.g. Windows Terminal over "
        "SSH) support sixel without saying so. Use Always On to force it "
        "for those, or Always Off if you just don't want it."))
    cursor_style = SelectField('Terminal Cursor (telnet/SSH)', validators=[Optional()], choices=[
        ('default', 'Default (unchanged)'),
        ('steady', 'Steady, no blink (accessibility)'),
        ('spinning', 'Spinning (Synchronet-style)'),
    ], description=(
        "Only affects telnet/SSH terminal sessions. Steady disables cursor "
        "blink -- useful if a blinking cursor fights accessibility tools "
        "that follow keyboard focus (e.g. iOS/macOS zoom). Spinning shows a "
        "rotating |/-\\ character while idle waiting for a keystroke, "
        "matching classic Synchronet BBS behavior."))
    echomail_name_pref = SelectField('Post echomail/netmail as', validators=[Optional()], choices=[
        ('handle', 'My handle (display name)'),
        ('real_name', 'My real name'),
    ], description=(
        "Default name used when posting somewhere that doesn't "
        "specifically require your real name. Areas/networks with a "
        "real-name requirement always use your real name regardless of "
        "this setting -- set Real Name above first if you want to post "
        "in those."))
    msg_scan_pref = SelectField('Scan for new messages at login (telnet/SSH)',
                                validators=[Optional()], choices=[
        ('ask', 'Ask each login (default)'),
        ('auto', 'Always scan automatically'),
        ('off', 'Never scan'),
    ], description=(
        "Only affects telnet/SSH/rlogin terminal sessions -- the web UI "
        "already shows new mail/PMs/notifications as always-on badges, "
        "so it has no equivalent prompt. Ask shows a Y/N prompt at "
        "login; Auto shows the summary every time with no prompt; Off "
        "skips it entirely."))
    submit = SubmitField('Update Profile')

    class Meta(FlaskForm.Meta):
        def get_translations(self, form):
            return FormTranslations()

    def __init__(self, original_email, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.original_email = original_email
        self.language.choices = [
            ('en', _t('profile.language.en', 'English')),
            ('es', _t('profile.language.es', 'Spanish')),
            ('de', _t('profile.language.de', 'German')),
            ('pt', _t('profile.language.pt', 'Portuguese')),
        ]
        preferred_language = getattr(current_user, 'language', None) or 'en'
        if preferred_language not in {value for value, _ in self.language.choices}:
            # Retain an existing language, including a sysop's custom pack.
            self.language.choices.append((preferred_language, preferred_language))
        _localize_form(self)
        # Populate theme choices. Choice 0 (theme_id=None) means "use
        # whatever the site's admin-configured default is" -- label it
        # with that theme's actual name rather than a hardcoded
        # "Classic Green", which used to be a lie whenever admin had set
        # a different Theme.is_default (the picker said Classic Green,
        # the page rendered something else). Falls back to "Classic
        # Green" only when no theme is marked default, matching the
        # unstyled :root CSS base.html renders in that case.
        themes = Theme.query.filter_by(is_active=True).all()
        site_default = Theme.query.filter_by(is_default=True, is_active=True).first()
        default_label = _t('profile.site_default', 'Site Default: {theme}',
                           theme=site_default.display_name if site_default else 'Classic Green')
        self.theme_id.choices = [(0, default_label)] + [(t.id, t.display_name) for t in themes]

    def _check_identity_name(self, field, attr):
        """Display and real names deliver network mail, so a new value
        can't be another account's name or a generic role name. Same
        check as the ANSI and PETSCII editors (messaging/recipients.py)."""
        from flask_login import current_user
        from ..messaging.recipients import identity_name_error
        if identity_name_error(current_user, attr, field.data):
            raise ValidationError(_t(
                'profile.name_in_use',
                'That name is already in use or reserved. Please choose another.'))

    def validate_display_name(self, field):
        self._check_identity_name(field, 'display_name')

    def validate_real_name(self, field):
        self._check_identity_name(field, 'real_name')

    def validate_email(self, field):
        """Check if email is already taken by another user"""
        if (field.data or '').lower() != (self.original_email or '').lower():
            if User.query.filter(db.func.lower(User.email) == (field.data or '').lower()).first():
                raise ValidationError(_t('profile.email_registered', 'Email already registered.'))


class ChangePasswordForm(FlaskForm):
    """Form for changing password"""
    current_password = PasswordField('Current Password', validators=[DataRequired()])
    new_password = PasswordField('New Password', validators=[
        DataRequired(),
        Length(min=6, message='Password must be at least 6 characters')
    ])
    confirm_password = PasswordField('Confirm New Password', validators=[
        DataRequired(),
        EqualTo('new_password', message='Passwords must match')
    ])
    submit = SubmitField('Change Password')

    class Meta(FlaskForm.Meta):
        def get_translations(self, form):
            return FormTranslations()

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        _localize_form(self, 'profile.password_field')


def _save_avatar(file_obj, old_filename=None):
    """Save avatar file. Returns tuple (filename, error_message); error_message is None on success."""
    avatars_dir = current_app.config.get('AVATARS_DIR', os.path.join(current_app.config['DATA_DIR'], 'avatars'))
    os.makedirs(avatars_dir, exist_ok=True)

    # Remove old avatar if exists
    if old_filename:
        old_path = os.path.join(avatars_dir, old_filename)
        if os.path.exists(old_path):
            try:
                os.remove(old_path)
            except OSError:
                pass

    # Check file size
    file_obj.seek(0, 2)
    size = file_obj.tell()
    file_obj.seek(0)
    max_size = current_app.config.get('AVATAR_MAX_SIZE', 2 * 1024 * 1024)
    if size > max_size:
        return None, _t('profile.avatar_too_large', 'Avatar too large. Maximum size is 2MB.')

    # Save with unique name
    original_name = secure_filename(file_obj.filename)
    ext = original_name.rsplit('.', 1)[-1].lower() if '.' in original_name else 'jpg'
    unique_name = f"{uuid.uuid4().hex}.{ext}"

    filepath = os.path.join(avatars_dir, unique_name)
    file_obj.save(filepath)

    return unique_name, None


@profile_bp.route('/avatars/<filename>')
def serve_avatar(filename):
    """Serve avatar files"""
    avatars_dir = current_app.config.get('AVATARS_DIR', os.path.join(current_app.config['DATA_DIR'], 'avatars'))
    return send_from_directory(avatars_dir, filename)


@profile_bp.route('/')
@login_required
def index():
    """View current user's profile"""
    return redirect(url_for('profile.view_user', username=current_user.username))


@profile_bp.route('/<username>')
def view_user(username):
    """View a user's profile"""
    user = User.query.filter(
        db.func.lower(User.username) == username.lower()).first_or_404()

    # Real gap found in a pre-release access-control audit, same class
    # already fixed once in boards.py's search_posts() (see its own
    # comment): this used to query Post directly with no board-level
    # min_access_level check at all, so a profile page leaked post
    # subjects + board names from restricted/sysop-only boards to ANY
    # visitor -- including anonymous ones, since this route has no
    # @login_required either. Drop rows the CURRENT VIEWER (not the
    # profile owner) can't see, same pattern.
    from ..models import Board
    from ..features.access_control import evaluate_access

    # Stats: an accurate visible-count needs every one of the user's
    # posts checked, not just a capped recent batch -- but only 2
    # lightweight columns per row, not full Post objects.
    all_rows = (db.session.query(Post.parent_id, Board.min_access_level)
               .join(Board, Post.board_id == Board.id)
               .filter(Post.author_id == user.id)
               .filter(Board.is_active.is_(True))
               .all())
    visible_rows = [r for r in all_rows if evaluate_access(current_user, r[1])]
    stats = {
        'total_posts': len(visible_rows),
        'total_replies': len([r for r in visible_rows if r[0] is not None]),
        'account_age': (datetime.utcnow().date() - user.created_at.date()).days,
    }

    # Recent-posts list: separate capped fetch, only the 10 most recent
    # visible ones are ever shown.
    candidate_rows = (db.session.query(Post, Board)
                     .join(Board, Post.board_id == Board.id)
                     .filter(Post.author_id == user.id)
                     .filter(Board.is_active.is_(True))
                     .order_by(Post.created_at.desc())
                     .limit(100)
                     .all())
    recent_posts = [post for post, board in candidate_rows
                    if evaluate_access(current_user, board.min_access_level)][:10]

    online = is_user_online(user)
    avatar = get_avatar_url(user)

    # Achievements earned (best-effort — tolerate missing tables)
    achievements = []
    try:
        from ..models import UserAchievement
        rows = (UserAchievement.query.filter_by(user_id=user.id)
                .order_by(UserAchievement.earned_at.desc()).all())
        for ua in rows:
            if ua.achievement:
                achievements.append({
                    'name': ua.achievement.name,
                    'description': ua.achievement.description,
                    'icon': ua.achievement.icon or 'patch-check',
                    'earned_at': ua.earned_at,
                })
    except Exception:
        db.session.rollback()

    # Group memberships (with leader flag)
    groups = []
    try:
        from ..models import UserGroupMember
        rows = UserGroupMember.query.filter_by(user_id=user.id).all()
        for r in rows:
            if r.group:
                groups.append({
                    'group': r.group,
                    'is_leader': (r.group.leader_id == user.id),
                })
    except Exception:
        db.session.rollback()

    custom_fields_list = (UserField.query
                          .filter_by(show_in_profile=True)
                          .order_by(UserField.sort_order, UserField.id).all())
    custom_values = {ufv.field_id: ufv.value
                     for ufv in UserFieldValue.query.filter_by(user_id=user.id).all()}

    return render_template('profile/view.html',
                         user=user,
                         recent_posts=recent_posts,
                         stats=stats,
                         online=online,
                         avatar=avatar,
                         achievements=achievements,
                         groups=groups,
                         custom_fields_list=custom_fields_list,
                         custom_values=custom_values,
                         field_config=get_builtin_field_config())


def _notify_email_change(old, new, username):
    """Tell both addresses about an email change (audit M-8)."""
    import threading
    app = current_app._get_current_object()

    def _send():
        try:
            with app.app_context():
                from ..mailer import smtp_enabled, send_email
                if not smtp_enabled():
                    return
                body = (f'The email address on the account {username} was changed '
                        f'from {old} to {new}. If you did not do this, contact the '
                        f'sysop and change your password.')
                for addr in {old, new} - {None, ''}:
                    send_email(addr, 'Your account email address was changed', body)
        except Exception:
            app.logger.exception('email-change notice failed')
    threading.Thread(target=_send, daemon=True).start()


@profile_bp.route('/edit', methods=['GET', 'POST'])
@login_required
def edit():
    """Edit current user's profile"""
    form = UpdateProfileForm(current_user.email)

    submitted = form.validate_on_submit()
    old_email = current_user.email
    email_changing = submitted and (form.email.data or '').lower() != (old_email or '').lower()
    if email_changing and not current_user.check_password(form.current_password.data or ''):
        # Re-show the form as posted, through the normal render below.
        flash(_t('profile.password_needed_for_email',
                 'Enter your current password to change your email address.'), 'danger')
        submitted = False
    if submitted:
        current_user.display_name = form.display_name.data or None
        current_user.email = form.email.data
        if email_changing:
            current_user.cancel_emailed_links()
            _notify_email_change(old_email, form.email.data, current_user.username)
        current_user.bio = form.bio.data or None
        current_user.location = form.location.data or None
        current_user.website = form.website.data or None
        current_user.signature = form.signature.data or None
        current_user.tagline = form.tagline.data or None
        current_user.real_name = form.real_name.data or None
        current_user.date_of_birth = form.date_of_birth.data
        current_user.show_email = form.show_email.data
        current_user.public_watch_optout = form.public_watch_optout.data

        # Internet Mail opt-in -- shared gate/uniqueness logic lives in
        # anetbbs/mail/policy.py's set_mail_optin() so every UI surface
        # (this, the ANSI/PETSCII terminal edit screens) goes through
        # the same check rather than duplicating it.
        mail_ok, mail_err = set_mail_optin(
            current_user, form.email_enabled.data, form.email_local_part.data)
        if not mail_ok and form.email_enabled.data:
            # Only worth a flash when the user was actively trying to
            # turn it ON -- a no-op/ineligible attempt to turn it off
            # (field wasn't even shown to them) shouldn't surface an
            # error they never asked for.
            flash(mail_err, 'danger')

        # Handle theme selection
        theme_id = form.theme_id.data
        current_user.theme_id = theme_id if theme_id and theme_id != 0 else None
        current_user.nav_position = form.nav_position.data or 'left'

        current_user.sixel_mode = form.sixel_mode.data or 'auto'
        current_user.cursor_style = form.cursor_style.data or 'default'
        current_user.echomail_name_pref = form.echomail_name_pref.data or 'handle'
        current_user.msg_scan_pref = form.msg_scan_pref.data or 'ask'
        if form.language.data:
            current_user.language = form.language.data

        # Handle avatar upload
        if form.avatar_file.data and form.avatar_file.data.filename:
            filename, error = _save_avatar(form.avatar_file.data, current_user.avatar_upload)
            if error:
                flash(error, 'danger')
            else:
                current_user.avatar_upload = filename
                current_user.avatar_url = None  # Clear URL if upload provided
        elif form.avatar_url.data:
            # Clear upload if URL provided
            if current_user.avatar_upload:
                avatars_dir = current_app.config.get('AVATARS_DIR', os.path.join(current_app.config['DATA_DIR'], 'avatars'))
                old_path = os.path.join(avatars_dir, current_user.avatar_upload)
                if os.path.exists(old_path):
                    try:
                        os.remove(old_path)
                    except OSError:
                        pass
                current_user.avatar_upload = None
            current_user.avatar_url = form.avatar_url.data

        # Save custom field values
        for cf in UserField.query.all():
            val = (request.form.get(f'cf_{cf.name}') or '').strip()
            ufv = (UserFieldValue.query
                   .filter_by(user_id=current_user.id, field_id=cf.id).first())
            if val:
                if ufv:
                    ufv.value = val[:2000]
                else:
                    db.session.add(UserFieldValue(
                        user_id=current_user.id, field_id=cf.id, value=val[:2000]))
            elif ufv:
                db.session.delete(ufv)

        db.session.commit()
        session['language'] = current_user.language or 'en'
        flash(_t('profile.updated_success', 'Profile updated successfully!'), 'success')
        return redirect(url_for('profile.view_user', username=current_user.username))
    elif request.method == 'GET':
        form.display_name.data = current_user.display_name
        form.email.data = current_user.email
        form.bio.data = current_user.bio
        form.location.data = current_user.location
        form.website.data = current_user.website
        form.signature.data = current_user.signature
        form.tagline.data = current_user.tagline
        form.real_name.data = current_user.real_name
        form.date_of_birth.data = current_user.date_of_birth
        form.show_email.data = current_user.show_email
        form.public_watch_optout.data = current_user.public_watch_optout
        form.email_enabled.data = current_user.email_enabled
        form.email_local_part.data = current_user.email_local_part
        form.avatar_url.data = current_user.avatar_url
        form.theme_id.data = current_user.theme_id or 0
        form.nav_position.data = current_user.nav_position or 'left'
        form.sixel_mode.data = current_user.sixel_mode or 'auto'
        form.cursor_style.data = current_user.cursor_style or 'default'
        form.echomail_name_pref.data = current_user.echomail_name_pref or 'handle'
        form.msg_scan_pref.data = current_user.msg_scan_pref or 'ask'
        form.language.data = current_user.language or 'en'

    themes = Theme.query.filter_by(is_active=True).all()
    avatar = get_avatar_url(current_user)
    custom_fields_list = UserField.query.order_by(UserField.sort_order, UserField.id).all()
    custom_values = {ufv.field_id: ufv.value
                     for ufv in UserFieldValue.query.filter_by(user_id=current_user.id).all()}
    mail_cfg = MailConfig.get()
    can_toggle_mail = mail_cfg.enabled and (current_user.email_enabled or can_enable_mail(current_user))
    return render_template('profile/edit.html', form=form, themes=themes, avatar=avatar,
                           custom_fields_list=custom_fields_list, custom_values=custom_values,
                           field_config=get_builtin_field_config(),
                           mail_feature_enabled=mail_cfg.enabled,
                           can_toggle_mail=can_toggle_mail)


@profile_bp.route('/avatar/remove', methods=['POST'])
@login_required
def remove_avatar():
    """Remove current user's avatar"""
    if current_user.avatar_upload:
        avatars_dir = current_app.config.get('AVATARS_DIR', os.path.join(current_app.config['DATA_DIR'], 'avatars'))
        old_path = os.path.join(avatars_dir, current_user.avatar_upload)
        if os.path.exists(old_path):
            try:
                os.remove(old_path)
            except OSError:
                pass
        current_user.avatar_upload = None
    current_user.avatar_url = None
    db.session.commit()
    flash(_t('profile.avatar_removed', 'Avatar removed.'), 'success')
    return redirect(url_for('profile.edit'))


@profile_bp.route('/change-password', methods=['GET', 'POST'])
@login_required
def change_password():
    """Change current user's password"""
    form = ChangePasswordForm()

    if form.validate_on_submit():
        if not current_user.check_password(form.current_password.data):
            flash(_t('profile.current_password_incorrect', 'Current password is incorrect.'), 'danger')
            return redirect(url_for('profile.change_password'))

        user = current_user._get_current_object()
        user.set_password(form.new_password.data)
        changed_auth_version = user.auth_version
        db.session.commit()
        # A later concurrent reset may win after this commit expires the
        # ORM object. Only renew the generation this request actually set.
        if user.auth_version != changed_auth_version:
            from flask_login import logout_user
            logout_user()
            flash('Your password changed again. Please log in.', 'warning')
            return redirect(url_for('auth.login'))
        # Keep this browser authenticated under the new generation. Copies
        # of its old cookies, other browsers and terminal sessions expire.
        login_user(user, remember=True, fresh=True)

        flash(_t('profile.password_changed', 'Password changed successfully!'), 'success')
        return redirect(url_for('profile.view_user', username=current_user.username))

    return render_template('profile/change_password.html', form=form)


@profile_bp.route('/ssh-keys', methods=['GET', 'POST'])
@login_required
def ssh_keys():
    """Register/revoke SSH public keys for password-free SSH login
    (anetbbs/core/ssh_server.py's validate_public_key(), anetbbs/core/
    user_manager.py's authenticate_by_public_key()). A registered key
    logs straight in over SSH with no password prompt at all -- the
    key itself is the credential, verified by a real signature
    challenge during the SSH handshake, not anything checked here.
    """
    import asyncssh

    if request.method == 'POST':
        action = request.form.get('action')
        if action == 'add':
            raw_key = (request.form.get('public_key') or '').strip()
            label = (request.form.get('label') or '').strip() or None
            if not raw_key:
                flash(_t('profile.paste_public_key', 'Paste a public key first.'), 'danger')
                return redirect(url_for('profile.ssh_keys'))
            try:
                parsed = asyncssh.import_public_key(raw_key)
                fingerprint = parsed.get_fingerprint()
            except asyncssh.KeyImportError:
                flash(_t('profile.invalid_public_key',
                         'That doesn\'t look like a valid OpenSSH public key '
                         '(the kind starting with "ssh-ed25519 AAAA..." or '
                         '"ssh-rsa AAAA...").'), 'danger')
                return redirect(url_for('profile.ssh_keys'))
            existing = UserSSHKey.query.filter_by(fingerprint=fingerprint).first()
            if existing:
                if existing.user_id == current_user.id:
                    flash(_t('profile.key_already_yours',
                             'That key is already registered to your account.'), 'warning')
                else:
                    # Deliberately vague -- confirming a specific key
                    # belongs to another named account would leak
                    # account-existence/key-ownership info to anyone
                    # who can paste a public key (they're public by
                    # design, easy to have gotten from anywhere).
                    flash(_t('profile.key_already_registered',
                             'That key is already registered to an account.'), 'danger')
                return redirect(url_for('profile.ssh_keys'))
            db.session.add(UserSSHKey(user_id=current_user.id,
                                      public_key=raw_key,
                                      fingerprint=fingerprint,
                                      label=label))
            db.session.commit()
            flash(_t('profile.key_added', 'SSH key added ({fingerprint}).',
                     fingerprint=fingerprint), 'success')
        elif action == 'delete':
            key_id = request.form.get('key_id', type=int)
            key_row = UserSSHKey.query.filter_by(
                id=key_id, user_id=current_user.id).first()
            if key_row:
                db.session.delete(key_row)
                db.session.commit()
                flash(_t('profile.key_removed', 'SSH key removed.'), 'success')
        return redirect(url_for('profile.ssh_keys'))

    keys = (UserSSHKey.query.filter_by(user_id=current_user.id)
           .order_by(UserSSHKey.created_at.desc()).all())
    return render_template('profile/ssh_keys.html', keys=keys)


@profile_bp.route('/themes')
@login_required
def themes():
    """Theme preview page"""
    all_themes = Theme.query.filter_by(is_active=True).all()
    return render_template('profile/themes.html', themes=all_themes)


@profile_bp.route('/akas')
@login_required
def akas():
    """Redirect to the new location under Echomail Admin."""
    return redirect(url_for('echomail_admin.akas'))


@profile_bp.route('/security-questions', methods=['GET', 'POST'])
@login_required
def security_questions():
    """Set or update security questions for password recovery."""
    if not PasswordRecoverySettings.get().security_questions_enabled:
        flash(_t('profile.security_questions_disabled',
                 'Security-question password recovery is currently turned '
                 'off by the sysop.'), 'info')
        return redirect(url_for('profile.index'))

    existing = {qa.question: qa for qa in current_user.security_answers}
    active_questions = _active_security_question_texts()
    q_choices = [(q, q) for q in active_questions]

    if request.method == 'POST':
        # Changing recovery answers needs the current password (audit M-8).
        if not current_user.check_password(request.form.get('current_password', '')):
            flash(_t('profile.current_password_incorrect', 'Current password is incorrect.'), 'danger')
            return redirect(url_for('profile.security_questions'))
        # Collect up to 3 question/answer pairs from the form
        saved = 0
        for i in range(1, 4):
            q = request.form.get(f'question_{i}', '').strip()
            a = request.form.get(f'answer_{i}', '').strip()
            if not q or not a:
                continue
            if q not in active_questions:
                continue
            rec = existing.get(q)
            if rec:
                rec.answer_hash = UserSecurityAnswer.hash_answer(a)
            else:
                rec = UserSecurityAnswer(
                    user_id=current_user.id,
                    question=q,
                    answer_hash=UserSecurityAnswer.hash_answer(a),
                )
                db.session.add(rec)
            saved += 1

        # Remove any questions that were cleared (question slot left blank)
        submitted_questions = set()
        for i in range(1, 4):
            q = request.form.get(f'question_{i}', '').strip()
            if q and q in active_questions:
                submitted_questions.add(q)
        for qa in list(current_user.security_answers):
            if qa.question not in submitted_questions:
                db.session.delete(qa)

        db.session.commit()
        flash(_t('profile.questions_updated', 'Security questions updated ({saved} saved).',
                 saved=saved), 'success')
        return redirect(url_for('profile.security_questions'))

    current_answers = list(current_user.security_answers)
    return render_template('profile/security_questions.html',
                           q_choices=q_choices,
                           current_answers=current_answers)


@profile_bp.route('/export')
@login_required
def export_data():
    """Self-service data takeout: download a JSON dump of the
    current user's profile, posts, and private messages.
    Each section is independent so a missing column / table won't
    blow up the whole export."""
    import json as _json
    from flask import Response

    def _attr(obj, name, default=None):
        try:
            v = getattr(obj, name, default)
            return v
        except Exception:
            return default

    def _iso(dt):
        try:
            return dt.isoformat() if dt else None
        except Exception:
            return None

    u = current_user
    out = {
        'profile': {
            'id': _attr(u, 'id'),
            'username': _attr(u, 'username'),
            'email': _attr(u, 'email'),
            'display_name': _attr(u, 'display_name'),
            'bio': _attr(u, 'bio'),
            'location': _attr(u, 'location'),
            'signature': _attr(u, 'signature'),
            'tagline': _attr(u, 'tagline'),
            'created_at': _iso(_attr(u, 'created_at')),
            'last_login': _iso(_attr(u, 'last_login')),
        },
        'posts': [],
        'pms_sent': [],
        'pms_received': [],
        'shouts': [],
    }

    try:
        from ..models import Post
        for p in (Post.query.filter_by(author_id=u.id)
                  .order_by(Post.created_at).all()):
            out['posts'].append({
                'id': p.id, 'board_id': p.board_id,
                'parent_id': p.parent_id,
                'subject': p.subject, 'content': p.content,
                'created_at': _iso(p.created_at),
            })
    except Exception:
        db.session.rollback()

    try:
        from ..models import PrivateMessage
        for m in (PrivateMessage.query.filter_by(sender_id=u.id)
                  .order_by(PrivateMessage.created_at).all()):
            out['pms_sent'].append({
                'id': m.id,
                'recipient_id': m.recipient_id,
                'subject': m.subject, 'content': m.content,
                'created_at': _iso(m.created_at),
            })
        for m in (PrivateMessage.query.filter_by(recipient_id=u.id)
                  .order_by(PrivateMessage.created_at).all()):
            out['pms_received'].append({
                'id': m.id,
                'sender_id': m.sender_id,
                'subject': m.subject, 'content': m.content,
                'created_at': _iso(m.created_at),
            })
    except Exception:
        db.session.rollback()

    try:
        from ..models import ShoutboxPost
        for s in (ShoutboxPost.query.filter_by(user_id=u.id)
                  .order_by(ShoutboxPost.created_at).all()):
            out['shouts'].append({
                'id': s.id, 'text': s.text,
                'created_at': _iso(s.created_at),
            })
    except Exception:
        db.session.rollback()

    body = _json.dumps(out, indent=2)
    fname = f'{_attr(u, "username", "user")}-export.json'
    return Response(body, mimetype='application/json',
                    headers={'Content-Disposition':
                             f'attachment; filename="{fname}"'})
