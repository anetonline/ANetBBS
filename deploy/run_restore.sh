#!/usr/bin/env bash
# Privileged restore helper for ANetBBS pre-update snapshots.
#
# Invoked by the admin "Restore" buttons in /admin/backups/:
#   sudo -n /usr/local/libexec/anetbbs/run_restore.sh env    INSTALL_DIR/data/backups/anetbbs-backup-YYYYMMDDHHMMSS
#   sudo -n /usr/local/libexec/anetbbs/run_restore.sh db     INSTALL_DIR/data/backups/anetbbs-backup-YYYYMMDDHHMMSS
#   sudo -n /usr/local/libexec/anetbbs/run_restore.sh delete INSTALL_DIR/data/backups/anetbbs-backup-YYYYMMDDHHMMSS
#
# Installed root:root 0755 in a root-owned directory (audit H-1). Every
# file operation below runs AS THE SERVICE USER: the backups, .env and
# the database all belong to that user anyway, and doing the copy/delete
# as root on paths that user controls would let a swapped-in symlink
# redirect root's rm/cp. Only `systemctl` needs root. Backups left
# root-owned by very old releases can no longer be restored or deleted
# from the web UI; remove those by hand as root.
#
# Restores `.env` or the SQLite production DB from the snapshot,
# preserving ownership. Refuses to operate on anything outside the
# expected INSTALL_DIR/data/backups/anetbbs-backup-* path so a
# malicious caller can't point us at arbitrary disk locations.
#
# Backups moved here from /tmp after a real incident: on a Pi where
# /tmp is a RAM-backed tmpfs (separate from, and much smaller than,
# the actual disk), backups routinely couldn't fit even with the disk
# itself nowhere near full. INSTALL_DIR/data/ is real, persistent disk.

set -eu -o pipefail
log()  { printf '[restore] %s\n' "$*"; }
fail() { printf '[restore] FAIL: %s\n' "$*" >&2; exit 1; }

[ $# -eq 2 ] || fail "usage: $0 <env|db> <backup-dir>"
KIND="$1"
BACKUP="$2"

# Resolve install dir from the sentinel update.sh drops. Must happen
# BEFORE path validation below, since the allowlisted prefix is now
# anchored to INSTALL_DIR rather than a fixed literal like /tmp was.
CONF=/etc/anetbbs.install
[ -f "$CONF" ] && [ ! -L "$CONF" ] || fail "$CONF missing -- re-run update.sh as root"
[ "$(stat -c %u "$CONF")" = 0 ] || fail "$CONF is not owned by root"
[ $(( 0$(stat -c %a "$CONF") & 022 )) -eq 0 ] || fail "$CONF is group/world writable"
_conf() { { grep -m1 "^$1=" "$CONF" || true; } | cut -d= -f2- | tr -d '"'"'"; }
INSTALL_DIR=$(_conf INSTALL_DIR)
SERVICE_USER=$(_conf SERVICE_USER)
[[ "$INSTALL_DIR" =~ ^/[A-Za-z0-9._/-]+$ ]] || fail "INSTALL_DIR not in $CONF — re-run update.sh"
[[ "${SERVICE_USER:-}" =~ ^[a-z_][a-z0-9_-]*$ ]] || fail "SERVICE_USER missing or invalid in $CONF"
[ "$SERVICE_USER" != root ] || fail "SERVICE_USER may not be root"
as_service() {
    if command -v runuser >/dev/null 2>&1; then
        runuser -u "$SERVICE_USER" -- "$@"
    else
        sudo -n -u "$SERVICE_USER" -- "$@"
    fi
}
log "install dir: $INSTALL_DIR  service user: $SERVICE_USER"
# The install dir with any links resolved. The kernel names open files
# (/proc/<pid>/fd) and the web admin names backups (os.path.realpath) by
# their resolved path, so on an install reached through a link
# (/opt/anetbbs -> a bigger disk) a plain comparison with INSTALL_DIR
# never matched: every restore was refused, and the open-database check
# found nothing open. Resolving it is safe: the service user can't
# replace the install dir itself (its parent isn't theirs).
REAL_INSTALL_DIR="$(realpath "$INSTALL_DIR" 2>/dev/null)" || REAL_INSTALL_DIR="$INSTALL_DIR"
_in_data_dir() {   # _in_data_dir PATH: PATH is directly in data/ (either spelling)
    local d
    d=$(dirname -- "$1")
    [ "$d" = "$INSTALL_DIR/data" ] || [ "$d" = "$REAL_INSTALL_DIR/data" ]
}

# Value of KEY in INSTALL_DIR/.env, read as the service user. Last
# assignment wins, as with systemd EnvironmentFile= and python-dotenv.
_dotenv() {
    { as_service cat -- "$INSTALL_DIR/.env" 2>/dev/null || true; } \
        | sed -nE "s/^[[:space:]]*(export[[:space:]]+)?$1[[:space:]]*=[[:space:]]*//p" | tail -n 1 \
        | sed -E "s/[[:space:]]+\$//; s/^\"(.*)\"\$/\1/; s/^'(.*)'\$/\1/"
}

# File name (inside INSTALL_DIR/data) of the database the BBS actually
# uses. Mirrors anetbbs/config.py: DATABASE_URL when set, otherwise
# data/anetbbs.db for FLASK_ENV=production and data/anetbbs_dev.db for
# anything else (get_config() defaults to development). Real defect found
# on a live host: this helper always restored data/anetbbs.db, so with
# DATABASE_URL=.../anetbbs_dev.db it overwrote an unused file, reported
# success, and left the live database unrestored. Anything this cannot
# resolve with certainty is refused rather than guessed.
_live_db_name() {
    local url env path name u units
    # Every ANetBBS unit's environment must come from .env alone: a value set
    # in a unit (Environment= or another EnvironmentFile=) is invisible here.
    mapfile -t units < <(systemctl list-unit-files --type=service --plain --no-legend 'anetbbs*' 2>/dev/null | awk '{print $1}')
    for u in "${units[@]}"; do
        if systemctl show "$u" -p Environment --value 2>/dev/null | tr ' ' '\n' \
                | grep -qE '^(DATABASE_URL|ANETBBS_DB_URL|FLASK_ENV)='; then
            fail "DATABASE_URL, ANETBBS_DB_URL or FLASK_ENV is set in $u, not only in .env -- restore the database by hand"
        fi
        if systemctl show "$u" -p EnvironmentFiles --value 2>/dev/null | awk '{print $1}' \
                | grep -vxF -e '' -e "$INSTALL_DIR/.env" | grep -q .; then
            fail "$u reads an environment file other than $INSTALL_DIR/.env -- restore the database by hand"
        fi
    done
    # deploy/serve.py ignores DATABASE_URL entirely (ANETBBS_DB_URL, else data/anetbbs.db).
    for u in "${units[@]}"; do
        if systemctl show "$u" -p ExecStart --value 2>/dev/null | grep -q 'deploy/serve\.py'; then
            SERVE_PY_UNIT=$u
        fi
    done
    # anetbbs/main.py and deploy/serve.py honour ANETBBS_DB_URL first; with it set,
    # processes can disagree about the database, so never guess.
    [ -z "$(_dotenv ANETBBS_DB_URL)" ] || fail "ANETBBS_DB_URL is set in .env -- restore the database by hand"
    # One plain assignment only: systemd's EnvironmentFile= and python-dotenv must agree.
    if [ "$(as_service cat -- "$INSTALL_DIR/.env" 2>/dev/null | grep -cE '^[[:space:]]*(export[[:space:]]+)?DATABASE_URL[[:space:]]*=')" -gt 1 ] \
       || as_service cat -- "$INSTALL_DIR/.env" 2>/dev/null | grep -qE '^[[:space:]]*export[[:space:]]+DATABASE_URL'; then
        fail "DATABASE_URL is assigned more than once or with 'export' in .env -- restore the database by hand"
    fi
    url=$(_dotenv DATABASE_URL)
    if [ -z "$url" ]; then
        env=$(_dotenv FLASK_ENV)
        # Without DATABASE_URL, main.py/serve.py use data/anetbbs.db whatever
        # FLASK_ENV says, while get_config() users switch to anetbbs_dev.db
        # outside production: only FLASK_ENV=production is unambiguous.
        [ "${env:-}" = production ] || fail "no DATABASE_URL and FLASK_ENV is not production -- processes may use different databases; restore by hand"
        echo anetbbs.db
        return 0
    fi
    case "$url" in
        sqlite:////*) path="/${url#sqlite:////}" ;;
        sqlite:///*)  path="$INSTALL_DIR/${url#sqlite:///}" ;;   # relative to WorkingDirectory=INSTALL_DIR
        *) fail "Restore DB supports only a SQLite database file (DATABASE_URL scheme: ${url%%:*}) -- restore it by hand" ;;
    esac
    case "$path" in *'?'*|*'#'*) fail "DATABASE_URL has query options -- restore the database by hand" ;; esac
    [ "$(dirname -- "$path")" = "$INSTALL_DIR/data" ] \
        || fail "the live database is not directly in $INSTALL_DIR/data -- restore it by hand"
    name=$(basename -- "$path")
    [[ "$name" =~ ^[A-Za-z0-9_][A-Za-z0-9_.-]*\.db$ ]] || fail "unexpected database file name in DATABASE_URL"
    if [ -n "${SERVE_PY_UNIT:-}" ] && [ "$name" != anetbbs.db ]; then
        fail "$SERVE_PY_UNIT runs deploy/serve.py, which uses data/anetbbs.db, not data/$name -- restore by hand"
    fi
    echo "$name"
}

# Data-directory SQLite files the running ANetBBS services hold open, one
# basename per line. Read from /proc/<pid>/fd links of every process in each
# running anetbbs* unit's cgroup -- link metadata only; root opens nothing.
CGROOT=/sys/fs/cgroup/system.slice
_open_dbs() {
    local u pid f
    for u in $(systemctl list-units --type=service --state=running --plain --no-legend 'anetbbs*' 2>/dev/null | awk '{print $1}'); do
        [ -r "$CGROOT/$u/cgroup.procs" ] || continue
        while read -r pid; do
            for f in /proc/"$pid"/fd/*; do
                f=$(readlink -- "$f" 2>/dev/null) || continue
                _in_data_dir "$f" || continue   # data/ itself, not subdirectories
                case "$f" in *.db) basename -- "$f" ;; esac
            done
        done < "$CGROOT/$u/cgroup.procs"
    done | sort -u
}

# Mode for a restored file: owner read/write, keep only the group bits
# (within GROUPMASK) the file it replaces had, never any world access.
# A fixed 0600 broke installs where a unit runs as a different account
# that reaches the file through the group (e.g. mrc-bridge/finger as the
# login user, in the service group). 0777 originals come back 0660/0640.
_restored_mode() {   # _restored_mode PREVIOUS_FILE GROUPMASK(octal)
    local m
    m=$(stat -c %a -- "$1" 2>/dev/null) || m=600
    printf '%o' $(( (8#$m & 8#$2) | 8#600 ))
}

# Path validation. INSTALL_DIR itself comes from a root-written sentinel
# file, not caller input, so anchoring the allowlist to it doesn't
# weaken this check -- a malicious BACKUP argument still can't point
# outside INSTALL_DIR/data/backups/ no matter what INSTALL_DIR resolves to.
# The web admin passes the backup's resolved path, so it may start with
# REAL_INSTALL_DIR; the resolved containment check below still decides.
case "$BACKUP" in
    "$INSTALL_DIR"/data/backups/anetbbs-backup-*) ;;
    "$REAL_INSTALL_DIR"/data/backups/anetbbs-backup-*) ;;
    *) fail "backup path must be $INSTALL_DIR/data/backups/anetbbs-backup-… (got $BACKUP)" ;;
esac
case "$BACKUP" in
    *..*|*';'*|*'&'*|*'|'*) fail "backup path contains forbidden chars" ;;
esac
[ -d "$BACKUP" ] || fail "not a directory: $BACKUP"

# Real gap found in a security/performance audit: SERVICE_USER owns
# every file/dir under INSTALL_DIR (both install.sh and update.sh
# chown -R the whole tree to it), including this backups directory and
# the live .env/DB this script goes on to overwrite -- but this script
# itself runs as ROOT via a passwordless sudoers grant
# (deploy/sudoers.anetbbs). The string-pattern check above only
# validates the literal path text, not that it actually resolves
# inside the trusted tree -- SERVICE_USER could replace any path
# component (e.g. the whole backup dir, or a subdirectory inside it)
# with a symlink pointing elsewhere and the pattern match would still
# pass, since it never touches the filesystem. Resolving here and
# re-checking closes that: a directory-level symlink trick now fails
# this check outright instead of silently being followed once root
# starts reading/writing through it below.
REAL_BACKUPS_ROOT="$(realpath "$INSTALL_DIR/data/backups" 2>/dev/null)" \
    || fail "cannot resolve $INSTALL_DIR/data/backups"
REAL_BACKUP="$(realpath "$BACKUP" 2>/dev/null)" \
    || fail "cannot resolve backup path: $BACKUP"
case "$REAL_BACKUP" in
    "$REAL_BACKUPS_ROOT"/*) ;;
    *) fail "resolved backup path escapes the trusted backups directory: $REAL_BACKUP" ;;
esac
BACKUP="$REAL_BACKUP"

case "$KIND" in
    delete)
        # Wipe a backup dir wholesale. Used by /admin/backups/ when the
        # dir is root-owned (created before update.sh started chowning
        # backups to the service user). Strict path check is already
        # above — only accepts INSTALL_DIR/data/backups/anetbbs-backup-*.
        log "rm -rf $BACKUP (as $SERVICE_USER)"
        as_service rm -rf -- "$BACKUP" \
            || fail "could not delete $BACKUP as $SERVICE_USER (root-owned backup from an old release? remove it by hand as root)"
        log "delete: ok"
        ;;
    env)
        SRC="$BACKUP/.env.bak"
        DST="$INSTALL_DIR/.env"
        # Real gap found in a security/performance audit: neither a
        # real backup's .env.bak nor the live .env is EVER legitimately
        # a symlink -- both are written directly by cp/heredocs in
        # install.sh/update.sh. SERVICE_USER owns both paths, so
        # without this check they could replace .env.bak with a
        # symlink to an arbitrary file (e.g. /etc/shadow) to have root
        # read it via the cp below, or replace the live .env with a
        # symlink to a root-writable file (e.g. a sudoers drop-in) to
        # have root overwrite it -- a full SERVICE_USER -> root file
        # read/write primitive via this passwordless-sudo script.
        [ -L "$SRC" ] && fail "refusing: $SRC is a symlink"
        [ -L "$DST" ] && fail "refusing: $DST is a symlink"
        [ -f "$SRC" ] || fail "no .env.bak in $BACKUP"
        log "copying $SRC -> $DST"
        # --remove-destination: unlink() the destination PATH itself
        # (never follows a symlink) before writing, so even a symlink
        # planted between the check above and this line gets removed
        # rather than written through -- defense in depth against the
        # same class of race, not just the already-checked case.
        MODE=$(_restored_mode "$DST" 040); GRP=$(stat -c %G -- "$DST" 2>/dev/null || true)
        as_service cp -f --remove-destination -- "$SRC" "$DST" \
            || fail "copy failed as $SERVICE_USER"
        if [ -n "$GRP" ]; then as_service chgrp -- "$GRP" "$DST" 2>/dev/null || true; fi
        as_service chmod "$MODE" -- "$DST"
        log "restore env: ok (mode $MODE)"
        ;;
    db)
        NAME=$(_live_db_name) || exit 1
        if [ "${ANETBBS_RESTORE_DETACHED:-}" != 1 ]; then   # services still running: confirm by observation
            OPEN=$(_open_dbs | tr '\n' ' ')
            if [ -n "$OPEN" ] && [ "$OPEN" != "$NAME " ]; then
                fail "running services hold open: ${OPEN% } -- not the resolved data/$NAME; restore by hand"
            fi
        fi
        SRC="$BACKUP/$NAME.bak"
        DST="$INSTALL_DIR/data/$NAME"
        log "live database: data/$NAME"
        [ -L "$SRC" ] && fail "refusing: $SRC is a symlink"
        [ -L "$DST" ] && fail "refusing: $DST is a symlink"
        [ -f "$SRC" ] || fail "this backup has no copy of the live database (no $NAME.bak in $(basename "$BACKUP"))"
        _db_ok() {   # integrity_check, read-only, as the service user
            as_service env DBF="$1" python3 -I -c 'import os, sqlite3, sys
c = sqlite3.connect("file:" + os.environ["DBF"] + "?mode=ro", uri=True)
sys.exit(0 if c.execute("pragma integrity_check").fetchone()[0] == "ok" else 1)' 2>/dev/null
        }
        _db_ok "$SRC" || fail "$SRC fails PRAGMA integrity_check -- not restoring it"
        if [ "${ANETBBS_RESTORE_DETACHED:-}" != 1 ]; then
            # The Restore button runs this helper from inside anetbbs-web.
            # Stopping that unit kills everything in its cgroup, this script
            # included, so the swap runs in its own transient unit.
            command -v systemd-run >/dev/null 2>&1 || fail "systemd-run is required to restore the database"
            systemd-run --unit=anetbbs-restore-db --collect --quiet \
                --setenv=ANETBBS_RESTORE_DETACHED=1 /bin/bash "$0" db "$BACKUP" \
                || fail "could not start anetbbs-restore-db (is another restore still running?)"
            log "restore db: started in anetbbs-restore-db.service; the BBS restarts in a few seconds (journalctl -u anetbbs-restore-db)"
            exit 0
        fi
        # Detached. The outcome goes to data/backups/.last-restore (written by
        # the service user) so Admin -> Backups can show it after the restart.
        _status() {
            printf '%s %s %s\n' "$(date -u +%Y-%m-%dT%H:%M:%SZ)" "$1" "$2" \
                | as_service sh -c 'cat > "$1.tmp" && mv -f "$1.tmp" "$1"' sh "$INSTALL_DIR/data/backups/.last-restore" || true
        }
        _fail() { _status fail "$1"; fail "$1"; }
        # Every running ANetBBS service holds the database open,
        # so all of them stop for the swap and start again afterwards.
        mapfile -t UNITS < <(systemctl list-units --type=service --state=running --plain --no-legend 'anetbbs*' \
            | awk '{print $1}' | grep -vxE 'anetbbs-(restore-db|upgrade)\.service' || true)
        _start_units() { if [ ${#UNITS[@]} -gt 0 ]; then systemctl start "${UNITS[@]}" || true; fi; }
        log "stopping: ${UNITS[*]:-(none running)}"
        if [ ${#UNITS[@]} -gt 0 ]; then systemctl stop "${UNITS[@]}"; fi
        # Move the live database and its WAL/SHM aside: a stale WAL must never
        # be replayed onto the restored file. Only the latest set is kept.
        MODE=$(_restored_mode "$DST" 060); GRP=$(stat -c %G -- "$DST" 2>/dev/null || true)
        TS=$(date +%Y%m%d%H%M%S); PRE="$DST.pre-restore-$TS"
        for s in "" -wal -shm; do
            if [ -L "$DST$s" ]; then _start_units; _fail "refusing: $DST$s is a symlink"; fi
        done
        as_service find "$INSTALL_DIR/data" -maxdepth 1 -name "$NAME.pre-restore-*" -delete 2>/dev/null || true
        # ORIG: what existed before; MOVED: what was actually set aside.
        ORIG=" "; MOVED=" "
        for s in "" -wal -shm; do if [ -e "$DST$s" ]; then ORIG+="[$s] "; fi; done
        _revert() {   # put back exactly what was moved aside; never touch an original that wasn't
            local s
            for s in "" -wal -shm; do
                if [[ "$MOVED" == *"[$s]"* ]]; then
                    as_service rm -f -- "$DST$s" || true
                    as_service mv -f -- "$PRE$s" "$DST$s" || true
                elif [[ "$ORIG" != *"[$s]"* ]] && [[ "$MOVED" == *"[]"* ]]; then
                    as_service rm -f -- "$DST$s" || true      # created after the swap began
                fi
            done
            _start_units
        }
        for s in "" -wal -shm; do
            if [[ "$ORIG" == *"[$s]"* ]]; then
                if as_service mv -f -- "$DST$s" "$PRE$s"; then MOVED+="[$s] "
                else _revert; _fail "could not move $DST$s aside -- database left as it was"; fi
            fi
        done
        log "copying $SRC -> $DST (previous database kept as $PRE)"
        as_service cp -f --remove-destination -- "$SRC" "$DST" || { _revert; _fail "copy from $(basename "$BACKUP") failed -- previous database put back"; }
        if [ -n "$GRP" ]; then as_service chgrp -- "$GRP" "$DST" 2>/dev/null || true; fi
        as_service chmod "$MODE" -- "$DST"
        _db_ok "$DST" || { _revert; _fail "restored database fails PRAGMA integrity_check -- previous database put back"; }
        _start_units
        _status ok "database data/$NAME restored from $(basename "$BACKUP")"
        log "restore db: ok (restarted: ${UNITS[*]:-none})"
        ;;
    *)
        fail "unknown kind: $KIND (use env or db)"
        ;;
esac
