"""Admin browser for the pre-update backups ``update.sh`` keeps.

Every upgrade snapshots `.env`, the production + dev SQLite DBs,
systemd unit files, and an `anetbbs-nginx` config (if present) into
``INSTALL_DIR/data/backups/anetbbs-backup-YYYYMMDDHHMMSS/`` and drops a
``MANIFEST`` file recording the version transition. update.sh keeps
only the 3 most recent (auto-pruning older ones after each successful
backup) -- before this, they accumulated forever, which is exactly how
a real sysop ended up with a dozen of them silently eating disk space
until an update ran the filesystem out of room and corrupted the
install.

Backups used to live under /tmp -- moved to INSTALL_DIR/data/backups/
after a second real incident: on a Pi where /tmp is a RAM-backed tmpfs
(separate from, and much smaller than, the actual disk), update.sh's
disk-space check correctly reported the real disk had 108GB free while
still refusing to proceed, because the backup itself couldn't fit in
/tmp's much smaller RAM allocation. INSTALL_DIR/data/ is real disk,
already excluded from update.sh's file-sync step, and survives a
reboot (unlike /tmp on distros that clear it at boot).

This page lists them, lets the sysop delete old ones, and offers a
"restore" path that's intentionally narrow:

* **Restore .env** — copies the snapshot's `.env.bak` over the live
  `.env`. Common case: a bad merge added/removed keys.
* **Restore DB** — copies the snapshot's `anetbbs.db.bak` over the
  live `anetbbs.db`. Catastrophic-rollback case: a botched migration.

Both restores require a privileged helper invocation (since the
service user can't typically chown/chmod arbitrary files outside the
install). Helper: ``deploy/run_upgrade.sh`` is too narrow — we add a
small ``deploy/run_restore.sh`` for these operations.

If the helper isn't installed (older release without sudoers grant),
the page degrades to "Delete" only and explains the situation.
"""
from __future__ import annotations

import logging
import os
import re
import shutil
import subprocess
from datetime import datetime
from typing import List, Optional

from flask import (Blueprint, current_app, flash,
                   redirect, render_template, url_for)
from flask_login import login_required


logger = logging.getLogger(__name__)
backups_bp = Blueprint('backups_admin', __name__,
                       url_prefix='/admin/backups')

_BACKUP_GLOB = re.compile(r'^anetbbs-backup-(\d{14})$')


def _backup_root() -> str:
    """INSTALL_DIR/data/backups -- matches update.sh's BACKUP_DIR. Lazily
    resolved (not a module-level constant) since INSTALL_DIR only exists
    once a Flask app context is active; falls back to computing the
    install root relative to this file, same pattern as
    _restore_helper() below."""
    install_root = current_app.config.get('INSTALL_DIR') or os.path.dirname(
        os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
    return os.path.join(install_root, 'data', 'backups')


from .access_control import require_admin_or_403 as _admin_required


def _parse_manifest(path: str) -> dict:
    """Read the small key=value MANIFEST file update.sh writes.
    Returns {} on any failure — the listing degrades to dir name only."""
    out = {}
    try:
        with open(path, 'r') as f:
            for line in f:
                k, _, v = line.partition('=')
                k = k.strip()
                if k and not k.startswith('#'):
                    out[k] = v.strip()
    except OSError:
        pass
    return out


def _dir_size(p: str) -> int:
    total = 0
    try:
        for entry in os.scandir(p):
            try:
                if entry.is_file(follow_symlinks=False):
                    total += entry.stat().st_size
                elif entry.is_dir(follow_symlinks=False):
                    total += _dir_size(entry.path)
            except OSError:
                pass
    except OSError:
        pass
    return total


def _scan() -> List[dict]:
    rows = []
    backup_root = _backup_root()
    try:
        for name in os.listdir(backup_root):
            m = _BACKUP_GLOB.match(name)
            if not m:
                continue
            full = os.path.join(backup_root, name)
            if not os.path.isdir(full):
                continue
            try:
                # YYYYMMDDHHMMSS → datetime
                created = datetime.strptime(m.group(1), '%Y%m%d%H%M%S')
            except ValueError:
                created = None
            manifest = _parse_manifest(os.path.join(full, 'MANIFEST'))
            present_files = {
                f for f in (
                    '.env.bak', 'anetbbs.db.bak', 'anetbbs_dev.db.bak',
                    'anetbbs-web.service.bak', 'anetbbs.service.bak',
                    'anetbbs-mrc-bridge.service.bak', 'anetbbs-finger.service.bak',
                    'anetbbs-nginx.bak',
                )
                if os.path.isfile(os.path.join(full, f))
            }
            rows.append({
                'name': name,
                'path': full,
                'created_at': created,
                'from_version': manifest.get('from_version', '?'),
                'to_version': manifest.get('to_version', '?'),
                'size_bytes': _dir_size(full),
                'files': present_files,
            })
    except OSError as exc:
        logger.warning('cannot scan %s: %s', backup_root, exc)
    rows.sort(key=lambda r: r['created_at'] or datetime.min, reverse=True)
    return rows


def _human_size(n: int) -> str:
    units = ['B', 'KB', 'MB', 'GB']
    f = float(n)
    for u in units:
        if f < 1024:
            return f'{f:.1f} {u}' if u != 'B' else f'{n} {u}'
        f /= 1024
    return f'{f:.1f} TB'


def _safe_backup_dir(name: str) -> Optional[str]:
    """Reject anything that doesn't match our glob — same defensive
    check we use elsewhere to prevent ../ escapes."""
    if not _BACKUP_GLOB.match(name):
        return None
    # Resolve both sides: comparing a resolved path with an unresolved
    # root wrongly refused every backup when the install path itself went
    # through a link or a Windows short name (C:\\PROGRA~1\\...).
    backup_root = os.path.realpath(_backup_root())
    p = os.path.realpath(os.path.join(backup_root, name))
    if not p.startswith(backup_root + os.sep):
        return None
    return p if os.path.isdir(p) else None


def _restore_helper() -> Optional[str]:
    if os.name == 'nt':
        # Windows: the supervisor of the ANetBBS service restores (see
        # anetbbs/winsvc/backup.py); this process is one of its programs.
        return 'the ANetBBS service' if os.environ.get('ANETBBS_SUPERVISOR_PORT') else None
    from .privileged_paths import RESTORE_WRAPPER
    return RESTORE_WRAPPER if os.path.isfile(RESTORE_WRAPPER) else None


def _last_restore() -> Optional[dict]:
    """The outcome deploy/run_restore.sh records after a database restore,
    which finishes after this web process has been restarted."""
    path = os.path.join(_backup_root(), '.last-restore')
    try:
        fd = os.open(path, os.O_RDONLY | getattr(os, 'O_NOFOLLOW', 0))  # none on Windows
        with open(fd) as f:
            line = f.read(2048).strip().splitlines()[0]
    except (OSError, IndexError, ValueError):
        return None
    when, _, rest = line.partition(' ')
    status, _, message = rest.partition(' ')
    if status not in ('ok', 'fail'):
        return None
    return {'when': when, 'ok': status == 'ok', 'message': message}


@backups_bp.route('/', methods=['GET'])
@login_required
def index():
    _admin_required()
    from ..core.tz import fmt_eastern
    rows = _scan()
    for r in rows:
        r['size_human'] = _human_size(r['size_bytes'])
        r['created_str'] = fmt_eastern(r['created_at'], '%Y-%m-%d %H:%M %Z', '?')
    helper = _restore_helper()
    from .control import _RUNTIME
    # (updater, restore helper source, web service name) per system
    updater, helper_src, web_service = {
        'rcd': ('update-freebsd.sh', 'deploy/freebsd/run_restore.sh', 'anetbbs_web'),
        'launchd': ('update-macos.sh', 'deploy/macos/run_restore.sh', 'anetbbs-web'),
    }.get(_RUNTIME, ('update.sh', 'deploy/run_restore.sh', 'anetbbs-web'))
    return render_template('admin/backups.html',
                           rows=rows,
                           last_restore=_last_restore(),
                           restore_available=bool(helper),
                           helper_path=helper,
                           is_windows=os.name == 'nt',
                           updater=updater, helper_src=helper_src, web_service=web_service)


@backups_bp.route('/<name>/delete', methods=['POST'])
@login_required
def delete(name):
    _admin_required()
    p = _safe_backup_dir(name)
    if not p:
        flash('Invalid backup name.', 'danger')
        return redirect(url_for('backups_admin.index'))
    # Try the direct path first — works for backups created by .58+
    # (update.sh chowns new backups to the service user). Falls back
    # to the sudoers-granted helper for older root-owned backups.
    try:
        shutil.rmtree(p)
        flash(f'Deleted {name}.', 'success')
        return redirect(url_for('backups_admin.index'))
    except PermissionError:
        ok, msg = _run_restore('delete', p)
        flash(f'Deleted {name} via helper. {msg}'
              if ok else f'Delete failed: {msg}',
              'success' if ok else 'danger')
    except OSError as exc:
        flash(f'Delete failed: {exc}', 'danger')
    return redirect(url_for('backups_admin.index'))


def _run_restore(kind: str, backup_dir: str) -> tuple[bool, str]:
    helper = _restore_helper()
    if os.name == 'nt':
        if not helper or kind not in ('env', 'db'):
            return False, 'not available: the ANetBBS service is not running this web admin'
        from ..winsvc.client import call, SupervisorUnavailable
        try:
            resp = call('restore', kind=kind, backup=os.path.basename(backup_dir), timeout=60)
        except SupervisorUnavailable as exc:
            return False, str(exc)
        return bool(resp.get('ok')), resp.get('message') or resp.get('error') or ''
    if not helper:
        return False, 'restore helper missing — re-run update.sh on this version'
    try:
        proc = subprocess.run(
            ['sudo', '-n', helper, kind, backup_dir],
            capture_output=True, text=True, timeout=60,
        )
        out = (proc.stdout + proc.stderr).strip()[:1000]
        return (proc.returncode == 0), out or f'exit {proc.returncode}'
    except subprocess.TimeoutExpired:
        return False, 'restore helper timed out'
    except FileNotFoundError as exc:
        return False, f'sudo or helper not callable: {exc}'


@backups_bp.route('/<name>/restore-env', methods=['POST'])
@login_required
def restore_env(name):
    _admin_required()
    p = _safe_backup_dir(name)
    if not p:
        flash('Invalid backup name.', 'danger')
        return redirect(url_for('backups_admin.index'))
    ok, msg = _run_restore('env', p)
    flash(('.env restored from ' + name + ' — restart services to pick up changes. ' + msg)
          if ok else 'Restore failed: ' + msg,
          'success' if ok else 'danger')
    return redirect(url_for('backups_admin.index'))


@backups_bp.route('/<name>/restore-db', methods=['POST'])
@login_required
def restore_db(name):
    _admin_required()
    p = _safe_backup_dir(name)
    if not p:
        flash('Invalid backup name.', 'danger')
        return redirect(url_for('backups_admin.index'))
    # The helper hands the swap to its own systemd unit and returns at once:
    # it stops every ANetBBS service, this web process included, restores
    # the file and starts them again.
    ok, msg = _run_restore('db', p)
    flash(('DB restore from ' + name + ' started: the BBS restarts in a few '
           'seconds; reload this page afterwards. ' + msg)
          if ok else 'Restore failed: ' + msg,
          'success' if ok else 'danger')
    return redirect(url_for('backups_admin.index'))
