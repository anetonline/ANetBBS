#!/bin/sh
#
# Update an ANetBBS install on FreeBSD to this release (tested on
# FreeBSD 15.1 amd64). Run as root, from the new release's folder:
#
#   sh update-freebsd.sh [--install-dir /usr/local/anetbbs]
#
# The FreeBSD counterpart of update.sh: back up (.env, database, code),
# stop the services, copy the new files in as the service user, update
# the Python packages, add new .env keys, update the database schema,
# refresh the rc.d scripts, sudo rule, log rotation and low-port grant,
# then restart -- and roll everything back if the web service won't
# come up. User data, .env and the MRC bridge config are never replaced.

SOURCE_DIR=$(cd "$(dirname "$0")" && pwd)
. "$SOURCE_DIR/deploy/freebsd/common.sh" || { echo "missing deploy/freebsd/common.sh" >&2; exit 1; }
VAR_DIR=/var/db/anetbbs          # root's: staging (readable) and rollback copies (root-only)

if [ "$(id -u)" -ne 0 ]; then
    fail "This updater must be run as root."; exit 1
fi
if [ "$(uname -s)" != FreeBSD ]; then
    fail "This is the FreeBSD updater. On Linux, run update.sh."; exit 1
fi

INSTALL_DIR=""
while [ $# -gt 0 ]; do
    case "$1" in
        --install-dir) INSTALL_DIR=$2; shift 2 || { fail "--install-dir needs a path"; exit 1; } ;;
        -h|--help) sed -n '3,13p' "$0"; exit 0 ;;
        *) fail "Unknown argument: $1"; echo "Usage: sh update-freebsd.sh [--install-dir DIR]"; exit 1 ;;
    esac
done

# ---------------------------------------------------------------- 1. detect

step "Step 1/9: Detecting existing installation"
[ -n "$INSTALL_DIR" ] || INSTALL_DIR=$(rcvar anetbbs_dir "$DEF_INSTALL_DIR")
SERVICE_USER=$(rcvar anetbbs_service_user "$DEF_SERVICE_USER")
ENV_FILE="$INSTALL_DIR/.env"
VENV_DIR="$INSTALL_DIR/venv"
if [ ! -d "$INSTALL_DIR" ]; then
    fail "Install directory not found: $INSTALL_DIR"
    echo "  Run install-freebsd.sh first, or pass --install-dir"; exit 1
fi
if [ "$SERVICE_USER" = root ] || ! id -u "$SERVICE_USER" >/dev/null 2>&1; then
    fail "Could not determine a non-root service user (got '$SERVICE_USER')."; exit 1
fi
if [ -L "$ENV_FILE" ] || ! [ -f "$ENV_FILE" ]; then
    fail "$ENV_FILE is missing or a symlink -- it must be a regular file owned by $SERVICE_USER."; exit 1
fi

# Root runs this release's code: the service account must not be able
# to change it (audit H-1, as update.sh).
_svc_gid=$(id -g "$SERVICE_USER")
if [ "${ANETBBS_ALLOW_SERVICE_OWNED_SOURCE:-}" != yes ] && \
   [ -n "$(find "$SOURCE_DIR" \( -user "$SERVICE_USER" -o -perm -0002 -o \( -perm -0020 -group "$_svc_gid" \) \) -print 2>/dev/null | head -1)" ]; then
    fail "This update-freebsd.sh (in $SOURCE_DIR) can be modified by the service user '$SERVICE_USER'."
    echo "  Running it as root would run code that account controls. Extract the release"
    echo "  to a root-owned directory and run it from there, for example:"
    echo "    mkdir -m 0700 /root/anetbbs-release && tar xzf ANetBBS-vX.Y.Z.tar.gz -C /root/anetbbs-release"
    echo "    sh /root/anetbbs-release/ANetBBS-vX.Y.Z/update-freebsd.sh"
    echo "  (git-checkout installs: set ANETBBS_ALLOW_SERVICE_OWNED_SOURCE=yes to accept that risk.)"
    exit 1
fi

NEW_VERSION=$(tr -d '[:space:]' < "$SOURCE_DIR/VERSION" 2>/dev/null)
if [ -n "${ANETBBS_EXPECTED_VERSION:-}" ] && [ "$NEW_VERSION" != "$ANETBBS_EXPECTED_VERSION" ]; then
    fail "Release VERSION '$NEW_VERSION' does not match the requested $ANETBBS_EXPECTED_VERSION."; exit 1
fi
OLD_VERSION=$(as_service cat -- "$INSTALL_DIR/VERSION" 2>/dev/null | tr -cd 'A-Za-z0-9._-')
OLD_VERSION=${OLD_VERSION:-unknown}
# -1 / 0 / 1 for dotted versions (v prefix and suffixes ignored)
_vcmp() {
    awk -v a="${1#v}" -v b="${2#v}" 'BEGIN {
        na = split(a, x, /[^0-9]+/); nb = split(b, y, /[^0-9]+/); n = na > nb ? na : nb
        for (i = 1; i <= n; i++) { if (x[i] + 0 < y[i] + 0) { print -1; exit } if (x[i] + 0 > y[i] + 0) { print 1; exit } }
        print 0 }'
}
# The root-owned record of the installed release decides direction when
# there is one; INSTALL_DIR/VERSION is the service user's to change.
PREV_RECORDED=$(release_state_read 2>/dev/null || true)
[ -n "$PREV_RECORDED" ] || PREV_RECORDED=$OLD_VERSION
if [ "$PREV_RECORDED" != unknown ] && [ -n "$NEW_VERSION" ]; then
    _cmp=$(_vcmp "$NEW_VERSION" "$PREV_RECORDED")
    if [ "${ANETBBS_UPGRADE_RUN:-}" = 1 ] && [ "$_cmp" != 1 ]; then
        fail "Web upgrades only move forward: $NEW_VERSION is not newer than the installed $PREV_RECORDED."; exit 1
    elif [ "$_cmp" = -1 ]; then
        warn "Installing $NEW_VERSION over the newer $PREV_RECORDED (operator downgrade)."
    fi
fi

install -d -o root -g wheel -m 0755 "$VAR_DIR"
if [ -L "$VAR_DIR" ] || [ "$(stat -f %u "$VAR_DIR")" != 0 ]; then
    fail "$VAR_DIR is not a root-owned directory -- refusing."; exit 1
fi
# The service user copies the release in from a root-owned stage it can
# read but not change.
if [ "$SOURCE_DIR" != "$INSTALL_DIR" ]; then
    install -d -o root -g wheel -m 0755 "$VAR_DIR/stage"
    STAGE_DIR=$(mktemp -d "$VAR_DIR/stage/XXXXXX") || { fail "Could not create a staging folder"; exit 1; }
    trap 'rm -rf "$STAGE_DIR"' EXIT
    chmod 0755 "$STAGE_DIR"
    if ! rsync -a --exclude='.git' --exclude='venv' --exclude='/.env' --exclude='/data/*.db' \
            "$SOURCE_DIR/" "$STAGE_DIR/src/"; then
        fail "Could not stage the release in $STAGE_DIR"; exit 1
    fi
    chown -R root:wheel "$STAGE_DIR/src"
    chmod -R a+rX,go-w "$STAGE_DIR/src"
    SRC_FOR_SERVICE="$STAGE_DIR/src"
else
    SRC_FOR_SERVICE="$INSTALL_DIR"
fi
chown -R -h "$SERVICE_USER":"$SERVICE_USER" "$INSTALL_DIR" 2>/dev/null \
    || warn "Could not hand every file under $INSTALL_DIR to $SERVICE_USER"

ENV_TEXT=$(as_service cat -- "$ENV_FILE") || ENV_TEXT=""
if [ -z "$ENV_TEXT" ]; then
    fail "Could not read $ENV_FILE as $SERVICE_USER -- aborting before changing anything."; exit 1
fi
env_has() { printf '%s\n' "$ENV_TEXT" | grep -q "^[[:space:]]*$1="; }
env_get() { printf '%s\n' "$ENV_TEXT" | sed -n "s/^[[:space:]]*$1=//p" | tail -1 | tr -d "\"'[:space:]"; }
env_port() {   # env_port KEY DEFAULT -> a validated port number
    _p=$(env_get "$1")
    case "$_p" in ''|*[!0-9]*) echo "$2" ;; *) [ "$_p" -ge 1 ] && [ "$_p" -le 65535 ] && echo "$_p" || echo "$2" ;; esac
}
ok "Installation found at $INSTALL_DIR (user: $SERVICE_USER, $OLD_VERSION -> ${NEW_VERSION:-unknown})"

# ---------------------------------------------------------------- 2. backup

step "Step 2/9: Creating pre-update backup"
_avail_kb=$(df -Pk "$INSTALL_DIR" | awk 'NR == 2 {print $4}')
if [ -n "$_avail_kb" ] && [ "$_avail_kb" -lt 512000 ]; then
    fail "Only $((_avail_kb / 1024))MB free on the install filesystem -- need at least 500MB."
    echo "  Free up space first (old backups in $INSTALL_DIR/data/backups, logs, uploads),"
    echo "  then re-run. Running out of space mid-update can corrupt the install."
    exit 1
fi
[ -n "$_avail_kb" ] && ok "Install filesystem: $((_avail_kb / 1024))MB free"
as_service mkdir -p -m 0700 "$INSTALL_DIR/data/backups"
BACKUP_DIR="$INSTALL_DIR/data/backups/anetbbs-backup-$(date +%Y%m%d%H%M%S)"
as_service mkdir -m 0700 -- "$BACKUP_DIR" || { fail "Could not create $BACKUP_DIR as $SERVICE_USER -- aborting."; exit 1; }
as_service cp -- "$ENV_FILE" "$BACKUP_DIR/.env.bak" || { fail "Could not back up .env -- aborting."; exit 1; }
ok "Backed up .env"
backup_sqlite() {   # backup_sqlite SRC DST LABEL  (SQLite online backup + integrity check)
    as_service test -f "$1" || return 0
    _out=$(as_service env SRC="$1" DST="$2" "$PYTHON" -I -c '
import os, sqlite3
s = sqlite3.connect(os.environ["SRC"]); d = sqlite3.connect(os.environ["DST"])
s.backup(d); s.close()
print(d.execute("PRAGMA integrity_check;").fetchone()[0]); d.close()' 2>&1)
    if [ "$_out" != ok ]; then warn "$3 backup failed (integrity_check: ${_out:-<empty>})"; return 1; fi
    ok "Backed up $3 (SQLite backup API, integrity_check ok)"
}
DB_FILE="$INSTALL_DIR/data/anetbbs.db"
backup_sqlite "$DB_FILE" "$BACKUP_DIR/anetbbs.db.bak" "database" \
    || { fail "Could not back up data/anetbbs.db -- aborting before touching anything live."; exit 1; }
backup_sqlite "$INSTALL_DIR/data/anetbbs_dev.db" "$BACKUP_DIR/anetbbs_dev.db.bak" "dev database" \
    || { fail "Could not back up data/anetbbs_dev.db -- aborting."; exit 1; }

# The files outside the install that this update replaces: root-only copy.
install -d -o root -g wheel -m 0700 "$VAR_DIR/rollback"
ROLLBACK_DIR="$VAR_DIR/rollback/$(date +%Y%m%d%H%M%S)"
mkdir -p "$ROLLBACK_DIR"
for f in $SERVICES anetbbs_portacl; do
    [ -f "$RC_DIR/$f" ] && cp -p "$RC_DIR/$f" "$ROLLBACK_DIR/rc.$f"
done
[ -f "$SUDOERS_FILE" ] && cp -p "$SUDOERS_FILE" "$ROLLBACK_DIR/sudoers"
[ -f "$NEWSYSLOG_FILE" ] && cp -p "$NEWSYSLOG_FILE" "$ROLLBACK_DIR/newsyslog"
for _w in run_upgrade.sh run_restore.sh; do
    [ -f "$WRAPPER_DIR/$_w" ] && cp -p "$WRAPPER_DIR/$_w" "$ROLLBACK_DIR/$_w"
done
ok "System files copied (root-only): $ROLLBACK_DIR"
ls -1d "$VAR_DIR"/rollback/*/ 2>/dev/null | sort | sed -e :a -e '$d;N;2,3ba' -e 'P;D' | xargs rm -rf

CODE_EXCLUDES="--exclude=.git --exclude=venv --exclude=__pycache__ --exclude=*.pyc
 --exclude=*.egg-info --exclude=.pytest_cache --exclude=*.log --exclude=bbs.log*
 --exclude=/.env --exclude=/data/ --exclude=/logs/ --exclude=/doors/
 --exclude=/gallery-config.json --exclude=/mrc/bridge/config.json
 --exclude=/mrc/bridge/config/ --exclude=/mrc/bridge/data/ --exclude=/mrc/bridge/data-*/
 --exclude=/mrc/bridge/logs/ --exclude=/mrc/bridge/*.db --exclude=/mrc/bridge/*.db-shm
 --exclude=/mrc/bridge/*.db-wal
 --exclude=/.cache/ --exclude=/.cargo/ --exclude=/.rustup/ --exclude=/.npm/"
# The service account's home is the install folder, so pip, Rust (Pillow
# and cryptography are built from source here) and npm keep their caches
# in it. They aren't code: the snapshot leaves them out, and a rollback
# leaves them alone.
set -f   # the excludes are patterns for rsync, not for the shell
if as_service rsync -a $CODE_EXCLUDES "$INSTALL_DIR/" "$BACKUP_DIR/code/"; then
    set +f; ok "Code snapshot stored"
else
    set +f; fail "Could not snapshot the application code -- aborting before touching anything live."; exit 1
fi
printf 'created_at = %s\nfrom_version = %s\nto_version = %s\nservice_user = %s\ninstall_dir = %s\n' \
    "$(date -u +%Y-%m-%dT%H:%M:%SZ)" "$OLD_VERSION" "${NEW_VERSION:-unknown}" "$SERVICE_USER" "$INSTALL_DIR" \
    | as_service sh -c 'cat > "$1"' _ "$BACKUP_DIR/MANIFEST"
ok "Backup stored at $BACKUP_DIR"
as_service sh -c 'ls -1d "$1"/anetbbs-backup-* 2>/dev/null | sort | sed -e :a -e "\$d;N;2,3ba" -e "P;D" |
    while IFS= read -r old; do rm -rf -- "$old" && echo "  pruned old backup: $old"; done' _ "$INSTALL_DIR/data/backups"

# cryptography and bcrypt from pkg, as install-freebsd.sh does: pip would
# build them with Rust, which a 1 GB board hasn't the memory for. Done
# while the services still run; step 5 lets the venv use them.
PKG_CRYPTO=false
if pkg info -e py312-cryptography && pkg info -e py312-bcrypt; then
    PKG_CRYPTO=true
else
    info "Installing cryptography and bcrypt from pkg..."
    pkg update -q >/dev/null 2>&1
    if pkg_install py312-cryptography py312-bcrypt; then
        PKG_CRYPTO=true; ok "py312-cryptography and py312-bcrypt installed"
    else
        warn "Could not install py312-cryptography and py312-bcrypt -- pip will build them if they need updating"
    fi
fi

# ---------------------------------------------------------------- 3. stop

step "Step 3/9: Stopping services"
WAS_RUNNING=""
for s in $SERVICES; do
    [ -f "$RC_DIR/$s" ] || continue
    if service "$s" onestatus >/dev/null 2>&1; then
        if service "$s" onestop >/dev/null 2>&1; then ok "Stopped $s"; WAS_RUNNING="$WAS_RUNNING $s"
        else warn "Could not stop $s"; fi
    else
        skip "$s was not running"
    fi
done
restart_previous() {
    for s in $WAS_RUNNING; do
        service "$s" onestart >/dev/null 2>&1 && ok "Restarted $s" || warn "Could not restart $s"
    done
}

# ---------------------------------------------------------------- 4. files

step "Step 4/9: Updating application files"
if [ "$SOURCE_DIR" != "$INSTALL_DIR" ]; then
    for _danger in data/anetbbs_dev.db data/uploads data/avatars data/echomail data/personal_pages data/ftp_root; do
        if [ -e "$SOURCE_DIR/$_danger" ]; then
            fail "SAFETY ABORT: the release folder contains live user data ($SOURCE_DIR/$_danger)."
            echo "  A release must never include data/, uploads or user databases."
            restart_previous; exit 1
        fi
    done
    if [ -f "$SOURCE_DIR/data/anetbbs.db" ] && [ "$(du -k "$SOURCE_DIR/data/anetbbs.db" | cut -f1)" -gt 500 ]; then
        fail "SAFETY ABORT: the release's data/anetbbs.db looks like a live database (> 500 KB)."
        restart_previous; exit 1
    fi
    info "Syncing files into $INSTALL_DIR ..."
    set -f
    if as_service rsync -a --no-owner --no-group $CODE_EXCLUDES "$SRC_FOR_SERVICE/" "$INSTALL_DIR/"; then
        set +f; ok "Files synced (user data and configs preserved)"
    else
        set +f; fail "File sync failed -- the old code is untouched."
        restart_previous
        fail "Update aborted. Check disk space, then re-run."; exit 1
    fi
    if [ -d "$SRC_FOR_SERVICE/doors" ]; then
        # Updated door files replace installed ones, except a program
        # built for another OS or CPU (doors are built per machine).
        as_service sh -s -- "$SRC_FOR_SERVICE/doors" "$INSTALL_DIR/doors" <<'DOORSEOF' || warn "Door tree sync reported errors"
src_root=$1; dst_root=$2
kind() { file -b -- "$1" 2>/dev/null | grep -oE 'x86-64|aarch64|ARM|80386|FreeBSD|GNU/Linux|SYSV' | sort | tr '\n' ' '; }
mkdir -p -- "$dst_root"
for src_door in "$src_root"/*/; do
    [ -d "$src_door" ] || continue
    name=$(basename "$src_door"); dst_door="$dst_root/$name"
    if [ ! -e "$dst_door" ] && [ ! -L "$dst_door" ]; then
        cp -Rp -- "$src_door" "$dst_door" && echo "  installed new door: doors/$name"; continue
    fi
    [ -d "$dst_door" ] && [ ! -L "$dst_door" ] || { echo "  [WARN] doors/$name is not a directory -- skipped"; continue; }
    changed=0
    for sf in "$src_door"*; do
        [ -f "$sf" ] || continue
        fname=$(basename "$sf"); df="$dst_door/$fname"
        [ -f "$df" ] && cmp -s -- "$sf" "$df" && continue
        if file -b -- "$sf" | grep -q ELF; then
            if [ -f "$df" ] && [ "$(kind "$sf")" != "$(kind "$df")" ]; then
                echo "  doors/$name/$fname: bundled program is for $(kind "$sf")-- installed one ($(kind "$df")) kept"
                continue
            fi
            cp -- "$sf" "$df" && chmod 755 "$df"
        else
            cp -- "$sf" "$df"
            case "$fname" in *.sh) chmod 755 "$df" ;; esac
        fi
        echo "  updated doors/$name/$fname"; changed=1
    done
    [ $changed -eq 1 ] || echo "  doors/$name -- no updates"
done
DOORSEOF
    fi
    if [ -d "$SRC_FOR_SERVICE/data/dos-games" ]; then
        as_service rsync -a --no-owner --no-group "$SRC_FOR_SERVICE/data/dos-games/" "$INSTALL_DIR/data/dos-games/" \
            && ok "DOS game bundles updated" || warn "DOS game bundle sync failed"
    fi
elif [ -d "$INSTALL_DIR/.git" ]; then
    info "Updating via git pull (as $SERVICE_USER)..."
    if (cd "$INSTALL_DIR" && as_service git pull --ff-only --quiet); then ok "git pull succeeded"
    else warn "git pull failed -- carrying on with the code as it is"; fi
else
    skip "Running from the install folder without .git: files are already in place"
fi

# ---------------------------------------------------------------- 5. python

step "Step 5/9: Updating Python dependencies"
cd "$INSTALL_DIR" || { fail "Cannot cd to $INSTALL_DIR"; exit 1; }
if [ ! -d "$VENV_DIR" ]; then
    warn "Virtual environment not found at $VENV_DIR -- skipping pip update"
else
    # Not undone by a rollback: the older release works with pkg's copies
    # too, and might have no others left.
    if $PKG_CRYPTO; then
        if _old_crypto=$(cd /tmp && as_service "$VENV_DIR/bin/python" \
                "$SRC_FOR_SERVICE/deploy/freebsd/venv_pkg_crypto.py" "$VENV_DIR" "$INSTALL_DIR/requirements.txt" 2>/dev/null); then
            if [ -n "$_old_crypto" ]; then
                as_service "$VENV_DIR/bin/pip" uninstall -y -q $_old_crypto >/dev/null 2>&1 \
                    && ok "Now using pkg's copy of: $_old_crypto" || warn "Could not remove the old $_old_crypto from the venv"
            fi
        else
            warn "Could not let the virtual environment use pkg's cryptography and bcrypt"
        fi
    fi
    info "Running pip install -e (FreeBSD builds some packages from source)..."
    PIP_LOG=$(mktemp -t anetbbs-pip)
    if as_service env CPPFLAGS=-I/usr/local/include LDFLAGS=-L/usr/local/lib \
            "$VENV_DIR/bin/pip" install --prefer-binary -e "$INSTALL_DIR" >"$PIP_LOG" 2>&1; then
        ok "Python dependencies updated"
    else
        warn "pip install failed -- dependencies may be out of date. Last lines:"
        tail -15 "$PIP_LOG" | sed 's/^/    /'
    fi
    rm -f "$PIP_LOG"
    for n in anetbbs anetbbs-web anetbbs-install anetbbs-upgrade anetbbs-symlinks \
             anetbbs-cleanup anetbbs-cfg anetbbs-admin anetbbs-monitor anetbbs-console; do
        [ -e "$VENV_DIR/bin/$n" ] && ln -sfn "$VENV_DIR/bin/$n" "/usr/local/bin/$n"
    done
    ok "Refreshed the /usr/local/bin command shortcuts"
    if ! as_service "$VENV_DIR/bin/python" -c "import bcrypt; bcrypt.hashpw(b'x', bcrypt.gensalt())" >/dev/null 2>&1; then
        info "bcrypt broken -- reinstalling..."
        as_service "$VENV_DIR/bin/pip" install --force-reinstall --no-cache-dir --quiet bcrypt >/dev/null 2>&1 \
            && ok "bcrypt reinstalled" || warn "bcrypt reinstall failed"
    fi
    if ! as_service "$VENV_DIR/bin/python" -c "from cryptography.fernet import Fernet; Fernet.generate_key()" >/dev/null 2>&1; then
        info "cryptography broken -- reinstalling..."
        as_service env CPPFLAGS=-I/usr/local/include LDFLAGS=-L/usr/local/lib \
            "$VENV_DIR/bin/pip" install --force-reinstall --no-deps --no-cache-dir --quiet cryptography >/dev/null 2>&1 \
            && ok "cryptography reinstalled" || warn "cryptography reinstall failed"
    fi
    as_service find "$INSTALL_DIR" -xdev -name __pycache__ -type d -prune -exec rm -rf {} + 2>/dev/null
    IMPORT_ERR=$(cd /tmp && as_service env PYTHONWARNINGS=ignore "$VENV_DIR/bin/python" -c "from anetbbs.main import main; from anetbbs.web_app import create_app; from anetbbs.core.ssh_server import start_ssh_server; print('OK')" 2>&1 | tail -5)
    if printf '%s\n' "$IMPORT_ERR" | grep -qx OK; then ok "Package imports verified"
    else warn "Package import check failed:"; printf '%s\n' "$IMPORT_ERR" | sed 's/^/    /'; fi
fi

# ---------------------------------------------------------------- 6. .env

step "Step 6/9: Merging configuration (.env)"
ADDED=0
if [ -f "$SOURCE_DIR/.env.example" ]; then
    _keys=$(mktemp -t anetbbs-env)
    grep -E '^[A-Za-z_][A-Za-z0-9_]*=' "$SOURCE_DIR/.env.example" > "$_keys"
    while IFS= read -r line; do
        key=${line%%=*}
        env_has "$key" && continue
        printf '%s\n' "$line" | as_service sh -c 'cat >> "$1"' _ "$ENV_FILE"
        info "Added new config key: $key"
        ADDED=$((ADDED + 1))
    done < "$_keys"
    rm -f "$_keys"
fi
if [ $ADDED -gt 0 ]; then ok "$ADDED new config key(s) added to .env"; ENV_TEXT=$(as_service cat -- "$ENV_FILE")
else ok ".env is up to date -- no new keys needed"; fi
case "$(env_get BBS_LOCATION)" in ''|Earth)
    info "Your BBS location is not set. It shows in BBS directories, the nodelist and BinkP; set it in Admin -> Settings." ;;
esac
env_has TRUST_PROXY_HEADERS || warn "TRUST_PROXY_HEADERS is not set in .env. Behind nginx or another reverse proxy, set it to true, or visitor IPs show as the proxy's."
if [ "$(lower "$(env_get TRUST_PROXY_HEADERS)")" = true ]; then
    case "$(env_get WEB_BIND)" in
        127.*|::1|localhost) ;;
        *) warn "TRUST_PROXY_HEADERS is on and the web service listens on every address. If your reverse proxy runs on this machine, set WEB_BIND=127.0.0.1 in .env and restart the web service; if it runs on another machine, let only that machine reach the web port." ;;
    esac
fi

# ---------------------------------------------------------------- 7. schema

step "Step 7/9: Updating database schema"
case "$(env_get SECRET_KEY)" in
    ''|changeme|dev-secret-key-change-in-production|your-secret-key-here)
        info "No real SECRET_KEY in .env -- generating one"
        as_service env NEWKEY="$(openssl rand -hex 32)" sh -c '
            umask 077; f=$1; tmp="$f.tmp.$$"
            grep -v "^SECRET_KEY=" "$f" > "$tmp"; [ $? -le 1 ] || { rm -f "$tmp"; exit 1; }
            printf "SECRET_KEY=%s\n" "$NEWKEY" >> "$tmp" && chmod 600 "$tmp" && mv -f "$tmp" "$f"' _ "$ENV_FILE" \
            && ok "SECRET_KEY written to .env (mode 0600)" || warn "Could not write SECRET_KEY to $ENV_FILE" ;;
esac
if [ ! -d "$VENV_DIR" ]; then
    warn "Virtual environment not found -- skipping the schema update"
else
    SCHEMA_OUT=$(cd "$INSTALL_DIR" && as_service env INSTALL_DIR="$INSTALL_DIR" FLASK_ENV=production \
        ANETBBS_SCHEMA_MIGRATE_ONLY=1 PYTHONWARNINGS=ignore \
        "$VENV_DIR/bin/python" -m anetbbs.installer.dbschema 2>&1)
    printf '%s\n' "$SCHEMA_OUT" | grep '^  [+c]'
    case "$SCHEMA_OUT" in
        *SCHEMA_OK*) ok "Database schema updated" ;;
        *) warn "Could not update the database schema:"; printf '%s\n' "$SCHEMA_OUT" | tail -10 | sed 's/^/    /' ;;
    esac
fi

# ---------------------------------------------------------------- 8. system

step "Step 8/9: Updating services and system configuration"
as_service mkdir -p -- "$INSTALL_DIR/data/mrc" "$INSTALL_DIR/data/text/menus" \
    "$INSTALL_DIR/data/mods/text/menus" "$INSTALL_DIR/data/mods/core"
if [ -d "$SRC_FOR_SERVICE/anetbbs/screens" ]; then
    # Stock screens the sysop hasn't replaced (never overwrites).
    as_service sh -c '
        for f in "$1"/*.ans "$1"/*.asc "$1"/menus/*.ans "$1"/menus/*.asc; do
            [ -f "$f" ] || continue
            rel=${f#"$1"/}; d="$2/$rel"
            [ -e "$d" ] || [ -L "$d" ] || { cp -- "$f" "$d" && echo "  seeded data/text/$rel"; }
        done' _ "$SRC_FOR_SERVICE/anetbbs/screens" "$INSTALL_DIR/data/text"
fi
as_service test -f "$INSTALL_DIR/mrc/bridge/config.json" || \
    warn "mrc/bridge/config.json is missing -- the MRC bridge won't start. Re-run install-freebsd.sh to create it."

install -d -o root -g wheel -m 755 /var/run/anetbbs
install -d -o root -g "$SERVICE_USER" -m 750 /var/log/anetbbs
for s in $SERVICES; do
    # Refresh the scripts this install uses; add none it doesn't.
    if [ -f "$RC_DIR/$s" ] || rc_enabled "$s"; then install_rc_script "$s" && ok "rc.d: $s"; fi
done
install_sudoers
setup_web_upgrade
install_newsyslog
apply_low_ports "$ENV_FILE"

# FTPS with a Let's Encrypt certificate (FTP_TLS_CERTFILE under
# $LE_DIR): the service user reads it through the ssl-cert group. As on
# Linux, a NEW grant needs the operator's say-so, since it makes every
# certificate key on this host readable by that account.
FTP_CERT=$(env_get FTP_TLS_CERTFILE)
case "$FTP_CERT" in "$LE_DIR"/*|/etc/letsencrypt/*)
    if id -Gn "$SERVICE_USER" | tr ' ' '\n' | grep -qx ssl-cert; then
        ok "FTPS: $SERVICE_USER is in the ssl-cert group"
    elif [ "${ANETBBS_ALLOW_LETSENCRYPT_GROUP:-}" = yes ]; then
        pw groupshow ssl-cert >/dev/null 2>&1 || pw groupadd ssl-cert
        pw groupmod ssl-cert -m "$SERVICE_USER" && ok "FTPS: added $SERVICE_USER to the ssl-cert group"
    else
        warn "FTP_TLS_CERTFILE points into Let's Encrypt, but $SERVICE_USER is not in the ssl-cert group."
        warn "Granting it lets that account read every certificate key here. To allow it, re-run:"
        warn "  ANETBBS_ALLOW_LETSENCRYPT_GROUP=yes sh update-freebsd.sh"
    fi ;;
esac

if [ -f "$NGINX_SITE" ] && command -v nginx >/dev/null; then
    MRC_PORT=$(env_port MRC_BRIDGE_PORT 8080)
    _ng_port=$(grep -oE '127\.0\.0\.1:[0-9]+/ws;' "$NGINX_SITE" | head -1 | sed -E 's/.*:([0-9]+)\/ws;/\1/')
    if [ -n "$_ng_port" ] && [ "$_ng_port" != "$MRC_PORT" ]; then
        warn "nginx sends /mrcws to port $_ng_port, but the MRC bridge listens on $MRC_PORT -- fix $NGINX_SITE"
    fi
    if nginx -t >/dev/null 2>&1; then ok "nginx configuration OK"
    else warn "nginx -t reports a problem:"; nginx -t 2>&1 | sed 's/^/    /'; fi
fi

# ---------------------------------------------------------------- 9. restart

step "Step 9/9: Restarting services"
# Every enabled service starts; one that is disabled but was running
# (started by hand) is started again too.
TO_START=""
for s in $SERVICES; do
    [ -f "$RC_DIR/$s" ] || continue
    case " $WAS_RUNNING " in *" $s "*) TO_START="$TO_START $s"; continue ;; esac
    rc_enabled "$s" && TO_START="$TO_START $s"
done
for s in $TO_START; do service "$s" onestart >/dev/null 2>&1; done
sleep 5
CRITICAL_FAILED=false
for s in $TO_START; do
    if service "$s" onestatus >/dev/null 2>&1; then
        ok "$s is running"
    else
        bad "$s failed to start -- last log lines:"
        tail -10 "/var/log/anetbbs/$(echo "$s" | tr _ -).log" 2>/dev/null | sed 's/^/    /'
        [ "$s" = anetbbs_web ] && CRITICAL_FAILED=true
    fi
done
WEB_PORT=$(env_port WEB_PORT 5000)
case " $TO_START " in *" anetbbs_web "*)
    # (service status reports daemon(8)'s supervisor, which keeps
    # restarting a broken child: the health probe is the real check)
    if web_healthy; then ok "Web health OK: $(printf '%s' "$_body" | cut -c1-120)"
    else bad "The web service is not answering on port $WEB_PORT"; CRITICAL_FAILED=true; fi ;;
esac
case " $TO_START " in *" anetbbs_mrc_bridge "*)
    MRC_PORT=$(env_port MRC_BRIDGE_PORT 8080)
    if sockstat -4l 2>/dev/null | awk '{print $6}' | grep -qx "127.0.0.1:$MRC_PORT"; then
        ok "MRC bridge listening on 127.0.0.1:$MRC_PORT"
    else
        warn "The MRC bridge is not listening on 127.0.0.1:$MRC_PORT -- see /var/log/anetbbs/anetbbs-mrc-bridge.log"
    fi ;;
esac

if $CRITICAL_FAILED; then
    warn "The web service failed to start. Rolling back from $BACKUP_DIR ..."
    for s in $TO_START; do service "$s" onestop >/dev/null 2>&1; done
    as_service cp -f -- "$BACKUP_DIR/.env.bak" "$ENV_FILE" || warn ".env rollback failed"
    as_service test -f "$BACKUP_DIR/anetbbs.db.bak" && as_service rm -f -- "$DB_FILE-wal" "$DB_FILE-shm" \
        && { as_service cp -f -- "$BACKUP_DIR/anetbbs.db.bak" "$DB_FILE" || warn "Database rollback failed"; }
    as_service test -f "$BACKUP_DIR/anetbbs_dev.db.bak" \
        && { as_service cp -f -- "$BACKUP_DIR/anetbbs_dev.db.bak" "$INSTALL_DIR/data/anetbbs_dev.db" || warn "dev database rollback failed"; }
    set -f
    if as_service rsync -a --delete $CODE_EXCLUDES "$BACKUP_DIR/code/" "$INSTALL_DIR/"; then
        set +f; ok "Application code rolled back"
    else
        set +f; warn "Code rollback reported errors -- check $BACKUP_DIR/code by hand"
    fi
    for f in $SERVICES anetbbs_portacl; do
        [ -f "$ROLLBACK_DIR/rc.$f" ] && cp -p "$ROLLBACK_DIR/rc.$f" "$RC_DIR/$f"
    done
    [ -f "$ROLLBACK_DIR/sudoers" ] && cp -p "$ROLLBACK_DIR/sudoers" "$SUDOERS_FILE"
    for _w in run_upgrade.sh run_restore.sh; do
        [ -f "$ROLLBACK_DIR/$_w" ] && cp -p "$ROLLBACK_DIR/$_w" "$WRAPPER_DIR/$_w"
    done
    [ -f "$ROLLBACK_DIR/newsyslog" ] && cp -p "$ROLLBACK_DIR/newsyslog" "$NEWSYSLOG_FILE"
    ok "rc.d scripts, sudo rule, web helpers and log rotation restored"
    for s in $TO_START; do service "$s" onestart >/dev/null 2>&1; done
    if web_healthy; then ok "The web service is answering again on the previous version"
    else bad "The web service is still not answering -- see /var/log/anetbbs/anetbbs-web.log"; fi
    fail "Rollback complete (.env, database, code and system files; the Python packages pip"
    echo "  updated were not rolled back). Logs: /var/log/anetbbs/anetbbs-web.log."
    echo "  To retry: sh update-freebsd.sh (as root)."
    exit 1
fi

record_release "$NEW_VERSION" || exit 1

printf '\n%s%s  Update Complete! (%s -> %s)%s\n\n' "$BOLD" "$CYAN" "$OLD_VERSION" "${NEW_VERSION:-unknown}" "$NC"
echo "  Backup stored at: $BACKUP_DIR"
echo "  Useful Commands:"
echo "    service anetbbs_web status        (also anetbbs, anetbbs_mrc_bridge, ...)"
echo "    tail -f /var/log/anetbbs/anetbbs-web.log"
echo ""
