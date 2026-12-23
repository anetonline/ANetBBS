"""
Data-driven BBS menu engine.

Reads BbsMenu / BbsMenuItem from the DB, renders the menu's ANSI screen +
hotkey items, and dispatches the user's choice to the appropriate action.

Falls back to a hard-coded default menu if no menus are configured (so a
fresh install still works without a sysop having to set up menus).
"""
import logging
import shlex
from .bbs_ui import BBSMenuUI, _app
from ..core.tz import fmt_eastern

logger = logging.getLogger(__name__)


def _get_flags(session):
    """Return UserAccessFlags for the session user, or None (unrestricted)."""
    try:
        from anetbbs.models import UserAccessFlags
        uid = (session.user or {}).get('id')
        if not uid:
            return None
        with _app().app_context():
            return UserAccessFlags.query.filter_by(user_id=uid).first()
    except Exception:
        return None


async def _suspended(session, feature):
    """Write a 'feature suspended' notice and wait for a keypress."""
    await session.write(
        f'\r\n\x1b[1;31mYour {feature} access has been suspended.\x1b[0m\r\n')
    await session.read_key('\r\n\x1b[33m[Press any key]\x1b[0m')


# Mapping from action_type -> async coroutine taking (BBSMenuUI, action_args)
async def _act_goto(ui, args):
    # Returns the next menu name to load (the engine handles the loop)
    return ('goto', args)

async def _act_logoff(ui, args):
    """Quit / log off — confirm first so a stray Q doesn't drop a session."""
    sess = ui.session
    from .ansi_ui import FG, RESET, BOLD
    answer = await sess.read_key(
        f"\r\n{FG['yel']}{BOLD}Log off - are you sure? (Y/N): {RESET}")
    if (answer or '').upper() == 'Y':
        return ('quit', None)
    await sess.write(f"{FG['cyan']}Cancelled.{RESET}\r\n")
    return None

async def _act_door(ui, args):
    """Launch a specific Game by id or slug.

    Slug preferred -- it's a labeled, visible field right on the
    game's own edit page (Admin -> Games -> edit); the numeric id
    isn't shown anywhere in either admin UI, only buried in the edit
    URL, which a sysop flagged as a real usability gap. Still accepts
    a raw numeric id too, for menu items already configured that way
    before slug support existed here -- tried first since a slug could
    theoretically be all-digits (Game.slug has no format restriction).
    """
    f = _get_flags(ui.session)
    if f and f.no_games:
        return await _suspended(ui.session, 'games')
    from anetbbs.models import Game
    from anetbbs.games.door_runner import play_door_game_telnet
    args = (args or '').strip()
    with _app().app_context():
        g = None
        try:
            g = Game.query.get(int(args))
        except ValueError:
            pass
        if g is None:
            g = Game.query.filter_by(slug=args).first()
        if not g:
            await ui.session.write("\r\nGame not found.\r\n")
            return None
        # Real gap found in a security audit: this looks games up by
        # raw numeric id with no other filtering at all, unlike every
        # normal games listing (which filters to is_active games only).
        # is_active=False is specifically how hidden, sysop-tool-only
        # entries like anetbbs-cfg are kept out of every normal list
        # (see web_app.py's _create_default_data()) -- there's no
        # legitimate reason a manually-configured menu action should
        # ever target one (action_args is free-text numeric entry, so
        # this is easy to hit by accident, not just deliberately).
        # door_runner.py's play_door_game_telnet() independently
        # enforces the specific SSH+admin requirement for anetbbs-cfg
        # itself; this is the general hygiene check for any hidden
        # game, present or future.
        if not g.is_active:
            await ui.session.write("\r\nGame not found.\r\n")
            return None
        # Real gap found in a security audit: every other door-launch
        # path (GameManager._launch(), session.py's _launch_direct_door()
        # for rlogin xtrn=) checks Game.min_access_level against the
        # user's access level -- this direct-by-id/slug menu action
        # never did, so a door an admin set a high access level on
        # (expecting it hidden from the Game Center list, where it IS
        # correctly filtered) was still reachable by any user through a
        # plain menu hotkey pointed at its id/slug.
        user_access = (ui.session.user or {}).get('access_level') or 10
        if (g.min_access_level or 0) > user_access:
            await ui.session.write(
                "\r\n\x1b[1;31mYou don't have access to that "
                "game.\x1b[0m\r\n")
            return None
    # Real live bug: run_menu()'s own generic pre-dispatch heartbeat
    # (see its 'action=f"{action_type}({action_args or ""})"' call)
    # fires BEFORE this function even resolves which game "580" (the
    # raw menu args -- an id or slug) actually refers to, and neither
    # this function nor play_door_game_telnet() ever corrected it
    # afterward -- so Who's Online showed "door 580" for the entire
    # session instead of the door's real name. GameManager._launch()
    # (features/games.py, the Game Center browse-and-pick path) already
    # does this correctly; this direct-by-id/slug launch path (a main-
    # menu hotkey going straight to one door) just never got the same
    # treatment.
    if hasattr(ui.session, '_heartbeat_node'):
        try:
            ui.session._heartbeat_node(action=f'door: {g.name}')
        except Exception:
            pass
    await play_door_game_telnet(g, ui.session.user, ui.session)
    return None

# Clear-screen prefix used by every submenu action so menus don't stack.
_CLR = '\x1b[2J\x1b[H'

async def _act_boards(ui, args):  await ui.session.write(_CLR); await ui.list_boards();      return None
async def _act_pm(ui, args):      await ui.session.write(_CLR); await ui.list_pm_inbox();    return None
async def _act_pm_send(ui, args): await ui.session.write(_CLR); await ui.send_pm();          return None
async def _act_mail(ui, args):      await ui.session.write(_CLR); await ui.list_mail_inbox();    return None
async def _act_mail_send(ui, args): await ui.session.write(_CLR); await ui.send_internet_mail(); return None
async def _act_imsg(ui, args):    await ui.session.write(_CLR); await ui.list_imsg_inbox();  return None
async def _act_imsg_send(ui, args): await ui.session.write(_CLR); await ui.send_imsg();      return None
async def _act_bbs_directory(ui, args): await ui.session.write(_CLR); await ui.browse_bbs_directory(); return None
async def _act_bulletins(ui, args): await ui.session.write(_CLR); await ui.list_bulletins(); return None

async def _act_echo(ui, args):
    f = _get_flags(ui.session)
    if f and f.no_echomail:
        return await _suspended(ui.session, 'echomail')
    await ui.session.write(_CLR); await ui.list_echo_areas(); return None

async def _act_echo_post(ui, args):
    f = _get_flags(ui.session)
    if f and f.no_echomail:
        return await _suspended(ui.session, 'echomail')
    await ui.session.write(_CLR); await ui.compose_echomail(); return None

async def _act_files(ui, args):
    f = _get_flags(ui.session)
    if f and f.no_files:
        return await _suspended(ui.session, 'file downloads')
    await ui.session.write(_CLR); await ui.list_files(); return None

async def _act_who(ui, args):     await ui.session.write(_CLR); await ui.show_online();      return None
async def _act_profile(ui, args): await ui.session.write(_CLR); await ui.show_profile();     return None
async def _act_edit_prof(ui, args): await ui.session.write(_CLR); await ui.edit_profile();   return None
async def _act_passwd(ui, args):  await ui.session.write(_CLR); await ui.change_password();  return None
async def _picker_goto_or_stock(mod_name, menu_name, stock_coro):
    """Shared 3-tier routing for the Chat/Game Center/Sysop Tools
    top-level picker action types: (1) a data/mods/core/<mod_name>.py
    override always wins -- checked cheaply here just to decide
    routing; the override itself, if present, actually runs later
    inside stock_coro()'s own call_core_override() call, not here, so
    checking twice is redundant but harmless; (2) otherwise, if an
    admin/anetbbs-cfg-editable BbsMenu named menu_name exists, hand
    off to it via the engine's own goto mechanism -- from there it's
    an ordinary sub-menu, no different from one a sysop built by hand;
    (3) otherwise fall through to stock_coro() (today's exact
    hardcoded picker, unchanged) -- covers an old/unmigrated install
    where the row doesn't exist yet. See docs/35-mods-directory.md."""
    from ..core.mods_override import has_core_override
    if not has_core_override(mod_name):
        with _app().app_context():
            from anetbbs.models import BbsMenu
            if BbsMenu.query.filter_by(name=menu_name).first() is not None:
                return ('goto', menu_name)
    await stock_coro()
    return None


async def _act_sysop(ui, args):
    await ui.session.write(_CLR)
    return await _picker_goto_or_stock('sysop_tools', 'sysop_tools', ui.sysop_menu)


async def _require_sysop(ui) -> bool:
    """Shared is_admin gate for the sysop_* leaf action types below --
    mirrors bbs_ui.py's _stock_sysop_menu()'s own check exactly (same
    message/flow), re-checked here too rather than trusted solely to
    that entry point's gate or to a sysop-editable BbsMenuItem's
    min_access, since an admin-editable sysop_tools menu means a
    sysop_users/sysop_boards/etc. item is now reachable via a plain
    'goto' from ANYWHERE (a custom sub-menu, a typo'd min_access on
    the item itself) -- not just through _stock_sysop_menu()'s own
    picker. Same double-gate reasoning as _sysop_cfg_tool()'s existing
    SSH-only check."""
    if not ui.session.user.get('is_admin'):
        await ui.session.write("\r\nSysop access required.\r\n")
        await ui.session.read_line("Press Enter...")
        return False
    return True


async def _act_sysop_users(ui, args):
    if not await _require_sysop(ui):
        return None
    await ui.session.write(_CLR); await ui.sysop_users(); return None

async def _act_sysop_boards(ui, args):
    if not await _require_sysop(ui):
        return None
    await ui.session.write(_CLR); await ui.sysop_boards(); return None

async def _act_sysop_echomail(ui, args):
    if not await _require_sysop(ui):
        return None
    await ui.session.write(_CLR); await ui.sysop_echomail(); return None

async def _act_sysop_games(ui, args):
    if not await _require_sysop(ui):
        return None
    await ui.session.write(_CLR); await ui.sysop_games(); return None

async def _act_sysop_wall(ui, args):
    if not await _require_sysop(ui):
        return None
    await ui.session.write(_CLR); await ui.sysop_wall(); return None

async def _act_sysop_file_queue(ui, args):
    if not await _require_sysop(ui):
        return None
    await ui.session.write(_CLR); await ui.sysop_file_queue(); return None

async def _act_sysop_events(ui, args):
    if not await _require_sysop(ui):
        return None
    await ui.session.write(_CLR); await ui.sysop_events(); return None

async def _act_sysop_rss_admin(ui, args):
    if not await _require_sysop(ui):
        return None
    await ui.session.write(_CLR); await ui.sysop_rss_admin(); return None

async def _act_sysop_login_modules(ui, args):
    if not await _require_sysop(ui):
        return None
    await ui.session.write(_CLR); await ui.sysop_login_modules(); return None

async def _act_sysop_notifications(ui, args):
    if not await _require_sysop(ui):
        return None
    await ui.session.write(_CLR); await ui.sysop_notifications(); return None

async def _act_sysop_registry(ui, args):
    if not await _require_sysop(ui):
        return None
    await ui.session.write(_CLR); await ui.sysop_registry(); return None

async def _act_sysop_callers(ui, args):
    if not await _require_sysop(ui):
        return None
    await ui.session.write(_CLR); await ui.sysop_callers(); return None

async def _act_sysop_node_monitor(ui, args):
    if not await _require_sysop(ui):
        return None
    await ui.session.write(_CLR); await ui.sysop_node_monitor(); return None

async def _act_sysop_status(ui, args):
    if not await _require_sysop(ui):
        return None
    await ui.session.write(_CLR); await ui.sysop_status(); return None

async def _act_sysop_cfg_tool(ui, args):
    """No SSH-only check here -- ui.sysop_cfg_tool() (bbs_ui.py's
    _sysop_cfg_tool()) already re-checks that itself and refuses on
    telnet, exactly the double-gate precedent this whole
    _require_sysop() pattern is modeled on."""
    if not await _require_sysop(ui):
        return None
    await ui.session.write(_CLR); await ui.sysop_cfg_tool(); return None

async def _act_sysop_anetdraw(ui, args):
    """Real gap found live (2026-09-30): _stock_sysop_menu()'s own
    categories list (bbs_ui.py) only ever gets reached on a fresh/
    unmigrated install with no 'sysop_tools' BbsMenu row yet -- any
    already-seeded install (which is every real one by now) takes the
    data-driven picker above instead, via _act_sysop()'s
    _picker_goto_or_stock() routing, which never looks at that Python
    list at all. Adding '[D] ANetDRAW' to _stock_sysop_menu() alone
    was therefore invisible in practice. This is the actual item real
    installs see. No availability check here, same reasoning as
    _act_sysop_cfg_tool() above -- ui.sysop_anetdraw()
    (bbs_ui.py's _sysop_anetdraw()) already refuses gracefully with an
    on-screen message when the Game row isn't there."""
    if not await _require_sysop(ui):
        return None
    await ui.session.write(_CLR); await ui.sysop_anetdraw(); return None


async def _act_chat(ui, args):
    await ui.session.write(_CLR)
    return await _picker_goto_or_stock('chat_menu', 'chat_systems', ui.session.chat.show_menu)


async def _act_chat_local(ui, args):
    """Leaf action for an admin-editable chat_systems menu item --
    launches local multinode chat directly, same as picking '1' on the
    stock Chat Systems menu."""
    await ui.session.write(_CLR)
    await ui.session.chat.local_chat()
    return None


async def _act_chat_irc(ui, args):
    """Leaf action for an admin-editable chat_systems menu item --
    launches IRC (A-Net IRC door), same as picking '2' on the stock
    Chat Systems menu, including the same no_irc suspension check."""
    f = _get_flags(ui.session)
    if f and f.no_irc:
        return await _suspended(ui.session, 'IRC')
    from .anetirc2 import launch_anetirc_telnet
    await ui.session.write(_CLR)
    await launch_anetirc_telnet(ui.session.user, ui.session)
    return None


async def _act_chat_mrc(ui, args):
    """Leaf action for an admin-editable chat_systems menu item --
    launches MRC (Inter-BBS chat), same as picking '3' on the stock
    Chat Systems menu, including the same no_mrc suspension check and
    the MRC_BRIDGE_ENABLED sysop-wide toggle (an admin-added item is
    independent of whether the stock menu would have shown option 3
    at all, so this degrades with a clear message rather than
    silently failing)."""
    from .chat import _mrc_enabled
    if not _mrc_enabled():
        await ui.session.write(
            '\r\n\x1b[1;31mMRC chat is currently disabled.\x1b[0m\r\n')
        await ui.session.read_key('\r\n\x1b[33m[Press any key]\x1b[0m')
        return None
    f = _get_flags(ui.session)
    if f and f.no_mrc:
        return await _suspended(ui.session, 'MRC')
    await ui.session.write(_CLR)
    ui.session.chat.current_chat = ui.session.chat.chat_systems['mrc']
    await ui.session.chat.current_chat.show_menu()
    return None


async def _act_rss(ui, args):     await ui.session.write(_CLR); await ui.show_rss();           return None
async def _act_guru(ui, args):    await ui.session.write(_CLR); await ui.show_guru();          return None

async def _act_ebooks(ui, args):
    """Ebook reader -- gated by the ebooks Game row's terminal_enabled
    flag (sysop-configurable independently of the web version)."""
    from anetbbs.models import Game
    with _app().app_context():
        g = Game.query.filter_by(slug='ebooks').first()
        enabled = bool(g and g.is_active and g.terminal_enabled)
    if not enabled:
        await ui.session.write(
            '\r\n\x1b[1;31mThe terminal Ebook Reader is currently disabled.\x1b[0m\r\n')
        await ui.session.read_key('\r\n\x1b[33m[Press any key]\x1b[0m')
        return None
    await ui.session.write(_CLR); await ui.show_ebooks(); return None


async def _act_multinode(ui, args):
    """Multinode chat: see who's connected and broadcast lines to them.
    Type /q to quit, /w <slot> <msg> to whisper, /list to see nodes."""
    from .multinode import run_chat_session
    await run_chat_session(ui.session)
    return None
async def _act_games(ui, args):
    f = _get_flags(ui.session)
    if f and f.no_games:
        return await _suspended(ui.session, 'games')
    await ui.session.write(_CLR)
    from .door_menu_addon import available
    if available():
        await ui.session.games.show_menu()
        return None
    return await _picker_goto_or_stock('game_center', 'game_center', ui.session.games.show_menu)


async def _act_game_door_list(ui, args):
    """Leaf action for an admin-editable game_center menu item -- the
    Door Games list, same as picking '1' on the stock Game Center
    menu. Re-checks no_games directly (not just relying on _act_games'
    own gate above) since an admin-added menu item elsewhere could
    reach game_center via a plain 'goto' action_args, bypassing
    _act_games entirely -- same defense-in-depth reasoning as
    _sysop_cfg_tool's own double SSH-only gate."""
    f = _get_flags(ui.session)
    if f and f.no_games:
        return await _suspended(ui.session, 'games')
    await ui.session.write(_CLR)
    await ui.session.games.show_door_menu()
    return None


async def _act_game_number_guess(ui, args):
    """Leaf action for an admin-editable game_center menu item -- the
    built-in Number Guessing game, same as picking '2' on the stock
    Game Center menu. See _act_game_door_list's docstring for why
    no_games is re-checked here too."""
    f = _get_flags(ui.session)
    if f and f.no_games:
        return await _suspended(ui.session, 'games')
    await ui.session.write(_CLR)
    await ui.session.games.play_number_guess()
    return None


async def _act_dialout(ui, args):
    """Open the dial-out / BBS travel menu — telnet/SSH OUT to other BBSes."""
    from .dialout import DialoutMenu
    await DialoutMenu(ui.session).show_menu()
    return None


async def _act_ansi(ui, args):
    """Show a sysop-defined ANSI screen by slot name, then return to caller."""
    if not args:
        await ui.session.write("\r\nMenu config error: ansi action_args needed.\r\n")
        return None
    try:
        await ui.session._show_ansi_screen(args.strip(), force_pause=True)
    except Exception:
        logger.exception('ansi action failed for slot %r', args)
    return None


async def _act_wall(ui, args):
    """Launch the graffiti wall."""
    try:
        from .wall import show_wall
        await show_wall(ui.session)
    except Exception:
        logger.exception('wall action failed')
    return None


async def _act_lastcallers(ui, args):
    """Show the paginated Last Callers list."""
    try:
        from .lastcallers import show_last_callers
        await show_last_callers(ui.session, args)
    except Exception:
        logger.exception('lastcallers action failed')
    return None


async def _act_fsxnet_ibol(ui, args):
    """Launch the fsxNet IBOL (InterBBS Oneliners) wall."""
    try:
        from .fsxnet_ibol import show_oneliner_wall
        await show_oneliner_wall(ui.session)
    except Exception:
        logger.exception('fsxnet_ibol action failed')
    return None


async def _act_fsxnet_iblc(ui, args):
    """Show the fsxNet IBLC (InterBBS Last Callers) feed + BBS directory."""
    try:
        from .fsxnet_iblc import show_last_callers
        await show_last_callers(ui.session, args)
    except Exception:
        logger.exception('fsxnet_iblc action failed')
    return None


async def _act_exec(ui, args):
    """Run an external program with the user's terminal attached.

    `args` is either a plain command line ("/usr/local/bin/weather --zip 12345")
    or a JSON object with keys:
      - cmd:      shell command to run (required)
      - name:     friendly name for the dropfile + logging (optional)
      - dropfile: any door drop file type ('door.sys', 'door.sys.gap',
                  'dorinfo', 'door32.sys', 'door32.sys.local', 'chain.txt',
                  'sfdoors.dat', 'bbsdev.drp') or null (optional)
      - cwd:      working directory (optional)

    The session is bridged to the child process's stdin/stdout — output
    is forwarded to the user, keystrokes are forwarded to the child, until
    the child exits. Sysop must already trust whatever they put here;
    this is a sysop-only configuration field.
    """
    import json
    import asyncio
    import os as _os
    from anetbbs.core.session import CarrierLost

    # Defense-in-depth backstop found in a full access-control audit:
    # the engine's dispatch has no per-action_type gate of its own --
    # access is enforced purely by min_access filtering which hotkeys
    # are even offered (see build_hotkey_map()). That's fine for most
    # action types since their own handlers re-check (e.g. 'sysop'
    # hard-checks is_admin downstream), but exec runs an arbitrary
    # sysop-configured shell command as the BBS service user with NO
    # such backstop -- a custom menu item left at the model's default
    # min_access=0 (confirmed: menu_admin.py's own seed_samples() ships
    # exactly this footgun) would otherwise let any logged-in user run
    # it. This action type is sysop-only by design (see docstring); make
    # that non-optional regardless of the menu item's own min_access.
    if not (ui.session.user or {}).get('is_admin'):
        await ui.session.write("\r\nAccess denied.\r\n")
        return None

    if not args:
        await ui.session.write("\r\nMenu config error: exec action_args required.\r\n")
        return None
    cmd = None
    cfg = {}
    try:
        cfg = json.loads(args)
        if isinstance(cfg, dict):
            cmd = cfg.get('cmd')
        else:
            cfg = {}
    except (ValueError, TypeError):
        cmd = args
        cfg = {'cmd': cmd}
    if not cmd:
        await ui.session.write("\r\nMenu config error: no 'cmd' in exec action.\r\n")
        return None

    name = cfg.get('name') or 'External program'
    dropfile = (cfg.get('dropfile') or '').lower() or None
    cwd = cfg.get('cwd') or None

    # Optional drop file, written by the same code as door games
    # (games.dropfile.write_drop_file, every type it knows) into a
    # private folder of this launch's own. It used to go in
    # temp/node<slot>, which door games numbered per game also use, so
    # the two could overwrite each other's file (door audit C6).
    user = ui.session.user or {}
    drop_dir = None
    drop_path = None
    node_number = getattr(getattr(ui.session, '_node_entry', None), 'slot', None) or 1
    _minutes = 60
    bbs_name = _os.environ.get('BBS_NAME', 'ANetBBS')
    try:
        # NEVER import anetbbs.web_app here — it triggers
        # eventlet.monkey_patch() which corrupts threading in the
        # telnet/SSH/rlogin processes.
        with _app().app_context():
            # Real remaining time, not a flat 60 -- same as
            # games/door_runner.py's launch_door_game().
            from ..core.time_budget import compute_remaining_minutes
            _minutes = compute_remaining_minutes(
                user.get('id') or 0, bool(user.get('is_admin')))
    except Exception:
        logger.exception('exec: could not work out the time left')
    if dropfile:
        try:
            from ..games.dropfile import write_drop_file, KNOWN_DROP_TYPES
            if dropfile not in KNOWN_DROP_TYPES:
                logger.warning('exec %s: unknown dropfile type %r; running '
                               'without one', name, dropfile)
            else:
                drop_dir = _exec_drop_dir()
                from types import SimpleNamespace
                # A pipe-connected program: the door32.sys stdio form.
                fake_game = SimpleNamespace(
                    drop_file_type=dropfile, drop_file_path=drop_dir + _os.sep,
                    game_type='door_native', slug='exec')
                with _app().app_context():
                    drop_path = write_drop_file(user, fake_game, node_number,
                                                _minutes, bbs_name)
        except Exception:
            logger.exception('dropfile write failed; running without one')

    # Substitute simple variables in the command.
    #
    # Real gap found in a security/performance audit: these values used
    # to be spliced into the shell command string raw, with no quoting.
    # Usernames are already restricted to a safe-looking charset at
    # registration (see auth.py's RegisterForm username Regexp), but
    # that charset still allows spaces and apostrophes -- either one
    # can still break a sysop-authored command template's OWN quoting
    # (e.g. `mydoor -u '{user}'`), turning what the sysop intended as
    # one quoted argument into multiple, or reopening a quote the
    # template didn't expect to be reopened. shlex.quote() makes every
    # substituted value safe to splice into ANY shell command
    # regardless of the surrounding template's own quoting style.
    subs = {
        '{user}':     shlex.quote(user.get('username', '')),
        '{userid}':   shlex.quote(str(user.get('id', ''))),
        '{dropdir}':  shlex.quote(drop_dir or ''),
    }
    rendered = cmd
    for k, v in subs.items():
        rendered = rendered.replace(k, v)

    # The same BBS_* / SBBSNNUM / BBSDEV_DRP variables a door game gets.
    child_env = dict(_os.environ)
    try:
        from types import SimpleNamespace
        from ..games.door_runner import _apply_door_env
        _apply_door_env(child_env,
                        SimpleNamespace(slug='exec', id=0, drop_file_type=dropfile,
                                        synchronet_exec_dir=None),
                        user, node_number, _minutes, bbs_name,
                        drop_path)
    except Exception:
        logger.exception('exec: door environment setup failed')

    await ui.session.write(f"\r\n[ Launching {name}... ]\r\n")
    try:
        proc = await asyncio.create_subprocess_shell(
            rendered,
            stdin=asyncio.subprocess.PIPE,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.STDOUT,
            cwd=cwd,
            env=child_env,
        )
    except Exception as exc:
        _remove_exec_drop_dir(drop_dir)
        await ui.session.write(f"\r\nFailed to launch: {exc}\r\n")
        return None

    async def pump_out():
        """Forward child stdout to the BBS terminal."""
        try:
            while True:
                chunk = await proc.stdout.read(1024)
                if not chunk:
                    break
                try:
                    await ui.session.write(chunk.decode('cp437',
                                                        errors='replace'))
                except Exception:
                    break
        except asyncio.CancelledError:
            raise
        except Exception:
            logger.exception('exec stdout pump failed')

    async def pump_in():
        """Forward terminal keystrokes to child stdin (raw bytes)."""
        try:
            while proc.returncode is None:
                buf = await ui.session.read_raw(64)
                if not buf:
                    break
                try:
                    proc.stdin.write(buf)
                    await proc.stdin.drain()
                except (BrokenPipeError, ConnectionResetError):
                    break
        except asyncio.CancelledError:
            raise
        except CarrierLost:
            # Real gap found in a security/performance audit: the
            # user's connection is gone, but nothing here ever told
            # the CHILD PROCESS that -- `await proc.wait()` down in
            # the caller has no idea this pump died, so a child that
            # just sits reading its now-abandoned stdin (rather than
            # itself noticing EOF) kept the whole exec action --and
            # therefore the ENTIRE session, since run_menu()'s
            # dispatch awaits this action synchronously -- blocked
            # alive indefinitely after the user physically
            # disconnected. Same v1.0.21-shaped "state persists past
            # when the underlying connection is actually gone" leak
            # this audit specifically looks for. End the child so
            # proc.wait() actually unblocks and the session can tear
            # down normally -- but as a door gets: end of input first,
            # and the same grace to save and exit before it is killed
            # (it used to be killed at once).
            try:
                proc.stdin.close()
            except Exception:
                pass
            from ..games.door_runner import _exit_grace_seconds
            try:
                await asyncio.wait_for(proc.wait(), timeout=_exit_grace_seconds())
            except (asyncio.TimeoutError, Exception):
                pass
            try:
                if proc.returncode is None:
                    proc.kill()
            except Exception:
                pass
        except Exception:
            logger.exception('exec stdin pump failed')

    has_read_raw = hasattr(ui.session, 'read_raw')
    out_task = asyncio.create_task(pump_out())
    in_task = asyncio.create_task(pump_in()) if has_read_raw else None
    try:
        await proc.wait()
    finally:
        try:
            if proc.returncode is None:
                proc.terminate()
        except Exception:
            pass
        if in_task:
            in_task.cancel()
            try:
                await in_task
            except (asyncio.CancelledError, Exception):
                pass
        # Real CI-only bug found live (2026-09-01): cancelling out_task
        # immediately after proc.wait() returns is racy -- the child's
        # stdout pipe can still have its last chunk sitting unread at
        # that exact moment (proc.wait() only guarantees the child has
        # exited, not that pump_out()'s current/next read() has been
        # serviced by the event loop yet). Rarely loses on a quiet
        # local machine; a loaded/shared CI runner hit it often enough
        # to silently truncate or drop a short-lived command's entire
        # output. Give pump_out() a bounded window to drain to EOF
        # naturally instead of yanking it out from under a pending
        # read; only cancel if it's still going after that (a child
        # that leaked its stdout fd to a grandchild process).
        try:
            await asyncio.wait_for(out_task, timeout=2.0)
        except asyncio.TimeoutError:
            out_task.cancel()
            try:
                await out_task
            except (asyncio.CancelledError, Exception):
                pass
        except Exception:
            pass

    _remove_exec_drop_dir(drop_dir)
    await ui.session.write(f"\r\n[ {name} exited (rc={proc.returncode}) ]\r\n")
    return None


def _exec_drop_dir():
    """A new private folder under the BBS temp folder for one exec
    launch's drop file: 'e' plus four base-36 characters, no longer than
    the temp/node1 it replaces (some door kits cut a drop file path at 59
    bytes)."""
    import os as _os
    import secrets
    from ..games.node_paths import temp_root
    root = temp_root()
    _os.makedirs(root, exist_ok=True)
    digits = '0123456789abcdefghijklmnopqrstuvwxyz'
    for _ in range(50):
        path = _os.path.join(root, 'e' + ''.join(secrets.choice(digits)
                                                 for _ in range(4)))
        try:
            _os.mkdir(path, 0o700)
        except FileExistsError:
            continue
        if _os.name != 'nt':
            _os.chmod(path, 0o700)
        return path
    raise OSError('no free exec drop folder name')


def _remove_exec_drop_dir(path):
    """Delete a folder made by _exec_drop_dir(), and nothing else."""
    import os as _os
    import re
    import shutil
    if not path:
        return
    try:
        from ..games.node_paths import temp_root
        if (_os.path.dirname(_os.path.realpath(path)) == _os.path.realpath(temp_root())
                and re.fullmatch(r'e[0-9a-z]{4}', _os.path.basename(path))
                and not _os.path.islink(path)):
            shutil.rmtree(path, ignore_errors=True)
    except Exception:
        logger.exception('exec drop folder cleanup failed')


async def _act_page(ui, args):
    """Page the sysop — record + emit a real-time toast on web admin tabs."""
    await ui.session.write(
        '\r\nPage the sysop:\r\n'
        '  Type a one-line message (or just Enter to cancel).\r\n')
    msg = await ui.session.read_line('Message: ')
    if not msg or not msg.strip():
        await ui.session.write('\r\nCancelled.\r\n')
        return None
    try:
        from .sysop_paging import page_sysop
        wname = type(ui.session.writer).__name__.lower()
        proto = 'ssh' if 'ssh' in wname else ('rlogin' if 'rlogin' in wname else 'telnet')
        page_id = page_sysop(ui.session.user['id'], msg.strip(), service=proto)
    except Exception:
        page_id = 0
    if page_id:
        await ui.session.write(
            f'\r\nSysop has been paged. Reference #{page_id}.\r\n')
    else:
        await ui.session.write(
            '\r\nCould not record your page (logged for review).\r\n')
    return None


_ACTIONS = {
    'goto': _act_goto,
    'logoff': _act_logoff,
    'door': _act_door,
    'boards': _act_boards,
    'pm': _act_pm,
    'pm_send': _act_pm_send,
    'mail': _act_mail,
    'mail_send': _act_mail_send,
    'imsg': _act_imsg,
    'imsg_send': _act_imsg_send,
    'bbs_directory': _act_bbs_directory,
    'bulletins': _act_bulletins,
    'echo': _act_echo,
    'echo_post': _act_echo_post,
    'files': _act_files,
    'who': _act_who,
    'profile': _act_profile,
    'edit_prof': _act_edit_prof,
    'passwd': _act_passwd,
    'sysop': _act_sysop,
    'chat': _act_chat,
    'rss': _act_rss,
    'guru': _act_guru,
    'ebooks': _act_ebooks,
    'games': _act_games,
    'page': _act_page,
    'dialout': _act_dialout,
    'ansi': _act_ansi,
    'wall': _act_wall,
    'lastcallers': _act_lastcallers,
    'fsxnet_ibol': _act_fsxnet_ibol,
    'fsxnet_iblc': _act_fsxnet_iblc,
    'exec': _act_exec,
    'multinode': _act_multinode,
    'chat_local': _act_chat_local,
    'chat_irc': _act_chat_irc,
    'chat_mrc': _act_chat_mrc,
    'game_door_list': _act_game_door_list,
    'game_number_guess': _act_game_number_guess,
    'sysop_users': _act_sysop_users,
    'sysop_boards': _act_sysop_boards,
    'sysop_echomail': _act_sysop_echomail,
    'sysop_games': _act_sysop_games,
    'sysop_wall': _act_sysop_wall,
    'sysop_file_queue': _act_sysop_file_queue,
    'sysop_events': _act_sysop_events,
    'sysop_rss_admin': _act_sysop_rss_admin,
    'sysop_login_modules': _act_sysop_login_modules,
    'sysop_notifications': _act_sysop_notifications,
    'sysop_registry': _act_sysop_registry,
    'sysop_callers': _act_sysop_callers,
    'sysop_node_monitor': _act_sysop_node_monitor,
    'sysop_status': _act_sysop_status,
    'sysop_cfg_tool': _act_sysop_cfg_tool,
    'sysop_anetdraw': _act_sysop_anetdraw,
}


def _user_access_level(user):
    """Return an access integer for the user.
    Sysops are forced to >=100. Otherwise honor user.access_level.
    """
    if user.get('is_admin'):
        return max(100, user.get('access_level') or 100)
    return user.get('access_level') or 10


def _apply_menu_translations(menu_name, title, item_list, lang):
    """Look up MenuTranslation overrides for one menu render and return
    (translated_title, translated_item_list). No-op (returns the inputs
    unchanged) for 'en' or a falsy lang, so the common case does zero
    extra queries.

    Keys are derived from menu_name + hotkey (f'menu.{menu_name}.title',
    f'menu.{menu_name}.item.{hotkey}') rather than a dedicated column --
    BbsMenu.name is DB-unique so there's no cross-menu collision. Falls
    back to the source text when no translation row exists for a given
    key, matching MenuTranslation's own docstring. One batched query for
    the whole menu, not one per item.

    Bundled Spanish labels only apply to unchanged default entries, so
    seeding the language pack cannot replace a sysop's custom wording
    or a repurposed hotkey. A translation edited away from the bundled
    value remains an explicit override and applies to custom entries.

    Must be called inside an app context (queries MenuTranslation).
    Pulled out of run_menu() as its own function so it's testable without
    driving the full async menu-render loop.
    """
    if not lang or lang == 'en':
        return title, item_list

    from anetbbs.features.i18n import DEFAULT_TRANSLATIONS, get_translations

    title_key = f'menu.{menu_name}.title'
    item_keys = [f'menu.{menu_name}.item.{hk}' for hk, _l, _a, _ar in item_list]
    translations = get_translations(lang, [title_key] + item_keys)

    bundled = DEFAULT_TRANSLATIONS.get('es', {}) if lang == 'es' else {}
    default_menu = next((menu for menu in DEFAULT_MENUS
                         if menu['name'] == menu_name), None)

    new_title = translations.get(title_key, title)
    if (title_key in bundled and new_title == bundled[title_key]
            and (not default_menu or title != default_menu['title'])):
        new_title = title

    default_items = ({item['hotkey']: item for item in default_menu['items']}
                     if default_menu else {})
    new_item_list = []
    for hk, label, action_type, action_args in item_list:
        key = f'menu.{menu_name}.item.{hk}'
        translated = translations.get(key, label)
        if key in bundled and translated == bundled[key]:
            default = default_items.get(hk)
            if (not default or (label, action_type, action_args or '') !=
                    (default['label'], default['action_type'],
                     default.get('action_args') or '')):
                translated = label
        new_item_list.append((hk, translated, action_type, action_args))
    return new_title, new_item_list


def _load_menu_art_from_disk(menus_dir, menu_name, mode):
    """Look up a menu's file-based ANSI/ASCII art override on disk, if
    any -- extracted out of run_menu() as its own pure function so this
    lookup (and the SAUCE-stripping it does) can be tested directly
    without needing to drive the whole interactive menu loop.

    wide : {menus_dir}/{menu_name}132.ans → {menu_name}.ans
    ansi : {menus_dir}/{menu_name}.ans
    ascii: {menus_dir}/{menu_name}.asc

    Returns (screen_text, is_plain_text). screen_text is '' if no
    override file exists or it couldn't be read -- caller falls back to
    the menu's own DB-stored `ansi_screen` field in that case (not
    applicable in ascii mode, which has no DB fallback).
    """
    import os as _os
    import re as _re
    from .sauce import strip as _strip_sauce

    # Path-traversal-shaped pattern found in a follow-up audit: menu_name
    # is BbsMenu.name, sysop-set via Admin -> BBS Menus with no character
    # restriction, never sanitized before reaching this join -- sibling
    # of the same bug already fixed in ansi_ui.py's load_menu_ansi()
    # 'slot' parameter. Restricting to the identifier-like charset every
    # real menu name already uses can't break any legitimate menu while
    # making a '..'/'/' segment simply not match any real file.
    menu_name = _re.sub(r'[^A-Za-z0-9_-]', '', menu_name or '')

    if mode == 'ascii':
        path = _os.path.join(menus_dir, f'{menu_name}.asc')
        if _os.path.exists(path):
            try:
                with open(path, 'rb') as fh:
                    return _strip_sauce(fh.read()).decode('latin-1'), True
            except Exception:
                pass
        return '', False

    candidates = ([f'{menu_name}132.ans', f'{menu_name}.ans'] if mode == 'wide'
                  else [f'{menu_name}.ans'])
    for fname in candidates:
        path = _os.path.join(menus_dir, fname)
        if _os.path.exists(path):
            try:
                with open(path, 'rb') as fh:
                    return _strip_sauce(fh.read()).decode('latin-1'), False
            except Exception:
                pass
            break
    return '', False


async def run_menu(session, start='main'):
    """Run the data-driven menu loop starting at *start* menu name.
    Falls back to BBSMenuUI.show_main() if no menus exist in the DB."""
    ui = BBSMenuUI(session)

    # Bootstrap: if no menus defined, use the hard-coded UI as fallback
    from anetbbs.models import BbsMenu, BbsMenuItem
    with _app().app_context():
        n = BbsMenu.query.count()
    if n == 0:
        logger.info('No BbsMenu rows — falling back to hard-coded BBSMenuUI')
        await ui.show_main()
        return

    current = start
    while True:
        # Drain any sysop replies into the user's terminal before drawing
        # the next menu. Keeps the conversation flowing without blocking
        # them from continuing whatever they were doing.
        try:
            from .sysop_paging import pop_messages
            pending = pop_messages(session.user.get('id'))
            if pending:
                await session.write('\r\n\x1b[1;31m=== Sysop Reply ===\x1b[0m\r\n')
                for m in pending:
                    await session.write(
                        f'\x1b[31m[{m["sender"]}]\x1b[0m {m["text"]}\r\n')
                await session.write('\r\n')
        except Exception:
            pass

        # Same idea, for anything notify()'d since login (echomail/QWK
        # replies addressed to this user, etc.) -- the "while already
        # online" half of the login-time notification banner.
        try:
            from .notify import check_new_notifications
            await check_new_notifications(session)
        except Exception:
            pass

        from .door_menu_addon import available as lightbar_available
        if current == 'game_center' and lightbar_available():
            from anetbbs.models import User as _LightbarUser, db as _lightbar_db
            with _app().app_context():
                live_user = _lightbar_db.session.get(_LightbarUser, session.user.get('id'))
                if live_user is not None:
                    session.user['access_level'] = live_user.access_level
                    session.user['is_admin'] = bool(live_user.is_admin)
                target = BbsMenu.query.filter_by(name=current).first()
                allowed = target is None or target.min_access <= _user_access_level(session.user)
            if allowed:
                await session.games.show_menu()
            else:
                await session.write('\r\nAccess denied.\r\n')
            current = 'main'
            continue

        with _app().app_context():
            # Real gap found in a security/performance audit: `access`
            # used to be computed ONCE from session.user before this
            # while loop even started -- session.user is a plain dict
            # snapshotted at login and never re-validated (see
            # core/session.py's _start_kick_watchdog docstring for the
            # identical is_active/is_locked gap already fixed there).
            # An admin promoting/demoting a user's access_level (or
            # flipping is_admin) mid-session had ZERO effect on an
            # already-connected terminal session's menu-item gating
            # until they reconnected -- unlike the web session path,
            # where flask_login's user_loader re-fetches the User row
            # fresh on every single request. Refreshed here, on the
            # same per-iteration DB round-trip this loop already makes
            # for the menu lookup itself, so a live access change takes
            # effect on the user's very next menu action rather than
            # requiring a reconnect.
            try:
                from anetbbs.models import User as _User, db as _db
                _u = _db.session.get(_User, (session.user or {}).get('id'))
                if _u is not None:
                    session.user['access_level'] = _u.access_level or 10
                    session.user['is_admin'] = bool(_u.is_admin)
            except Exception:
                pass
            access = _user_access_level(session.user)

            menu = BbsMenu.query.filter_by(name=current).first()
            if not menu:
                # Real High finding from a security/performance audit: a
                # broken `goto` target (a sysop deleted/renamed a
                # submenu that's still linked from elsewhere, or typo'd
                # one when saving a menu item) used to write an error
                # and `return` here -- which unwinds all the way out of
                # run_menu() and, per core/session.py's top-level
                # finally: block, kills the user's ENTIRE session
                # (disconnects them) instead of just failing that one
                # navigation. petscii_ui.py's own menu loop already
                # fails safe into its hardcoded default menu for the
                # identical bug shape; the ANSI/main menu engine never
                # got the same fix. Mirror it here rather than
                # dead-ending the session.
                logger.warning(
                    "goto target menu %r not found; falling back to "
                    "the hardcoded default menu", current)
                await ui.show_main()
                return
            if menu.min_access > access:
                await session.write("\r\nAccess denied.\r\n")
                return
            items = (BbsMenuItem.query
                     .filter_by(menu_id=menu.id, is_visible=True)
                     .filter(BbsMenuItem.min_access <= access)
                     .order_by(BbsMenuItem.sort_order, BbsMenuItem.id)
                     .all())
            # Detach into plain tuples for use outside the app context
            title = menu.title
            prompt = menu.prompt or 'Choice: '
            item_list = [(it.hotkey.upper(), it.label, it.action_type, it.action_args)
                         for it in items]

            # Menu translation overrides (MenuTranslation) -- previously
            # defined in the schema but never read anywhere.
            lang = (session.user.get('language') or 'en') if isinstance(session.user, dict) else 'en'
            title, item_list = _apply_menu_translations(menu.name, title, item_list, lang)
            # CP437 supports Spanish lowercase accents but lacks several
            # uppercase forms (such as Ú in MENÚ). Keep the source case
            # when uppercasing would turn a valid title into replacement
            # characters in the terminal's negotiated encoding.
            display_title = title.upper()
            try:
                display_title.encode(getattr(session, 'encoding', 'cp437'))
            except (UnicodeEncodeError, LookupError):
                display_title = title
            # Mode-aware screen content lookup, mods-first (same
            # precedence every other data/mods/ override in this
            # project already uses -- see ansi_ui.py's load_menu_ansi()
            # and docs/35-mods-directory.md). Real gap found live:
            # data/mods/text/menus/ was never checked here at all, only
            # the older data/text/menus/, so a sysop dropping a file in
            # the documented, update-safe mods/ location for a
            # database-driven menu (including chat_systems/game_center/
            # sysop_tools, all of which render through this exact path)
            # silently had no effect.
            # wide : {name}132.ans → {name}.ans, checked in mods/ then data/text/menus/, then DB ANSI field
            # ansi : {name}.ans, checked in mods/ then data/text/menus/, then DB ANSI field
            # ascii: {name}.asc, checked in mods/ then data/text/menus/ (no DB -- it has ANSI content)
            import os as _os
            from flask import current_app as _ca
            _mode = getattr(session, 'term_mode', 'ansi')
            _data_dir = _ca.config.get('DATA_DIR', '')
            _mods_menus_dir = _os.path.join(_data_dir, 'mods', 'text', 'menus')
            _menus_dir = _os.path.join(_data_dir, 'text', 'menus')
            screen, is_plain_text = _load_menu_art_from_disk(_mods_menus_dir, menu.name, _mode)
            if not screen:
                screen, is_plain_text = _load_menu_art_from_disk(_menus_dir, menu.name, _mode)
            if _mode != 'ascii' and not screen:
                screen = menu.ansi_screen or ''

        # ANSI palette
        RESET = '\x1b[0m'
        BOLD  = '\x1b[1m'
        # Foregrounds (bright = bold + base color, classic ANSI.SYS
        # convention -- bare 90-97 aixterm codes aren't recognized by
        # MagiTerm/NetRunner/PuTTY, see ansi_ui.FG for the full story)
        FG = {
            'cyan':  '\x1b[1;36m', 'yel': '\x1b[1;33m', 'grn': '\x1b[1;32m',
            'wht':   '\x1b[1;37m', 'dim': '\x1b[37m',   'red': '\x1b[1;31m',
            'blu':   '\x1b[1;34m', 'mag': '\x1b[1;35m', 'gry': '\x1b[1;30m',
        }
        BG = {
            'blu': '\x1b[44m', 'cya': '\x1b[46m', 'red': '\x1b[41m',
            'blk': '\x1b[40m',
        }

        # Factored into a closure (not just inline code) so it can also
        # serve as read_key()'s on_afk_redraw hook -- real gap found
        # live: the AFK screensaver's own screen-clear wiped this whole
        # menu, and read_key()'s own fallback redraw only had `prompt`
        # ("Choice: ") to work with, so a caller coming back from AFK
        # saw a bare prompt with no menu until they pressed ANOTHER key.
        # Closing over this iteration's own already-computed title/
        # item_list/screen/etc means a redraw mid-wait shows exactly
        # what was on screen before AFK triggered, not a stale value
        # from a different menu.
        async def _draw_menu():
            if _mode == 'enhanced':
                # Auto-generated graphical menu for the ANetBBS Enhanced
                # Client (see the "ANetBBS Enhanced Client" plan and
                # anetbbs/core/enhanced_server.py) -- sends the SAME
                # item_list rows already queried above as a structured
                # JSON message instead of ANSI text; a mouse click on
                # one of these becomes an ordinary synthesized
                # keystroke before it ever reaches the hotkey-dispatch
                # code below (_WSReaderAdapter.read() in
                # enhanced_server.py), so no new dispatch logic is
                # needed here. Custom .ans/.asc menu art is
                # intentionally not shown in this mode for v0 --
                # rendering arbitrary ANSI/ASCII art in the graphical
                # client is explicitly deferred.
                from .enhanced_protocol import encode_menu
                # Reset the persistent virtual-screen buffer
                # (session._enhanced_feed()) -- a structured menu
                # message is a completely separate client-side overlay
                # (shows its own #menu div, hides the screen canvas),
                # not something drawn into that buffer. Without this,
                # whatever cursor position/colors were left over from
                # before the menu appeared would carry into the FIRST
                # plain write() after the user picks an item.
                session._enhanced_vt_state = None
                session.writer.write(encode_menu(title, item_list).encode('utf-8'))
                await session._drain_protected()
                session._enhanced_menu_active = True
                return
            # Clear screen.  ASCII terminals get newlines; ANSI/wide get ESC[2J.
            if _mode == 'ascii':
                await session.write('\r\n' * 4)
            else:
                await session.write('\x1b[2J\x1b[H')

            if screen.strip():
                # Custom screen passthrough (ANSI art or plain .asc file).
                # Substitute Synchronet @CODE@ / Mystic |XX placeholders first.
                try:
                    from .display_codes import apply as _apply_codes
                    from .bbs_ui import _app as _bbs_app
                    import anetbbs as _anetbbs_pkg
                    _cfg = _bbs_app().config
                    rendered = _apply_codes(
                        screen,
                        user=session.user,
                        bbs_name=_cfg.get('BBS_NAME', ''),
                        sysop=_cfg.get('SYSOP_NAME', ''),
                        node=(getattr(session, '_node_entry', None).slot
                              if getattr(session, '_node_entry', None) else 1),
                        version=getattr(_anetbbs_pkg, '__version__', 'v1.0a'),
                    )
                except Exception:
                    rendered = screen
                if is_plain_text:
                    await session.write(rendered)
                else:
                    # Write as raw bytes to preserve CP437 high-byte characters.
                    # session.write() re-encodes strings as CP437, which corrupts
                    # content decoded from latin-1: e.g. U+00DC (from byte 0xDC ▄)
                    # re-encodes to CP437 byte 0x9A (Ü) — wrong glyph on terminal.
                    #
                    # This bypasses session.write() entirely, so it also
                    # bypassed the NodeSpy live screen mirror -- a real
                    # live bug report: a custom ANSI menu screen (exactly
                    # this path, since most real BBS main menus have one)
                    # never reached the mirror at all, leaving it stuck
                    # showing whatever the PREVIOUS screen was,
                    # indefinitely, since nothing ever told it this
                    # screen replaced it. Tee the same content a real
                    # CP437 terminal would see, cp437-decoded (not
                    # latin-1) to recover real Unicode glyphs for the
                    # browser-rendered mirror -- same convention
                    # _show_ansi_screen's own 'enhanced' branch uses.
                    try:
                        session.writer.write(rendered.encode('latin-1'))
                        await session._drain_protected()
                        session._spy_tee(
                            rendered.encode('latin-1').decode('cp437', errors='replace'))
                    except (UnicodeEncodeError, AttributeError):
                        await session.write(rendered)
                await session.write("\r\n")
            elif _mode == 'ascii':
                # ASCII auto-render: plain text, no escape codes, ASCII box chars.
                inner_w = 64
                bar = '+' + '-' * (inner_w - 2) + '+'
                cell = f'| {display_title}'.ljust(inner_w - 1) + '|'
                await session.write(f"{bar}\r\n{cell}\r\n{bar}\r\n")

                # Single-column item list for ASCII readability
                for hk, lbl, _, _ in item_list:
                    line = f"  [{hk}] {lbl}"
                    await session.write(line + '\r\n')

                await session.write('-' * inner_w + '\r\n')
            else:
                # ANSI/wide auto-render.
                inner_w = 128 if _mode == 'wide' else 64
                top_bar = '▄' * inner_w
                bot_bar = '▀' * inner_w
                await session.write(f"{FG['cyan']}{BG['blk']}{top_bar}{RESET}\r\n")
                cell = f"╣ {display_title} ╠".center(inner_w)
                await session.write(
                    f"{BG['cya']}{FG['wht']}{BOLD}{cell}{RESET}\r\n")
                await session.write(f"{FG['cyan']}{BG['blk']}{bot_bar}{RESET}\r\n")

                # Two-column item list — fits more options on one screen
                cols = 2
                col_w = (inner_w // cols) - 2
                items_padded = list(item_list)
                if len(items_padded) % cols:
                    items_padded += [None] * (cols - len(items_padded) % cols)
                for i in range(0, len(items_padded), cols):
                    pieces = []
                    for j in range(cols):
                        it = items_padded[i + j]
                        if it is None:
                            pieces.append(' ' * col_w)
                            continue
                        hk, lbl, _, _ = it
                        text = f"  [{hk}] {lbl}"
                        if len(text) > col_w:
                            text = text[:col_w - 1] + '>'
                        text = text.ljust(col_w)
                        text = text.replace(
                            f"[{hk}]",
                            f"{FG['yel']}{BOLD}[{hk}]{RESET}{FG['grn']}", 1)
                        pieces.append(f"{FG['grn']}{text}{RESET}")
                    await session.write(''.join(pieces) + '\r\n')

                await session.write(f"{FG['gry']}{'─' * inner_w}{RESET}\r\n")

            # NodeSpy heartbeat — log current menu so sysop's web panel can see.
            try:
                if hasattr(session, '_heartbeat_node'):
                    session._heartbeat_node(page=current,
                                            action=f'menu: {title}')
            except Exception:
                pass

            await session.write(f"\r\n{prompt}")

        await _draw_menu()

        # Single-key hotkey input — no Enter required. Bare Enter
        # falls through to a redraw.
        choice = await session.read_key('', on_afk_redraw=_draw_menu)
        if not choice:
            continue

        # Match a hotkey
        match = next((it for it in item_list if it[0] == choice), None)
        if match is None:
            await session.write(f"\r\nUnknown choice '{choice}'.\r\n")
            continue
        _, _, action_type, action_args = match
        action = _ACTIONS.get(action_type)
        if action is None:
            await session.write(f"\r\nMenu config error: unknown action_type '{action_type}'.\r\n")
            continue

        try:
            try:
                if hasattr(session, '_heartbeat_node'):
                    session._heartbeat_node(
                        action=f'{action_type}({action_args or ""})')
            except Exception:
                pass
            try:
                # "Who's on" fix: SessionPresence.set_page() used to be
                # called exactly once, at login -- so UserSession.page
                # (read by both the terminal Who's Online command and the
                # web /who/ page) was frozen at "main" for the rest of
                # every session, regardless of what the user actually did
                # next. This is the same dispatch point _heartbeat_node()
                # already fires from, so every top-level menu action
                # (games, chat, boards, files, echo, pm, ...) now updates
                # both presence tables.
                if getattr(session, 'presence', None) is not None:
                    session.presence.set_page(f'{action_type} {action_args or ""}'.strip())
            except Exception:
                pass
            try:
                # Activity-log detail: one row per top-level menu action.
                # 'goto' is pure menu-tree plumbing (submenu navigation),
                # not a user action worth logging.
                if action_type != 'goto' and hasattr(session, '_log_activity'):
                    session._log_activity(f'menu:{action_type}', action_args or None)
            except Exception:
                pass
            result = await action(ui, action_args)
        except Exception as exc:
            # Carrier dropped inside an action — propagate so the session
            # unwinds cleanly. Anything else: log + continue.
            from anetbbs.core.session import CarrierLost
            if isinstance(exc, CarrierLost):
                raise
            logger.exception('Menu action %s(%r) failed', action_type, action_args)
            try:
                await session.write("\r\nMenu action failed (see server log).\r\n")
            except CarrierLost:
                raise
            except Exception:
                pass
            continue

        if isinstance(result, tuple):
            kind = result[0]
            if kind == 'quit':
                return
            if kind == 'goto':
                current = result[1] or current
                continue


# ---------------------------------------------------------------------------
# Default menu seeding (called by web app startup if no menus exist)
# ---------------------------------------------------------------------------

DEFAULT_MENUS = [
    {
        'name': 'main', 'title': 'ANetBBS - Main Menu', 'is_default': True,
        'items': [
            {'hotkey': 'M', 'label': 'Message Boards', 'action_type': 'boards', 'sort_order': 10},
            {'hotkey': 'B', 'label': 'Bulletins', 'action_type': 'bulletins', 'sort_order': 20},
            {'hotkey': 'P', 'label': 'PM Inbox', 'action_type': 'pm', 'sort_order': 30},
            {'hotkey': 'N', 'label': 'New PM', 'action_type': 'pm_send', 'sort_order': 35},
            {'hotkey': 'I', 'label': 'InterBBS IM Inbox', 'action_type': 'imsg', 'sort_order': 36},
            {'hotkey': 'J', 'label': 'Send InterBBS IM', 'action_type': 'imsg_send', 'sort_order': 37},
            {'hotkey': 'V', 'label': 'BBS Directory', 'action_type': 'bbs_directory', 'sort_order': 38},
            {'hotkey': 'E', 'label': 'Echomail', 'action_type': 'echo', 'sort_order': 40},
            {'hotkey': 'C', 'label': 'Compose Echomail', 'action_type': 'echo_post', 'sort_order': 45},
            {'hotkey': 'F', 'label': 'File Library', 'action_type': 'files', 'sort_order': 50},
            {'hotkey': 'G', 'label': 'Game Center', 'action_type': 'games', 'sort_order': 60},
            {'hotkey': 'H', 'label': 'Chat', 'action_type': 'chat', 'sort_order': 70},
            {'hotkey': 'R', 'label': 'RSS News Reader', 'action_type': 'rss', 'sort_order': 75},
            {'hotkey': 'K', 'label': 'Ebook Reader', 'action_type': 'ebooks', 'sort_order': 76},
            {'hotkey': 'L', 'label': 'Ask Anet (Help Guru)', 'action_type': 'guru', 'sort_order': 77},
            {'hotkey': 'U', 'label': "Who's Online", 'action_type': 'who', 'sort_order': 80},
            {'hotkey': 'A', 'label': 'Page Sysop', 'action_type': 'page', 'sort_order': 85},
            {'hotkey': 'D', 'label': 'Dial Out (visit other BBSes)', 'action_type': 'dialout', 'sort_order': 86},
            {'hotkey': 'Y', 'label': 'Your Profile', 'action_type': 'profile', 'sort_order': 90},
            {'hotkey': 'X', 'label': 'Edit Profile', 'action_type': 'edit_prof', 'sort_order': 95},
            {'hotkey': 'W', 'label': 'Change Password', 'action_type': 'passwd', 'sort_order': 100},
            {'hotkey': 'S', 'label': 'Sysop Tools', 'action_type': 'sysop', 'sort_order': 200, 'min_access': 100},
            {'hotkey': 'Z', 'label': 'Internet Mail', 'action_type': 'mail', 'sort_order': 997},
            {'hotkey': 'O', 'label': 'Send Internet Mail', 'action_type': 'mail_send', 'sort_order': 998},
            {'hotkey': 'Q', 'label': 'Logoff', 'action_type': 'logoff', 'sort_order': 999},
        ],
    },
    # The three picker screens below are seeded (and top-up-backfilled
    # on upgrade, same as 'main' above) so they're admin/anetbbs-cfg
    # editable by default, matching today's exact stock hotkeys/order --
    # a sysop can freely add/remove/reorder/relabel items from here,
    # or delete the whole menu to fall back to the hardcoded picker
    # (_picker_goto_or_stock()'s tier-3 fallback). Not entry points
    # themselves (is_default left False) -- only reached via the
    # 'chat'/'games'/'sysop' actions on 'main' (or any other menu),
    # exactly like a sysop-built custom sub-menu already works. See
    # docs/35-mods-directory.md.
    {
        'name': 'chat_systems', 'title': 'Chat Systems',
        'items': [
            {'hotkey': '1', 'label': 'Local Chat', 'action_type': 'chat_local', 'sort_order': 10},
            {'hotkey': '2', 'label': 'IRC Chat (A-Net IRC)', 'action_type': 'chat_irc', 'sort_order': 20},
            {'hotkey': '3', 'label': 'MRC Chat (Inter-BBS)', 'action_type': 'chat_mrc', 'sort_order': 30},
            {'hotkey': 'Q', 'label': 'Return to Main Menu', 'action_type': 'goto', 'action_args': 'main', 'sort_order': 999},
        ],
    },
    {
        'name': 'game_center', 'title': 'Game Center',
        'items': [
            {'hotkey': '1', 'label': 'Door Games (LORD, TradeWars, etc.)', 'action_type': 'game_door_list', 'sort_order': 10},
            {'hotkey': '2', 'label': 'Number Guessing (built-in)', 'action_type': 'game_number_guess', 'sort_order': 20},
            {'hotkey': 'Q', 'label': 'Return to Main Menu', 'action_type': 'goto', 'action_args': 'main', 'sort_order': 999},
        ],
    },
    {
        'name': 'sysop_tools', 'title': 'Sysop Tools', 'min_access': 100,
        'items': [
            {'hotkey': 'U', 'label': 'Users', 'action_type': 'sysop_users', 'min_access': 100, 'sort_order': 10},
            {'hotkey': 'B', 'label': 'Boards/Bulletins', 'action_type': 'sysop_boards', 'min_access': 100, 'sort_order': 20},
            {'hotkey': 'E', 'label': 'Echomail/Hub', 'action_type': 'sysop_echomail', 'min_access': 100, 'sort_order': 30},
            {'hotkey': 'G', 'label': 'Games', 'action_type': 'sysop_games', 'min_access': 100, 'sort_order': 40},
            {'hotkey': 'W', 'label': 'Wall', 'action_type': 'sysop_wall', 'min_access': 100, 'sort_order': 50},
            {'hotkey': 'F', 'label': 'File Queue', 'action_type': 'sysop_file_queue', 'min_access': 100, 'sort_order': 60},
            {'hotkey': 'V', 'label': 'Events', 'action_type': 'sysop_events', 'min_access': 100, 'sort_order': 70},
            {'hotkey': 'R', 'label': 'RSS Feeds', 'action_type': 'sysop_rss_admin', 'min_access': 100, 'sort_order': 80},
            {'hotkey': 'L', 'label': 'Login Modules', 'action_type': 'sysop_login_modules', 'min_access': 100, 'sort_order': 90},
            {'hotkey': 'N', 'label': 'Notifications', 'action_type': 'sysop_notifications', 'min_access': 100, 'sort_order': 100},
            {'hotkey': 'P', 'label': 'Registry/Peers', 'action_type': 'sysop_registry', 'min_access': 100, 'sort_order': 110},
            {'hotkey': 'C', 'label': 'Caller Log', 'action_type': 'sysop_callers', 'min_access': 100, 'sort_order': 120},
            {'hotkey': 'M', 'label': 'Node Monitor', 'action_type': 'sysop_node_monitor', 'min_access': 100, 'sort_order': 130},
            {'hotkey': 'S', 'label': 'Server Status', 'action_type': 'sysop_status', 'min_access': 100, 'sort_order': 140},
            # Always present, same reasoning as Config Tool (SSH)
            # below -- ui.sysop_anetdraw() (bbs_ui.py's
            # _sysop_anetdraw()) already refuses gracefully with an
            # on-screen message when ANetDRAW isn't actually installed
            # (a Game row with slug 'anetdraw' doesn't exist), so
            # showing it unconditionally and letting the action's own
            # existing check handle that is consistent with every
            # other admin-editable item here relying on its action's
            # own gating, rather than this static seed trying to
            # dynamically query Game availability itself.
            {'hotkey': 'D', 'label': 'ANetDRAW', 'action_type': 'sysop_anetdraw', 'min_access': 100, 'sort_order': 145},
            # Unlike the hardcoded stock picker (which only ADDS this
            # item for an SSH session), this default item is always
            # present -- ui.sysop_cfg_tool() (bbs_ui.py's
            # _sysop_cfg_tool()) already refuses gracefully with an
            # on-screen message when reached over telnet, so showing
            # it and letting the action's own existing check handle
            # the refusal is consistent with every other admin-
            # editable item here relying on its action's own gating.
            {'hotkey': 'X', 'label': 'Config Tool (SSH)', 'action_type': 'sysop_cfg_tool', 'min_access': 100, 'sort_order': 150},
            {'hotkey': 'Q', 'label': 'Return to Main Menu', 'action_type': 'goto', 'action_args': 'main', 'min_access': 100, 'sort_order': 999},
        ],
    },
]


def _create_menu_from_def(mdef):
    """Insert one DEFAULT_MENUS entry (the menu row + all its items)
    from scratch. Shared by both branches of seed_default_menus() below
    -- a brand-new install creating the whole tree, and an upgrading
    install whose DB predates this particular menu (see that function's
    own docstring for the real incident that exposed this gap: a
    whole NEW top-level menu shipping in a release, not just a new item
    on an existing one, went entirely unseeded on any already-installed
    DB, silently, since DEFAULT_MENUS had only ever contained one entry
    ('main') until chat_systems/game_center/sysop_tools were added)."""
    from anetbbs.models import db, BbsMenu, BbsMenuItem
    m = BbsMenu(
        name=mdef['name'],
        title=mdef['title'],
        is_default=mdef.get('is_default', False),
        ansi_screen=mdef.get('ansi_screen', ''),
        prompt=mdef.get('prompt', 'Choice: '),
        min_access=mdef.get('min_access', 0),
    )
    db.session.add(m)
    db.session.flush()
    added = 0
    for idef in mdef['items']:
        db.session.add(BbsMenuItem(
            menu_id=m.id,
            hotkey=idef['hotkey'],
            label=idef['label'],
            action_type=idef['action_type'],
            action_args=idef.get('action_args'),
            min_access=idef.get('min_access', 0),
            sort_order=idef.get('sort_order', 0),
            is_visible=True,
        ))
        added += 1
    return added


def seed_default_menus():
    """Create default menu rows + backfill missing default items on existing
    installs. Idempotent — safe to call on every startup.

    Real gap found live (2026-09): the "existing install" branch below
    was only ever designed to top up new ITEMS on an already-existing
    menu (e.g. a new hotkey added to 'main' in a later release) --
    when a whole NEW top-level menu name showed up in DEFAULT_MENUS
    for the first time (chat_systems/game_center/sysop_tools), an
    upgrading install (which already has 'main', so takes this branch)
    looked it up by name, found nothing, and silently skipped creating
    it entirely, `if not m: continue`. A fresh install was unaffected
    (it takes the other branch below, which always creates every
    DEFAULT_MENUS entry) -- confirmed live on a real upgraded Pi
    install: main showed up in Admin -> BBS Menus / anetbbs-cfg as
    expected, the three new picker menus never did.
    """
    from anetbbs.models import db, BbsMenu, BbsMenuItem
    with _app().app_context():
        # Existing install: create any whole menu that's missing
        # entirely (see this function's own docstring above), then top
        # up newly-added default items on menus that DO already exist
        # (e.g. when a new release ships an extra hotkey).
        if BbsMenu.query.count() > 0:
            backfilled = 0
            for mdef in DEFAULT_MENUS:
                m = BbsMenu.query.filter_by(name=mdef['name']).first()
                if not m:
                    backfilled += _create_menu_from_def(mdef)
                    continue
                existing_items = BbsMenuItem.query.filter_by(menu_id=m.id).all()
                # Check by (action_type, action_args) — not by hotkey — so sysops
                # who rebound or removed default hotkeys don't get duplicates added
                # back on every startup. Only truly new action types (new features
                # added in a new release) get backfilled.
                existing_actions = {
                    (it.action_type, it.action_args or '')
                    for it in existing_items
                }
                existing_labels  = {it.label for it in existing_items}
                existing_hotkeys = {(it.hotkey or '').upper() for it in existing_items}
                for idef in mdef['items']:
                    action_key = (idef['action_type'], idef.get('action_args') or '')
                    if action_key in existing_actions:
                        continue  # functionality already present; hotkey may differ — leave it alone
                    if idef['label'] in existing_labels:
                        continue  # same label exists under a legacy action_type — leave it alone
                    hotkey = idef['hotkey']
                    if hotkey.upper() in existing_hotkeys:
                        continue  # new feature but hotkey conflicts — skip rather than create duplicate
                    db.session.add(BbsMenuItem(
                        menu_id=m.id,
                        hotkey=hotkey,
                        label=idef['label'],
                        action_type=idef['action_type'],
                        action_args=idef.get('action_args'),
                        min_access=idef.get('min_access', 0),
                        sort_order=idef.get('sort_order', 0),
                        is_visible=True,
                    ))
                    backfilled += 1
            if backfilled:
                db.session.commit()
            return backfilled
        added = 0
        for mdef in DEFAULT_MENUS:
            added += _create_menu_from_def(mdef)
        db.session.commit()
        return added


async def _act_oneliners(ui, args):
    """Show last 30 one-liners + last 10 callers like Mystic does."""
    sess = ui.session
    try:
        from ..models import OneLiner
        from .bbs_ui import _app
        from .lastcallers import recent_callers_query
        with _app().app_context():
            ol = (OneLiner.query.filter_by(is_hidden=False)
                  .order_by(OneLiner.created_at.desc()).limit(30).all())
            ol = [(o.user.username if o.user else '?',
                   o.text, o.created_at) for o in ol]
            callers = recent_callers_query(10).all()
            callers = [(c.username or '?', c.service or '?',
                        c.started_at) for c in callers]
    except Exception:
        ol, callers = [], []
    await sess.write("\r\n\x1b[1;36m=== Last 10 Callers ===\x1b[0m\r\n")
    for u, p, w in callers:
        await sess.write(
            f"  \x1b[1;33m{u:<20}\x1b[0m \x1b[1;30m{p:<8}\x1b[0m "
            f"{fmt_eastern(w, '%m-%d %H:%M')}\r\n")
    await sess.write("\r\n\x1b[1;36m=== Recent One-Liners ===\x1b[0m\r\n")
    if not ol:
        await sess.write("  (none yet)\r\n")
    # Real gap found in a security/performance audit: `txt` is free text
    # any OTHER user typed (OneLiner.text, no ANSI filtering at write
    # time), rendered here directly to THIS user's real terminal -- the
    # exact untrusted cross-user display path text_safety.py exists for
    # (see its own module docstring). A malicious one-liner could embed
    # raw ANSI/CSI escapes to clear/spoof this viewer's screen.
    from ..core.text_safety import strip_untrusted_escapes
    for u, txt, w in ol:
        await sess.write(
            f"  \x1b[33m<{u}>\x1b[0m {strip_untrusted_escapes(txt)}\r\n")
    line = await sess.read_line(
        "\r\nLeave a one-liner (Enter to skip): ")
    if line and line.strip():
        try:
            from ..models import OneLiner, db as _db
            from .bbs_ui import _app as _a
            with _a().app_context():
                _db.session.add(OneLiner(
                    user_id=sess.user.get('id'),
                    text=line.strip()[:120]))
                _db.session.commit()
            await sess.write("\r\nThanks!\r\n")
        except Exception:
            pass
    return None

# Late-bound action registrations — for actions defined below the dict.
_ACTIONS['oneliners'] = _act_oneliners


# Canonical (value, label) list of every action_type _ACTIONS knows how
# to dispatch -- the SINGLE shared source for both admin surfaces that
# let a sysop pick an action_type from a dropdown/choice field:
# anetbbs/web/menu_admin.py's ACTION_TYPES and
# anetbbs/cfg/sections/menu.py's ACTION_TYPE_CHOICES both import this
# rather than keeping their own copy. Previously all three lists were
# maintained by hand (a code comment in menu_admin.py literally said
# "keep in sync with menu_engine._ACTIONS") and had already drifted --
# the cfg copy was missing 12 action types the web UI had. Keep this
# list and the _ACTIONS dict above in sync by construction: every key
# in _ACTIONS should have an entry here, and vice versa (see
# tests/test_action_type_choices_consolidation.py).
ACTION_TYPE_CHOICES = [
    ('goto', 'Go to another menu (action_args = menu name)'),
    ('door', 'Launch a door game (action_args = Game slug or id — slug is on the game\'s own edit page)'),
    ('exec', 'Run external program — args is JSON or simple cmdline'),
    ('ansi', 'Show an ANSI screen (action_args = slot name)'),
    ('boards', 'Open message boards'),
    ('pm', 'PM inbox'),
    ('pm_send', 'Compose new PM'),
    ('mail', 'Internet Mail inbox'),
    ('mail_send', 'Compose new Internet Mail'),
    ('imsg', 'InterBBS IM inbox (MSP)'),
    ('imsg_send', 'Send InterBBS IM (MSP)'),
    ('bbs_directory', 'Browse the BBS directory (scrollable lightbar list)'),
    ('bulletins', 'Bulletins'),
    ('wall', 'Graffiti wall'),
    ('echo', 'Echomail areas'),
    ('echo_post', 'Compose echomail'),
    ('files', 'File library'),
    ('games', 'Game center'),
    ('game_door_list', 'Game Center: Door Games list (for an admin-editable game_center sub-menu)'),
    ('game_number_guess', 'Game Center: built-in Number Guessing (for an admin-editable game_center sub-menu)'),
    ('ebooks', 'Ebook reader'),
    ('rss', 'RSS news reader'),
    ('guru', 'Ask Anet (help guru search)'),
    ('chat', 'Chat menu'),
    ('chat_local', 'Chat: Local multinode chat (for an admin-editable chat_systems sub-menu)'),
    ('chat_irc', 'Chat: IRC — A-Net IRC door (for an admin-editable chat_systems sub-menu)'),
    ('chat_mrc', 'Chat: MRC — Inter-BBS chat (for an admin-editable chat_systems sub-menu)'),
    ('multinode', 'Multinode chat (between connected terminal nodes)'),
    ('oneliners', 'Show one-liners + last 10 callers'),
    ('lastcallers', 'Last callers list (full, paginated)'),
    ('fsxnet_ibol', 'fsxNet IBOL — InterBBS Oneliners wall (real wire-format FSX_DAT sync)'),
    ('fsxnet_iblc', 'fsxNet IBLC — InterBBS Last Callers + BBS directory (real wire-format FSX_DAT sync)'),
    ('who', "Who's online"),
    ('profile', 'View own profile'),
    ('edit_prof', 'Edit profile'),
    ('passwd', 'Change password'),
    ('sysop', 'Sysop tools (admin only)'),
    ('sysop_users', 'Sysop: Manage Users (for an admin-editable sysop_tools sub-menu, admin only)'),
    ('sysop_boards', 'Sysop: Manage Boards/Bulletins (for an admin-editable sysop_tools sub-menu, admin only)'),
    ('sysop_echomail', 'Sysop: Echomail/Hub (for an admin-editable sysop_tools sub-menu, admin only)'),
    ('sysop_games', 'Sysop: Games admin (for an admin-editable sysop_tools sub-menu, admin only)'),
    ('sysop_wall', 'Sysop: Wall admin (for an admin-editable sysop_tools sub-menu, admin only)'),
    ('sysop_file_queue', 'Sysop: File Queue (for an admin-editable sysop_tools sub-menu, admin only)'),
    ('sysop_events', 'Sysop: Scheduled Events (for an admin-editable sysop_tools sub-menu, admin only)'),
    ('sysop_rss_admin', 'Sysop: RSS Feeds admin (for an admin-editable sysop_tools sub-menu, admin only)'),
    ('sysop_login_modules', 'Sysop: Login Modules (for an admin-editable sysop_tools sub-menu, admin only)'),
    ('sysop_notifications', 'Sysop: Notifications (for an admin-editable sysop_tools sub-menu, admin only)'),
    ('sysop_registry', 'Sysop: Registry/Peers (for an admin-editable sysop_tools sub-menu, admin only)'),
    ('sysop_callers', 'Sysop: Caller Log (for an admin-editable sysop_tools sub-menu, admin only)'),
    ('sysop_node_monitor', 'Sysop: Node Monitor (for an admin-editable sysop_tools sub-menu, admin only)'),
    ('sysop_status', 'Sysop: Server Status (for an admin-editable sysop_tools sub-menu, admin only)'),
    ('sysop_cfg_tool', 'Sysop: anetbbs-cfg tool, SSH only (for an admin-editable sysop_tools sub-menu, admin only)'),
    ('sysop_anetdraw', 'Sysop: Launch ANetDRAW (for an admin-editable sysop_tools sub-menu, admin only)'),
    ('page', 'Page sysop'),
    ('dialout', 'Dial-out menu'),
    ('logoff', 'End session'),
]

