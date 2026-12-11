# anetbbs/web/games_admin.py
"""
Admin Games blueprint — manage the ANetBBS Game Center.
"""
import logging
import os as _os
from datetime import datetime

from flask import (Blueprint, render_template, redirect, url_for,
                   flash, current_app, request, jsonify)
from flask_login import login_required
from flask_wtf import FlaskForm
from wtforms import (StringField, TextAreaField, SelectField, IntegerField,
                     BooleanField, SubmitField)
from wtforms.validators import DataRequired, Length, Optional, NumberRange, Regexp

from sqlalchemy.exc import IntegrityError

from ..models import db, Game, GameSession, GameCategory

logger = logging.getLogger(__name__)

games_admin_bp = Blueprint('games_admin', __name__, url_prefix='/admin/games')

from .access_control import require_admin as _admin_required


# ---------------------------------------------------------------------------
# Forms
# ---------------------------------------------------------------------------

class GameCategoryForm(FlaskForm):
    """Add/Edit game category form."""
    name = StringField('Category Name', validators=[DataRequired(), Length(max=80)])
    slug = StringField('Slug (URL-safe)', validators=[
        DataRequired(), Length(max=80),
        Regexp(r'^[A-Za-z0-9_-]+$',
               message='Slug may only contain letters, numbers, hyphens, and underscores.')])
    sort_order = IntegerField('Sort Order', validators=[Optional()], default=0)
    as_submenu = BooleanField(
        'Show as a submenu section (instead of listing games inline)',
        default=False)
    submit = SubmitField('Save Category')


def _category_choices():
    """Load category choices from DB, falling back to a sensible default."""
    try:
        cats = GameCategory.query.order_by(GameCategory.sort_order, GameCategory.name).all()
        if cats:
            return [(c.slug, c.name) for c in cats]
    except Exception:
        pass
    return [('other', 'Other')]


def _msgbase_area_choices():
    """Real EchoArea rows for the InterBBS score-sharing dropdown --
    0 means "off" (Game.msgbase_area_id stays NULL). Flat list, used
    only for form validation (coerce=int against a real id); the
    template renders the actual <select> itself, grouped by network
    via _msgbase_area_groups() below -- see that function's own
    docstring for why a flat list isn't good enough on its own."""
    from ..models import EchoArea
    choices = [(0, '— None —')]
    try:
        areas = EchoArea.query.order_by(EchoArea.name).all()
        choices += [(a.id, f'[{a.network.name}] {a.name}') for a in areas]
    except Exception:
        pass
    return choices


def _msgbase_area_groups():
    """Real EchoArea rows grouped by network, for a real <optgroup>-
    per-network <select> in the template. Real gap Jerry hit live: a
    flat alphabetical-by-area-name list buries DOVE-Net's one
    "Synchronet Data" area among dozens of unrelated FidoNet areas --
    grouping by network at least gets a sysop to the right network's
    areas immediately instead of scanning the whole list."""
    from ..models import EchoArea, EchomailNetwork
    groups = []
    try:
        networks = EchomailNetwork.query.order_by(EchomailNetwork.name).all()
        for net in networks:
            areas = (EchoArea.query.filter_by(network_id=net.id)
                     .order_by(EchoArea.name).all())
            if areas:
                groups.append((net.name, [(a.id, a.name) for a in areas]))
    except Exception:
        pass
    return groups


class GameForm(FlaskForm):
    """Add/Edit game form."""
    name = StringField('Name', validators=[DataRequired(), Length(max=100)])
    slug = StringField('Slug (URL-safe)', validators=[
        DataRequired(), Length(max=100),
        Regexp(r'^[A-Za-z0-9_-]+$',
               message='Slug may only contain letters, numbers, hyphens, and underscores.')])
    description = TextAreaField('Description', validators=[Optional()])
    category = SelectField('Category', choices=[], default='other', validate_choice=False)
    min_access_level = IntegerField(
        'Min Access Level',
        validators=[Optional(), NumberRange(min=0, max=255)],
        default=0,
    )
    game_type = SelectField('Game Type', choices=[
        ('builtin_web', 'Built-in Web Game'),
        ('door_dos_browser', 'In-Browser DOS Game (js-dos)'),
        ('door_dos', 'DOS Door Game (DOSBox)'),
        ('door_dosemu', 'DOS Door Game (dosemu2, Linux only)'),
        ('door_mystic', 'Mystic BBS Python Game'),
        ('door_mystic_mps', 'Mystic BBS Pascal Script (.mps)'),
        ('door_native', 'Native/Script Door Game'),
        ('door_synchronet', 'Synchronet JS Game'),
        ('door_rlogin', 'A-Net Game Server (rlogin)'),
        ('door_telnet', 'Telnet Door Server (TWGS, etc.)'),
        ('builtin_python', 'Built-in Python Game (in-process, e.g. ANetCRAFT)'),
    ], validators=[DataRequired()])
    icon = StringField('Bootstrap Icon Class', validators=[Optional(), Length(max=50)])
    max_nodes = IntegerField('Max Simultaneous Players',
                             validators=[NumberRange(min=1, max=100)], default=1)
    sort_order = IntegerField('Sort Order', validators=[Optional()], default=0)
    is_active = BooleanField('Active', default=True)
    is_multiplayer = BooleanField('Multiplayer', default=False)
    web_enabled = BooleanField('Web enabled', default=True)
    terminal_enabled = BooleanField('Terminal enabled', default=True)
    guest_playable = BooleanField(
        'Playable without an account (no-login guest demo)', default=False,
        description=('Only turn this on for a game with no server-side '
                     'per-user state -- not one using the wallet/casino '
                     'system or a persistent per-account save. Score '
                     'submission still requires a real login either way.'))
    share_scores_interbbs = BooleanField(
        'Share high scores via InterBBS score sharing', default=True)

    # Door game fields
    executable_path = StringField('Executable Path', validators=[Optional(), Length(max=500)])
    working_directory = StringField('Working Directory', validators=[Optional(), Length(max=500)])
    command_line_args = StringField('Command Line Args', validators=[Optional(), Length(max=500)])
    rlogin_bbs_tag = StringField('BBS Tag', validators=[Optional(), Length(max=20)])
    drop_file_type = SelectField('Drop File Type', choices=[
        ('none', 'None'),
        ('door.sys', 'DOOR.SYS (TW2002/LORD convention)'),
        ('door.sys.gap', 'DOOR.SYS (GAP convention -- try this if a door says "no time left")'),
        ('dorinfo', 'DORINFO1.DEF'),
        ('door32.sys', 'DOOR32.SYS'),
        ('chain.txt', 'CHAIN.TXT'),
        ('sfdoors.dat', 'SFDOORS.DAT'),
        ('bbsdev.drp', 'BBSDEV.DRP'),
    ], default='none', validators=[Optional()], validate_choice=False)
    drop_file_path = StringField('Drop File Path', validators=[Optional(), Length(max=500)])
    use_dosbox = BooleanField('Use DOSBox/dosemu2', default=False)
    needs_fossil_driver = BooleanField('Requires FOSSIL Driver (BNU.COM / X00.COM)', default=False)
    idle_timeout_enabled = BooleanField(
        'Auto-abort on inactivity', default=True,
        description=(
            "On by default -- most doors should be auto-aborted after "
            "a stretch of zero activity, so an abandoned session doesn't "
            "tie up a node forever. Turn OFF for chat-type doors (MRC "
            "clients, IRC bridges, etc.) where sitting idle reading is "
            "the entire point, not a hang."))

    # Mystic Python
    mystic_script_path = StringField('Mystic Script Path (.mpy)', validators=[Optional(), Length(max=500)])

    # Synchronet JS
    synchronet_script_path = StringField('Synchronet Script Path (.js)', validators=[Optional(), Length(max=500)])
    synchronet_exec_dir = StringField('Synchronet Exec Dir', validators=[Optional(), Length(max=500)])
    # InterBBS score-sharing (e.g. Minesweeper's real "syncdata" MsgBase
    # feature) -- optional, only meaningful for door_synchronet games
    # that actually call new MsgBase(...). Choices populated at request
    # time from real EchoArea rows (same pattern as EchoAreaForm.network_id
    # in echomail_admin.py), not a fixed list -- validate_choice=False
    # so a game whose configured area was since deleted doesn't hard-fail
    # form validation, it just shows as unset.
    msgbase_area_id = SelectField('InterBBS Score-Sharing Area', coerce=int,
                                  validators=[Optional()], validate_choice=False)

    # Web game
    web_game_module = StringField('Web Game Module Name', validators=[Optional(), Length(max=100)])
    web_game_url = StringField('Web Game URL', validators=[Optional(), Length(max=500)])

    submit = SubmitField('Save Game')


# ---------------------------------------------------------------------------
# Routes
# ---------------------------------------------------------------------------

@games_admin_bp.route('/')
@login_required
@_admin_required
def dashboard():
    total_games = Game.query.count()
    active_sessions = GameSession.query.filter_by(status='active').count()
    total_plays = db.session.query(db.func.sum(Game.play_count)).scalar() or 0
    top_games = (Game.query
                 .filter_by(is_active=True)
                 .order_by(Game.play_count.desc())
                 .limit(5).all())
    recent_sessions = (GameSession.query
                       .order_by(GameSession.started_at.desc())
                       .limit(10).all())
    return render_template(
        'games/admin/dashboard.html',
        total_games=total_games,
        active_sessions=active_sessions,
        total_plays=total_plays,
        top_games=top_games,
        recent_sessions=recent_sessions,
    )


@games_admin_bp.route('/list')
@login_required
@_admin_required
def list_games():
    games = Game.query.order_by(Game.sort_order, Game.name).all()
    categories = GameCategory.query.order_by(GameCategory.sort_order, GameCategory.name).all()
    grouped = {}
    for g in games:
        grouped.setdefault(g.category or 'other', []).append(g)
    cat_names = {c.slug: c.name for c in categories}
    cat_as_submenu = {c.slug: bool(c.as_submenu) for c in categories}
    # Preserve first-seen order of categories as they appear among the
    # already sort_order-ordered games, same convention
    # features/games.py's terminal menu uses, so the admin list visually
    # matches what a user actually sees.
    cat_order = []
    seen = set()
    for g in games:
        slug = g.category or 'other'
        if slug not in seen:
            seen.add(slug)
            cat_order.append(slug)
    return render_template('games/admin/list.html', games=games,
                           grouped=grouped, cat_names=cat_names,
                           cat_as_submenu=cat_as_submenu, cat_order=cat_order)


@games_admin_bp.route('/reorder', methods=['POST'])
@login_required
@_admin_required
def reorder_games():
    """Bulk reorder, posted by the admin list page's drag-and-drop UI --
    a JSON body `{"order": [game_id, game_id, ...]}` in the new desired
    order. Only touches games actually present in `order`; any other
    game's sort_order is left alone (a drag-and-drop reorder within one
    category shouldn't renumber a different category's games).

    For a non-submenu category's games (or a game with no category),
    writes back GAPPED sort_order values (10, 20, 30, ...), not
    consecutive ones, specifically so a sysop can insert a new door
    later (sort_order=15) between two existing ones without renumbering
    anything else -- the exact same prevention this whole fix is about.

    Real bug found alongside the identical one in renumber_games():
    games inside an as_submenu=True category's own submenu used to get
    this same gapped treatment unconditionally, contradicting
    resolve_sort_order_collisions()'s (features/games.py) every-boot
    policy of a clean 1/2/3/... run for exactly those games -- nothing
    hardcodes a submenu game's number into ANSI art the way a top-level
    one can be, so there's no reason to preserve gaps there. Grouped by
    category (not a single flat pass) so a mixed drag -- unlikely, but
    not assumed away -- still applies the right scheme to each game."""
    payload = request.get_json(silent=True) or {}
    try:
        order = [int(gid) for gid in (payload.get('order') or [])]
    except (TypeError, ValueError):
        return jsonify({'ok': False, 'error': 'invalid order payload'}), 400
    if not order:
        return jsonify({'ok': False, 'error': 'empty order'}), 400
    games_by_id = {g.id: g for g in Game.query.filter(Game.id.in_(order)).all()}
    submenu_cat_slugs = {c.slug for c in GameCategory.query.filter_by(as_submenu=True).all()}
    groups = {}
    for gid in order:
        g = games_by_id.get(gid)
        if g is None:
            continue
        groups.setdefault(g.category or 'other', []).append(g)
    for cat_slug, cat_games in groups.items():
        if cat_slug in submenu_cat_slugs:
            for i, g in enumerate(cat_games, start=1):
                g.sort_order = i
        else:
            for i, g in enumerate(cat_games, start=1):
                g.sort_order = i * 10
    db.session.commit()
    return jsonify({'ok': True})


@games_admin_bp.route('/categories/reorder', methods=['POST'])
@login_required
@_admin_required
def reorder_categories():
    """Bulk reorder, posted by the admin categories page's drag-and-drop
    UI, scoped to GameCategory.sort_order.

    Real bug found live: this used to assign a sequential run to EVERY
    dragged category, submenu or not -- but an as_submenu=False
    (inline) category's own sort_order is never read for anything in
    the terminal door menu (features/games.py's top_level_order
    construction only reads it for as_submenu=True stand-ins; an
    inline category's position there is driven entirely by its own
    GAMES' sort_order instead). Mixing inline categories into this same
    sequential run just "steals" numbers from the submenu categories
    that actually show/compete for a typed number, producing a
    confusing, gap-riddled sequence for exactly the entries a sysop is
    looking at. Fixed: only as_submenu=True categories that currently
    show a numbered line at all (at least one visible active game --
    an empty category would otherwise waste a number the same way an
    inline one used to) consume a slot in the sequence.

    Real live feedback across several rounds ("numbers should start at
    1"): unlike games (whose own numbers can be hardcoded into a
    sysop's hand-drawn ANSI door-menu art -- see renumber_games()'s own
    docstring for why THAT stays gapped), a category's number is just a
    short navigational list label, so this assigns a plain 1, 2, 3, ...
    run -- matches resolve_sort_order_collisions()'s own automatic
    every-boot resequencing of categories, which this endpoint gives
    the sysop an immediate way to trigger without waiting for a
    restart."""
    payload = request.get_json(silent=True) or {}
    try:
        order = [int(cid) for cid in (payload.get('order') or [])]
    except (TypeError, ValueError):
        return jsonify({'ok': False, 'error': 'invalid order payload'}), 400
    if not order:
        return jsonify({'ok': False, 'error': 'empty order'}), 400
    cats_by_id = {c.id: c for c in GameCategory.query.filter(GameCategory.id.in_(order)).all()}
    active_cat_slugs = {g.category for g in Game.query.filter_by(is_active=True).all()}
    next_num = 0
    for cid in order:
        c = cats_by_id.get(cid)
        if c is None or not c.as_submenu or c.slug not in active_cat_slugs:
            continue
        next_num += 1
        c.sort_order = next_num
    db.session.commit()
    return jsonify({'ok': True})


@games_admin_bp.route('/renumber', methods=['POST'])
@login_required
@_admin_required
def renumber_games():
    """One-click clean renumber for ALL games (or, with a `category`
    form field, just one category's games -- real bug reported live: a
    bulk-imported network category (17 games, all left at the
    Game.sort_order column's own default of 0) showed EVERY entry as
    "0." in its submenu and only the first was actually reachable by
    number at all, "first claimant wins" on the rest -- a sysop fixing
    just that one category shouldn't have every OTHER category's
    carefully-set custom numbers reshuffled along with it), in their
    current effective order (Game.sort_order, Game.name -- the same
    ordering every other query in this codebase already uses).

    Real bug reported live: this used to assign a GAPPED 10/20/30/...
    sequence unconditionally, even for games inside an as_submenu=True
    category -- directly contradicting resolve_sort_order_collisions()'s
    own every-boot policy (features/games.py), which gives submenu
    games a clean 1/2/3/... run since, unlike top-level/inline games,
    nothing hardcodes a submenu game's number into ANSI art. A sysop
    editing a submenu game's number to 1 and clicking this button saw
    it immediately jump back to 10 -- this button must match the same
    split resolve_sort_order_collisions() already enforces at boot,
    not reintroduce the gap the next time a sysop clicks it."""
    category = (request.form.get('category') or '').strip()
    submenu_cat_slugs = {c.slug for c in GameCategory.query.filter_by(as_submenu=True).all()}
    q = Game.query
    if category:
        q = q.filter_by(category=category)
    games = q.order_by(Game.sort_order, Game.name).all()

    if category:
        groups = {category: games}
    else:
        groups = {}
        for g in games:
            groups.setdefault(g.category or 'other', []).append(g)

    for cat_slug, cat_games in groups.items():
        if cat_slug in submenu_cat_slugs:
            for i, g in enumerate(cat_games, start=1):
                g.sort_order = i
        else:
            for i, g in enumerate(cat_games, start=1):
                g.sort_order = i * 10
    db.session.commit()
    scope = f'"{category}"' if category else 'all'
    scheme = ('a clean 1/2/3/...' if category and category in submenu_cat_slugs
              else 'a clean 10/20/30/...')
    flash(f'Renumbered {len(games)} game(s) in {scope} to {scheme} sequence.', 'success')
    return redirect(url_for('games_admin.list_games'))


@games_admin_bp.route('/categories/renumber', methods=['POST'])
@login_required
@_admin_required
def renumber_categories():
    """Same clean-renumber convenience as renumber_games(), scoped to
    GameCategory.sort_order -- which matters because an as_submenu=True
    category's own sort_order is what's actually DISPLAYED as its menu
    number at the top level (see features/games.py), sharing that same
    number space with ordinary (non-submenu) games.

    Only as_submenu=True categories that currently show a numbered line
    at all (at least one visible active game) are actually renumbered
    -- an inline or empty category's own sort_order is never read for
    anything in the terminal menu (see reorder_categories()'s own
    docstring for the full reasoning), so including it here would just
    burn a number out of the sequence that matters for no visible
    effect. Assigns a plain 1, 2, 3, ... run, not a gapped one -- see
    reorder_categories()'s own docstring for why categories don't need
    gaps the way games' own hardcoded-into-ANSI-art numbers do."""
    active_cat_slugs = {g.category for g in Game.query.filter_by(is_active=True).all()}
    cats = [c for c in GameCategory.query.filter_by(as_submenu=True)
            .order_by(GameCategory.sort_order, GameCategory.name).all()
            if c.slug in active_cat_slugs]
    for i, c in enumerate(cats, start=1):
        c.sort_order = i
    db.session.commit()
    flash(f'Renumbered {len(cats)} submenu categor{"y" if len(cats) == 1 else "ies"}.', 'success')
    return redirect(url_for('games_admin.list_categories'))


def _sort_order_collision_warning(game):
    """Returns a warning string if `game`'s sort_order collides with
    another entry that would show the SAME displayed menu number in
    features/games.py's terminal door menu -- None if clear. This
    mirrors that module's actual numbering domains precisely:

    - A game inside an as_submenu=True category only ever competes with
      OTHER games in that same category (that category's own internal
      submenu page uses each game's sort_order as its number).
    - A game NOT in an as_submenu category appears in the top-level
      list, which also shows every as_submenu category's own
      GameCategory.sort_order as that category's stand-in entry -- so
      it competes with both other top-level games AND every submenu
      category's sort_order.

    Call this AFTER the game has been committed (so `game.id` is
    populated) -- it's advisory only (flash a warning), never blocks
    the save, matching this codebase's existing fail-open admin-UX
    conventions elsewhere in this same file."""
    cat = GameCategory.query.filter_by(slug=game.category).first()
    if cat is not None and cat.as_submenu:
        dupe = (Game.query
                .filter(Game.category == game.category,
                        Game.sort_order == game.sort_order,
                        Game.id != game.id,
                        Game.is_active.is_(True))
                .first())
        if dupe:
            return (f'Sort Order {game.sort_order} is already used by '
                    f'"{dupe.name}" in this category -- one of them '
                    f"won't be reachable by its number until this is fixed.")
        return None

    submenu_cat_slugs = [c.slug for c in
                        GameCategory.query.filter_by(as_submenu=True).all()]
    dupe = (Game.query
            .filter(Game.sort_order == game.sort_order,
                    Game.id != game.id,
                    Game.is_active.is_(True),
                    ~Game.category.in_(submenu_cat_slugs or ['']))
            .first())
    if dupe:
        return (f'Sort Order {game.sort_order} is already used by '
                f'"{dupe.name}" -- one of them won\'t be reachable by '
                f'its number until this is fixed.')
    dupe_cat = (GameCategory.query
                .filter_by(as_submenu=True, sort_order=game.sort_order)
                .first())
    if dupe_cat:
        return (f'Sort Order {game.sort_order} is already used by the '
                f'"{dupe_cat.name}" category section -- one of them '
                f"won't be reachable by its number until this is fixed.")
    return None


def _label_windows_game_types(form):
    """On a Windows host, mark the door types that can't launch there."""
    if _os.name != 'nt':
        return
    from anetbbs.games.door_runner import WINDOWS_NOT_YET_DOOR_TYPES
    form.game_type.choices = [
        (value, f'{label} (not on Windows yet)' if value in WINDOWS_NOT_YET_DOOR_TYPES else label)
        for value, label in form.game_type.choices]


@games_admin_bp.route('/add', methods=['GET', 'POST'])
@login_required
@_admin_required
def add_game():
    form = GameForm()
    form.category.choices = _category_choices()
    form.msgbase_area_id.choices = _msgbase_area_choices()
    _label_windows_game_types(form)
    if form.validate_on_submit():
        game = Game()
        _populate_game(game, form)
        db.session.add(game)
        try:
            db.session.commit()
        except IntegrityError:
            # Most likely cause: the auto-filled slug collides with an
            # existing game (e.g. typing "Minesweeper" auto-slugs to
            # "minesweeper", which the built-in browser minigame already
            # owns -- the real Synchronet door needs a different slug
            # like "sbbs-minesweeper"). Roll back and let the sysop pick
            # a different slug instead of a raw 500.
            db.session.rollback()
            flash(f'Could not add game -- the slug "{form.slug.data}" is already in use. '
                 f'Pick a different slug and try again.', 'danger')
            return render_template('games/admin/form.html', form=form, game=None, msgbase_area_groups=_msgbase_area_groups(), host_is_windows=(_os.name == 'nt'))
        flash(f'Game "{game.name}" added successfully.', 'success')
        warning = _sort_order_collision_warning(game)
        if warning:
            flash(warning, 'warning')
        return redirect(url_for('games_admin.list_games'))
    return render_template('games/admin/form.html', form=form, game=None, msgbase_area_groups=_msgbase_area_groups(), host_is_windows=(_os.name == 'nt'))


@games_admin_bp.route('/<int:game_id>/edit', methods=['GET', 'POST'])
@login_required
@_admin_required
def edit_game(game_id):
    game = Game.query.get_or_404(game_id)
    form = GameForm(obj=game)
    form.category.choices = _category_choices()
    form.msgbase_area_id.choices = _msgbase_area_choices()
    _label_windows_game_types(form)
    if form.validate_on_submit():
        _populate_game(game, form)
        try:
            db.session.commit()
        except IntegrityError:
            db.session.rollback()
            flash(f'Could not update game -- the slug "{form.slug.data}" is already in use '
                 f'by a different game. Pick a different slug and try again.', 'danger')
            return render_template('games/admin/form.html', form=form, game=game, msgbase_area_groups=_msgbase_area_groups(), host_is_windows=(_os.name == 'nt'))
        flash(f'Game "{game.name}" updated.', 'success')
        warning = _sort_order_collision_warning(game)
        if warning:
            flash(warning, 'warning')
        return redirect(url_for('games_admin.list_games'))
    return render_template('games/admin/form.html', form=form, game=game, msgbase_area_groups=_msgbase_area_groups(), host_is_windows=(_os.name == 'nt'))


@games_admin_bp.route('/<int:game_id>/delete', methods=['POST'])
@login_required
@_admin_required
def delete_game(game_id):
    game = Game.query.get_or_404(game_id)
    name = game.name
    # GameSession / GameScore have FK -> games.id without cascade. Manually
    # remove dependent rows first so SQLAlchemy doesn't raise IntegrityError
    # (which surfaces as a 500 in admin). Both relationships are dynamic
    # so we use .delete() on the queries.
    try:
        game.sessions.delete()
        game.scores.delete()
    except Exception:
        # If any dependent table is missing or the relationship doesn't exist
        # yet, fall through and let the main delete try.
        db.session.rollback()
    db.session.delete(game)
    db.session.commit()
    flash(f'Game "{name}" deleted.', 'success')
    return redirect(url_for('games_admin.list_games'))


@games_admin_bp.route('/config')
@login_required
@_admin_required
def config():
    cfg = {
        'DOSBOX_PATH': current_app.config.get('DOSBOX_PATH', ''),
        'DOSEMU_PATH': current_app.config.get('DOSEMU_PATH', ''),
        'NODEJS_PATH': current_app.config.get('NODEJS_PATH', ''),
        'MYSTIC_PYTHON_PATH': current_app.config.get('MYSTIC_PYTHON_PATH', ''),
        'GAMES_MAX_NODES': current_app.config.get('GAMES_MAX_NODES', 10),
        'GAMES_SESSION_TIMEOUT': current_app.config.get('GAMES_SESSION_TIMEOUT', 3600),
        'GAMES_DATA_DIR': current_app.config.get('GAMES_DATA_DIR', ''),
    }
    return render_template('games/admin/config.html', cfg=cfg)


@games_admin_bp.route('/sessions')
@login_required
@_admin_required
def sessions():
    active = (GameSession.query
              .filter_by(status='active')
              .order_by(GameSession.started_at.desc())
              .all())
    return render_template('games/admin/sessions.html', sessions=active)


@games_admin_bp.route('/sessions/<int:session_id>/disconnect', methods=['POST'])
@login_required
@_admin_required
def disconnect_session(session_id):
    from ..games.door_runner import terminate_session
    terminate_session(session_id)
    gs = GameSession.query.get(session_id)
    if gs:
        gs.status = 'completed'
        gs.ended_at = datetime.utcnow()
        db.session.commit()
    flash('Session terminated.', 'success')
    return redirect(url_for('games_admin.sessions'))


@games_admin_bp.route('/sessions/clear-stale', methods=['POST'])
@login_required
@_admin_required
def clear_stale_sessions():
    """Mark all active sessions as stale (bulk cleanup after restart / runaway sessions)."""
    count = GameSession.query.filter_by(status='active').update(
        {'status': 'stale', 'ended_at': datetime.utcnow()})
    db.session.commit()
    flash(f'Marked {count} session(s) as stale.', 'success')
    return redirect(url_for('games_admin.sessions'))


# ---------------------------------------------------------------------------
# TW2 — universe reset
# ---------------------------------------------------------------------------
# Trade Wars 2002 keeps every sector, player, port, planet, team, and the
# Cabal record in one JSON file at
# {INSTALL_DIR}/data/sbbs_doors/tw2/db/tw2.json (path resolved at runtime
# via ANETBBS_TW2_DB_DIR — see games/door_runner.py). On first launch
# tw2.js notices the file is missing and re-runs the universe build
# cascade. So a "reset" is just deleting that JSON plus the game.ini.
# Sysop use-cases: a botched test, exploring init bugs, wiping after
# unsupervised playtesting before a public launch.



def _tw2_db_dir():
    """Resolve the tw2 db dir the same way door_runner.py does."""
    install_root = current_app.config.get('INSTALL_DIR') or \
        _os.path.dirname(_os.path.dirname(
            _os.path.dirname(_os.path.abspath(__file__))))
    return _os.path.join(install_root, 'data', 'sbbs_doors', 'tw2', 'db')


def _tw2_legacy_db_dir():
    """Pre-v1.0a2.39 location, inside the source tree. We wipe both so a
    sysop installing the fix doesn't end up running off stale state."""
    install_root = current_app.config.get('INSTALL_DIR') or \
        _os.path.dirname(_os.path.dirname(
            _os.path.dirname(_os.path.abspath(__file__))))
    return _os.path.join(install_root, 'anetbbs', 'games',
                         'sbbs_doors', 'tw2', 'localhost')


def _tw2_game_ini():
    install_root = current_app.config.get('INSTALL_DIR') or \
        _os.path.dirname(_os.path.dirname(
            _os.path.dirname(_os.path.abspath(__file__))))
    return _os.path.join(install_root, 'anetbbs', 'games',
                         'sbbs_doors', 'tw2', 'game.ini')


@games_admin_bp.route('/tw2/reset-universe', methods=['POST'])
@login_required
@_admin_required
def tw2_reset_universe():
    wiped = []
    for d in (_tw2_db_dir(), _tw2_legacy_db_dir()):
        if not _os.path.isdir(d):
            continue
        try:
            for f in _os.listdir(d):
                if f.endswith(('.json', '.json.tmp')):
                    _os.remove(_os.path.join(d, f))
                    wiped.append(_os.path.join(d, f))
        except OSError as exc:
            logger.warning('tw2 reset: cannot scan %s: %s', d, exc)
    ini = _tw2_game_ini()
    if _os.path.isfile(ini):
        try:
            _os.remove(ini)
            wiped.append(ini)
        except OSError as exc:
            logger.warning('tw2 reset: cannot remove %s: %s', ini, exc)
    if wiped:
        flash(f'Trade Wars universe reset — {len(wiped)} file(s) removed. '
              'Next launch will re-generate the universe.', 'success')
    else:
        flash('Nothing to reset — no TW2 state on disk yet.', 'info')
    return redirect(url_for('games_admin.dashboard'))


# ---------------------------------------------------------------------------
# Helper
# ---------------------------------------------------------------------------

def _strip_or_none(value):
    """Strip leading/trailing whitespace from a path/command-ish form
    field, real bug found live: a trailing space or two (easy to pick
    up copy-pasting a path from elsewhere) survives the form save
    silently -- no validation error, nothing visibly wrong in the form
    -- and then blows up door_runner.py's os.chdir()/os.path.isfile()
    checks with a raw FileNotFoundError referencing a path that LOOKS
    right in every error message except for invisible trailing
    whitespace. Only applied to path/command fields, not free-text
    ones like description, where leading/trailing whitespace is the
    user's own business."""
    if value is None:
        return value
    return value.strip()


def _populate_game(game, form):
    """Copy form data onto a Game model instance."""
    game.name = form.name.data
    game.slug = form.slug.data
    game.description = form.description.data
    game.category = form.category.data
    game.min_access_level = form.min_access_level.data or 0
    game.game_type = form.game_type.data
    game.icon = form.icon.data
    game.max_nodes = form.max_nodes.data or 1
    game.sort_order = form.sort_order.data or 0
    game.is_active = form.is_active.data
    game.is_multiplayer = form.is_multiplayer.data
    game.web_enabled = form.web_enabled.data
    game.terminal_enabled = form.terminal_enabled.data
    game.guest_playable = form.guest_playable.data
    game.share_scores_interbbs = form.share_scores_interbbs.data
    game.executable_path = _strip_or_none(form.executable_path.data)
    game.working_directory = _strip_or_none(form.working_directory.data)
    game.command_line_args = _strip_or_none(form.command_line_args.data)
    game.rlogin_bbs_tag = _strip_or_none(form.rlogin_bbs_tag.data)
    game.drop_file_type = form.drop_file_type.data
    game.drop_file_path = _strip_or_none(form.drop_file_path.data)
    game.use_dosbox = form.use_dosbox.data
    game.needs_fossil_driver = form.needs_fossil_driver.data
    game.idle_timeout_enabled = form.idle_timeout_enabled.data
    game.mystic_script_path = _strip_or_none(form.mystic_script_path.data)
    game.synchronet_script_path = _strip_or_none(form.synchronet_script_path.data)
    game.synchronet_exec_dir = _strip_or_none(form.synchronet_exec_dir.data)
    game.msgbase_area_id = form.msgbase_area_id.data or None
    game.web_game_module = form.web_game_module.data
    game.web_game_url = form.web_game_url.data


# ---------------------------------------------------------------------------
# Category management routes
# ---------------------------------------------------------------------------

@games_admin_bp.route('/categories')
@login_required
@_admin_required
def list_categories():
    cats = GameCategory.query.order_by(GameCategory.sort_order, GameCategory.name).all()
    return render_template('games/admin/categories.html', categories=cats)


@games_admin_bp.route('/categories/add', methods=['GET', 'POST'])
@login_required
@_admin_required
def add_category():
    form = GameCategoryForm()
    if form.validate_on_submit():
        cat = GameCategory(
            name=form.name.data,
            slug=form.slug.data,
            sort_order=form.sort_order.data or 0,
            as_submenu=form.as_submenu.data,
        )
        db.session.add(cat)
        db.session.commit()
        flash(f'Category "{cat.name}" added.', 'success')
        return redirect(url_for('games_admin.list_categories'))
    return render_template('games/admin/category_form.html', form=form, category=None)


@games_admin_bp.route('/categories/<int:cat_id>/edit', methods=['GET', 'POST'])
@login_required
@_admin_required
def edit_category(cat_id):
    cat = GameCategory.query.get_or_404(cat_id)
    form = GameCategoryForm(obj=cat)
    if form.validate_on_submit():
        cat.name = form.name.data
        cat.slug = form.slug.data
        cat.sort_order = form.sort_order.data or 0
        cat.as_submenu = form.as_submenu.data
        db.session.commit()
        flash(f'Category "{cat.name}" updated.', 'success')
        return redirect(url_for('games_admin.list_categories'))
    return render_template('games/admin/category_form.html', form=form, category=cat)


@games_admin_bp.route('/categories/<int:cat_id>/delete', methods=['POST'])
@login_required
@_admin_required
def delete_category(cat_id):
    cat = GameCategory.query.get_or_404(cat_id)
    name = cat.name
    db.session.delete(cat)
    db.session.commit()
    flash(f'Category "{name}" deleted.', 'success')
    return redirect(url_for('games_admin.list_categories'))


# ---------------------------------------------------------------------------
# A-Net Game Server bulk import
# ---------------------------------------------------------------------------

@games_admin_bp.route('/anet-import', methods=['GET'])
@login_required
@_admin_required
def anet_import():
    """Review page: scrape the live A-Net Game Server listing, group by
    its own on-page categories, and let the sysop map each one to a
    local category (or skip it, or create a new local category) before
    actually importing anything -- see anet_import_confirm() for the
    POST that does the real work. Nothing is written to the DB here."""
    from ..features.anet_game_import import (
        scrape_games, group_by_category, category_form_key,
        AnetGameImportError)
    try:
        games = scrape_games()
    except AnetGameImportError as exc:
        flash(str(exc), 'danger')
        return redirect(url_for('games_admin.dashboard'))

    grouped = group_by_category(games)
    local_cats = GameCategory.query.order_by(GameCategory.sort_order, GameCategory.name).all()
    already_imported = {
        g.slug for g in Game.query.filter(Game.slug.like('anet-%')).all()
    }
    categories = []
    for name, cat_games in grouped.items():
        from ..features.anet_game_import import slug_for_code
        new_count = sum(1 for g in cat_games
                        if slug_for_code(g['code']) not in already_imported)
        categories.append({
            'name': name,
            'key': category_form_key(name),
            'count': len(cat_games),
            'new_count': new_count,
        })

    return render_template('games/admin/anet_import.html',
                           categories=categories, local_cats=local_cats,
                           total_games=len(games))


@games_admin_bp.route('/anet-import', methods=['POST'])
@login_required
@_admin_required
def anet_import_confirm():
    """Actually create Game rows for every game in a selected/mapped
    category. Re-scrapes rather than trusting a POSTed payload of
    hundreds of games -- re-fetching a live page moments after the GET
    that rendered this form is far simpler and safer than serializing
    450+ rows through hidden form fields. Idempotent: a game whose
    computed slug already exists (from a previous import run) is
    skipped, not duplicated, so re-running the import later to pick up
    newly added games on the remote server is safe."""
    from ..features.anet_game_import import (
        scrape_games, group_by_category, category_form_key, slug_for_code,
        build_game_kwargs, base_server_credentials, AnetGameImportError)

    try:
        host_port, password, bbs_tag = base_server_credentials()
    except AnetGameImportError as exc:
        flash(str(exc), 'danger')
        return redirect(url_for('games_admin.dashboard'))

    try:
        games = scrape_games()
    except AnetGameImportError as exc:
        flash(str(exc), 'danger')
        return redirect(url_for('games_admin.dashboard'))

    grouped = group_by_category(games)
    existing_slugs = {g.slug for g in Game.query.with_entities(Game.slug).all()}
    existing_cat_slugs = {c.slug for c in GameCategory.query.all()}

    imported = 0
    skipped_existing = 0
    categories_touched = 0

    for name, cat_games in grouped.items():
        key = category_form_key(name)
        action = (request.form.get(f'cat_{key}') or '').strip()
        if not action:
            continue  # this category wasn't selected -- skip entirely

        if action == '__new__':
            target_slug = category_form_key(name)
            if target_slug not in existing_cat_slugs:
                db.session.add(GameCategory(name=name, slug=target_slug))
                existing_cat_slugs.add(target_slug)
        else:
            # An existing local category slug the sysop picked from the
            # dropdown. Fall back to 'other' if it somehow no longer
            # exists (e.g. deleted between GET and POST) rather than
            # erroring the whole batch out.
            target_slug = action if action in existing_cat_slugs else 'other'

        categories_touched += 1
        for g in cat_games:
            slug = slug_for_code(g['code'])
            if not slug or slug in existing_slugs:
                skipped_existing += 1
                continue
            kwargs = build_game_kwargs(g, target_slug, host_port, password, bbs_tag)
            db.session.add(Game(**kwargs))
            existing_slugs.add(slug)
            imported += 1

    if imported == 0 and categories_touched == 0:
        flash('No categories were selected -- nothing imported.', 'warning')
        return redirect(url_for('games_admin.anet_import'))

    try:
        db.session.commit()
    except IntegrityError:
        db.session.rollback()
        flash('Import failed partway through due to a duplicate slug -- '
             'no changes were saved. Try again.', 'danger')
        return redirect(url_for('games_admin.anet_import'))

    flash(f'Imported {imported} new game(s) across {categories_touched} '
         f'categor{"y" if categories_touched == 1 else "ies"}'
         + (f'; {skipped_existing} already imported previously and were '
            f'skipped.' if skipped_existing else '.'),
         'success')
    return redirect(url_for('games_admin.list_games'))
