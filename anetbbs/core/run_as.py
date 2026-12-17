"""Run a sysop command-line tool as the account that owns the BBS data.

The database is SQLite in WAL mode. Opened by root while the BBS is
stopped, SQLite creates the -wal and -shm files owned by root, and the
service (which never runs as root) then can't write its own database.
Files a tool writes (backups, .env) would be root-owned the same way. So
when started as root, the tools switch to the owner of the database file
before touching anything.
"""
import os


def sqlite_path(uri):
    """The file of a sqlite:/// URI, or None for anything else."""
    if not uri or not uri.startswith("sqlite:///"):
        return None
    path = uri[len("sqlite:///"):]
    return None if not path or path == ":memory:" else path


def data_owner(db_path, data_dir=None):
    """(uid, gid) of the database file, or else of the data folder; None
    when neither exists."""
    for p in (db_path, data_dir):
        if p and os.path.exists(p):
            st = os.stat(p)
            return st.st_uid, st.st_gid
    return None


def drop_to_data_owner(db_path, data_dir=None):
    """When running as root and the data belongs to another account,
    become that account. Returns the account name switched to, or None.
    A no-op on Windows and when not root."""
    if not hasattr(os, "geteuid") or os.geteuid() != 0:
        return None
    owner = data_owner(db_path, data_dir)
    if owner is None or owner[0] == 0:
        return None
    import pwd
    uid, gid = owner
    try:
        entry = pwd.getpwuid(uid)
        name, home = entry.pw_name, entry.pw_dir
        os.initgroups(name, gid)
    except KeyError:
        name, home = str(uid), None
        os.setgroups([])
    os.setgid(gid)
    os.setuid(uid)
    os.environ["USER"] = os.environ["LOGNAME"] = name
    if home:
        os.environ["HOME"] = home
    return name


def drop_for_config(config):
    """drop_to_data_owner() for a Flask config (object or mapping)."""
    get = config.get if hasattr(config, "get") else lambda k, d=None: getattr(config, k, d)
    return drop_to_data_owner(sqlite_path(get("SQLALCHEMY_DATABASE_URI")), get("DATA_DIR"))
