"""Pre-upgrade backups and restores on Windows.

The Windows counterpart of update.sh's backup step and
deploy/run_restore.sh, using the same layout so Admin -> Backups reads both:

    data/backups/anetbbs-backup-YYYYMMDDHHMMSS/
        .env.bak          the settings file
        <db>.bak          a consistent SQLite copy of the live database
        MANIFEST          key = value lines (created_at, from/to version)
    data/backups/.last-restore   "<UTC time> ok|fail <message>"

Standard library only and no imports from the rest of ANetBBS: Setup runs
this file as a script with the Python of the install it is about to
upgrade, before any of that install's files are replaced:

    python -I backup.py create <install dir> <new version>
"""
import os
import re
import shutil
import sqlite3
import sys
import time
from datetime import datetime, timezone

KEEP = 3                                  # as update.sh
BACKUP_RE = re.compile(r'^anetbbs-backup-(\d{14})$')
DB_NAME_RE = re.compile(r'^[A-Za-z0-9_][A-Za-z0-9_.-]*\.db$')


class RestoreError(Exception):
    """A refusal or failure, worded for the sysop."""


def _utc():
    return datetime.now(timezone.utc).strftime('%Y-%m-%dT%H:%M:%SZ')


def _is_link(path):
    """A symlink or a junction: never legitimately a backup or live file."""
    if os.path.islink(path):
        return True
    isjunction = getattr(os.path, 'isjunction', None)
    return bool(isjunction and isjunction(path))


def read_env(install_dir):
    out = {}
    try:
        with open(os.path.join(install_dir, '.env'), encoding='utf-8-sig') as f:
            for line in f:
                line = line.strip()
                if not line or line.startswith('#') or '=' not in line:
                    continue
                k, _, v = line.partition('=')
                k = k.strip()
                if k.startswith('export '):
                    k = k[len('export '):].strip()
                out[k] = v.strip().strip('"').strip("'")
    except OSError:
        pass
    return out


def live_db_name(install_dir):
    """The database file in <install>/data that the BBS uses, like
    run_restore.sh's _live_db_name(): anything it can't be sure of is
    refused rather than guessed."""
    env = read_env(install_dir)
    if env.get('ANETBBS_DB_URL'):
        raise RestoreError('ANETBBS_DB_URL is set in .env -- restore the database by hand')
    url = env.get('DATABASE_URL', '')
    if not url:
        if env.get('FLASK_ENV') != 'production':
            raise RestoreError('no DATABASE_URL and FLASK_ENV is not production -- '
                               'restore the database by hand')
        return 'anetbbs.db'
    if not url.startswith('sqlite:///'):
        raise RestoreError('only a SQLite database file can be restored here -- '
                           'restore it by hand')
    path = url[len('sqlite:///'):]
    if '?' in path or '#' in path:
        raise RestoreError('DATABASE_URL has query options -- restore the database by hand')
    if not os.path.isabs(path):
        path = os.path.join(install_dir, path)
    data = os.path.normcase(os.path.realpath(os.path.join(install_dir, 'data')))
    if os.path.normcase(os.path.realpath(os.path.dirname(path))) != data:
        raise RestoreError('the live database is not directly in data\\ -- restore it by hand')
    name = os.path.basename(path)
    if not DB_NAME_RE.match(name):
        raise RestoreError('unexpected database file name in DATABASE_URL')
    return name


def backup_root(install_dir):
    return os.path.join(install_dir, 'data', 'backups')


def _db_ok(path):
    try:
        uri = 'file:' + path.replace('\\', '/') + '?mode=ro'
        con = sqlite3.connect(uri, uri=True)
        try:
            return con.execute('PRAGMA integrity_check').fetchone()[0] == 'ok'
        finally:
            con.close()
    except sqlite3.Error:
        return False


def _copy_db(src, dst):
    """A consistent single-file copy, WAL included (SQLite's backup API)."""
    s = sqlite3.connect('file:' + src.replace('\\', '/') + '?mode=ro', uri=True)
    try:
        d = sqlite3.connect(dst)
        try:
            s.backup(d)
        finally:
            d.close()
    finally:
        s.close()


def create(install_dir, to_version='unknown', keep=KEEP):
    """Back up .env and the live database. Returns the backup folder, or
    None when there is nothing to back up (a fresh install)."""
    env_file = os.path.join(install_dir, '.env')
    if not os.path.isfile(env_file):
        return None
    root = backup_root(install_dir)
    os.makedirs(root, exist_ok=True)
    while True:
        path = os.path.join(root, 'anetbbs-backup-' + time.strftime('%Y%m%d%H%M%S'))
        try:
            os.mkdir(path)
            break
        except FileExistsError:
            time.sleep(1)
    shutil.copyfile(env_file, os.path.join(path, '.env.bak'))
    try:
        name = live_db_name(install_dir)
    except RestoreError:
        name = None          # not a plain SQLite file in data\: settings only
    if name:
        live = os.path.join(install_dir, 'data', name)
        if os.path.isfile(live):
            _copy_db(live, os.path.join(path, name + '.bak'))
    try:
        with open(os.path.join(install_dir, 'VERSION'), encoding='utf-8') as f:
            from_version = re.sub(r'[^A-Za-z0-9._-]', '', f.read()) or 'unknown'
    except OSError:
        from_version = 'unknown'
    with open(os.path.join(path, 'MANIFEST'), 'w', encoding='utf-8') as f:
        f.write(f'created_at = {_utc()}\nfrom_version = {from_version}\n'
                f'to_version = {re.sub(r"[^A-Za-z0-9._-]", "", to_version) or "unknown"}\n'
                f'install_dir = {install_dir}\n')
    prune(install_dir, keep)
    return path


def prune(install_dir, keep=KEEP):
    root = backup_root(install_dir)
    try:
        names = sorted(n for n in os.listdir(root) if BACKUP_RE.match(n))
    except OSError:
        return
    for name in names[:-keep] if keep else names:
        full = os.path.join(root, name)
        if not _is_link(full):
            shutil.rmtree(full, ignore_errors=True)


def backup_dir(install_dir, name):
    """The folder for a backup name, or RestoreError."""
    if not isinstance(name, str) or not BACKUP_RE.match(name):
        raise RestoreError('invalid backup name')
    root = os.path.realpath(backup_root(install_dir))
    path = os.path.realpath(os.path.join(root, name))
    if os.path.dirname(path) != root or not os.path.isdir(path):
        raise RestoreError('no such backup')
    return path


def restore_env(install_dir, name):
    src = os.path.join(backup_dir(install_dir, name), '.env.bak')
    dst = os.path.join(install_dir, '.env')
    if _is_link(src) or _is_link(dst):
        raise RestoreError('refusing: .env or .env.bak is a link')
    if not os.path.isfile(src):
        raise RestoreError(f'no .env.bak in {name}')
    shutil.copyfile(src, dst)
    return f'.env restored from {name}'


def write_status(install_dir, ok, message):
    root = backup_root(install_dir)
    os.makedirs(root, exist_ok=True)
    tmp = os.path.join(root, '.last-restore.tmp')
    with open(tmp, 'w', encoding='utf-8') as f:
        f.write(f'{_utc()} {"ok" if ok else "fail"} {message}\n')
    os.replace(tmp, os.path.join(root, '.last-restore'))


def restore_db(install_dir, name, stop_all=lambda: None, start_all=lambda: None):
    """Swap the live database for the backup's copy. Every ANetBBS program
    holds the database open, so they stop for the swap (stop_all) and start
    again after (start_all), whatever the outcome. The previous database is
    kept beside it as <db>.pre-restore-<time> (only the latest set)."""
    folder = backup_dir(install_dir, name)
    db_name = live_db_name(install_dir)
    src = os.path.join(folder, db_name + '.bak')
    dst = os.path.join(install_dir, 'data', db_name)
    if _is_link(src):
        raise RestoreError(f'refusing: {db_name}.bak is a link')
    if not os.path.isfile(src):
        raise RestoreError(f'this backup has no copy of the live database ({db_name}.bak)')
    if not _db_ok(src):
        raise RestoreError(f'{db_name}.bak fails PRAGMA integrity_check -- not restoring it')
    suffixes = ('', '-wal', '-shm')
    if any(_is_link(dst + s) for s in suffixes):
        raise RestoreError('refusing: the live database is a link')
    stop_all()
    try:
        data = os.path.dirname(dst)
        for old in os.listdir(data):
            if old.startswith(db_name + '.pre-restore-'):
                try:
                    os.remove(os.path.join(data, old))
                except OSError:
                    pass
        pre = f'{dst}.pre-restore-{time.strftime("%Y%m%d%H%M%S")}'
        moved = []

        def revert():
            for s in suffixes:
                if os.path.exists(dst + s):
                    os.remove(dst + s)
            for s in moved:
                os.replace(pre + s, dst + s)
        try:
            for s in suffixes:
                if os.path.exists(dst + s):
                    os.replace(dst + s, pre + s)
                    moved.append(s)
            shutil.copyfile(src, dst)
        except OSError as exc:
            revert()
            raise RestoreError(f'could not swap the database ({exc}) -- previous database put back')
        if not _db_ok(dst):
            revert()
            raise RestoreError('restored database fails PRAGMA integrity_check -- '
                               'previous database put back')
    finally:
        start_all()
    return f'database data\\{db_name} restored from {name}'


def main(argv):
    if len(argv) >= 2 and argv[0] == 'create':
        path = create(argv[1], argv[2] if len(argv) > 2 else 'unknown')
        print(f'Backup stored at {path}' if path else 'Nothing to back up (new install).')
        return 0
    print('usage: backup.py create <install dir> [new version]', file=sys.stderr)
    return 2


if __name__ == '__main__':
    sys.exit(main(sys.argv[1:]))
