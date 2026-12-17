# anetbbs/web/social_admin.py
"""
Sysop review queue for the auto-social-posting system
(features/social_queue.py queues rows here; this blueprint is the only
place anything actually gets posted). Nothing in features/social_queue.py
ever calls the platform clients directly -- posting only ever happens
from the approve() view below, in response to a real sysop click.

Routes:
    GET  /admin/social/            -- queue (pending first, then recent history)
    GET  /admin/social/new         -- compose a manual post (a version bump, a new feature, ...)
    POST /admin/social/new         -- queue it
    GET  /admin/social/<id>/image  -- serve the rendered PNG
    POST /admin/social/<id>/save   -- edit the caption text
    POST /admin/social/<id>/approve -- post to every configured+enabled platform
    POST /admin/social/<id>/skip   -- mark skipped, never posted
"""
import logging
import os

from flask import (Blueprint, abort, current_app, flash,
                   redirect, render_template, request, send_file, url_for)
from flask_login import login_required

from ..models import SocialPost, db
from .access_control import require_admin_or_403

# Manual-post image upload cap. Generous for a screenshot/banner, well
# short of anything that would strain the platform APIs (Bluesky caps
# images at 1MB server-side and Mastodon typically several MB, both
# handled as a normal per-platform error at approve-time either way).
MANUAL_POST_IMAGE_MAX_SIZE = 5 * 1024 * 1024

logger = logging.getLogger(__name__)
social_admin_bp = Blueprint('social_admin', __name__, url_prefix='/admin/social')


@social_admin_bp.route('/')
@login_required
def index():
    require_admin_or_403()
    pending = (SocialPost.query.filter_by(status='pending')
              .order_by(SocialPost.created_at.desc()).all())
    history = (SocialPost.query.filter(SocialPost.status != 'pending')
              .order_by(SocialPost.created_at.desc()).limit(30).all())
    configured = {
        'bluesky': bool(current_app.config.get('BLUESKY_HANDLE') and
                        current_app.config.get('BLUESKY_APP_PASSWORD')),
        'mastodon': bool(current_app.config.get('MASTODON_INSTANCE_URL') and
                         current_app.config.get('MASTODON_ACCESS_TOKEN')),
    }
    return render_template('social_admin/index.html', pending=pending,
                           history=history, configured=configured)


@social_admin_bp.route('/new', methods=['GET', 'POST'])
@login_required
def new_post():
    """Manual counterpart to the automatic high-score/milestone
    triggers -- for a version bump, a new feature, or anything else
    that isn't a detectable in-app event. Queues exactly like an
    automatic trigger: pending here until a sysop approves it."""
    require_admin_or_403()
    if request.method == 'GET':
        return render_template('social_admin/new.html')

    text = (request.form.get('text') or '').strip()
    if not text:
        flash('Post text cannot be empty.', 'danger')
        return render_template('social_admin/new.html',
                               text=text), 400

    png_bytes = None
    f = request.files.get('image')
    if f and f.filename:
        f.seek(0, os.SEEK_END)
        size = f.tell()
        f.seek(0)
        if size > MANUAL_POST_IMAGE_MAX_SIZE:
            flash(f'Image too large. Maximum size is '
                 f'{MANUAL_POST_IMAGE_MAX_SIZE // (1024 * 1024)}MB.', 'danger')
            return render_template('social_admin/new.html', text=text), 400
        try:
            from io import BytesIO
            from PIL import Image
            raw = f.read()
            img = Image.open(BytesIO(raw))
            img.verify()  # cheap corruption check before the real decode below
            img = Image.open(BytesIO(raw)).convert('RGB')
            out = BytesIO()
            img.save(out, format='PNG')
            png_bytes = out.getvalue()
        except Exception:
            flash('That file is not a readable image.', 'danger')
            return render_template('social_admin/new.html', text=text), 400

    from ..features.social_queue import queue_manual_post
    post = queue_manual_post(text, png_bytes, label='Manual post')
    if post is None:
        flash('Failed to queue post — please try again.', 'danger')
        return render_template('social_admin/new.html', text=text), 400

    flash('Queued for review below.', 'success')
    return redirect(url_for('social_admin.index'))


@social_admin_bp.route('/<int:post_id>/image')
@login_required
def image(post_id):
    require_admin_or_403()
    post = SocialPost.query.get_or_404(post_id)
    if not post.image_path or not os.path.isfile(post.image_path):
        abort(404)
    return send_file(post.image_path, mimetype='image/png')


@social_admin_bp.route('/<int:post_id>/save', methods=['POST'])
@login_required
def save(post_id):
    require_admin_or_403()
    post = SocialPost.query.get_or_404(post_id)
    if post.status != 'pending':
        abort(400)
    text = (request.form.get('text') or '').strip()
    if not text:
        flash('Post text cannot be empty.', 'danger')
        return redirect(url_for('social_admin.index'))
    post.text = text
    db.session.commit()
    flash('Saved.', 'success')
    return redirect(url_for('social_admin.index'))


@social_admin_bp.route('/<int:post_id>/skip', methods=['POST'])
@login_required
def skip(post_id):
    require_admin_or_403()
    post = SocialPost.query.get_or_404(post_id)
    if post.status == 'pending':
        post.status = 'skipped'
        db.session.commit()
        _remove_post_image(post)
    return redirect(url_for('social_admin.index'))


def _remove_post_image(post):
    """Best-effort delete of the rendered PNG once a post reaches a
    terminal state (skipped, posted, or failed) and will never be
    approve()'d again -- image_path is left set on the row (the
    /<id>/image route already 404s gracefully on a missing file), this
    just stops the file itself from accumulating on disk forever.
    Confirmed live: 25 orphaned PNGs found in data/social_posts/ with
    no matching pending row before this fix existed."""
    if not post.image_path:
        return
    try:
        os.remove(post.image_path)
    except OSError as exc:
        logger.warning('social_admin: could not remove image %s: %s', post.image_path, exc)


@social_admin_bp.route('/<int:post_id>/approve', methods=['POST'])
@login_required
def approve(post_id):
    """Post to every platform with credentials configured. Runs
    synchronously -- the sysop clicking this button is deliberately
    the trigger for the real, external, irreversible action, so they
    see the result (success + link, or a clear error) right away."""
    require_admin_or_403()
    post = SocialPost.query.get_or_404(post_id)
    if post.status != 'pending':
        abort(400)

    from ..core.site_admin import publish_social_post, SiteAdminError
    try:
        any_success, results = publish_social_post(post, current_app.config)
    except SiteAdminError as exc:
        flash(str(exc), 'danger')
        return redirect(url_for('social_admin.index'))

    if any_success:
        flash('Posted: ' + ', '.join(f'{k}: {v}' for k, v in results.items()), 'success')
    else:
        flash('All platforms failed: ' + ', '.join(f'{k}: {v}' for k, v in results.items()),
             'danger')
    return redirect(url_for('social_admin.index'))
