"""`anetbbs-console` -- starts the optional ANetBBS Console add-on.

The console itself is not part of the stock release. Admin -> Add-ons
installs it under DATA_DIR/addons/console, together with its own copy
of Textual and Rich in DATA_DIR/addons/console/_vendor (all pure
Python), so no pip install is needed and a core upgrade leaves it in
place. This launcher only finds that copy and starts it; without it, it
explains how to install it and points at the stock tools.

No auth check, same reasoning as anetbbs-cfg/anetbbs-monitor: whoever
can run this already has a shell on the box.
"""
import os
import sys

ADDON_SUBDIR = os.path.join('addons', 'console')
REQUIRED_FILES = ('__init__.py', 'app.py', 'data.py', 'dialogs.py',
                  'config_specs.py', 'console.tcss')

NOT_INSTALLED = """\
The ANetBBS Console add-on is not installed.

Install it from the web admin: Admin -> Add-ons -> ANetBBS Console
(no restart needed), then run anetbbs-console again.

Until then, the stock tools still work:
  anetbbs-monitor   live node monitor
  anetbbs-cfg       configuration
"""


def addon_dir(config):
    return os.path.join(config['DATA_DIR'], ADDON_SUBDIR)


def installed(config):
    root = addon_dir(config)
    return all(os.path.isfile(os.path.join(root, f)) for f in REQUIRED_FILES)


def activate(config):
    """Puts the installed copy and its bundled libraries first on the
    import path. Must run before anything imports textual/rich."""
    import anetbbs.addons
    root = addon_dir(config)
    vendor = os.path.join(root, '_vendor')
    if os.path.isdir(vendor) and vendor not in sys.path:
        sys.path.insert(0, vendor)
    addons_parent = os.path.dirname(root)
    if addons_parent not in anetbbs.addons.__path__:
        anetbbs.addons.__path__.insert(0, addons_parent)


def main(argv=None):
    argv = sys.argv[1:] if argv is None else argv
    if argv and argv[0] in ('-h', '--help'):
        print('usage: anetbbs-console\n\nFull-screen sysop console '
              '(dashboard, node spy, logs, services, configuration).')
        return 0
    if not sys.stdin.isatty() or not sys.stdout.isatty():
        print('anetbbs-console needs an interactive terminal.', file=sys.stderr)
        return 2
    from anetbbs.cfg.db_bootstrap import create_minimal_app
    flask_app = create_minimal_app()
    if not installed(flask_app.config):
        print(NOT_INSTALLED, file=sys.stderr)
        return 1
    activate(flask_app.config)
    try:
        from anetbbs.addons.console.app import run
    except ImportError as exc:
        print(f'The ANetBBS Console add-on could not start: {exc}\n'
              'Reinstall it from Admin -> Add-ons.', file=sys.stderr)
        return 1
    run(flask_app)
    return 0


if __name__ == '__main__':
    sys.exit(main())
