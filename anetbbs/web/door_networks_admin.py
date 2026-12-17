# anetbbs/web/door_networks_admin.py
"""Admin UI for door-network federation (Phase 4 of the door-games
roadmap, 2026-10-20): shared multi-BBS door catalogs a sysop can join
instead of hosting every door locally.

Only DoorParty is wired up with a real connection mechanism here --
confirmed directly from its own setup docs (see
anetbbs/features/doorparty_import.py's module docstring). BBSLink and
CombatNet are real, confirmed-to-exist networks (ENiGMA 1/2 ships
modules for both) but their wire-level connection mechanism was NOT
confirmed this session -- ENiGMA's own docs page lists the credential
KEYS each needs (BBSLink: sysCode/authCode/schemeCode; CombatNet:
bbsTag/password) but not how a session is actually brokered, and that
detail is gated behind each service's own sysop registration. Building
a credentials-only admin page for two services with nothing real to
connect them to yet would be dead weight -- deliberately NOT built
until that research gate clears (either real ENiGMA module source, or
Jerry's own registration + whatever connection instructions the
service provides).

Routes:
    GET   /admin/door-networks/              — DoorParty settings + game list
    POST  /admin/door-networks/doorparty/settings
    POST  /admin/door-networks/doorparty/add-game
    POST  /admin/door-networks/doorparty/game/<id>/delete
"""

from flask import (Blueprint, current_app, flash, redirect,
                   render_template, request, url_for)
from flask_login import login_required

from ..models import db, Game
from .access_control import require_admin_or_403 as _admin_required

door_networks_admin_bp = Blueprint(
    'door_networks_admin', __name__, url_prefix='/admin/door-networks')


def _env_path():
    from .env_file import env_path
    return env_path()


@door_networks_admin_bp.route('/')
@login_required
def index():
    _admin_required()
    games = (Game.query.filter_by(game_type='door_rlogin')
            .filter(Game.slug.like('doorparty-%'))
            .order_by(Game.sort_order, Game.name).all())
    return render_template(
        'admin/door_networks.html',
        games=games,
        local_port=current_app.config.get('DOORPARTY_LOCAL_PORT', ''),
        bbs_tag=current_app.config.get('DOORPARTY_BBS_TAG', ''),
        shared_secret=current_app.config.get('DOORPARTY_SHARED_SECRET', ''),
        configured=bool(current_app.config.get('DOORPARTY_LOCAL_PORT')
                       and current_app.config.get('DOORPARTY_BBS_TAG')
                       and current_app.config.get('DOORPARTY_SHARED_SECRET')))


@door_networks_admin_bp.route('/doorparty/settings', methods=['POST'])
@login_required
def doorparty_settings():
    _admin_required()
    from ..core import games_ops
    try:
        games_ops.save_doorparty_settings(
            current_app, request.form.get('local_port'), request.form.get('bbs_tag'),
            request.form.get('shared_secret'), env_path=_env_path())
    except games_ops.GamesOpError as e:
        flash(str(e), 'danger')
        return redirect(url_for('.index'))
    except Exception as e:
        flash(f'Settings updated in memory but could not save to .env: {e}', 'warning')
        return redirect(url_for('.index'))
    flash('DoorParty connection settings saved.', 'success')
    return redirect(url_for('.index'))


@door_networks_admin_bp.route('/doorparty/add-game', methods=['POST'])
@login_required
def doorparty_add_game():
    _admin_required()
    from ..core import games_ops
    try:
        game = games_ops.add_doorparty_game(current_app, request.form.get('name'),
                                            request.form.get('door_code'))
    except games_ops.GamesOpError as e:
        flash(str(e), 'danger')
        return redirect(url_for('.index'))
    flash(f'Added "{game.name}" via DoorParty.', 'success')
    return redirect(url_for('.index'))


@door_networks_admin_bp.route('/doorparty/game/<int:game_id>/delete', methods=['POST'])
@login_required
def doorparty_delete_game(game_id):
    _admin_required()
    game = Game.query.filter_by(id=game_id).filter(
        Game.slug.like('doorparty-%')).first_or_404()
    name = game.name
    db.session.delete(game)
    db.session.commit()
    flash(f'"{name}" removed.', 'success')
    return redirect(url_for('.index'))
