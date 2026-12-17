"""Backups section (anetbbs-cfg) -- browse/delete update.sh's pre-update
snapshots (data/backups/anetbbs-backup-YYYYMMDDHHMMSS/). Reuses
anetbbs.web.backups_admin's own _scan()/_safe_backup_dir()/_human_size()
helpers directly rather than re-implementing the manifest parsing and
path-safety checks.

Restore (key R) runs the same privileged helper as the web admin's
Restore buttons and `anetbbs-admin restore` (web/backups_admin
._run_restore: sudo -n to the platform's restore script, or the Windows
supervisor), after the sysop types the snapshot's name back.
"""
import shutil

from anetbbs.cfg import ui

COLUMNS = [
    ("Created", 17, lambda b: b["created_at"].strftime("%Y-%m-%d %H:%M") if b["created_at"] else "?"),
    ("From", 10, lambda b: b["from_version"]),
    ("To", 10, lambda b: b["to_version"]),
    ("Size", 10, lambda b: _human_size(b["size_bytes"])),
    ("Files", 20, lambda b: ",".join(sorted(f.replace(".bak", "") for f in b["files"]))[:20]),
]


def _human_size(n):
    from anetbbs.web.backups_admin import _human_size as _hs
    return _hs(n)


def list_backups():
    from anetbbs.web.backups_admin import _scan
    return _scan()


def delete_backup(name):
    """Returns (ok: bool, message: str)."""
    from anetbbs.web.backups_admin import _safe_backup_dir
    p = _safe_backup_dir(name)
    if not p:
        return False, "Invalid backup name."
    try:
        shutil.rmtree(p)
        return True, f"Deleted {name}."
    except PermissionError:
        return False, ("Delete failed: permission denied. This backup was created by an "
                        "older update.sh (root-owned) -- delete it via the web admin "
                        "(Admin -> Backups), which has the privileged-helper fallback.")


RESTORE_FILES = {"env": ".env.bak", "db": "anetbbs.db.bak"}


def restore_backup(name, kind):
    """Restore .env or the database from snapshot `name`. Returns
    (ok, message). Shared with `anetbbs-admin restore`."""
    from anetbbs.web.backups_admin import _safe_backup_dir, _run_restore
    p = _safe_backup_dir(name)
    if not p:
        return False, f"No backup named {name!r}."
    import os
    if not os.path.isfile(os.path.join(p, RESTORE_FILES[kind])):
        return False, f"{name} has no {RESTORE_FILES[kind]} to restore."
    return _run_restore(kind, p)


def _restore(stdscr, b):
    kinds = [(k, ".env" if k == "env" else "Database (restarts every service)")
             for k, f in RESTORE_FILES.items() if f in b["files"]]
    if not kinds:
        ui.show_message(stdscr, "This backup has no .env or database copy.", error=True)
        return
    kind = ui.run_menu(stdscr, f"Restore from {b['name']}", kinds)
    if kind is None:
        return
    typed = ui.prompt_text(stdscr, "Type the backup's name to confirm: ")
    if typed is None or typed.strip() != b["name"]:
        ui.show_message(stdscr, "Not restored: the name didn't match.", error=True)
        return
    ok, msg = restore_backup(b["name"], kind)
    if not ok:
        ui.show_message(stdscr, "Restore failed: " + msg, error=True)
    elif kind == "env":
        ui.show_message(stdscr, ".env restored; restart the services to use it. " + msg)
    else:
        ui.show_message(stdscr, "Database restore started: the BBS restarts in a few seconds. " + msg)


def _delete(stdscr, b):
    if not ui.confirm(stdscr, f"Delete backup '{b['name']}' ({_human_size(b['size_bytes'])})?"):
        return
    ok, msg = delete_backup(b["name"])
    if not ok:
        ui.show_message(stdscr, msg, error=True)


def run(stdscr):
    ui.run_list(
        stdscr, "Backups", COLUMNS, list_backups,
        on_delete=_delete, extra_actions={"r": ("Restore", _restore)},
        empty_hint="(no backups found)",
    )
