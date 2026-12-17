"""`anetbbs-admin` -- sysop tasks as plain commands, for scripts, cron and
anyone who prefers a shell to a menu. The interactive counterpart is
anetbbs-cfg; both use the same rules (anetbbs/core/*) as the web admin.

    anetbbs-admin preflight                 health checks (exit 1 on a failure)
    anetbbs-admin backup db [--out FILE]    verified copy of the SQLite database
    anetbbs-admin backup env [--out FILE]   copy of .env
    anetbbs-admin backups                   update snapshots (data/backups)
    anetbbs-admin restore env|db NAME --yes restore .env or the database from one
    anetbbs-admin broadcast TEXT [--minutes N]
    anetbbs-admin user list|show|create|passwd|set|rename|email|approve|delete ...
    anetbbs-admin poll NETWORK              poll an echomail network now
    anetbbs-admin door-errors [--clear]
    anetbbs-admin connection-test HOST [--ports SPEC]
    anetbbs-admin addon list|install|enable|disable [ID]

Started as root, it switches to the account that owns the BBS data first
(see anetbbs/core/run_as.py). Run any command with --help for details.
"""
import argparse
import getpass
import json
import os
import shutil
import sys
from datetime import datetime

EXIT_OK, EXIT_FAIL, EXIT_USAGE = 0, 1, 2


class CommandError(Exception):
    """A refused or failed command; the message is printed as is."""


def _out(args, data, text):
    """Print JSON with --json, otherwise the text."""
    if getattr(args, "json", False):
        print(json.dumps(data, indent=2, default=str))
    else:
        print(text)


# ---------------------------------------------------------------- preflight

def cmd_preflight(app, args):
    from flask import current_app
    from anetbbs.web.preflight import _run_all
    checks = _run_all(current_app.config)
    worst = ("fail" if any(c["status"] == "fail" for c in checks)
             else "warn" if any(c["status"] == "warn" for c in checks) else "ok")
    lines = []
    for c in checks:
        lines.append(f"{c['status'].upper():4}  {c['name']}" + (f" -- {c['detail']}" if c["detail"] else ""))
        if c["status"] != "ok" and c.get("fix"):
            lines.append(f"      fix: {c['fix']}")
    lines.append(f"\noverall: {worst}")
    _out(args, {"overall": worst, "checks": checks}, "\n".join(lines))
    return EXIT_FAIL if worst == "fail" else EXIT_OK


# ---------------------------------------------------------------- backups

def _backup_dir(app):
    from anetbbs.core.games_ops import install_root
    return os.path.join(app.config.get("DATA_DIR") or os.path.join(install_root(app), "data"),
                        "backups")


def backup_database(db_path, out_path):
    """A consistent copy of a live SQLite database (the online backup
    API), checked with PRAGMA integrity_check. The copy is owner-only."""
    import sqlite3
    from contextlib import closing
    if not db_path or not os.path.isfile(db_path):
        raise CommandError(f"No SQLite database at {db_path!r}.")
    if os.path.exists(out_path):
        raise CommandError(f"{out_path} already exists.")
    tmp = out_path + ".part"
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    os.close(fd)
    try:
        with closing(sqlite3.connect(f"file:{db_path}?mode=ro", uri=True, timeout=30)) as src, \
                closing(sqlite3.connect(tmp)) as dst:
            src.backup(dst)
            if dst.execute("PRAGMA integrity_check").fetchall() != [("ok",)]:
                raise CommandError("The copy failed its integrity check; not kept.")
        os.replace(tmp, out_path)
    finally:
        if os.path.exists(tmp):
            os.unlink(tmp)
    return os.path.getsize(out_path)


def cmd_backup(app, args):
    from anetbbs.core.run_as import sqlite_path
    from anetbbs.web.env_file import env_path
    stamp = datetime.now().strftime("%Y%m%d%H%M%S")
    if args.what == "db":
        src = sqlite_path(app.config.get("SQLALCHEMY_DATABASE_URI"))
        if src is None:
            raise CommandError("backup db only handles SQLite databases "
                               "(use your database server's own tools).")
        out = args.out or os.path.join(_backup_dir(app), f"anetbbs-db-{stamp}.db")
        os.makedirs(os.path.dirname(os.path.abspath(out)), exist_ok=True)
        size = backup_database(src, out)
        _out(args, {"file": out, "bytes": size}, f"Database copied to {out} ({size} bytes, integrity ok).")
    else:
        src = env_path()
        if not os.path.isfile(src):
            raise CommandError(f"No .env at {src}.")
        out = args.out or os.path.join(_backup_dir(app), f"anetbbs-env-{stamp}.env")
        os.makedirs(os.path.dirname(os.path.abspath(out)), exist_ok=True)
        if os.path.exists(out):
            raise CommandError(f"{out} already exists.")
        fd = os.open(out, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
        with open(fd, "wb") as dst, open(src, "rb") as s:
            shutil.copyfileobj(s, dst)
        _out(args, {"file": out}, f".env copied to {out} (owner-only).")
    return EXIT_OK


def cmd_backups(app, args):
    from anetbbs.web.backups_admin import _scan, _human_size
    rows = _scan()
    text = "\n".join(
        f"{b['name']}  {b['created_at']:%Y-%m-%d %H:%M}  {b['from_version']} -> {b['to_version']}  "
        f"{_human_size(b['size_bytes'])}  {','.join(sorted(b['files']))}"
        if b.get("created_at") else f"{b['name']}  {_human_size(b['size_bytes'])}" for b in rows)
    _out(args, rows, text or "(no update snapshots)")
    return EXIT_OK


def cmd_restore(app, args):
    from anetbbs.cfg.sections.backups import restore_backup
    from anetbbs.web.backups_admin import _safe_backup_dir
    if not _safe_backup_dir(args.name):
        raise CommandError(f"No backup named {args.name!r} (see: anetbbs-admin backups).")
    if not args.yes:
        raise CommandError("Restoring replaces the current "
                           + (".env" if args.what == "env" else "database, restarting every ANetBBS service")
                           + "; add --yes to go ahead.")
    ok, msg = restore_backup(args.name, args.what)
    if not ok:
        raise CommandError("Restore failed: " + msg)
    print((".env restored; restart the services to use it. " if args.what == "env" else
           "Database restore started: the BBS restarts in a few seconds. ") + msg)
    return EXIT_OK


# ---------------------------------------------------------------- broadcast

def cmd_broadcast(app, args):
    from anetbbs.cfg.sections.messaging import send_broadcast, OpError
    try:
        b = send_broadcast(args.text, args.minutes, getattr(args, "as_admin", None))
    except OpError as exc:
        raise CommandError(str(exc)) from None
    print(f"Broadcast #{b.id} sent" + (f", expires in {args.minutes} minute(s)." if args.minutes else "."))
    return EXIT_OK


# ---------------------------------------------------------------- users

def _user(name):
    from anetbbs.core import user_admin as ua
    u = ua.find_user(name)
    if u is None:
        raise CommandError(f"No user {name!r}.")
    return u


def _user_dict(u):
    return {"id": u.id, "username": u.username, "email": u.email, "display_name": u.display_name,
            "access_level": u.access_level, "is_admin": bool(u.is_admin), "is_active": bool(u.is_active),
            "is_locked": bool(u.is_locked), "is_verified": bool(u.is_verified),
            "created_at": u.created_at, "last_login": u.last_login, "login_count": u.login_count}


def _flags(u):
    return ",".join(k for k, on in (("admin", u.is_admin), ("inactive", not u.is_active),
                                    ("locked", u.is_locked), ("unverified", not u.is_verified)) if on)


def _new_password(args):
    """--password-stdin reads one line; otherwise a random one is made.
    Never from the command line, where other users can see it."""
    if getattr(args, "password_stdin", False):
        pw = sys.stdin.readline().rstrip("\r\n")
        if not pw:
            raise CommandError("No password on standard input.")
        return pw
    if getattr(args, "prompt", False):
        pw = getpass.getpass("New password: ")
        if pw != getpass.getpass("Again: "):
            raise CommandError("The passwords don't match.")
        return pw
    return None


_SETTABLE = {"admin": "is_admin", "active": "is_active", "locked": "is_locked",
             "verified": "is_verified", "hide-from-last-callers": "hide_from_last_callers",
             "level": "access_level", "display-name": "display_name"}
_TRUE, _FALSE = {"yes", "y", "true", "on", "1"}, {"no", "n", "false", "off", "0"}


def parse_settings(pairs):
    """["admin=yes", "level=50"] -> {"is_admin": True, "access_level": 50}."""
    out = {}
    for pair in pairs:
        key, sep, value = pair.partition("=")
        key = key.strip().lower()
        if not sep or key not in _SETTABLE:
            raise CommandError(f"Use NAME=VALUE with NAME one of: {', '.join(_SETTABLE)}.")
        field = _SETTABLE[key]
        if field == "access_level":
            try:
                out[field] = int(value)
            except ValueError:
                raise CommandError("level must be a whole number.") from None
        elif field == "display_name":
            out[field] = value
        elif value.strip().lower() in _TRUE | _FALSE:
            out[field] = value.strip().lower() in _TRUE
        else:
            raise CommandError(f"{key} takes yes or no.")
    return out


def cmd_user(app, args):
    from anetbbs.core import user_admin as ua
    from anetbbs.models import db
    try:
        if args.action == "list":
            if args.pending:
                rows = ua.pending_users()
            elif args.inactive_days:
                rows = ua.inactive_users(args.inactive_days)
            else:
                rows = ua.search_users(args.search or "", limit=args.limit)
            _out(args, [_user_dict(u) for u in rows],
                 "\n".join(f"{u.id:>5}  {u.username:<20} {u.email:<30} lvl {u.access_level or 0:<4} {_flags(u)}"
                           for u in rows) or "(no users)")
        elif args.action == "show":
            u = _user(args.name)
            d = _user_dict(u)
            _out(args, d, "\n".join(f"{k:>13}: {v}" for k, v in d.items()))
        elif args.action == "create":
            u, pw = ua.create_user(args.name, args.email, _new_password(args), args.admin)
            print(f"Created {u.username} (id {u.id})."
                  + ("" if args.password_stdin or args.prompt else f" Password: {pw}"))
        elif args.action == "passwd":
            u = _user(args.name)
            given = _new_password(args)
            pw = ua.set_password(u, given)
            print(f"Password changed for {u.username}." + ("" if given else f" New password: {pw}"))
        elif args.action == "set":
            u = _user(args.name)
            ua.set_status(u, **parse_settings(args.settings))
            print(f"Updated {u.username}: {_flags(u) or 'active'}, level {u.access_level}.")
        elif args.action == "rename":
            u = _user(args.name)
            ua.set_identity(u, username=args.new)
            print(f"Renamed to {u.username}.")
        elif args.action == "email":
            u = _user(args.name)
            ua.set_identity(u, email=args.new)
            print(f"Email for {u.username} is now {u.email}.")
        elif args.action == "approve":
            from anetbbs.cfg.sections.messaging import acting_admin
            u = _user(args.name)
            ua.approve_user(u, acting_admin())
            print(f"Approved {u.username}.")
        elif args.action == "delete":
            u = _user(args.name)
            name = u.username
            if args.purge and args.confirm != name:
                raise CommandError(f"Purging deletes everything {name} wrote; add --confirm {name}.")
            ua.delete_user(u, purge=args.purge, confirm_username=args.confirm)
            print(f"Deleted {name}" + (" and everything they wrote." if args.purge else "."))
    except ua.UserAdminError as exc:
        db.session.rollback()
        raise CommandError(str(exc)) from None
    return EXIT_OK


# ---------------------------------------------------------------- echomail, doors, network

def cmd_poll(app, args):
    from anetbbs.models import EchomailNetwork, EchomailPollLog
    from anetbbs.core.echomail_ops import poll_network
    n = (EchomailNetwork.query.filter(EchomailNetwork.name.ilike(args.network)).first()
         or (EchomailNetwork.query.get(int(args.network)) if args.network.isdigit() else None))
    if n is None:
        raise CommandError(f"No echomail network {args.network!r}.")
    poll_network(app, n)
    log = (EchomailPollLog.query.filter_by(network_id=n.id)
           .order_by(EchomailPollLog.id.desc()).first())
    if log is None:
        print(f"Polled {n.name}.")
        return EXIT_OK
    print(f"{n.name}: {log.status}" + (f" -- {log.error_message}" if log.error_message else ""))
    return EXIT_FAIL if log.status == "error" else EXIT_OK


def cmd_door_errors(app, args):
    from anetbbs.core import games_ops as go
    if args.clear:
        print("Door error log cleared." if go.clear_door_errors(app) else "There was no door error log.")
        return EXIT_OK
    entries, _size = go.door_errors(app)
    entries = entries[:args.limit]
    _out(args, entries, "\n\n".join(f"{e['ts']}  door={e['slug']}  user={e['user']}\n{e['trace']}"
                                    for e in entries) or "(no door errors logged)")
    return EXIT_OK


def cmd_connection_test(app, args):
    from anetbbs.core.site_admin import connection_test, parse_probe_ports
    results = connection_test(args.host, parse_probe_ports(args.ports))
    _out(args, results, "\n".join(
        f"{'open' if r['ok'] else 'FAIL':4}  {r['label']:<10} {r['port']:>5}  "
        f"{(str(r['ms']) + ' ms') if r['ms'] is not None else '':>7}  {r['note'][:60]}" for r in results))
    return EXIT_OK if results and all(r["ok"] for r in results) else EXIT_FAIL


# ---------------------------------------------------------------- add-ons

def cmd_addon(app, args):
    from anetbbs.web import addons as ad
    if args.action == "list":
        rows = []
        for e in ad.ADDONS:
            try:
                installed = bool(e["installed_check"](app))
            except Exception:
                installed = False
            mod = ad._toggle_module(e["id"]) if e.get("toggleable") else None
            rows.append({"id": e["id"], "name": e["name"], "installed": installed,
                         "enabled": bool(mod and mod.enabled(app.config)) if mod else None,
                         "configured": bool(app.config.get(e["url_config_key"])),
                         "url_setting": e["url_config_key"]})
        _out(args, rows, "\n".join(
            f"{r['id']:<16} {r['name']:<22} {'installed' if r['installed'] else 'not installed':<14}"
            + ("" if r["enabled"] is None else ("on " if r["enabled"] else "off"))
            + ("" if r["configured"] else f"  ({r['url_setting']} not set)") for r in rows))
        return EXIT_OK
    entry = ad.find_addon(args.id or "")
    if entry is None:
        raise CommandError(f"No add-on {args.id!r}; see: anetbbs-admin addon list")
    if args.action == "install":
        try:
            installed, skipped = ad.install_addon_files(app, entry)
        except ad.AddonInstallError as exc:
            raise CommandError(str(exc)) from None
        print(f"{entry['name']}: {installed} file(s) installed"
              + (f", {skipped} skipped." if skipped else "."))
        hint = ad.restart_hint(entry)
        if hint:
            print(hint)
        if entry.get("usage"):
            print(ad._os_text(entry["usage"]))
        return EXIT_OK
    mod = ad._toggle_module(entry["id"]) if entry.get("toggleable") else None
    if mod is None:
        raise CommandError(f"{entry['name']} has no on/off switch.")
    on = args.action == "enable"
    if on and not entry["installed_check"](app):
        raise CommandError(f"Install {entry['name']} before enabling it.")
    mod.set_enabled(app.config, on)
    print(ad._os_text(entry.get("toggle_on_msg" if on else "toggle_off_msg")) or
          f"{entry['name']} {'enabled' if on else 'disabled'}.")
    return EXIT_OK


# ---------------------------------------------------------------- argument parsing

def build_parser():
    p = argparse.ArgumentParser(prog="anetbbs-admin", description=(
        "ANetBBS sysop tasks as commands. The interactive tool is anetbbs-cfg."))
    p.add_argument("--json", action="store_true", help="machine-readable output where offered")
    sub = p.add_subparsers(dest="command", metavar="COMMAND")
    sub.required = True

    s = sub.add_parser("preflight", help="run the health checks (exit 1 if any fail)")
    s.set_defaults(fn=cmd_preflight)

    s = sub.add_parser("backup", help="copy the database or .env")
    s.add_argument("what", choices=["db", "env"])
    s.add_argument("--out", help="file to write (default: data/backups/anetbbs-<what>-<time>)")
    s.set_defaults(fn=cmd_backup)

    s = sub.add_parser("backups", help="list the update snapshots in data/backups")
    s.set_defaults(fn=cmd_backups)

    s = sub.add_parser("restore", help="restore .env or the database from an update snapshot")
    s.add_argument("what", choices=["env", "db"])
    s.add_argument("name", help="snapshot name, from: anetbbs-admin backups")
    s.add_argument("--yes", action="store_true", help="really do it")
    s.set_defaults(fn=cmd_restore)

    s = sub.add_parser("broadcast", help="send a sysop broadcast to callers")
    s.add_argument("text")
    s.add_argument("--minutes", type=int, default=0, help="expire after N minutes (0 = never)")
    s.add_argument("--as", dest="as_admin", metavar="ADMIN", help="admin account to send it as")
    s.set_defaults(fn=cmd_broadcast)

    s = sub.add_parser("user", help="look up and change accounts")
    us = s.add_subparsers(dest="action", metavar="ACTION")
    us.required = True
    x = us.add_parser("list", help="list or search accounts")
    x.add_argument("--search", help="part of a username or email")
    x.add_argument("--pending", action="store_true", help="only accounts awaiting approval")
    x.add_argument("--inactive-days", type=int, help="only accounts not seen for N days")
    x.add_argument("--limit", type=int, default=100)
    x = us.add_parser("show", help="one account's details")
    x.add_argument("name", help="username or id")
    x = us.add_parser("create", help="add an account")
    x.add_argument("name")
    x.add_argument("email")
    x.add_argument("--admin", action="store_true")
    for y in (x, us.add_parser("passwd", help="set a password (random unless given)")):
        g = y.add_mutually_exclusive_group()
        g.add_argument("--password-stdin", action="store_true", help="read the password from standard input")
        g.add_argument("--prompt", action="store_true", help="ask for the password (not echoed)")
        if y is not x:
            y.add_argument("name")
    x = us.add_parser("set", help="change flags: admin=, active=, locked=, verified=, "
                                  "hide-from-last-callers=, level=, display-name=")
    x.add_argument("name")
    x.add_argument("settings", nargs="+", metavar="NAME=VALUE")
    for action, helptext in (("rename", "change the username"), ("email", "change the email address")):
        x = us.add_parser(action, help=helptext)
        x.add_argument("name")
        x.add_argument("new")
    x = us.add_parser("approve", help="approve an account awaiting approval")
    x.add_argument("name")
    x = us.add_parser("delete", help="delete an account (refused if it wrote anything, unless --purge)")
    x.add_argument("name")
    x.add_argument("--purge", action="store_true", help="also delete everything it wrote")
    x.add_argument("--confirm", metavar="USERNAME", help="the username again, required with --purge")
    s.set_defaults(fn=cmd_user)

    s = sub.add_parser("poll", help="poll an echomail network now")
    s.add_argument("network", help="network name or id")
    s.set_defaults(fn=cmd_poll)

    s = sub.add_parser("door-errors", help="show (or clear) the door error log")
    s.add_argument("--clear", action="store_true")
    s.add_argument("--limit", type=int, default=20)
    s.set_defaults(fn=cmd_door_errors)

    s = sub.add_parser("connection-test", help="check which ports of a host answer")
    s.add_argument("host")
    s.add_argument("--ports", default="", help='e.g. "Telnet:23,SSH:22" (default: the usual BBS ports)')
    s.set_defaults(fn=cmd_connection_test)

    s = sub.add_parser("addon", help="list, install, enable or disable add-ons")
    s.add_argument("action", choices=["list", "install", "enable", "disable"])
    s.add_argument("id", nargs="?", help="add-on id, from: anetbbs-admin addon list")
    s.set_defaults(fn=cmd_addon)
    return p


def make_app():
    from anetbbs.config import get_config
    from anetbbs.core.run_as import drop_for_config
    drop_for_config(get_config(os.environ.get("FLASK_ENV", "development")))
    from anetbbs.cfg.app import log_to_file
    from anetbbs.cfg.db_bootstrap import create_minimal_app
    app = create_minimal_app()
    log_to_file(app)
    return app


def main(argv=None, app=None):
    args = build_parser().parse_args(argv)
    app = app or make_app()
    with app.app_context():
        try:
            return args.fn(app, args)
        except CommandError as exc:
            print(f"anetbbs-admin: {exc}", file=sys.stderr)
            return EXIT_FAIL


if __name__ == "__main__":
    sys.exit(main())
