"""Admin UI for Last Callers.

Routes:
    GET   /admin/lastcallers/            — list recent callers (paginated)
    POST  /admin/lastcallers/settings    — InterBBS sharing on/off + network
"""
from __future__ import annotations

import os

from flask import (Blueprint, current_app, flash, redirect,
                   render_template, request, url_for)
from flask_login import login_required

from ..models import CallerLog, EchomailNetwork, User

lastcallers_admin_bp = Blueprint('lastcallers_admin', __name__, url_prefix='/admin/lastcallers')

PER_PAGE = 30


from .access_control import require_admin_or_403 as _admin_required


def _env_path():
    return os.path.abspath(os.path.join(
        os.path.dirname(os.path.dirname(os.path.abspath(__file__))), '..', '.env'))


@lastcallers_admin_bp.route('/')
@login_required
def index():
    _admin_required()
    page = request.args.get('page', 1, type=int)
    pagination = CallerLog.query.order_by(CallerLog.started_at.desc()).paginate(
        page=page, per_page=PER_PAGE, error_out=False)
    return render_template('admin/lastcallers.html',
                           pagination=pagination,
                           interbbs_enabled=current_app.config.get('LASTCALLERS_INTERBBS_ENABLED', False),
                           interbbs_network_id=current_app.config.get('LASTCALLERS_INTERBBS_NETWORK_ID'),
                           hide_sysop=current_app.config.get('LASTCALLERS_HIDE_SYSOP', False),
                           display_count=current_app.config.get('LASTCALLERS_DISPLAY_COUNT', 20),
                           hidden_accounts=User.query.filter(
                               User.hide_from_last_callers.is_(True)
                           ).order_by(User.username).all(),
                           # BinkP only -- see wall_admin.py's identical
                           # filter for why (QWK areas are numeric
                           # conferences, not symbolic tags).
                           networks=EchomailNetwork.query.filter_by(
                               is_active=True, network_type='binkp'
                           ).order_by(EchomailNetwork.name).all())


@lastcallers_admin_bp.route('/settings', methods=['POST'])
@login_required
def settings():
    _admin_required()
    from ..core import games_ops
    interbbs_enabled = request.form.get('interbbs_enabled') == 'on'
    hide_sysop = request.form.get('hide_sysop') == 'on'
    try:
        warning = games_ops.save_lastcallers_settings(
            current_app, interbbs_enabled, request.form.get('interbbs_network_id'),
            hide_sysop, request.form.get('display_count', type=int) or 20,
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
    flash(f'Last Callers InterBBS sharing {"enabled" if interbbs_enabled else "disabled"}. '
          f'Sysop logins are {"hidden from" if hide_sysop else "shown in"} the Last Callers displays.',
          'success')
    return redirect(url_for('.index'))

