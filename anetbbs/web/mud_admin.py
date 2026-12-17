# anetbbs/web/mud_admin.py
"""Admin UI for The Shattered Realm's world content -- rooms/exits,
items, and mob templates. Plain Flask CRUD routes, modeled directly on
menu_admin.py's own list/new/edit/delete shape (plain request.form.get()
reads, not WTForms -- matching that file's own established convention
rather than introducing a second admin-form pattern for no reason).

No visual room-graph/map editor -- confirmed there isn't one anywhere
in this codebase to model after (the ANSI editor is a character-cell
canvas, not a node graph; the BBS menu tree admin page is a plain
nested <ul>). A sysop manages the room graph the same way they already
manage the BbsMenu tree: a flat list plus per-room exit rows, no visual
map needed.

Routes mounted under /admin/mud/.
"""
from flask import Blueprint, render_template, redirect, url_for, request, flash
from flask_login import login_required

from ..models import (db, MudRoom, MudExit, MudItemTemplate, MudMobTemplate,
                      MudQuestTemplate)
from ..features.mud.classes import CLASS_SLUGS
from .access_control import require_admin as _admin_required
from ..core import games_ops

mud_admin_bp = Blueprint('mud_admin', __name__, url_prefix='/admin/mud')


def _form(int_keys=()):
    """The posted form as a dict, with the listed id fields as ints."""
    data = request.form.to_dict()
    for k in int_keys:
        data[k] = request.form.get(k, type=int)
    if 'giver_room_id' in data:
        data['giver_room_id'] = request.form.get('giver_room_id', type=int)
    return data

ITEM_TYPE_CHOICES = ['weapon', 'armor', 'consumable', 'quest', 'misc']
FEATURE_CHOICES = ['', 'shop', 'healer']
REQUIRED_CLASS_CHOICES = [''] + list(CLASS_SLUGS)


@mud_admin_bp.route('/')
@login_required
@_admin_required
def index():
    return render_template(
        'mud_admin/index.html',
        room_count=MudRoom.query.count(),
        item_count=MudItemTemplate.query.count(),
        mob_count=MudMobTemplate.query.count(),
        quest_count=MudQuestTemplate.query.count())


# ---------------------------------------------------------------------------
# Rooms + exits
# ---------------------------------------------------------------------------

@mud_admin_bp.route('/rooms')
@login_required
@_admin_required
def list_rooms():
    rooms = MudRoom.query.order_by(MudRoom.zone, MudRoom.name).all()
    return render_template('mud_admin/rooms_list.html', rooms=rooms)


@mud_admin_bp.route('/rooms/new', methods=['GET', 'POST'])
@login_required
@_admin_required
def new_room():
    if request.method == 'POST':
        try:
            room = games_ops.save_room(None, _form(('mob_template_id',)))
        except games_ops.GamesOpError as e:
            db.session.rollback()
            flash(str(e), 'danger')
            return redirect(url_for('mud_admin.new_room'))
        flash(f'Room "{room.name}" created.', 'success')
        return redirect(url_for('mud_admin.edit_room', room_id=room.id))
    mobs = MudMobTemplate.query.order_by(MudMobTemplate.name).all()
    return render_template('mud_admin/room_form.html', room=None, mobs=mobs,
                           feature_choices=FEATURE_CHOICES, all_rooms=[])


@mud_admin_bp.route('/rooms/<int:room_id>/edit', methods=['GET', 'POST'])
@login_required
@_admin_required
def edit_room(room_id):
    room = MudRoom.query.get_or_404(room_id)
    if request.method == 'POST':
        try:
            games_ops.save_room(room, _form(('mob_template_id',)))
        except games_ops.GamesOpError as e:
            db.session.rollback()
            flash(str(e), 'danger')
            return redirect(url_for('mud_admin.edit_room', room_id=room.id))
        flash('Room saved.', 'success')
        return redirect(url_for('mud_admin.edit_room', room_id=room.id))
    mobs = MudMobTemplate.query.order_by(MudMobTemplate.name).all()
    all_rooms = (MudRoom.query.filter(MudRoom.id != room.id)
                .order_by(MudRoom.zone, MudRoom.name).all())
    return render_template('mud_admin/room_form.html', room=room, mobs=mobs,
                           feature_choices=FEATURE_CHOICES, all_rooms=all_rooms)


@mud_admin_bp.route('/rooms/<int:room_id>/delete', methods=['POST'])
@login_required
@_admin_required
def delete_room(room_id):
    room = MudRoom.query.get_or_404(room_id)
    name = room.name
    games_ops.delete_room(room)
    flash(f'Room "{name}" (and its exits) deleted.', 'success')
    return redirect(url_for('mud_admin.list_rooms'))


@mud_admin_bp.route('/rooms/<int:room_id>/exits/new', methods=['POST'])
@login_required
@_admin_required
def new_exit(room_id):
    room = MudRoom.query.get_or_404(room_id)
    try:
        games_ops.add_exit(room, request.form.get('direction'),
                           request.form.get('target_room_id', type=int))
    except games_ops.GamesOpError as e:
        flash(str(e), 'danger')
        return redirect(url_for('mud_admin.edit_room', room_id=room.id))
    flash('Exit added.', 'success')
    return redirect(url_for('mud_admin.edit_room', room_id=room.id))


@mud_admin_bp.route('/rooms/<int:room_id>/exits/<int:exit_id>/delete', methods=['POST'])
@login_required
@_admin_required
def delete_exit(room_id, exit_id):
    exit_row = MudExit.query.filter_by(id=exit_id, room_id=room_id).first_or_404()
    db.session.delete(exit_row)
    db.session.commit()
    flash('Exit removed.', 'success')
    return redirect(url_for('mud_admin.edit_room', room_id=room_id))


# ---------------------------------------------------------------------------
# Items
# ---------------------------------------------------------------------------

@mud_admin_bp.route('/items')
@login_required
@_admin_required
def list_items():
    items = MudItemTemplate.query.order_by(MudItemTemplate.name).all()
    return render_template('mud_admin/items_list.html', items=items)



@mud_admin_bp.route('/items/new', methods=['GET', 'POST'])
@login_required
@_admin_required
def new_item():
    if request.method == 'POST':
        try:
            item = games_ops.save_item(None, _form())
        except games_ops.GamesOpError as e:
            db.session.rollback()
            flash(str(e), 'danger')
            return redirect(url_for('mud_admin.new_item'))
        flash(f'Item "{item.name}" created.', 'success')
        return redirect(url_for('mud_admin.list_items'))
    return render_template('mud_admin/item_form.html', item=None,
                           item_type_choices=ITEM_TYPE_CHOICES,
                           required_class_choices=REQUIRED_CLASS_CHOICES)


@mud_admin_bp.route('/items/<int:item_id>/edit', methods=['GET', 'POST'])
@login_required
@_admin_required
def edit_item(item_id):
    item = MudItemTemplate.query.get_or_404(item_id)
    if request.method == 'POST':
        try:
            games_ops.save_item(item, _form())
        except games_ops.GamesOpError as e:
            db.session.rollback()
            flash(str(e), 'danger')
            return redirect(url_for('mud_admin.list_items'))
        flash('Item saved.', 'success')
        return redirect(url_for('mud_admin.list_items'))
    return render_template('mud_admin/item_form.html', item=item,
                           item_type_choices=ITEM_TYPE_CHOICES,
                           required_class_choices=REQUIRED_CLASS_CHOICES)


@mud_admin_bp.route('/items/<int:item_id>/delete', methods=['POST'])
@login_required
@_admin_required
def delete_item(item_id):
    item = MudItemTemplate.query.get_or_404(item_id)
    name = item.name
    db.session.delete(item)
    db.session.commit()
    flash(f'Item "{name}" deleted.', 'success')
    return redirect(url_for('mud_admin.list_items'))


# ---------------------------------------------------------------------------
# Mobs
# ---------------------------------------------------------------------------

@mud_admin_bp.route('/mobs')
@login_required
@_admin_required
def list_mobs():
    mobs = MudMobTemplate.query.order_by(MudMobTemplate.level, MudMobTemplate.name).all()
    return render_template('mud_admin/mobs_list.html', mobs=mobs)



@mud_admin_bp.route('/mobs/new', methods=['GET', 'POST'])
@login_required
@_admin_required
def new_mob():
    if request.method == 'POST':
        try:
            mob = games_ops.save_mob(None, _form())
        except games_ops.GamesOpError as e:
            db.session.rollback()
            flash(str(e), 'danger')
            return redirect(url_for('mud_admin.new_mob'))
        flash(f'Mob "{mob.name}" created.', 'success')
        return redirect(url_for('mud_admin.list_mobs'))
    return render_template('mud_admin/mob_form.html', mob=None)


@mud_admin_bp.route('/mobs/<int:mob_id>/edit', methods=['GET', 'POST'])
@login_required
@_admin_required
def edit_mob(mob_id):
    mob = MudMobTemplate.query.get_or_404(mob_id)
    if request.method == 'POST':
        try:
            games_ops.save_mob(mob, _form())
        except games_ops.GamesOpError as e:
            db.session.rollback()
            flash(str(e), 'danger')
            return redirect(url_for('mud_admin.list_mobs'))
        flash('Mob saved.', 'success')
        return redirect(url_for('mud_admin.list_mobs'))
    return render_template('mud_admin/mob_form.html', mob=mob)


@mud_admin_bp.route('/mobs/<int:mob_id>/delete', methods=['POST'])
@login_required
@_admin_required
def delete_mob(mob_id):
    mob = MudMobTemplate.query.get_or_404(mob_id)
    name = mob.name
    try:
        games_ops.delete_mob(mob)
    except games_ops.GamesOpError as e:
        flash(str(e), 'danger')
        return redirect(url_for('mud_admin.list_mobs'))
    flash(f'Mob "{name}" deleted.', 'success')
    return redirect(url_for('mud_admin.list_mobs'))


# ---------------------------------------------------------------------------
# Quests
# ---------------------------------------------------------------------------

@mud_admin_bp.route('/quests')
@login_required
@_admin_required
def list_quests():
    quests = MudQuestTemplate.query.order_by(MudQuestTemplate.name).all()
    return render_template('mud_admin/quests_list.html', quests=quests)



@mud_admin_bp.route('/quests/new', methods=['GET', 'POST'])
@login_required
@_admin_required
def new_quest():
    if request.method == 'POST':
        try:
            quest = games_ops.save_quest(None, _form())
        except games_ops.GamesOpError as e:
            db.session.rollback()
            flash(str(e), 'danger')
            return redirect(url_for('mud_admin.new_quest'))
        flash(f'Quest "{quest.name}" created.', 'success')
        return redirect(url_for('mud_admin.list_quests'))
    rooms = MudRoom.query.order_by(MudRoom.zone, MudRoom.name).all()
    mobs = MudMobTemplate.query.order_by(MudMobTemplate.name).all()
    items = MudItemTemplate.query.order_by(MudItemTemplate.name).all()
    return render_template('mud_admin/quest_form.html', quest=None,
                           rooms=rooms, mobs=mobs, items=items)


@mud_admin_bp.route('/quests/<int:quest_id>/edit', methods=['GET', 'POST'])
@login_required
@_admin_required
def edit_quest(quest_id):
    quest = MudQuestTemplate.query.get_or_404(quest_id)
    if request.method == 'POST':
        try:
            games_ops.save_quest(quest, _form())
        except games_ops.GamesOpError as e:
            db.session.rollback()
            flash(str(e), 'danger')
            return redirect(url_for('mud_admin.edit_quest', quest_id=quest.id))
        flash('Quest saved.', 'success')
        return redirect(url_for('mud_admin.list_quests'))
    rooms = MudRoom.query.order_by(MudRoom.zone, MudRoom.name).all()
    mobs = MudMobTemplate.query.order_by(MudMobTemplate.name).all()
    items = MudItemTemplate.query.order_by(MudItemTemplate.name).all()
    return render_template('mud_admin/quest_form.html', quest=quest,
                           rooms=rooms, mobs=mobs, items=items)


@mud_admin_bp.route('/quests/<int:quest_id>/delete', methods=['POST'])
@login_required
@_admin_required
def delete_quest(quest_id):
    quest = MudQuestTemplate.query.get_or_404(quest_id)
    name = quest.name
    db.session.delete(quest)
    db.session.commit()
    flash(f'Quest "{name}" deleted.', 'success')
    return redirect(url_for('mud_admin.list_quests'))
