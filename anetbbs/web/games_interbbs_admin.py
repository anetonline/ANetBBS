"""Admin UI for InterBBS Game Score Sharing.

Routes:
    GET   /admin/games-interbbs/            — status + settings
    POST  /admin/games-interbbs/settings    — InterBBS sharing on/off + network
"""
from __future__ import annotations


from flask import (Blueprint, current_app, flash, redirect,
                   render_template, request, url_for)
from flask_login import login_required

from ..models import GameScore, EchomailNetwork

games_interbbs_admin_bp = Blueprint(
    'games_interbbs_admin', __name__, url_prefix='/admin/games-interbbs')

PER_PAGE = 30


from .access_control import require_admin_or_403 as _admin_required


def _env_path():
    from .env_file import env_path
    return env_path()


@games_interbbs_admin_bp.route('/')
@login_required
def index():
    _admin_required()
    page = request.args.get('page', 1, type=int)
    pagination = (GameScore.query.filter(GameScore.origin_bbs.isnot(None))
                  .order_by(GameScore.achieved_at.desc())
                  .paginate(page=page, per_page=PER_PAGE, error_out=False))
    return render_template('admin/games_interbbs.html',
                           pagination=pagination,
                           interbbs_enabled=current_app.config.get('GAMES_INTERBBS_ENABLED', False),
                           interbbs_network_id=current_app.config.get('GAMES_INTERBBS_NETWORK_ID'),
                           # BinkP only -- see wall_admin.py's identical
                           # filter for why (QWK areas are numeric
                           # conferences, not symbolic tags).
                           networks=EchomailNetwork.query.filter_by(
                               is_active=True, network_type='binkp'
                           ).order_by(EchomailNetwork.name).all())


@games_interbbs_admin_bp.route('/settings', methods=['POST'])
@login_required
def settings():
    _admin_required()
    from ..core import games_ops
    interbbs_enabled = request.form.get('interbbs_enabled') == 'on'
    try:
        warning = games_ops.save_scores_settings(
            current_app, interbbs_enabled, request.form.get('interbbs_network_id'),
            env_path=_env_path())
    except games_ops.GamesOpError as e:
        flash(str(e), 'danger')
        return redirect(url_for('.index'))
    except Exception as e:
        flash(f'Settings updated in memory but could not save to .env: {e}', 'warning')
        return redirect(url_for('.index'))
    if warning:
        flash(warning, 'warning')
        return redirect(url_for('.index'))
    if interbbs_enabled:
        flash('Game score InterBBS sharing enabled. Casino starting balances '
              'have been reset to the shared standard values.', 'success')
    else:
        flash('Game score InterBBS sharing disabled.', 'success')
    return redirect(url_for('.index'))

