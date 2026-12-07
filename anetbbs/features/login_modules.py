"""Logon / Logoff module runner.

Queries active LoginModule rows for the given event_type, checks security
level, respects fast-logon skip, and dispatches each module in sort_order.

Supported module_type values:
  wall         — graffiti wall (params: none)
  ansi         — display an ANSI screen slot (params: {"slot": "welcome"})
  file_bulletin — browse file bulletins (params: none; see features/file_bulletins.py)
  shell        — run a shell command (params: {"command": "/path/script.sh"})
  door_game    — launch a door from the Games list (params: {"slug": "..."}) through
                 the same PTY bridge the menus use, so the Game's own drop file
                 type, working directory, node allocation and time limit all
                 apply. Synchronet precedent: an external program's "Execute on
                 Event: Logon/Logoff" setting runs the fully configured program,
                 drop file included.
  door_native  — run a native program and show its output (params: {"path": "...",
                 "args": "..."}). NOT an interactive door: no drop file, no PTY,
                 no caller input, 30s limit -- it is a shell command under
                 another name. Use door_game for a real door.
  door_python  — import and call a Python door (params: {"module": "pkg.mod", "func": "run"})
  fsxnet_ibol  — fsxNet InterBBS Oneliners wall (params: none; see features/fsxnet_ibol.py)
  fsxnet_iblc  — fsxNet InterBBS Last Callers + BBS directory (params: none; see
                 features/fsxnet_iblc.py) -- display only; the actual login-event
                 POST to FSX_DAT happens unconditionally elsewhere (core/session.py's
                 and web/auth.py's CallerLog hook), never gated by this module or by
                 fast-logon -- same precedent as the existing ANET_LASTCALLERS relay.
"""
from __future__ import annotations

import asyncio
import json
import logging
import os
import signal

logger = logging.getLogger(__name__)

# Module-level so tests can shrink it for fast runs -- same convention
# as core/session.py's _SPIN_TICK_SECONDS / _AFK_TICK_SECONDS.
_SHELL_MODULE_TIMEOUT_SECONDS = 30


async def run_modules(session, event_type: str, fast_logon: bool = False) -> None:
    """Run all active login/logoff modules for *event_type*.

    *fast_logon* — when True, skip modules marked skip_on_fast_logon=True.
    """
    try:
        from ..features.bbs_ui import _app
        from ..models import LoginModule

        user = session.user or {}
        user_level = int(user.get('access_level', 10))
        is_admin = bool(user.get('is_admin'))

        app = _app()
        with app.app_context():
            mods = (LoginModule.query
                    .filter_by(is_active=True, event_type=event_type)
                    .order_by(LoginModule.sort_order, LoginModule.id)
                    .all())
            # Detach from session before async work
            mod_list = [
                {
                    'id': m.id,
                    'name': m.name,
                    'module_type': m.module_type,
                    'params_json': m.params_json or '{}',
                    'min_access_level': m.min_access_level or 0,
                    'skip_on_fast_logon': bool(m.skip_on_fast_logon),
                }
                for m in mods
            ]

        for mod in mod_list:
            if fast_logon and mod['skip_on_fast_logon']:
                continue
            if not is_admin and user_level < mod['min_access_level']:
                continue
            try:
                params = json.loads(mod['params_json'])
            except Exception:
                params = {}
            try:
                await _dispatch(session, mod['module_type'], params)
            except Exception as exc:
                logger.warning('login module %d (%s) failed: %s',
                               mod['id'], mod['module_type'], exc)
    except Exception as exc:
        logger.warning('run_modules(%s) error: %s', event_type, exc)


async def _dispatch(session, module_type: str, params: dict) -> None:
    if module_type == 'wall':
        from .wall import show_wall
        await show_wall(session, allow_post=True)

    elif module_type == 'lastcallers':
        from .lastcallers import show_last_callers
        await show_last_callers(session)

    elif module_type == 'ansi':
        slot = params.get('slot', '')
        if slot:
            await session._show_ansi_screen(slot)

    elif module_type == 'file_bulletin':
        from .file_bulletins import show_file_bulletins
        await show_file_bulletins(session)

    elif module_type == 'shell':
        await _run_shell(session, params)

    elif module_type == 'door_game':
        await _run_door_game(session, params)

    elif module_type == 'door_native':
        await _run_door_native(session, params)

    elif module_type == 'door_python':
        await _run_door_python(session, params)

    elif module_type == 'fsxnet_ibol':
        from .fsxnet_ibol import show_oneliner_wall
        await show_oneliner_wall(session)

    elif module_type == 'fsxnet_iblc':
        from .fsxnet_iblc import show_last_callers
        await show_last_callers(session)


async def _run_shell(session, params: dict) -> None:
    cmd = params.get('command', '').strip()
    if not cmd:
        return
    user = session.user or {}
    env = {**os.environ,
           'BBS_USERNAME': user.get('username', ''),
           'BBS_NODE': str(getattr(getattr(session, '_node_entry', None), 'slot', 1))}
    try:
        # start_new_session=True (== fork-time os.setsid()) puts the
        # shell in its own process group, same convention as
        # games/door_runner.py's launch_door_game()/close() -- see that
        # module's own comment on why killpg (not kill) is required.
        # Needed here specifically because this spawns via /bin/sh -c
        # <cmd>: a sysop-configured command that backgrounds work
        # (`long-thing &`) or is a pipeline (`a | b`) forks children
        # that are NOT proc.pid -- killing just the shell leaves them
        # as orphans the OS reparents to init, still running.
        proc = await asyncio.create_subprocess_shell(
            cmd,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.STDOUT,
            env=env,
            start_new_session=True,
        )
        stdout, _ = await asyncio.wait_for(
            proc.communicate(), timeout=_SHELL_MODULE_TIMEOUT_SECONDS)
        if stdout:
            session.writer.write(stdout.replace(b'\n', b'\r\n'))
            # Timeout-protected, not a raw session.writer.drain() --
            # found missing in a follow-up audit. Runs on every login
            # that uses a sysop-configured shell login module; a
            # client whose socket stops accepting data while this
            # module's output exceeds the buffer used to hang the
            # login path here indefinitely. run_modules()'s own
            # broad except Exception (see its caller) already treats
            # any failure here as best-effort, so the CarrierLost this
            # can now raise on a real timeout is handled the same way
            # every other login-module failure already is.
            await session._drain_protected()
    except asyncio.TimeoutError:
        logger.warning('login module shell cmd timed out: %s', cmd)
        # Real gap found in a security/performance audit: on timeout,
        # `proc` was left completely unmanaged -- nothing ever killed
        # or waited on it, so a hung/runaway sysop-configured shell
        # command (a login module runs on every single login that
        # doesn't use fast-logon) kept running indefinitely as a live
        # child of the BBS process, unbounded by this function's own
        # 30s timeout. Kill the whole process GROUP (see
        # start_new_session above) so a backgrounded or piped child the
        # shell itself spawned is reaped too, not just the shell -- a
        # plain proc.kill() only signals /bin/sh, which verified live
        # (via `sleep 50 & wait`) leaves the backgrounded child running
        # as an orphan after the shell dies.
        try:
            pid = proc.pid
            if pid is None:
                raise OSError('no pid to kill a process group for')
            os.killpg(pid, signal.SIGKILL)
        except (ProcessLookupError, OSError, AttributeError):
            # No process group (e.g. start_new_session unsupported on
            # this platform), no pid available, or it's already gone --
            # fall back to killing just the shell itself rather than
            # doing nothing.
            try:
                proc.kill()
            except Exception:
                pass
        try:
            await proc.wait()
        except Exception:
            pass
    except Exception as exc:
        logger.warning('login module shell error: %s', exc)


def _caller_gone(session) -> bool:
    """True when the caller's side of the connection has already closed --
    e.g. logoff modules running from the finally: block after a hang-up.
    An interactive door has nobody to talk to then."""
    reader = getattr(session, 'reader', None)
    at_eof = getattr(reader, 'at_eof', None)
    if callable(at_eof):
        try:
            return bool(at_eof())
        except Exception:
            return False
    return False


async def _run_door_game(session, params: dict) -> None:
    """Launch an existing Games-list door by slug (or numeric id).

    Same gating as menu_engine._act_door(): the Game must be active and
    the user must meet its min_access_level (on top of this module's own
    min_access_level, already checked by run_modules()). The launch goes
    through door_runner.play_door_game_telnet(), the one entry point
    every interactive door path funnels through.
    """
    ref = str(params.get('slug') or params.get('id') or '').strip()
    if not ref:
        logger.warning('login module door_game: no "slug" in params')
        return
    if _caller_gone(session):
        return

    from .bbs_ui import _app
    from ..models import Game
    from ..games.door_runner import play_door_game_telnet
    from .menu_engine import _get_flags

    # Same "games suspended" gate as menu_engine._act_door(); a logon
    # module skips quietly rather than showing the suspension notice.
    flags = _get_flags(session)
    if flags and flags.no_games:
        return

    user = session.user or {}
    with _app().app_context():
        g = Game.query.filter_by(slug=ref).first()
        if g is None and ref.isdigit():
            g = Game.query.get(int(ref))
        if g is None or not g.is_active:
            logger.warning('login module door_game: no active game %r', ref)
            return
        if (g.min_access_level or 0) > int(user.get('access_level') or 10):
            return
        game_name = g.name

    if hasattr(session, '_heartbeat_node'):
        try:
            session._heartbeat_node(action=f'door: {game_name}')
        except Exception:
            pass
    await play_door_game_telnet(g, session.user, session)


async def _run_door_native(session, params: dict) -> None:
    path = params.get('path', '').strip()
    if not path or not os.path.isfile(path):
        return
    args = params.get('args', '')
    cmd = f'{path} {args}'.strip()
    await _run_shell(session, {'command': cmd})


async def _run_door_python(session, params: dict) -> None:
    module_path = params.get('module', '').strip()
    func_name = params.get('func', 'run')
    if not module_path:
        return
    try:
        import importlib
        mod = importlib.import_module(module_path)
        fn = getattr(mod, func_name)
        result = fn(session)
        if asyncio.iscoroutine(result):
            await result
    except Exception as exc:
        logger.warning('login module door_python %s: %s', module_path, exc)
