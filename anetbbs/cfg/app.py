"""Entry point for the anetbbs-cfg terminal admin tool.

Usage:
    python -m anetbbs.cfg
    anetbbs-cfg               (once installed via setup.py console_scripts)

Uses anetbbs.cfg.db_bootstrap.create_minimal_app() rather than
anetbbs.web_app.create_app() -- this tool only needs db/models bound to
an app context for plain queries, not the full web server (blueprints,
eventlet, background services). See db_bootstrap.py's docstring for why
that matters: it's the difference between anetbbs-cfg launching in a
couple seconds vs ~10s on a Raspberry Pi 3. Both paths point at the same
database as the running BBS/web processes, so there's no separate
config to keep in sync either way.

Deliberately no internal auth check of its own, reviewed and confirmed
correct in a security audit: this module has two real, independent
launch paths, and an internal check adds no value on either one --

1. Direct shell/SSH invocation (the `Usage:` above) -- whoever can run
   this already has a real shell on the box, i.e. already-equivalent-
   or-greater privilege than anything this tool could grant (they
   could edit the SQLite DB directly, run their own script against the
   same models, etc.). There's nothing meaningful to gate.
2. Via a BBS terminal session, bridged through door_runner.py's PTY
   machinery (see bbs_ui.py's _sysop_cfg_tool()) -- THIS is the path
   that actually needs gating, since a regular telnet user has no
   shell access at all. That's enforced at door_runner.py's
   play_door_game_telnet(), the one place that actually knows the
   calling session's protocol (SSH vs telnet) and the user's admin
   flag -- not here. A flag passed into this process's own environment
   claiming "caller already verified" would be checking something any
   shell-access caller could trivially fake anyway, adding complexity
   without closing any real gap.
"""
import curses
import sys

from anetbbs import __version__
from anetbbs.cfg import ui
from anetbbs.cfg.db_bootstrap import create_minimal_app
from anetbbs.cfg.sections import (
    boards, echomail, files, users, system, games, hub, file_bulletins,
    gallery, menu, petscii_menu, events, wall, login_modules, lastcallers,
    backups, i18n, internet_mail, messaging, site,
)


SECTIONS = [
    ("boards", "Boards & Message Areas", boards.run),
    ("echomail", "Echomail Networks & Areas", echomail.run),
    ("hub", "Echomail Hub (AreaFix/Poll Log/QWK Requests)", hub.run),
    ("files", "File Areas", files.run),
    ("file_bulletins", "File Bulletins", file_bulletins.run),
    ("users", "Users & Security", users.run),
    ("messaging", "Messaging & Announcements", messaging.run),
    ("internet_mail", "Internet Mail", internet_mail.run),
    ("site", "Website & Directory (themes, webhooks, RSS, social, dial-out)", site.run),
    ("games", "Games", games.run),
    ("gallery", "Image Galleries", gallery.run),
    ("menu", "BBS Menus", menu.run),
    ("petscii_menu", "PETSCII Menus", petscii_menu.run),
    ("events", "Scheduled Events", events.run),
    ("wall", "Graffiti Wall", wall.run),
    ("login_modules", "Login Modules", login_modules.run),
    ("lastcallers", "Last Callers", lastcallers.run),
    ("backups", "Backups", backups.run),
    ("i18n", "Translations", i18n.run),
    ("system", "System / Network Settings", system.run),
]


def _main_menu(stdscr):
    ui.safe_curs_set(0)
    try:
        ui.init_colors()
    except curses.error:
        pass
    items = [(key, label) for key, label, _fn in SECTIONS] + [("quit", "Quit")]
    by_key = {key: fn for key, _label, fn in SECTIONS}
    while True:
        choice = ui.run_menu(stdscr, f"Main Menu (v{__version__})", items,
                              footer="[Up/Down] Move  [Enter] Select  [Q/Esc] Quit")
        if choice is None or choice == "quit":
            return
        by_key[choice](stdscr)


def log_to_file(app):
    """Send log records to the BBS log file while the full-screen tool
    runs. With no handler set up, Python writes warnings and errors to
    stderr, which lands on top of the curses screen (a failed poll's
    error line used to appear in the middle of a dialog). If the log
    file can't be opened, the records are dropped instead; the screens
    already report each action's outcome."""
    import logging
    from logging.handlers import RotatingFileHandler
    try:
        handler = RotatingFileHandler(app.config.get("LOG_FILE") or "bbs.log",
                                      maxBytes=20 * 1024 * 1024, backupCount=5)
        handler.setFormatter(logging.Formatter(
            "%(asctime)s - %(name)s - %(levelname)s - %(message)s"))
    except OSError:
        handler = logging.NullHandler()
    logging.basicConfig(level=logging.INFO, handlers=[handler], force=True)
    return handler


def main():
    # Started as root (common on FreeBSD), become the account that owns the
    # BBS data first: SQLite would otherwise create root-owned -wal/-shm
    # files the service can't write. See anetbbs/core/run_as.py.
    import os
    from anetbbs.config import get_config
    from anetbbs.core.run_as import drop_for_config
    drop_for_config(get_config(os.environ.get("FLASK_ENV", "development")))
    app = create_minimal_app()
    log_to_file(app)
    with app.app_context():
        try:
            curses.wrapper(_main_menu)
        except KeyboardInterrupt:
            pass
    print("Goodbye.")
    return 0


if __name__ == "__main__":
    sys.exit(main())
