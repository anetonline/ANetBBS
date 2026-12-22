#!/bin/sh
#
# run_restore.sh (FreeBSD) -- root-run helper behind the Restore and
# Delete buttons in the web admin's Backups page. Installed root:wheel
# 0755 as /usr/local/libexec/anetbbs/run_restore.sh; sudoers lets the
# service user run it, and only it.
#
#   run_restore.sh env    INSTALL_DIR/data/backups/anetbbs-backup-YYYYMMDDHHMMSS
#   run_restore.sh db     INSTALL_DIR/data/backups/anetbbs-backup-YYYYMMDDHHMMSS
#   run_restore.sh delete INSTALL_DIR/data/backups/anetbbs-backup-YYYYMMDDHHMMSS
#
# The FreeBSD counterpart of deploy/run_restore.sh, with the same rules.
# The install folder and service user come from rc.conf (root's). Every
# file operation runs AS THE SERVICE USER: the backups, .env and the
# database are that user's, and root copying or deleting paths that user
# controls could be redirected by a link. Only stopping and starting the
# services needs root. A database restore stops the services, keeps the
# current database beside the restored one (data/<name>.pre-restore-*),
# checks the restored copy, puts the old one back on any failure, and
# starts the services again. It runs detached with daemon(8), since it
# stops the web service that called it; the outcome is written to
# data/backups/.last-restore, which the Backups page shows.

set -eu
PATH=/sbin:/bin:/usr/sbin:/usr/bin:/usr/local/sbin:/usr/local/bin
export PATH
SERVICES="anetbbs_web anetbbs anetbbs_mrc_bridge anetbbs_finger anetbbs_binkp anetbbs_mail"

log()  { printf '[restore] %s\n' "$*"; }
fail() { printf '[restore] FAIL: %s\n' "$*" >&2; exit 1; }

[ "$(id -u)" = 0 ] || fail "must run as root (through sudo)"
[ $# -eq 2 ] || fail "usage: $0 <env|db|delete> <backup-dir>"
KIND=$1
BACKUP=$2

INSTALL_DIR=$(sysrc -n anetbbs_dir 2>/dev/null || true)
SERVICE_USER=$(sysrc -n anetbbs_service_user 2>/dev/null || true)
[ -n "$INSTALL_DIR" ] || INSTALL_DIR=/usr/local/anetbbs
[ -n "$SERVICE_USER" ] || SERVICE_USER=anetbbs
printf '%s\n' "$INSTALL_DIR" | grep -qxE '/[A-Za-z0-9._/-]+' || fail "anetbbs_dir in rc.conf is not a plain path"
printf '%s\n' "$SERVICE_USER" | grep -qxE '[a-z_][a-z0-9_-]*' || fail "anetbbs_service_user in rc.conf is invalid"
[ "$SERVICE_USER" != root ] || fail "the service user may not be root"
log "install folder: $INSTALL_DIR  service user: $SERVICE_USER"
# The install folder with any links resolved. Open files and the web
# admin's backup paths may name it resolved, so a plain comparison with
# INSTALL_DIR misses on an install reached through a link: restores were
# refused, and the open-database check found nothing open. Resolving it
# is safe: the service user can't replace the install folder itself.
REAL_INSTALL_DIR=$(realpath "$INSTALL_DIR" 2>/dev/null) || REAL_INSTALL_DIR=$INSTALL_DIR
_in_data_dir() {   # _in_data_dir PATH: PATH is directly in data/ (either spelling)
    _d=$(dirname -- "$1")
    [ "$_d" = "$INSTALL_DIR/data" ] || [ "$_d" = "$REAL_INSTALL_DIR/data" ]
}

as_service() { sudo -n -u "$SERVICE_USER" -- "$@"; }

_dotenv() {   # _dotenv KEY -> the last value of KEY in .env, unquoted
    { as_service cat -- "$INSTALL_DIR/.env" 2>/dev/null || true; } \
        | sed -nE "s/^[[:space:]]*(export[[:space:]]+)?$1[[:space:]]*=[[:space:]]*//p" | tail -n 1 \
        | sed -E "s/[[:space:]]+\$//; s/^\"(.*)\"\$/\1/; s/^'(.*)'\$/\1/"
}

# The database the services really use. Anything this can't be sure of
# is refused, so a restore never swaps a file nobody reads.
_live_db_name() {
    for _s in $SERVICES; do
        case "$(sysrc -n "${_s}_env" 2>/dev/null || true)" in
            *DATABASE_URL=*|*ANETBBS_DB_URL=*|*FLASK_ENV=*)
                fail "DATABASE_URL, ANETBBS_DB_URL or FLASK_ENV is set in rc.conf (${_s}_env), not only in .env -- restore the database by hand" ;;
        esac
        [ -z "$(sysrc -n "${_s}_env_file" 2>/dev/null || true)" ] \
            || fail "${_s}_env_file is set in rc.conf -- restore the database by hand"
    done
    [ -z "$(_dotenv ANETBBS_DB_URL)" ] || fail "ANETBBS_DB_URL is set in .env -- restore the database by hand"
    if [ "$(as_service cat -- "$INSTALL_DIR/.env" 2>/dev/null | grep -cE '^[[:space:]]*(export[[:space:]]+)?DATABASE_URL[[:space:]]*=' || true)" -gt 1 ] \
       || as_service cat -- "$INSTALL_DIR/.env" 2>/dev/null | grep -qE '^[[:space:]]*export[[:space:]]+DATABASE_URL'; then
        fail "DATABASE_URL is assigned more than once or with 'export' in .env -- restore the database by hand"
    fi
    _url=$(_dotenv DATABASE_URL)
    if [ -z "$_url" ]; then
        [ "$(_dotenv FLASK_ENV)" = production ] \
            || fail "no DATABASE_URL and FLASK_ENV is not production -- the services may use different databases; restore by hand"
        echo anetbbs.db
        return 0
    fi
    case "$_url" in
        sqlite:////*) _path="/${_url#sqlite:////}" ;;
        sqlite:///*)  _path="$INSTALL_DIR/${_url#sqlite:///}" ;;   # relative to the install folder (the services' working folder)
        *) fail "Restore DB supports only a SQLite database file (DATABASE_URL scheme: ${_url%%:*}) -- restore it by hand" ;;
    esac
    case "$_path" in *'?'*|*'#'*) fail "DATABASE_URL has query options -- restore the database by hand" ;; esac
    [ "$(dirname -- "$_path")" = "$INSTALL_DIR/data" ] \
        || fail "the live database is not directly in $INSTALL_DIR/data -- restore it by hand"
    _name=$(basename -- "$_path")
    printf '%s\n' "$_name" | grep -qxE '[A-Za-z0-9_][A-Za-z0-9_.-]*\.db' || fail "unexpected database file name in DATABASE_URL"
    # The web service runs deploy/serve.py, which always uses data/anetbbs.db.
    [ "$_name" = anetbbs.db ] \
        || fail "the web service (deploy/serve.py) uses data/anetbbs.db, not data/$_name -- restore by hand"
    echo "$_name"
}

# The *.db files directly in data/ that the service user's processes
# have open.
_open_dbs() {
    for _pid in $(pgrep -U "$SERVICE_USER" 2>/dev/null || true); do
        procstat -f "$_pid" 2>/dev/null | awk 'NR > 1 { print $NF }'
    done | while read -r _f; do
        _in_data_dir "$_f" || continue
        case "$_f" in *.db) basename -- "$_f" ;; esac
    done | sort -u
}

_restored_mode() {   # _restored_mode PREVIOUS_FILE GROUPMASK(octal)
    _m=$(stat -f %Lp -- "$1" 2>/dev/null) || _m=600
    printf '%o' $(( (0$_m & 0$2) | 0600 ))
}

# The web admin passes the backup's resolved path, so it may start with
# REAL_INSTALL_DIR; the resolved containment check below still decides.
case "$BACKUP" in
    "$INSTALL_DIR"/data/backups/anetbbs-backup-*) ;;
    "$REAL_INSTALL_DIR"/data/backups/anetbbs-backup-*) ;;
    *) fail "backup path must be $INSTALL_DIR/data/backups/anetbbs-backup-... (got $BACKUP)" ;;
esac
case "$BACKUP" in
    *..*|*';'*|*'&'*|*'|'*) fail "backup path contains forbidden characters" ;;
esac
[ -d "$BACKUP" ] || fail "not a folder: $BACKUP"
REAL_BACKUPS_ROOT=$(realpath "$INSTALL_DIR/data/backups" 2>/dev/null) || fail "cannot resolve $INSTALL_DIR/data/backups"
REAL_BACKUP=$(realpath "$BACKUP" 2>/dev/null) || fail "cannot resolve backup path: $BACKUP"
case "$REAL_BACKUP" in
    "$REAL_BACKUPS_ROOT"/*) ;;
    *) fail "resolved backup path leaves the backups folder: $REAL_BACKUP" ;;
esac
BACKUP=$REAL_BACKUP

case "$KIND" in
    delete)
        log "rm -rf $BACKUP (as $SERVICE_USER)"
        as_service rm -rf -- "$BACKUP" \
            || fail "could not delete $BACKUP as $SERVICE_USER (a root-owned backup? remove it by hand as root)"
        log "delete: ok"
        ;;
    env)
        SRC="$BACKUP/.env.bak"
        DST="$INSTALL_DIR/.env"
        [ ! -L "$SRC" ] || fail "refusing: $SRC is a link"
        [ ! -L "$DST" ] || fail "refusing: $DST is a link"
        [ -f "$SRC" ] || fail "no .env.bak in $BACKUP"
        log "copying $SRC -> $DST"
        MODE=$(_restored_mode "$DST" 040); GRP=$(stat -f %Sg -- "$DST" 2>/dev/null || true)
        TMPF="$DST.restore.$$"
        as_service cp -- "$SRC" "$TMPF" || fail "copy failed as $SERVICE_USER"
        if [ -n "$GRP" ]; then as_service chgrp -- "$GRP" "$TMPF" 2>/dev/null || true; fi
        as_service chmod "$MODE" "$TMPF" || { as_service rm -f -- "$TMPF"; fail "could not set the mode of the restored .env"; }
        as_service mv -f -- "$TMPF" "$DST" || { as_service rm -f -- "$TMPF"; fail "could not replace $DST"; }
        log "restore env: ok (mode $MODE)"
        ;;
    db)
        NAME=$(_live_db_name) || exit 1
        if [ "${ANETBBS_RESTORE_DETACHED:-}" != 1 ]; then   # services still running: confirm by looking
            OPEN=$(_open_dbs | tr '\n' ' ')
            if [ -n "$OPEN" ] && [ "$OPEN" != "$NAME " ]; then
                fail "running services hold open: ${OPEN% } -- not the resolved data/$NAME; restore by hand"
            fi
        fi
        SRC="$BACKUP/$NAME.bak"
        DST="$INSTALL_DIR/data/$NAME"
        log "live database: data/$NAME"
        [ ! -L "$SRC" ] || fail "refusing: $SRC is a link"
        [ ! -L "$DST" ] || fail "refusing: $DST is a link"
        [ -f "$SRC" ] || fail "this backup has no copy of the live database (no $NAME.bak in $(basename "$BACKUP"))"
        PY=""
        for _p in python3 python3.13 python3.12 python3.11; do
            if command -v "$_p" >/dev/null 2>&1; then PY=$(command -v "$_p"); break; fi
        done
        [ -n "$PY" ] || fail "no python3 found to check the database"
        _db_ok() {   # integrity_check, read-only, as the service user
            as_service env DBF="$1" "$PY" -I -c 'import os, sqlite3, sys
c = sqlite3.connect("file:" + os.environ["DBF"] + "?mode=ro", uri=True)
sys.exit(0 if c.execute("pragma integrity_check").fetchone()[0] == "ok" else 1)' 2>/dev/null
        }
        _db_ok "$SRC" || fail "$SRC fails PRAGMA integrity_check -- not restoring it"
        if [ "${ANETBBS_RESTORE_DETACHED:-}" != 1 ]; then
            RLOG=/var/log/anetbbs/restore.log   # root's, one run at a time
            install -d -o root -g "$SERVICE_USER" -m 0750 /var/log/anetbbs
            [ ! -L "$RLOG" ] || fail "$RLOG is a link"
            : > "$RLOG"; chmod 0640 "$RLOG"
            daemon -f -t anetbbs-restore-db -o "$RLOG" \
                env ANETBBS_RESTORE_DETACHED=1 lockf -s -t 0 /var/run/anetbbs-restore.lock /bin/sh "$0" db "$BACKUP" \
                || fail "could not start the database restore"
            log "restore db: started; the BBS restarts in a few seconds (log: /var/log/anetbbs/restore.log)"
            exit 0
        fi
        _status() {
            printf '%s %s %s\n' "$(date -u +%Y-%m-%dT%H:%M:%SZ)" "$1" "$2" \
                | as_service sh -c 'cat > "$1.tmp" && mv -f "$1.tmp" "$1"' sh "$INSTALL_DIR/data/backups/.last-restore" || true
        }
        _fail() { _DONE=1; _status fail "$1"; fail "$1"; }
        UNITS=""
        for _s in $SERVICES; do
            if service "$_s" onestatus >/dev/null 2>&1; then UNITS="$UNITS $_s"; fi
        done
        _start_units() { for _s in $UNITS; do service "$_s" onestart >/dev/null 2>&1 || true; done; }
        log "stopping:${UNITS:- (none running)}"
        for _s in $UNITS; do service "$_s" onestop >/dev/null 2>&1 || true; done
        MODE=$(_restored_mode "$DST" 060); GRP=$(stat -f %Sg -- "$DST" 2>/dev/null || true)
        TS=$(date +%Y%m%d%H%M%S); PRE="$DST.pre-restore-$TS"
        for _x in "" -wal -shm; do
            if [ -L "$DST$_x" ]; then _start_units; _fail "refusing: $DST$_x is a link"; fi
        done
        as_service find "$INSTALL_DIR/data" -maxdepth 1 -name "$NAME.pre-restore-*" -delete 2>/dev/null || true
        ORIG=" "; MOVED=" "
        for _x in "" -wal -shm; do if [ -e "$DST$_x" ]; then ORIG="$ORIG[$_x] "; fi; done
        _revert() {   # put back exactly what was moved aside; never touch an original that wasn't
            for _x in "" -wal -shm; do
                case "$MOVED" in
                    *"[$_x]"*)
                        as_service rm -f -- "$DST$_x" || true
                        as_service mv -f -- "$PRE$_x" "$DST$_x" || true ;;
                    *)
                        case "$ORIG" in *"[$_x]"*) ;; *)
                            case "$MOVED" in *"[]"*) as_service rm -f -- "$DST$_x" || true ;; esac ;;
                        esac ;;
                esac
            done
            _start_units
        }
        # Anything that stops this script from here on (set -e included)
        # still puts the previous database back and restarts the services.
        _DONE=0
        trap '[ "$_DONE" = 1 ] || { _DONE=1; _revert; _status fail "restore stopped unexpectedly -- previous database put back"; }' EXIT
        for _x in "" -wal -shm; do
            case "$ORIG" in *"[$_x]"*)
                if as_service mv -f -- "$DST$_x" "$PRE$_x"; then MOVED="$MOVED[$_x] "
                else _revert; _fail "could not move $DST$_x aside -- database left as it was"; fi ;;
            esac
        done
        log "copying $SRC -> $DST (previous database kept as $PRE)"
        as_service cp -- "$SRC" "$DST" || { _revert; _fail "copy from $(basename "$BACKUP") failed -- previous database put back"; }
        if [ -n "$GRP" ]; then as_service chgrp -- "$GRP" "$DST" 2>/dev/null || true; fi
        as_service chmod "$MODE" "$DST" || { _revert; _fail "could not set the restored database's mode -- previous database put back"; }
        _db_ok "$DST" || { _revert; _fail "restored database fails PRAGMA integrity_check -- previous database put back"; }
        _DONE=1
        _start_units
        _status ok "database data/$NAME restored from $(basename "$BACKUP")"
        log "restore db: ok (restarted:${UNITS:- none})"
        ;;
    *)
        fail "unknown kind: $KIND (use env, db or delete)"
        ;;
esac
