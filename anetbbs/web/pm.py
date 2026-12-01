# anetbbs/web/pm.py
"""
Private messaging blueprint
"""
from flask import Blueprint, render_template, redirect, url_for, flash, request, abort, jsonify
from flask_login import login_required, current_user
from wtforms import StringField, TextAreaField, SubmitField
from wtforms.validators import DataRequired, Length
from flask_wtf import FlaskForm
from datetime import datetime, timedelta

from ..models import db, User, PrivateMessage
from ..messaging.access import pm_visible
from ..core.activity_log import web_log_activity
from ..features.i18n import translate as _t, FormTranslations

pm_bp = Blueprint('pm', __name__, url_prefix='/messages')

# Per-user PM rate limit (sysops exempt). 10 PMs per 5-minute window
# is generous for normal users but blocks runaway loops or spam scripts.
_PM_LIMIT = 10
_PM_WINDOW_SECONDS = 300


class ComposeForm(FlaskForm):
    recipient = StringField('To (username)', validators=[DataRequired()])
    subject = StringField('Subject', validators=[DataRequired(), Length(max=200)])
    content = TextAreaField('Message', validators=[DataRequired()])
    submit = SubmitField('Send')

    class Meta(FlaskForm.Meta):
        def get_translations(self, form):
            return FormTranslations()

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        for name in ('recipient', 'subject', 'content', 'submit'):
            field = self[name]
            field.label.text = _t(f'messages.field.{name}', field.label.text)


# Real gap found in a security/performance audit: both routes below
# used to do a plain unbounded .all() -- every message a user ever
# sent/received got fetched and rendered on every single visit.
# netmail.py's equivalent routes already cap at .limit(200), but a
# flat cap makes anything past it permanently unreachable; real
# pagination (the same query.paginate() pattern already used
# throughout this codebase -- see boards.py, admin.py, etc.) keeps
# every message reachable without the unbounded per-visit cost.
PM_PER_PAGE = 50


@pm_bp.route('/')
@login_required
def inbox():
    page = request.args.get('page', 1, type=int)
    pagination = PrivateMessage.query.filter_by(
        recipient_id=current_user.id,
        is_deleted_recipient=False
    ).order_by(PrivateMessage.created_at.desc()).paginate(
        page=page, per_page=PM_PER_PAGE, error_out=False)
    return render_template('pm/inbox.html', messages=pagination.items, pagination=pagination)


@pm_bp.route('/sent')
@login_required
def sent():
    page = request.args.get('page', 1, type=int)
    pagination = PrivateMessage.query.filter_by(
        sender_id=current_user.id,
        is_deleted_sender=False
    ).order_by(PrivateMessage.created_at.desc()).paginate(
        page=page, per_page=PM_PER_PAGE, error_out=False)
    return render_template('pm/sent.html', messages=pagination.items, pagination=pagination)


@pm_bp.route('/compose', methods=['GET', 'POST'])
@pm_bp.route('/compose/<username>', methods=['GET', 'POST'])
@login_required
def compose(username=None):
    form = ComposeForm()
    if username and request.method == 'GET':
        form.recipient.data = username
        # If quote=<pm-id> is supplied, pre-fill the body with quoted text.
        qid = request.args.get('quote')
        if qid and qid.isdigit():
            try:
                src = PrivateMessage.query.get(int(qid))
                if src and pm_visible(current_user, src):
                    quoted = '\n'.join('> ' + ln
                                       for ln in (src.body or '').splitlines())
                    form.subject.data = ('Re: ' + (src.subject or '')).strip()
                    attribution = _t('messages.quote_attribution', '{username} wrote:',
                                     username=src.sender.username if src.sender else '?')
                    form.content.data = f'{attribution}\n{quoted}\n\n'
            except Exception:
                pass

    if form.validate_on_submit():
        recipient = User.query.filter(
            db.func.lower(User.username) == form.recipient.data.lower()).first()
        if not recipient:
            flash(_t('messages.user_not_found', 'User not found.'), 'danger')
            from ..models import get_active_taglines
            return render_template('pm/compose.html', form=form, taglines=get_active_taglines())
        if recipient.id == current_user.id:
            flash(_t('messages.cannot_message_self', 'You cannot message yourself.'), 'danger')
            from ..models import get_active_taglines
            return render_template('pm/compose.html', form=form, taglines=get_active_taglines())

        # Honor recipient's block list — sysops bypass.
        try:
            from .blocks import is_blocked
            if is_blocked(recipient.id, current_user.id) and not getattr(current_user, 'is_admin', False):
                flash(_t('messages.blocked', 'That user has blocked you.'), 'danger')
                from ..models import get_active_taglines
                return render_template('pm/compose.html', form=form, taglines=get_active_taglines())
        except Exception:
            pass

        # Rate limit (sysops exempt) — prevents PM spam scripts.
        if not getattr(current_user, 'is_admin', False):
            window_start = datetime.utcnow() - timedelta(seconds=_PM_WINDOW_SECONDS)
            recent = (PrivateMessage.query
                      .filter_by(sender_id=current_user.id)
                      .filter(PrivateMessage.created_at >= window_start)
                      .count())
            if recent >= _PM_LIMIT:
                flash(_t('messages.rate_limit',
                         'PM rate limit exceeded — max {limit} per {minutes} minutes.',
                         limit=_PM_LIMIT, minutes=_PM_WINDOW_SECONDS // 60), 'danger')
                from ..models import get_active_taglines
                return render_template('pm/compose.html', form=form, taglines=get_active_taglines())

        try:
            from ..features import word_filter as _wf
            clean_subject = _wf.apply(form.subject.data or '')
            clean_content = _wf.apply(form.content.data or '')
        except Exception:
            clean_subject = form.subject.data
            clean_content = form.content.data
        _tagline_id = request.form.get('tagline_id', type=int)
        if _tagline_id:
            from ..models import Tagline, format_tagline_append
            _tagline = Tagline.query.filter_by(id=_tagline_id, is_active=True).first()
            if _tagline:
                clean_content = clean_content + format_tagline_append(_tagline.localized_text())
        msg = PrivateMessage(
            sender_id=current_user.id,
            recipient_id=recipient.id,
            subject=clean_subject,
            body=clean_content,
        )
        db.session.add(msg)
        db.session.commit()
        web_log_activity(current_user.id, 'pm_sent',
                         details=f'to {recipient.username}: {(clean_subject or "")[:80]}')
        # All post-send side effects: notifications, achievements,
        # mention scanning. Each is best-effort — none of them must
        # ever 500 the response. The PM itself is already in the DB.
        try:
            from ..features.notify import notify, notify_mentions
            notify(recipient.id, 'pm',
                   title=f'New PM from {current_user.username}',
                   body=clean_subject or (clean_content or '')[:120],
                   target_url=url_for('pm.read', message_id=msg.id))
            notify_mentions(clean_content or '', current_user.username,
                            target_url=url_for('pm.read', message_id=msg.id))
        except Exception:
            try:
                db.session.rollback()
            except Exception:
                pass
        try:
            from ..features.achievements import check_for_user
            check_for_user(current_user)
        except Exception:
            try:
                db.session.rollback()
            except Exception:
                pass
        flash(_t('messages.sent_success', 'Message sent!'), 'success')
        return redirect(url_for('pm.sent'))

    from ..models import get_active_taglines
    return render_template('pm/compose.html', form=form, taglines=get_active_taglines())


@pm_bp.route('/<int:message_id>')
@login_required
def read(message_id):
    message = PrivateMessage.query.get_or_404(message_id)

    if not pm_visible(current_user, message):
        abort(403)

    if message.recipient_id == current_user.id and not message.read_at:
        message.read_at = datetime.utcnow()
        db.session.commit()

    # Conversation thread: all messages between these two users.
    other_id = (message.sender_id if message.sender_id != current_user.id
                else message.recipient_id)
    conversation = (PrivateMessage.query
                    .filter(db.or_(
                        db.and_(PrivateMessage.sender_id == current_user.id,
                                PrivateMessage.recipient_id == other_id,
                                PrivateMessage.is_deleted_sender.isnot(True)),
                        db.and_(PrivateMessage.sender_id == other_id,
                                PrivateMessage.recipient_id == current_user.id,
                                PrivateMessage.is_deleted_recipient.isnot(True))))
                    .order_by(PrivateMessage.created_at).all())
    other = User.query.get(other_id)
    return render_template('pm/read.html', message=message,
                           conversation=conversation, other=other)


@pm_bp.route('/<int:message_id>/markdown')
@login_required
def read_markdown(message_id):
    """Lazy JSON endpoint backing read.html's "Toggle Markdown view" --
    see echomail.py's read_markdown() for why this moved off the
    always-on render path. Same ownership check as read() above."""
    message = PrivateMessage.query.get_or_404(message_id)
    if not pm_visible(current_user, message):
        abort(403)
    from .markdown_render import render_markdown
    return jsonify({'html': str(render_markdown(message.body, remote_images=False))})


@pm_bp.route('/<int:message_id>/delete', methods=['POST'])
@login_required
def delete(message_id):
    message = PrivateMessage.query.get_or_404(message_id)

    if message.recipient_id == current_user.id:
        message.is_deleted_recipient = True
        if message.sender_id == current_user.id:   # note to self: both copies
            message.is_deleted_sender = True
        db.session.commit()
        flash(_t('messages.deleted_inbox', 'Message deleted from inbox.'), 'success')
        return redirect(url_for('pm.inbox'))
    elif message.sender_id == current_user.id:
        message.is_deleted_sender = True
        db.session.commit()
        flash(_t('messages.deleted_sent', 'Message deleted from sent.'), 'success')
        return redirect(url_for('pm.sent'))
    else:
        abort(403)
