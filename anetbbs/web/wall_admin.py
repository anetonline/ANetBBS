"""Admin UI for the Graffiti Wall.

Routes:
    GET   /admin/wall/                  — list posts (paginated)
    POST  /admin/wall/<id>/delete       — soft-delete a post
    POST  /admin/wall/clear             — soft-delete ALL posts
"""
from __future__ import annotations


from flask import (Blueprint, current_app, flash, redirect,
                   render_template, request, url_for)
from flask_login import login_required

from ..models import db, WallPost, EchomailNetwork
from ..features.wall import WALL_SCHEMES, WALL_SCHEME_LABELS

wall_admin_bp = Blueprint('wall_admin', __name__, url_prefix='/admin/wall')

PER_PAGE = 30


from .access_control import require_admin_or_403 as _admin_required


def _env_path():
    from .env_file import env_path
    return env_path()


@wall_admin_bp.route('/')
@login_required
def index():
    _admin_required()
    page = request.args.get('page', 1, type=int)
    show_deleted = request.args.get('deleted', '0') == '1'
    q = WallPost.query
    if not show_deleted:
        q = q.filter_by(is_deleted=False)
    pagination = q.order_by(WallPost.created_at.desc()).paginate(
        page=page, per_page=PER_PAGE, error_out=False)
    current_scheme = current_app.config.get('WALL_COLOR_SCHEME', 'cyan')
    return render_template('admin/wall.html',
                           pagination=pagination,
                           show_deleted=show_deleted,
                           current_scheme=current_scheme,
                           schemes=WALL_SCHEME_LABELS,
                           interbbs_enabled=current_app.config.get('WALL_INTERBBS_ENABLED', False),
                           interbbs_network_id=current_app.config.get('WALL_INTERBBS_NETWORK_ID'),
                           # BinkP only -- QWK areas are identified by
                           # numeric conference number end to end (see
                           # qwk.py/qwk_hub_ftp.py), so a symbolic tag
                           # like ANET_WALL can never actually receive
                           # real QWK traffic no matter how the EchoArea
                           # row is created. Offering a QWK network here
                           # would silently never work.
                           networks=EchomailNetwork.query.filter_by(
                               is_active=True, network_type='binkp'
                           ).order_by(EchomailNetwork.name).all())


@wall_admin_bp.route('/settings', methods=['POST'])
@login_required
def settings():
    _admin_required()
    from ..core import games_ops
    scheme = request.form.get('color_scheme', 'cyan')
    if scheme not in WALL_SCHEMES:
        scheme = 'cyan'
    interbbs_enabled = request.form.get('interbbs_enabled') == 'on'
    try:
        warning = games_ops.save_wall_settings(
            current_app, scheme, interbbs_enabled,
            request.form.get('interbbs_network_id'), env_path=_env_path())
    except games_ops.GamesOpError as e:
        flash(str(e), 'danger')
        return redirect(url_for('.index'))
    except Exception as e:
        flash(f'Settings updated in memory but could not save to .env: {e}', 'warning')
        return redirect(url_for('.index'))
    if warning:
        flash(warning, 'warning')
        return redirect(url_for('.index'))
    flash(f'Wall settings saved (color: "{WALL_SCHEME_LABELS.get(scheme, scheme)}", '
          f'InterBBS: {"on" if interbbs_enabled else "off"}).', 'success')
    return redirect(url_for('.index'))




@wall_admin_bp.route('/<int:post_id>/delete', methods=['POST'])
@login_required
def delete(post_id):
    _admin_required()
    post = WallPost.query.get_or_404(post_id)
    post.is_deleted = True
    db.session.commit()
    flash(f'Wall post #{post_id} deleted.', 'success')
    return redirect(url_for('.index'))


@wall_admin_bp.route('/restore/<int:post_id>', methods=['POST'])
@login_required
def restore(post_id):
    _admin_required()
    post = WallPost.query.get_or_404(post_id)
    post.is_deleted = False
    db.session.commit()
    flash(f'Wall post #{post_id} restored.', 'success')
    return redirect(url_for('.index', deleted=1))


@wall_admin_bp.route('/clear', methods=['POST'])
@login_required
def clear_all():
    _admin_required()
    count = WallPost.query.filter_by(is_deleted=False).update({'is_deleted': True})
    db.session.commit()
    flash(f'Cleared {count} wall posts.', 'warning')
    return redirect(url_for('.index'))
