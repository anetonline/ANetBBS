"""Stock integration for the optional Lightbar Door Menus package.

The renderer is excluded from stock release archives. A small JSON
setting is shared by the web and terminal processes, so toggles apply
on the next menu visit without restarting either service.
"""
import importlib
import importlib.machinery
import importlib.util
import json
import logging
import os
import tempfile
import sys

logger = logging.getLogger(__name__)
MODULE = 'anetbbs.addons.lightbar_doors'
SETTING = 'lightbar-door-menus.json'


class _FreshSourceLoader(importlib.machinery.SourceFileLoader):
    """Use installed source even when a rapid update has matching pyc metadata."""

    def get_code(self, fullname):
        source_path = self.get_filename(fullname)
        return self.source_to_code(self.get_data(source_path), source_path)


def settings_path(config):
    return os.path.join(config['DATA_DIR'], SETTING)


def enabled(config):
    try:
        with open(settings_path(config), encoding='utf-8') as fh:
            value = json.load(fh)
        return isinstance(value, dict) and value.get('enabled') is True
    except (OSError, ValueError):
        return False


def set_enabled(config, value):
    path = settings_path(config)
    os.makedirs(os.path.dirname(path), exist_ok=True)
    fd, tmp = tempfile.mkstemp(dir=os.path.dirname(path), prefix='.lightbar-')
    try:
        with os.fdopen(fd, 'w', encoding='utf-8') as fh:
            json.dump({'enabled': bool(value)}, fh)
        os.replace(tmp, path)
    finally:
        if os.path.exists(tmp):
            os.unlink(tmp)


def addon_path(config):
    return os.path.join(config['DATA_DIR'], 'addons', 'lightbar_doors')


def installed(config):
    return all(os.path.isfile(os.path.join(addon_path(config), name))
               for name in ('__init__.py', 'renderer.py'))


def available(config=None):
    if config is None:
        from .bbs_ui import _app
        config = _app().config
    return enabled(config) and installed(config)


def _load(config):
    # Install under shared DATA_DIR: web and terminal containers see the
    # same files, and normal core upgrades preserve the installed add-on.
    importlib.import_module('anetbbs.addons')
    root = addon_path(config)
    files = [os.path.join(root, name) for name in ('__init__.py', 'renderer.py')]
    stamp = tuple((name, os.stat(name).st_mtime_ns, os.stat(name).st_size)
                  for name in files)
    old = sys.modules.get(MODULE)
    if old is not None and getattr(old, '_addon_stamp', None) == stamp:
        return old
    for name in list(sys.modules):
        if name == MODULE or name.startswith(MODULE + '.'):
            del sys.modules[name]
    importlib.invalidate_caches()
    # Avoid stale timestamp-based bytecode after rapid add-on updates.
    renderer_path = files[1]
    renderer_name = MODULE + '.renderer'
    package = importlib.util.module_from_spec(importlib.util.spec_from_file_location(
        MODULE, files[0], loader=_FreshSourceLoader(MODULE, files[0]),
        submodule_search_locations=[root]))
    package._addon_stamp = stamp
    sys.modules[MODULE] = package
    try:
        renderer = importlib.util.module_from_spec(importlib.util.spec_from_file_location(
            renderer_name, renderer_path,
            loader=_FreshSourceLoader(renderer_name, renderer_path)))
        sys.modules[renderer_name] = renderer
        renderer.__spec__.loader.exec_module(renderer)
        package.__spec__.loader.exec_module(package)
        return package
    except Exception:
        sys.modules.pop(MODULE, None)
        sys.modules.pop(renderer_name, None)
        raise


async def try_show(screen, session, manager, data=None):
    if not available():
        return False
    from ..core.session import CarrierLost
    from .menu_engine import _get_flags, _suspended
    flags = _get_flags(session)
    if flags and flags.no_games:
        await _suspended(session, 'games')
        return True
    try:
        from .bbs_ui import _app
        if screen == 'center':
            from ..models import BbsMenu
            from .menu_engine import _user_access_level
            with _app().app_context():
                target = BbsMenu.query.filter_by(name='game_center').first()
                allowed = target is None or target.min_access <= _user_access_level(session.user or {})
            if not allowed:
                await session.write('\r\nAccess denied.\r\n')
                return True
        module = _load(_app().config)
        await getattr(module, screen)(session, manager, data)
        return True
    except (CarrierLost, ConnectionError):
        raise
    except Exception:
        logger.exception('Lightbar Door Menus failed; using the stock menu')
        return False
