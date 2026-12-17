"""Games administration shared by the web admin and the command-line tools
(anetbbs-cfg's Games section, anetbbs-admin): InterBBS sharing settings
(Wall, Last Callers, game scores, fsxNet IBOL/IBLC), DoorParty, The
Shattered Realm (MUD) world, the Trade Wars universe reset and the door
error log.

Needs a Flask app context. Refused requests raise GamesOpError with a
message for the sysop.
"""
import os
import re
from datetime import datetime

from ..models import (db, EchomailNetwork, ScheduledEvent, Game, MudRoom, MudExit,
                      MudItemTemplate, MudMobTemplate, MudQuestTemplate)


class GamesOpError(ValueError):
    """A request the rules refuse; the message is for the sysop."""


def install_root(app):
    """INSTALL_DIR, or the directory above the package (as the web pages
    and door_runner.py work it out)."""
    return app.config.get('INSTALL_DIR') or os.path.dirname(
        os.path.dirname(os.path.dirname(os.path.abspath(__file__))))


def write_env(updates, path=None):
    """Save KEY=VALUE pairs to the install's .env (the same file and
    writer the web admin uses); path overrides the file (the web pages
    pass their own, which tests point at a scratch file)."""
    from ..web.env_file import env_path
    from ..web.admin import _write_env_keys
    _write_env_keys(path or env_path(), {k: str(v) for k, v in updates.items()})


# ---------------------------------------------------------------- InterBBS sharing

INTERBBS = {
    'wall': {'label': 'InterBBS Wall sharing', 'short': 'InterBBS Wall', 'enabled': 'WALL_INTERBBS_ENABLED',
             'network': 'WALL_INTERBBS_NETWORK_ID', 'area': 'ANET_WALL',
             'event': ('sync_wall_inbound', 'InterBBS Wall: import inbound posts')},
    'lastcallers': {'label': 'InterBBS Last Callers sharing', 'short': 'InterBBS Last Callers',
                    'enabled': 'LASTCALLERS_INTERBBS_ENABLED',
                    'network': 'LASTCALLERS_INTERBBS_NETWORK_ID', 'area': 'ANET_LASTCALLERS',
                    'event': ('sync_lastcallers_inbound',
                              'InterBBS Last Callers: import inbound entries')},
    'scores': {'label': 'InterBBS score sharing', 'short': 'InterBBS score sharing', 'enabled': 'GAMES_INTERBBS_ENABLED',
               'network': 'GAMES_INTERBBS_NETWORK_ID', 'area': 'ANET_GAMESCORES',
               'event': ('sync_scores_inbound', 'InterBBS Game Scores: import inbound scores')},
    'fsxnet': {'label': 'fsxNet IBOL/IBLC sharing', 'short': 'fsxNet IBOL/IBLC', 'enabled': None,
               'network': 'FSXNET_NETWORK_ID', 'area': None,
               'event': ('sync_fsxnet_inbound', 'fsxNet IBOL/IBLC: import inbound data')},
}

DISPLAY_COUNT_CHOICES = (5, 10, 15, 20, 25, 30, 50, 100)


def check_sharing_network(feature, enabled, network_id):
    """The BinkP network sharing runs over, or None when sharing is off
    and no network was picked."""
    label = INTERBBS[feature]['label']
    network_id = str(network_id or '').strip()
    if enabled and not network_id:
        raise GamesOpError(f'Pick a network before enabling {label}.')
    if not network_id:
        return None
    try:
        network = db.session.get(EchomailNetwork, int(network_id))
    except ValueError:
        network = None
    if network is None or network.network_type != 'binkp':
        raise GamesOpError(f'{INTERBBS[feature]["short"]} only works '
                           'over a BinkP network -- QWK areas are identified by conference '
                           'number, not by name, so this area could never actually receive '
                           'QWK traffic.')
    return network


def ensure_sync_event(feature):
    """The scheduled event that imports inbound data every 15 minutes."""
    handler, name = INTERBBS[feature]['event']
    if ScheduledEvent.query.filter_by(handler_key=handler).first() is None:
        db.session.add(ScheduledEvent(name=name, handler_key=handler, params_json='{}',
                                      schedule_json='{"kind": "interval", "minutes": 15}'))
        db.session.commit()


def start_sharing(feature, network, area_tag=None):
    """After enabling: the sync event and the shared area, created now
    rather than on first use. Returns a warning, or None."""
    ensure_sync_event(feature)
    tag = area_tag or INTERBBS[feature]['area']
    try:
        from ..echomail.interbbs_sync import ensure_special_area
        ensure_special_area(network, tag)
    except Exception as exc:
        return f'Settings saved, but could not create the {tag} area yet: {exc}'
    return None


def save_wall_settings(app, scheme, enabled, network_id, env_path=None):
    from ..features.wall import WALL_SCHEMES
    scheme = scheme if scheme in WALL_SCHEMES else 'cyan'
    network = check_sharing_network('wall', enabled, network_id)
    nid = str(network_id or '').strip()
    app.config.update(WALL_COLOR_SCHEME=scheme, WALL_INTERBBS_ENABLED=bool(enabled),
                      WALL_INTERBBS_NETWORK_ID=nid or None)
    write_env({'WALL_COLOR_SCHEME': scheme,
                    'WALL_INTERBBS_ENABLED': 'true' if enabled else 'false',
                    'WALL_INTERBBS_NETWORK_ID': nid}, env_path)
    return start_sharing('wall', network) if enabled else None


def save_lastcallers_settings(app, enabled, network_id, hide_sysop, display_count, env_path=None):
    display_count = int(display_count or 20)
    if display_count not in DISPLAY_COUNT_CHOICES:
        display_count = min(DISPLAY_COUNT_CHOICES, key=lambda c: abs(c - display_count))
    network = check_sharing_network('lastcallers', enabled, network_id)
    nid = str(network_id or '').strip()
    app.config.update(LASTCALLERS_INTERBBS_ENABLED=bool(enabled),
                      LASTCALLERS_INTERBBS_NETWORK_ID=nid or None,
                      LASTCALLERS_HIDE_SYSOP=bool(hide_sysop),
                      LASTCALLERS_DISPLAY_COUNT=display_count)
    write_env({'LASTCALLERS_INTERBBS_ENABLED': 'true' if enabled else 'false',
                    'LASTCALLERS_INTERBBS_NETWORK_ID': nid,
                    'LASTCALLERS_HIDE_SYSOP': 'true' if hide_sysop else 'false',
                    'LASTCALLERS_DISPLAY_COUNT': str(display_count)}, env_path)
    return start_sharing('lastcallers', network) if enabled else None


def save_scores_settings(app, enabled, network_id, env_path=None):
    """Enabling also resets the four casino starting balances to the
    shared standard, so peak scores compare like with like."""
    network = check_sharing_network('scores', enabled, network_id)
    nid = str(network_id or '').strip()
    updates = {'GAMES_INTERBBS_ENABLED': 'true' if enabled else 'false',
               'GAMES_INTERBBS_NETWORK_ID': nid}
    app.config.update(GAMES_INTERBBS_ENABLED=bool(enabled), GAMES_INTERBBS_NETWORK_ID=nid or None)
    if enabled:
        from ..echomail.interbbs_sync import CASINO_INTERBBS_STANDARD_STARTS
        app.config.update(CASINO_INTERBBS_STANDARD_STARTS)
        updates.update(CASINO_INTERBBS_STANDARD_STARTS)
    write_env(updates, env_path)
    return start_sharing('scores', network) if enabled else None


def casino_change_breaks_sharing(config, current_env, updates):
    """True when score sharing is on and an update changes a casino
    starting balance away from its current value: sharing must then be
    turned off (the balances are part of what makes scores comparable)."""
    if not config.get('GAMES_INTERBBS_ENABLED'):
        return False
    from ..echomail.interbbs_sync import CASINO_INTERBBS_STANDARD_STARTS
    for key in CASINO_INTERBBS_STANDARD_STARTS:
        if key in updates:
            cur = current_env.get(key, str(config.get(key, '')))
            if str(updates[key]).strip() != str(cur).strip():
                return True
    return False


def save_fsxnet_settings(app, ibol, iblc, network_id, area_tag, system_name, telnet_port,
                         hide_sysop, env_path=None):
    area_tag = (area_tag or '').strip() or 'FSX_DAT'
    network = check_sharing_network('fsxnet', ibol or iblc, network_id)
    telnet_port = str(telnet_port or '').strip()
    if telnet_port:
        try:
            if not 1 <= int(telnet_port) <= 65535:
                raise ValueError
        except ValueError:
            raise GamesOpError('Telnet port must be a number between 1 and 65535.') from None
    nid = str(network_id or '').strip()
    system_name = (system_name or '').strip()
    app.config.update(FSXNET_IBOL_ENABLED=bool(ibol), FSXNET_IBLC_ENABLED=bool(iblc),
                      FSXNET_NETWORK_ID=nid or None, FSXNET_AREA_TAG=area_tag,
                      FSXNET_SYSTEM_NAME=system_name, FSXNET_TELNET_PORT=telnet_port,
                      FSXNET_HIDE_SYSOP=bool(hide_sysop))
    write_env({'FSXNET_IBOL_ENABLED': 'true' if ibol else 'false',
                    'FSXNET_IBLC_ENABLED': 'true' if iblc else 'false',
                    'FSXNET_NETWORK_ID': nid, 'FSXNET_AREA_TAG': area_tag,
                    'FSXNET_SYSTEM_NAME': system_name, 'FSXNET_TELNET_PORT': telnet_port,
                    'FSXNET_HIDE_SYSOP': 'true' if hide_sysop else 'false'}, env_path)
    if (ibol or iblc) and network is not None:
        return start_sharing('fsxnet', network, area_tag)
    return None


# ---------------------------------------------------------------- DoorParty

def save_doorparty_settings(app, local_port, bbs_tag, shared_secret, env_path=None):
    local_port = str(local_port or '').strip()
    if local_port:
        try:
            if not 1 <= int(local_port) <= 65535:
                raise ValueError
        except ValueError:
            raise GamesOpError('Local port must be a number between 1 and 65535.') from None
    bbs_tag, shared_secret = (bbs_tag or '').strip(), (shared_secret or '').strip()
    app.config.update(DOORPARTY_LOCAL_PORT=local_port, DOORPARTY_BBS_TAG=bbs_tag,
                      DOORPARTY_SHARED_SECRET=shared_secret)
    write_env({'DOORPARTY_LOCAL_PORT': local_port, 'DOORPARTY_BBS_TAG': bbs_tag,
                    'DOORPARTY_SHARED_SECRET': shared_secret}, env_path)


def add_doorparty_game(app, name, door_code=''):
    from ..features.doorparty_import import build_doorparty_game_kwargs
    name = (name or '').strip()
    if not name:
        raise GamesOpError('Name is required.')
    cfg = app.config
    port, tag, secret = (cfg.get('DOORPARTY_LOCAL_PORT', ''), cfg.get('DOORPARTY_BBS_TAG', ''),
                         cfg.get('DOORPARTY_SHARED_SECRET', ''))
    if not (port and tag and secret):
        raise GamesOpError('Save your DoorParty connection settings first (local port, '
                           'BBS tag, shared secret).')
    kwargs = build_doorparty_game_kwargs(name, door_code=(door_code or '').strip(),
                                         local_port=port, bbs_tag=tag, shared_secret=secret)
    if kwargs['slug'] is None:
        raise GamesOpError('Could not derive a slug from that name -- try something '
                           'with at least one letter or number.')
    if Game.query.filter_by(slug=kwargs['slug']).first() is not None:
        raise GamesOpError(f'A game with slug "{kwargs["slug"]}" already exists.')
    game = Game(**kwargs)
    db.session.add(game)
    db.session.commit()
    return game


def doorparty_games():
    return Game.query.filter(Game.slug.like('doorparty-%')).order_by(Game.name).all()


# ---------------------------------------------------------------- MUD world

ITEM_TYPE_CHOICES = ['weapon', 'armor', 'consumable', 'quest', 'misc']
FEATURE_CHOICES = ['', 'shop', 'healer']


def _new_slug(model, slug, what):
    slug = (slug or '').strip()
    if not slug:
        raise GamesOpError('Slug and name are required.')
    if model.query.filter_by(slug=slug).first():
        raise GamesOpError(f'{what} with slug "{slug}" already exists.')
    return slug


def _int(data, key, default):
    v = data.get(key)
    if v in (None, ''):
        return default
    try:
        return int(v)
    except (TypeError, ValueError):
        raise GamesOpError(f'{key.replace("_", " ")} must be a whole number.') from None


def save_room(room, data):
    name = (data.get('name') or '').strip()
    if room is None:
        slug = _new_slug(MudRoom, data.get('slug'), 'A room')
        if not name:
            raise GamesOpError('Slug and name are required.')
        room = MudRoom(slug=slug, zone='village')
        db.session.add(room)
    elif not name:
        raise GamesOpError('Name is required.')
    room.name = name
    room.zone = (data.get('zone') or room.zone or 'village').strip()
    room.description = (data.get('description') or '').strip()
    room.mob_template_id = data.get('mob_template_id') or None
    room.feature = (data.get('feature') or '').strip() or None
    db.session.commit()
    return room


def delete_room(room):
    """Also removes every exit into or out of it."""
    MudExit.query.filter((MudExit.room_id == room.id) | (MudExit.target_room_id == room.id)
                         ).delete(synchronize_session=False)
    db.session.delete(room)
    db.session.commit()


def add_exit(room, direction, target_room_id):
    direction = (direction or '').strip().lower()
    if not direction or not target_room_id:
        raise GamesOpError('Direction and target room are required.')
    if MudExit.query.filter_by(room_id=room.id, direction=direction).first():
        raise GamesOpError(f'This room already has a "{direction}" exit.')
    ex = MudExit(room_id=room.id, direction=direction, target_room_id=target_room_id)
    db.session.add(ex)
    db.session.commit()
    return ex


def save_item(item, data):
    if item is None:
        slug = _new_slug(MudItemTemplate, data.get('slug'), 'An item')
        if not (data.get('name') or '').strip():
            raise GamesOpError('Slug and name are required.')
        item = MudItemTemplate(slug=slug)
        db.session.add(item)
    item.name = (data.get('name') or '').strip()
    item.description = (data.get('description') or '').strip()
    item.item_type = data.get('item_type') or 'misc'
    item.attack_bonus = _int(data, 'attack_bonus', 0)
    item.defense_bonus = _int(data, 'defense_bonus', 0)
    item.heal_amount = _int(data, 'heal_amount', 0)
    item.value = _int(data, 'value', 0)
    item.is_shop_stock = bool(data.get('is_shop_stock'))
    item.required_class = (data.get('required_class') or '').strip() or None
    db.session.commit()
    return item


def save_mob(mob, data):
    if mob is None:
        slug = _new_slug(MudMobTemplate, data.get('slug'), 'A mob')
        if not (data.get('name') or '').strip():
            raise GamesOpError('Slug and name are required.')
        mob = MudMobTemplate(slug=slug)
        db.session.add(mob)
    mob.name = (data.get('name') or '').strip()
    mob.description = (data.get('description') or '').strip()
    mob.level = _int(data, 'level', 1)
    mob.hp = _int(data, 'hp', 10)
    mob.attack = _int(data, 'attack', 3)
    mob.defense = _int(data, 'defense', 0)
    mob.xp_reward = _int(data, 'xp_reward', 10)
    mob.gold_reward = _int(data, 'gold_reward', 5)
    db.session.commit()
    return mob


def delete_mob(mob):
    if MudRoom.query.filter_by(mob_template_id=mob.id).first():
        raise GamesOpError(f'Cannot delete "{mob.name}" -- at least one room still '
                           f'spawns it. Update those rooms first.')
    db.session.delete(mob)
    db.session.commit()


def save_quest(quest, data):
    if quest is None:
        slug = _new_slug(MudQuestTemplate, data.get('slug'), 'A quest')
        if not (data.get('name') or '').strip():
            raise GamesOpError('Slug and name are required.')
    if not data.get('giver_room_id'):
        raise GamesOpError('A giver room is required.')
    if quest is None:
        quest = MudQuestTemplate(slug=slug)
        db.session.add(quest)
    quest.name = (data.get('name') or '').strip()
    quest.description = (data.get('description') or '').strip()
    quest.giver_room_id = int(data['giver_room_id'])
    quest.target_mob_slug = (data.get('target_mob_slug') or '').strip()
    quest.target_count = _int(data, 'target_count', 1)
    quest.reward_xp = _int(data, 'reward_xp', 0)
    quest.reward_gold = _int(data, 'reward_gold', 0)
    quest.reward_item_slug = (data.get('reward_item_slug') or '').strip() or None
    db.session.commit()
    return quest


# ---------------------------------------------------------------- Trade Wars

def tw2_state_files(app):
    root = install_root(app)
    files = []
    for d in (os.path.join(root, 'data', 'sbbs_doors', 'tw2', 'db'),
              os.path.join(root, 'anetbbs', 'games', 'sbbs_doors', 'tw2', 'db')):
        if os.path.isdir(d):
            files += [os.path.join(d, f) for f in os.listdir(d)
                      if f.endswith(('.json', '.json.tmp'))]
    ini = os.path.join(root, 'anetbbs', 'games', 'sbbs_doors', 'tw2', 'game.ini')
    if os.path.isfile(ini):
        files.append(ini)
    return files


def reset_tw2_universe(app):
    """Remove the Trade Wars universe; the next launch generates a new
    one. Returns the files removed."""
    removed = []
    for path in tw2_state_files(app):
        try:
            os.remove(path)
            removed.append(path)
        except OSError:
            pass
    return removed


# ---------------------------------------------------------------- door error log

DOOR_ERROR_TAIL_BYTES = 2 * 1024 * 1024

_ENTRY_RE = re.compile(
    r'^\[(?P<ts>\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}\.\d+Z)\]\s+'
    r'door=(?P<slug>\S+)\s+user=(?P<user>\S+)\s*$', re.MULTILINE)


def door_error_log_path(app):
    return os.path.join(install_root(app), 'logs', 'door-errors.log')


def read_door_error_tail(path, max_bytes=DOOR_ERROR_TAIL_BYTES):
    """The end of the log (the door wrapper appends to it with no size
    cap, so a crash-looping door can grow it without limit). Returns
    (text, total size); raises FileNotFoundError when there is no log."""
    size = os.path.getsize(path)
    with open(path, 'rb') as f:
        if size > max_bytes:
            f.seek(size - max_bytes)
        raw = f.read(max_bytes)
    return raw.decode('utf-8', errors='replace'), size


def parse_door_errors(text):
    """One dict per entry (ts, slug, user, trace), newest first. An entry
    cut off at the start of a tail read is skipped, as it has no header."""
    entries = []
    matches = list(_ENTRY_RE.finditer(text))
    for i, m in enumerate(matches):
        end = matches[i + 1].start() if i + 1 < len(matches) else len(text)
        entries.append({'ts': m.group('ts'), 'slug': m.group('slug'),
                        'user': m.group('user'), 'trace': text[m.end():end].strip('\n')})
    entries.reverse()
    return entries


def door_errors(app):
    """(entries, log size); empty when there is no log yet."""
    try:
        text, size = read_door_error_tail(door_error_log_path(app))
    except FileNotFoundError:
        return [], 0
    return parse_door_errors(text), size


def clear_door_errors(app):
    """Truncate in place: running doors keep the file open. Returns False
    if there was no log."""
    try:
        with open(door_error_log_path(app), 'r+'):
            pass
    except FileNotFoundError:
        return False
    with open(door_error_log_path(app), 'w'):
        pass
    return True


def error_age(iso_ts):
    try:
        dt = datetime.strptime(iso_ts.split('.')[0], '%Y-%m-%dT%H:%M:%S')
    except ValueError:
        return ''
    secs = (datetime.utcnow() - dt).total_seconds()
    if secs < 60:
        return 'just now'
    if secs < 3600:
        return f'{int(secs // 60)}m ago'
    if secs < 86400:
        return f'{int(secs // 3600)}h ago'
    return f'{int(secs // 86400)}d ago'
