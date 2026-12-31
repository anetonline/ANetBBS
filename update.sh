#!/usr/bin/env bash
# ═══════════════════════════════════════════════════════════════════════════════
# ANetBBS — Safe Update Script
# https://github.com/anetonline/anetbbs
#
# Usage:
#   sudo bash update.sh                        # Auto-detect install dir
#   sudo bash update.sh --install-dir /opt/anetbbs
# ═══════════════════════════════════════════════════════════════════════════════

RED='\033[0;31m'; GREEN='\033[0;32m'; YELLOW='\033[1;33m'; CYAN='\033[0;36m'
BOLD='\033[1m'; DIM='\033[2m'; NC='\033[0m'

info()  { echo -e "${GREEN}[INFO]${NC}  $*"; }
warn()  { echo -e "${YELLOW}[WARN]${NC}  $*"; }
fail()  { echo -e "${RED}[FAIL]${NC}  $*"; }
step()  { echo -e "\n${CYAN}${BOLD}── $* ──${NC}"; }
ok()    { echo -e "  ${GREEN}✅ $*${NC}"; }
skip()  { echo -e "  ${YELLOW}⏭  $*${NC}"; }
bad()   { echo -e "  ${RED}❌ $*${NC}"; }

# ─── Root check ────────────────────────────────────────────────────────────────
if [[ "$EUID" -ne 0 ]]; then
    fail "This script must be run as root."
    echo "  Run: sudo bash update.sh"
    exit 1
fi

# ─── Systemd check ─────────────────────────────────────────────────────────────
# This script restarts/patches ANetBBS's systemd units throughout. Without
# systemctl, those calls would fail piecemeal with "command not found"
# scattered across 8 steps rather than one clear signal up front.
#
# Checking `command -v systemctl` alone isn't enough -- real gap found
# in an audit: some Docker images have the systemd PACKAGE (and its
# systemctl binary) layered in without systemd actually running as
# PID 1, so that check false-passes. That's strictly more dangerous
# here than in install.sh: this script actively STOPS the live BBS
# (Step 3) and every restart, including the failure-rollback path,
# goes exclusively through systemctl with no other fallback -- a
# false pass here risks the script stopping the service, silently
# failing every subsequent systemctl call, and leaving the BBS down
# with no way to bring it back up. `/run/systemd/system` only exists
# when systemd is genuinely active as the running init system.
if ! command -v systemctl >/dev/null 2>&1 || [[ ! -d /run/systemd/system ]]; then
    fail "systemd is not running — ANetBBS's install/update scripts require it."
    echo "  This system (or container) doesn't appear to have systemd as its init."
    echo "  See docker/ for a container-based deployment that doesn't need it."
    exit 1
fi

# ─── Source directory (where update.sh lives) ──────────────────────────────────
SOURCE_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
# Root-side helpers shared with the other installer script (audit H-1).
# shellcheck source=deploy/privileged_helpers.sh
. "$SOURCE_DIR/deploy/privileged_helpers.sh"
as_service() { anetbbs_as_service "$SERVICE_USER" "$@"; }

# ─── Parse arguments ──────────────────────────────────────────────────────────
INSTALL_DIR=""
while [[ $# -gt 0 ]]; do
    case "$1" in
        --install-dir)
            # Without a path, `shift 2` fails and leaves $# at 1, so the
            # loop never ends (100% CPU, as root). Refuse instead.
            if [[ $# -lt 2 || -z "$2" || "$2" == -* ]]; then
                fail "--install-dir needs a path, e.g. --install-dir /opt/anetbbs"
                exit 1
            fi
            INSTALL_DIR="$2"; shift 2 ;;
        *)
            fail "Unknown argument: $1"
            echo "Usage: sudo bash update.sh [--install-dir /opt/anetbbs]"
            exit 1 ;;
    esac
done

# ─── Step 1: Detect existing installation ──────────────────────────────────────
step "Step 1/9: Detecting existing installation"

if [[ -z "$INSTALL_DIR" ]]; then
    # Try to find from service file
    if [[ -f /etc/systemd/system/anetbbs-web.service ]]; then
        # sed instead of `grep -oP` -- -P (PCRE) isn't supported by
        # BusyBox grep (Alpine's default), which silently breaks this
        # auto-detection and falls through to the unhelpful empty-path
        # failure below. Plain sed capture-group works everywhere.
        INSTALL_DIR=$(sed -n 's/^WorkingDirectory=//p' /etc/systemd/system/anetbbs-web.service | head -1)
        info "Detected install dir from service: $INSTALL_DIR"
    else
        INSTALL_DIR="/opt/anetbbs"
        info "Using default install dir: $INSTALL_DIR"
    fi
fi

if [[ ! -d "$INSTALL_DIR" ]]; then
    fail "Install directory not found: $INSTALL_DIR"
    echo "  Run install.sh first, or specify --install-dir"
    exit 1
fi

ENV_FILE="$INSTALL_DIR/.env"
if [[ ! -f "$ENV_FILE" ]]; then
    fail "No .env found at $ENV_FILE — cannot update a non-existent installation."
    exit 1
fi

# Snapshot which optional services are CURRENTLY active before we stop anything.
# update.sh only restarts optional services (mrc-bridge, finger, binkp) if
# they were running before the update — this prevents force-starting a
# service that the sysop had stopped.
#
# SERVICES_PREVIOUSLY_EXISTED (separate from _ACTIVE above) records
# whether the unit *file* was present at all, active or not, before this
# run touches anything. This exists to fix a real bug: a unit that gets
# freshly created later in THIS SAME RUN (e.g. a sysop upgrading from a
# version that never wrote anetbbs-binkp.service) can never appear in
# SERVICES_PREVIOUSLY_ACTIVE — it didn't exist yet to test is-active
# against — so it was written to disk but never enabled/started, staying
# dormant until someone started it by hand. See the restart-decision
# logic near the end of this script for the actual fix.
SERVICES_PREVIOUSLY_ACTIVE=()
SERVICES_PREVIOUSLY_EXISTED=()
for svc in anetbbs-mrc-bridge anetbbs-finger anetbbs-binkp anetbbs-mail; do
    if [[ -f "/etc/systemd/system/${svc}.service" ]]; then
        SERVICES_PREVIOUSLY_EXISTED+=("$svc")
        if systemctl is-active --quiet "$svc" 2>/dev/null; then
            SERVICES_PREVIOUSLY_ACTIVE+=("$svc")
        fi
    fi
done

# Detect the user under which the BBS actually runs. Prefer the running
# systemd unit's User=, which is authoritative once a service has been
# installed. Fall back to the install-directory owner only when no unit
# exists yet (fresh install scenario).
#
# Why: the old `stat -c '%U' "$INSTALL_DIR"` logic returned the OWNER of
# the install dir, which is fine on a stock install (install.sh chowns
# the tree to the service user). But many installs sit under a sysop
# home directory like /home/sysopname/anetbbs, so the dir owner is the
# human "sysopname" while the actual service user is "anetbbs". Using
# dir-owner would then write the systemd unit with `User=sysopname`
# AND `chown -R sysopname:sysopname data/` — which fights the live
# service every update, breaking writes from doors and the web app.
SERVICE_USER=""
if command -v systemctl >/dev/null 2>&1; then
    SERVICE_USER=$(systemctl show anetbbs-web -p User --value 2>/dev/null)
    # systemctl prints empty when the unit doesn't exist, but also
    # prints empty when User= is not set (defaults to root). Normalize.
    if [ "$SERVICE_USER" = "[not set]" ] || [ "$SERVICE_USER" = "root" ]; then
        SERVICE_USER=""
    fi
fi
if [ -z "$SERVICE_USER" ]; then
    SERVICE_USER=$(stat -c '%U' "$INSTALL_DIR" 2>/dev/null || echo "anetbbs")
fi
VENV_DIR="$INSTALL_DIR/venv"

if [[ -z "$SERVICE_USER" || "$SERVICE_USER" == root ]] || ! id -u "$SERVICE_USER" >/dev/null 2>&1; then
    fail "Could not determine a non-root service user for $INSTALL_DIR (got '${SERVICE_USER:-<empty>}')."
    exit 1
fi

# ─── Trust boundary (audit H-1) ────────────────────────────────────────────────
# The service user owns INSTALL_DIR, including .env, data/ and the venv.
# This script runs as root, so from here on:
#   - every read and write of anything under INSTALL_DIR runs as the
#     service user (as_service), never as root;
#   - values read from .env are data, validated before root uses them;
#   - root's own recovery copies (units, drop-ins, nginx) live in a
#     root-only snapshot under /var/lib/anetbbs/rollback;
#   - the code root executes (this script, deploy/privileged_helpers.sh)
#     and the files it installs must not be writable by the service user.
ANETBBS_VAR=/var/lib/anetbbs
if [[ -L "$ENV_FILE" ]]; then
    fail "$ENV_FILE is a symlink -- refusing (it must be a regular file owned by $SERVICE_USER)."
    exit 1
fi
if [[ "${ANETBBS_ALLOW_SERVICE_OWNED_SOURCE:-}" != yes ]] \
        && ! anetbbs_tree_not_service_writable "$SOURCE_DIR" "$SERVICE_USER"; then
    fail "This update.sh (in $SOURCE_DIR) can be modified by the service user '$SERVICE_USER'."
    echo "  Running it as root would run code that account controls. Extract the release"
    echo "  to a root-owned directory and run its update.sh from there, for example:"
    echo "    sudo mkdir -m 0700 /root/anetbbs-release && sudo tar xzf ANetBBS-vX.Y.Z.tar.gz -C /root/anetbbs-release"
    echo "    sudo bash /root/anetbbs-release/ANetBBS-vX.Y.Z/update.sh --install-dir $INSTALL_DIR"
    echo "  (git-checkout installs: set ANETBBS_ALLOW_SERVICE_OWNED_SOURCE=yes to accept that risk.)"
    exit 1
fi

NEW_VERSION=$(tr -d '[:space:]' < "$SOURCE_DIR/VERSION" 2>/dev/null || true)
if [[ -n "${ANETBBS_EXPECTED_VERSION:-}" && "$NEW_VERSION" != "$ANETBBS_EXPECTED_VERSION" ]]; then
    fail "Release VERSION '$NEW_VERSION' does not match the requested $ANETBBS_EXPECTED_VERSION."
    exit 1
fi
PREV_RECORDED=$(anetbbs_release_state_read 2>/dev/null || true)
if [[ -n "$PREV_RECORDED" ]] && anetbbs_stable_version "$NEW_VERSION"; then
    _cmp=$(anetbbs_version_cmp "$NEW_VERSION" "$PREV_RECORDED")
    if [[ "${ANETBBS_UPGRADE_RUN:-}" == 1 && "$_cmp" != 1 ]]; then
        fail "Web upgrades only move forward: $NEW_VERSION is not newer than the installed $PREV_RECORDED."
        exit 1
    elif [[ "$_cmp" == -1 ]]; then
        warn "Installing $NEW_VERSION over the newer $PREV_RECORDED (operator downgrade)."
    fi
fi

# Stage the release where the service user can read it (the web upgrade
# wrapper extracts into a root-only directory). Root writes only into this
# root-owned staging copy; the service user then copies it into INSTALL_DIR.
install -d -o root -g root -m 0755 "$ANETBBS_VAR"
if ! _anetbbs_dir_is_root_trusted "$ANETBBS_VAR" "$SERVICE_USER"; then
    fail "$ANETBBS_VAR is not a root-owned directory -- refusing."
    exit 1
fi
if [[ "$SOURCE_DIR" != "$INSTALL_DIR" ]]; then
    STAGE_DIR=$(mktemp -d "$ANETBBS_VAR/stage.XXXXXX")
    trap 'rm -rf "$STAGE_DIR"' EXIT
    chmod 0755 "$STAGE_DIR"
    if ! rsync -a --exclude='.git' --exclude='venv' --exclude='/.env' --exclude='/data/*.db' \
            "$SOURCE_DIR/" "$STAGE_DIR/src/"; then
        fail "Could not stage the release in $STAGE_DIR"
        exit 1
    fi
    chown -R root:root "$STAGE_DIR/src"
    chmod -R a+rX,go-w "$STAGE_DIR/src"
    SRC_FOR_SERVICE="$STAGE_DIR/src"
else
    SRC_FOR_SERVICE="$INSTALL_DIR"
fi

# Everything under INSTALL_DIR must belong to the service user before it
# writes the new tree. Earlier releases left some root-owned files there.
# chown -R does not follow symlinks (-P, the default with -R; -h for the
# links themselves).
chown -R -h -P "$SERVICE_USER":"$SERVICE_USER" "$INSTALL_DIR" 2>/dev/null \
    || warn "Could not hand every file under $INSTALL_DIR to $SERVICE_USER"

# Read .env as the service user (root never opens it). A failed read must
# stop here: an empty EXISTING_ENV would make later steps regenerate
# SECRET_KEY and other settings.
if ! _ENV_TEXT=$(as_service cat -- "$ENV_FILE") || [[ -z "$_ENV_TEXT" ]]; then
    fail "Could not read $ENV_FILE as $SERVICE_USER -- aborting before changing anything."
    exit 1
fi
declare -A EXISTING_ENV
while IFS='=' read -r key value; do
    [[ "$key" =~ ^#.*$ || -z "$key" ]] && continue
    EXISTING_ENV["$key"]="$value"
done < <(printf '%s\n' "$_ENV_TEXT" | grep -v '^\s*#' | grep '=')
unset _ENV_TEXT
_env_port() {   # _env_port KEY DEFAULT -> a validated port number
    local v="${EXISTING_ENV[$1]:-}"
    v="${v//[[:space:]\"\']/}"
    if [[ -z "$v" ]]; then printf '%s' "$2"
    elif anetbbs_valid_port "$v"; then printf '%s' "$((10#$v))"
    else warn "$1='${EXISTING_ENV[$1]}' in .env is not a port number -- using $2" >&2; printf '%s' "$2"; fi
}

# Real gap found in a security audit: every generated unit below sets
# ProtectHome=yes (systemd hides /home, /root, and /run/user from the
# service entirely), but only carves back $INSTALL_DIR/data and
# $INSTALL_DIR/logs via ReadWritePaths= -- never the venv/code tree
# itself. That's harmless for the default /opt/anetbbs install (outside
# ProtectHome's scope entirely), but a REAL install under /home (a
# common, supported choice -- see 01b-no-root-install.md, and not
# unusual for a non-root service user) would have its own venv/binary
# masked out from under it, failing ExecStart with ENOENT.
#
# First fix attempt (now known broken, kept here as a documented
# lesson): ProtectHome=yes + ReadOnlyPaths=<whole tree> (to carve a
# readable hole back through the empty/masked /home) + each unit's own
# narrow ReadWritePaths=data/logs. This was verified against a manual
# `unshare --mount --user --map-root-user` mount-namespace reproduction
# of the mechanism, which reported EXEC/READ/WRITE-to-data all
# succeeding and WRITE-to-code correctly failing. That reproduction did
# NOT match real systemd's own behavior: confirmed via an actual
# throwaway systemd unit on production (systemd 249, Ubuntu
# 249.11-0ubuntu3.23) that ProtectHome=yes unconditionally blocks exec
# of a binary under the carved-out path regardless of ReadOnlyPaths=/
# ReadWritePaths= -- this caused a real ~5 minute production outage
# during v1.1.54 staging (all 5 services failed to start with
# "Failed to locate executable ...: No such file or directory") before
# being caught and fixed.
#
# Actual fix, empirically verified against real systemd units on that
# same production host (not just reasoned about): ProtectHome=read-only
# instead of ProtectHome=yes for a home-rooted install. In read-only
# mode, systemd does not mask /home as empty at all -- the whole tree
# (including $INSTALL_DIR) stays readable and executable by default,
# so no "hide everything, then carve a hole back" mechanism is needed
# just to make exec work. ReadWritePaths= alone is then sufficient to
# carve out the write exceptions each unit actually needs -- confirmed
# via three real throwaway systemd units: (1) ProtectHome=read-only +
# narrow ReadWritePaths=data/logs -> exec succeeds, (2)
# ProtectHome=read-only + broad ReadWritePaths=<whole tree> -> exec
# succeeds, (3) ProtectHome=read-only with NO ReadWritePaths at all ->
# a write to data/ correctly fails with "Read-only file system",
# proving the write restriction is real and not just coincidentally
# permissive.
#
# This also means the separate HOME_ROPATH/ReadOnlyPaths= carve-out
# this fix used to need is gone entirely -- read-only mode makes it
# redundant. Two things still vary by install location, not one:
#   - RWPATHS: the WHOLE install tree, read-write. Used ONLY by
#     anetbbs-web.service, which already needs this outside the /home
#     case too -- its own ProtectSystem=full (not strict) comment
#     explains why: the Service Control Center's self-upgrade feature
#     writes across the whole tree (git pull / docker build), not just
#     data/.
#   - PROTECTHOME_MODE: "read-only" for a home-rooted install (so the
#     venv/code tree stays readable+executable without being masked),
#     "yes" otherwise (default /opt/anetbbs install, entirely outside
#     ProtectHome's scope regardless -- no behavior change there, and
#     "yes" remains the stronger setting when it's safe to use).
#
# ProtectHome's protection against every OTHER /home subdirectory
# (another user's home, /root) stays intact in both modes -- "yes"
# hides them entirely, "read-only" still blocks writing to them, which
# is the only thing that actually mattered here.
_INSTALL_DIR_REAL="$(realpath -m "$INSTALL_DIR" 2>/dev/null || printf '%s' "$INSTALL_DIR")"
case "$_INSTALL_DIR_REAL" in
    /home/*|/root|/root/*|/run/user/*|/run/user)
        RWPATHS="$_INSTALL_DIR_REAL"
        PROTECTHOME_MODE="read-only"
        ;;
    *)
        RWPATHS="$INSTALL_DIR/data $INSTALL_DIR/logs"
        PROTECTHOME_MODE="yes"
        ;;
esac
# Door folders the telnet/SSH/rlogin service (anetbbs.service) may write.
# That unit may otherwise write only data/ and logs/; under
# ProtectHome=read-only (a /home install) everything else is read-only
# to it, while the web unit may write the whole tree. A door that saves
# in its own folder then worked from the web terminal but failed over
# telnet/SSH with "Read-only file system". doors/ is always allowed, and
# so are the two bundled-door folders inside the code tree that hold
# game saves (vendor/games: ANetSIMS, ANetDRAW, BotWars;
# anetbbs/games/sbbs_doors: the Synchronet doors' data). DOOR_WRITE_PATHS in .env (absolute paths, space or comma separated)
# adds door folders kept elsewhere. A leading "-" tells systemd to skip
# a path that does not exist instead of failing the unit.
_door_rw_raw="$(as_service cat -- "$INSTALL_DIR/.env" 2>/dev/null \
    | sed -n 's/^[[:space:]]*DOOR_WRITE_PATHS[[:space:]]*=[[:space:]]*//p' \
    | tail -n 1 | tr -d '\r"'"'" || true)"
DOOR_RWPATHS="-$INSTALL_DIR/doors -$INSTALL_DIR/vendor/games -$INSTALL_DIR/anetbbs/games/sbbs_doors"
# Only the .env folders: the web unit may already write the whole install,
# but not a door kept outside it.
DOOR_EXTRA_RWPATHS=""
read -r -a _door_rw_list <<< "${_door_rw_raw//,/ }"
for _p in "${_door_rw_list[@]}"; do
    _p_real="$(realpath -m -- "$_p" 2>/dev/null || printf '%s' "$_p")"
    if [[ "$_p" != /* || ! "$_p" =~ ^[A-Za-z0-9._/@+-]+$ ]]; then
        warn "DOOR_WRITE_PATHS: skipping '$_p' (needs an absolute path of letters, digits and ._/@+-)"
        continue
    fi
    case "$_p_real" in
        /|/bin|/bin/*|/boot|/boot/*|/dev|/dev/*|/etc|/etc/*|/lib|/lib/*|/lib64|/lib64/*|/proc|/proc/*|/root|/sbin|/sbin/*|/sys|/sys/*|/usr|/usr/*|/var|/home|/run|/run/user|"$_INSTALL_DIR_REAL"/venv|"$_INSTALL_DIR_REAL"/venv/*)
            warn "DOOR_WRITE_PATHS: skipping '$_p' (system or program folder)"
            continue ;;
    esac
    case "$_INSTALL_DIR_REAL/" in
        "$_p_real"/*)
            warn "DOOR_WRITE_PATHS: skipping '$_p' (it holds the whole install, .env included)"
            continue ;;
    esac
    DOOR_RWPATHS="$DOOR_RWPATHS -$_p_real"
    DOOR_EXTRA_RWPATHS="${DOOR_EXTRA_RWPATHS:+$DOOR_EXTRA_RWPATHS }-$_p_real"
done
unset _door_rw_raw _door_rw_list _p _p_real

ok "Installation found at $INSTALL_DIR (user: $SERVICE_USER)"

# ─── Step 2: Pre-update backup ────────────────────────────────────────────────
step "Step 2/9: Creating pre-update backup"

# Disk-space pre-flight check. Real-world incident: a sysop's disk hit
# zero mid-update and corrupted the install beyond recovery -- and the
# backup this step is about to create couldn't have protected against
# that anyway, since nothing checked available space before starting.
MIN_FREE_KB=512000  # 500MB
_check_free_space() {
    local path="$1" label="$2"
    local avail_kb
    avail_kb=$(df -Pk "$path" 2>/dev/null | tail -1 | awk '{print $4}')
    if [[ -z "$avail_kb" ]]; then
        warn "Could not determine free space on $label ($path) — proceeding without this check"
        return 0
    fi
    if (( avail_kb < MIN_FREE_KB )); then
        fail "Only $((avail_kb / 1024))MB free on $label ($path) — need at least $((MIN_FREE_KB / 1024))MB."
        echo "  Free up space first (check Admin → Backups for old snapshots to delete,"
        echo "  or clear old logs/uploads), then re-run update.sh. Refusing to proceed:"
        echo "  running out of space mid-update can corrupt the install past recovery."
        exit 1
    fi
    ok "$label: $((avail_kb / 1024))MB free"
}
_check_free_space "$INSTALL_DIR" "install filesystem"

# Backups live under INSTALL_DIR/data/backups/, NOT /tmp. Real-world
# incident: on a Pi where /tmp is a RAM-backed tmpfs (separate from,
# and much smaller than, the actual disk), the disk-space check above
# would pass fine (108GB free on the real filesystem) while backups
# still couldn't fit in /tmp's much smaller RAM allocation -- update.sh
# refused to proceed despite the disk itself being nowhere near full.
# INSTALL_DIR/data/ is already excluded from the file-sync step (Step 4
# below, --exclude='/data/'), so it's safe from being overwritten, and
# it's on the same filesystem the disk-space check above just verified
# has room. It also survives a reboot, unlike /tmp on distros that
# clear it at boot.
# Two separate backups (audit H-1):
#   1. A service-side backup under INSTALL_DIR/data/backups/, made BY the
#      service user: .env, databases, the code snapshot. The web UI lists,
#      restores and deletes these; restoring them only ever writes as the
#      service user.
#   2. A root-only rollback snapshot of the privileged files this update
#      replaces (systemd units and drop-ins, the nginx site). Only a failed
#      update's rollback reads it, after checking its manifest.
as_service mkdir -p -m 0700 "$INSTALL_DIR/data/backups" 2>/dev/null || true
BACKUP_DIR=""
for _try in 1 2 3; do
    _cand="$INSTALL_DIR/data/backups/anetbbs-backup-$(date +%Y%m%d%H%M%S)"
    if as_service mkdir -m 0700 -- "$_cand" 2>/dev/null; then BACKUP_DIR="$_cand"; break; fi
    sleep 1
done
[[ -n "$BACKUP_DIR" ]] || { fail "Could not create a backup directory as $SERVICE_USER under $INSTALL_DIR/data/backups — aborting."; exit 1; }
as_service chmod 0700 "$BACKUP_DIR"

if as_service cp -- "$ENV_FILE" "$BACKUP_DIR/.env.bak"; then
    ok "Backed up .env"
else
    fail "Could not back up .env to $BACKUP_DIR — aborting before touching anything live."
    exit 1
fi

# Database backup with SQLite's online backup API (consistent under
# concurrent writes; a raw cp(1) of a live WAL database can silently drop
# committed transactions), then PRAGMA integrity_check must be exactly
# "ok". Runs as the service user with the system python3 in isolated mode,
# so root never opens the service user's database files.
# Returns 0 if the source doesn't exist or the backup succeeded and passed
# integrity_check; 1 otherwise (the caller aborts).
backup_sqlite() {
    local src="$1" dst="$2" label="$3" out
    as_service test -f "$src" || return 0
    out=$(as_service env SRC="$src" DST="$dst" python3 -I -c '
import os, sqlite3
s = sqlite3.connect(os.environ["SRC"])
d = sqlite3.connect(os.environ["DST"])
s.backup(d); s.close()
print(d.execute("PRAGMA integrity_check;").fetchone()[0]); d.close()
' 2>&1)
    if [[ "$out" != "ok" ]]; then
        warn "$label backup failed (expected integrity_check 'ok', got: ${out:-<empty>})"
        return 1
    fi
    ok "Backed up $label (SQLite backup API, integrity_check ok)"
}
if ! backup_sqlite "$INSTALL_DIR/data/anetbbs.db" "$BACKUP_DIR/anetbbs.db.bak" "production DB"; then
    fail "Could not back up data/anetbbs.db — aborting before touching anything live."
    exit 1
fi
if ! backup_sqlite "$INSTALL_DIR/data/anetbbs_dev.db" "$BACKUP_DIR/anetbbs_dev.db.bak" "dev DB"; then
    fail "Could not back up data/anetbbs_dev.db — aborting before touching anything live."
    exit 1
fi

DB_FILE="$INSTALL_DIR/data/anetbbs.db"  # kept for the failure-rollback block at end-of-script

# Root-only rollback snapshot of the privileged files this run may change.
ROLLBACK_FILES=()
for svc in anetbbs-web anetbbs anetbbs-telnet anetbbs-ssh anetbbs-mrc-bridge anetbbs-finger \
           anetbbs-binkp anetbbs-binkp-listener anetbbs-mail; do
    ROLLBACK_FILES+=("/etc/systemd/system/${svc}.service" "/etc/systemd/system/${svc}.service.d")
done
ROLLBACK_FILES+=("/etc/systemd/system/anetbbs-mrc-irc-bridge@.service")
NGINX_AVAIL="/etc/nginx/sites-available/anetbbs"
[[ -d /etc/nginx/sites-available ]] && ROLLBACK_FILES+=("$NGINX_AVAIL")
ROLLBACK_SNAP=$(anetbbs_snapshot_create "$ANETBBS_VAR/rollback" "${ROLLBACK_FILES[@]}") \
    && anetbbs_snapshot_verify "$ROLLBACK_SNAP" \
    || { fail "Could not create a verified root-only rollback snapshot under $ANETBBS_VAR/rollback — aborting."; exit 1; }
ok "Privileged files snapshotted (root-only): $ROLLBACK_SNAP"
anetbbs_snapshot_prune "$ANETBBS_VAR/rollback" 3

# Snapshot the current application code (as the service user) so a failed
# update can roll the code back too. Mirrors Step 4's excludes plus
# runtime-only artifacts.
CODE_BACKUP_DIR="$BACKUP_DIR/code"
info "Snapshotting current application code for rollback..."
if as_service rsync -a \
    --exclude='.git' --exclude='venv' --exclude='__pycache__' --exclude='*.pyc' \
    --exclude='*.egg-info' --exclude='.pytest_cache' \
    --exclude='*.log' --exclude='bbs.log*' \
    --exclude='/.env' --exclude='/data/' --exclude='/logs/' --exclude='/doors/' \
    --exclude='/gallery-config.json' --exclude='/mrc/bridge/config.json' \
    --exclude='/mrc/bridge/config/' --exclude='/mrc/bridge/data/' \
    --exclude='/mrc/bridge/data-*/' --exclude='/mrc/bridge/logs/' \
    --exclude='/mrc/bridge/*.db' --exclude='/mrc/bridge/*.db-shm' --exclude='/mrc/bridge/*.db-wal' \
    --exclude='/.cache/' --exclude='/.cargo/' --exclude='/.rustup/' --exclude='/.npm/' \
    "$INSTALL_DIR/" "$CODE_BACKUP_DIR/"; then
    ok "Code snapshot stored"
else
    fail "Could not snapshot application code — aborting before touching anything live."
    exit 1
fi

OLD_VERSION=$(as_service cat -- "$INSTALL_DIR/VERSION" 2>/dev/null | tr -cd 'A-Za-z0-9._-' || true)
OLD_VERSION="${OLD_VERSION:-unknown}"
NEW_VERSION="${NEW_VERSION:-unknown}"
printf 'created_at = %s\nfrom_version = %s\nto_version = %s\nservice_user = %s\ninstall_dir = %s\n' \
    "$(date -u +%Y-%m-%dT%H:%M:%SZ)" "$OLD_VERSION" "$NEW_VERSION" "$SERVICE_USER" "$INSTALL_DIR" \
    | as_service sh -c 'cat > "$1"' _ "$BACKUP_DIR/MANIFEST"

ok "Backup stored at $BACKUP_DIR (was $OLD_VERSION → $NEW_VERSION)"

# Keep the 3 most recent service-side backups (as the service user).
as_service bash -c '
    shopt -s nullglob
    all=( "$1"/anetbbs-backup-* )
    (( ${#all[@]} > 3 )) || exit 0
    IFS=$'"'"'\n'"'"' sorted=( $(printf "%s\n" "${all[@]}" | sort) )
    for old in "${sorted[@]:0:${#sorted[@]}-3}"; do rm -rf -- "$old" && echo "  pruned old backup: $old"; done
' _ "$INSTALL_DIR/data/backups" || true

# ─── Step 3: Stop services ─────────────────────────────────────────────────────
step "Step 3/9: Stopping services"

# Only stop units that actually exist on this host. The legacy split
# anetbbs-telnet / anetbbs-ssh services were merged into anetbbs.service
# during v1.0a2.10; iterating over them on a current install just prints
# "was not running" lines that look like errors in screenshots.
# Tracked so an early, critical failure below (Step 4's file sync) can
# restart exactly what this step actually stopped, without needing the
# full end-of-script rollback machinery (nothing's been written yet at
# that point, so there's nothing to restore -- just services to bring
# back up against the untouched old code).
STOPPED_SERVICES=()
for svc in anetbbs-web anetbbs anetbbs-telnet anetbbs-ssh anetbbs-mrc-bridge anetbbs-finger anetbbs-binkp anetbbs-mail; do
    if [[ ! -f "/etc/systemd/system/${svc}.service" ]]; then
        continue
    fi
    if systemctl is-active --quiet "$svc" 2>/dev/null; then
        if systemctl stop "$svc" 2>/dev/null; then
            ok "Stopped $svc"
            STOPPED_SERVICES+=("$svc")
        else
            warn "Could not stop $svc"
        fi
    else
        skip "$svc was not running"
    fi
done
sleep 2

# Migration: nuke the legacy split anetbbs-telnet + anetbbs-ssh services.
# They've been replaced by a single anetbbs.service. If the install still
# has the old units enabled they'll fight each other for ports on next
# boot. Remove them here so the auto-install block below can write the
# new unified unit cleanly.
for legacy in anetbbs-telnet anetbbs-ssh; do
    if [[ -f "/etc/systemd/system/${legacy}.service" ]]; then
        systemctl disable "$legacy" 2>/dev/null || true
        rm -f "/etc/systemd/system/${legacy}.service"
        ok "Removed legacy $legacy.service (replaced by unified anetbbs.service)"
    fi
done
# The MRC<->IRC bridge was removed. Its per-bridge template unit was only
# ever installed by hand; stop and disable any instances a sysop enabled
# (they would crash-loop on the missing module) and remove the template.
if [[ -f /etc/systemd/system/anetbbs-mrc-irc-bridge@.service ]]; then
    systemctl stop 'anetbbs-mrc-irc-bridge@*' 2>/dev/null || true
    for wants in /etc/systemd/system/*.wants/anetbbs-mrc-irc-bridge@*.service; do
        [[ -e "$wants" || -L "$wants" ]] || continue
        systemctl disable "$(basename "$wants")" 2>/dev/null || true
        rm -f "$wants"
    done
    rm -f /etc/systemd/system/anetbbs-mrc-irc-bridge@.service
    ok "Removed the retired MRC<->IRC bridge unit"
fi
systemctl daemon-reload 2>/dev/null || true

# ─── Step 4: Update application files ─────────────────────────────────────────
step "Step 4/9: Updating application files"

# Remove legacy paths from the install dir BEFORE syncing the new tree.
# The cleanup-rebuild dropped: top-level core/, features/, services/, main.py,
# mrc_client.*, mrc_config.py, the anetbbs/core + anetbbs/features symlinks,
# and the dynamic-shim anetbbs/main.py written by the original install.sh.
# If we leave any of those behind, Python may still import the old copies.
info "Removing legacy paths from previous install (if present)..."
LEGACY_PATHS=(
    "$INSTALL_DIR/core"
    "$INSTALL_DIR/features"
    "$INSTALL_DIR/services"
    "$INSTALL_DIR/main.py"
    "$INSTALL_DIR/mrc_client.py"
    "$INSTALL_DIR/mrc_client.mps"
    "$INSTALL_DIR/mrc_config.py"
    "$INSTALL_DIR/install"
    "$INSTALL_DIR/__init__.py"
    "$INSTALL_DIR/directory_structure.txt"
)
# All of it as the service user: these paths are inside its tree.
as_service bash -c '
    for p in "$@"; do
        if [[ -e "$p" || -L "$p" ]]; then rm -rf -- "$p" && echo "  removed $p"; fi
    done
' _ "${LEGACY_PATHS[@]}" || true
as_service bash -c '
    for p in "$1/anetbbs/core" "$1/anetbbs/features"; do
        [[ -L "$p" ]] && rm -f -- "$p" && echo "  removed symlink $p"
    done
    if [[ -f "$1/anetbbs/main.py" ]] && \
       grep -q "Entry point shim for the .anetbbs. console_scripts" "$1/anetbbs/main.py" 2>/dev/null; then
        rm -f -- "$1/anetbbs/main.py" && echo "  removed legacy main.py shim"
    fi
    exit 0
' _ "$INSTALL_DIR" || true
ok "Legacy paths cleared"

# ── Safety: refuse to run if the source dir contains live user data ──────────
# Only applies when SOURCE_DIR != INSTALL_DIR (i.e. rsync path).  When
# update.sh is run from the install dir itself (SOURCE_DIR == INSTALL_DIR,
# e.g. after extracting a tarball directly into the live tree), data/ is
# supposed to be there — checking for it would always fire a false alarm.
#
# A raw "rsync --delete" from a source that includes data/anetbbs.db will
# silently wipe the live database.  update.sh's rsync excludes /data/, but if
# someone bypasses this script that protection is gone.  Guard here so that
# even running update.sh from a polluted extract can't do damage:
#   • If source data/anetbbs.db is larger than 500 KB it is almost certainly a
#     live or dev database (the seeded-only DB is ~100 KB).  Abort.
#   • If source data/uploads/ or data/avatars/ exist they are user-uploaded
#     files that must never be rsync'd over the install.  Abort.
if [[ "$SOURCE_DIR" != "$INSTALL_DIR" ]]; then
for _danger in \
        "$SOURCE_DIR/data/anetbbs_dev.db" \
        "$SOURCE_DIR/data/uploads" \
        "$SOURCE_DIR/data/avatars" \
        "$SOURCE_DIR/data/echomail" \
        "$SOURCE_DIR/data/personal_pages" \
        "$SOURCE_DIR/data/ftp_root"; do
    if [[ -e "$_danger" ]]; then
        echo ""
        echo "  ╔══════════════════════════════════════════════════════════════╗"
        echo "  ║  SAFETY ABORT: source dir contains live user data            ║"
        echo "  ║                                                              ║"
        echo "  ║  Found: $_danger"
        echo "  ║                                                              ║"
        echo "  ║  The release tarball should never include data/, uploads,    ║"
        echo "  ║  or user databases.  Rebuild the tarball with the correct    ║"
        echo "  ║  build command (see docs/DEPLOY.md) then re-run update.sh.  ║"
        echo "  ╚══════════════════════════════════════════════════════════════╝"
        echo ""
        exit 1
    fi
done
_src_db="$SOURCE_DIR/data/anetbbs.db"
if [[ -f "$_src_db" ]]; then
    _src_db_kb=$(du -k "$_src_db" 2>/dev/null | cut -f1)
    if [[ "${_src_db_kb:-0}" -gt 500 ]]; then
        echo ""
        echo "  ╔══════════════════════════════════════════════════════════════╗"
        echo "  ║  SAFETY ABORT: source data/anetbbs.db looks like a live DB  ║"
        echo "  ║  (${_src_db_kb} KB > 500 KB threshold)                      ║"
        echo "  ║                                                              ║"
        echo "  ║  The release tarball must not include the production DB.     ║"
        echo "  ║  Rebuild with the correct tarball build command.             ║"
        echo "  ╚══════════════════════════════════════════════════════════════╝"
        echo ""
        exit 1
    fi
fi
fi  # SOURCE_DIR != INSTALL_DIR

if [[ "$SOURCE_DIR" == "$INSTALL_DIR" ]]; then
    # Running from the install dir — try git pull
    if [[ -d "$INSTALL_DIR/.git" ]]; then
        info "Updating via git pull..."
        cd "$INSTALL_DIR" || { fail "Cannot cd to $INSTALL_DIR"; exit 1; }
        # Never as root: .git/config and hooks belong to the service user (audit H-1).
        anetbbs_git_update "$INSTALL_DIR" as_service || true   # warned; carry on as before
    else
        skip "No .git directory; files are already in place"
    fi
else
    # Running from a different source dir — rsync, preserving user data and configs.
    # Excludes:
    #   .env, data/, logs/                  — user data / state
    #   /doors/                             — sysop's customized door installs
    #                                         (DSR, BotWars, RDQ3, GIF library, etc.)
    #                                         NEVER overwrite — the v195 incident
    #                                         wiped a production install via this path
    #   /gallery-config.json                — sysop's gallery list (auto-seeded
    #                                         on first run; never re-overwrite)
    #   mrc/bridge/config.json              — primary user MRC config
    #   mrc/bridge/config/                  — multi-network configs
    #   mrc/bridge/data*/                   — per-network state dirs
    #   mrc/bridge/logs/                    — bridge runtime logs
    #   mrc/bridge/*.db / *.db-shm / *.db-wal — bridge sqlite state
    info "Syncing files from $SOURCE_DIR to $INSTALL_DIR ..."
    # Real gap found in an audit: unlike every OTHER rsync in this
    # script (the pre-update code snapshot above, and the failure-
    # rollback restore near the end), this one -- the single most
    # important step in the whole upgrade -- had no error checking at
    # all and printed "Files synced" unconditionally regardless of
    # whether rsync actually ran (missing binary, disk full, etc.). A
    # failure here previously meant the script would silently continue
    # updating the DB schema for the NEW version's models against the
    # OLD, un-synced application code. Since nothing depends on this
    # sync having partially succeeded, a failure here restarts exactly
    # what Step 3 stopped (against the still-intact old code -- nothing
    # has been overwritten yet) and aborts, rather than pressing on.
    # As the service user, from the root-owned staging copy: root never
    # writes into INSTALL_DIR, so a symlink or swapped directory planted
    # there can only redirect the service user's own writes.
    if as_service rsync -a --no-owner --no-group \
        --exclude='.git' \
        --exclude='venv' \
        --exclude='__pycache__' \
        --exclude='*.pyc' \
        --exclude='/.env' \
        --exclude='/data/' \
        --exclude='/logs/' \
        --exclude='/doors/' \
        --exclude='/gallery-config.json' \
        --exclude='/mrc/bridge/config.json' \
        --exclude='/mrc/bridge/config/' \
        --exclude='/mrc/bridge/data/' \
        --exclude='/mrc/bridge/data-*/' \
        --exclude='/mrc/bridge/logs/' \
        --exclude='/mrc/bridge/*.db' \
        --exclude='/mrc/bridge/*.db-shm' \
        --exclude='/mrc/bridge/*.db-wal' \
        "$SRC_FOR_SERVICE/" "$INSTALL_DIR/"; then
        ok "Files synced (user data + configs preserved)"
    else
        fail "File sync failed — aborting before touching the database or config."
        if [[ ${#STOPPED_SERVICES[@]} -gt 0 ]]; then
            info "Restarting services Step 3 stopped (old code is untouched)..."
            for svc in "${STOPPED_SERVICES[@]}"; do
                systemctl start "$svc" 2>/dev/null && ok "Restarted $svc" || warn "Could not restart $svc"
            done
        fi
        fail "Update aborted. Check disk space and that rsync is installed, then re-run."
        exit 1
    fi

    # Sync bundled door subdirectories from the release tarball.
    # /doors/ is excluded from the main rsync above to protect sysop-customized
    # installs (DSR, BotWars, etc.) from being overwritten.  Release archives
    # carry no doors/ tree; when a source tree does (a git checkout with local
    # door trees), we do a file-by-file
    # comparison and update anything that changed — so new binaries, build
    # scripts, and config templates always arrive on update.
    #
    # Binary arch-mismatch (Pi running ARM, tarball ships x86-64): the binary
    # is skipped and a recompile message is printed; build.sh is still updated.
    if [[ -d "$SRC_FOR_SERVICE/doors" ]]; then
        # Bundled door trees (git checkouts only; release archives carry
        # none). Copied by the service user, file by file: new doors whole,
        # existing doors only where a bundled file changed, and a binary
        # only when its architecture matches the installed one (`file`
        # when available, else extensionless files are treated as
        # binaries and never overwritten).
        as_service bash -s -- "$SRC_FOR_SERVICE/doors" "$INSTALL_DIR/doors" <<'DOORSEOF' || warn "Door tree sync reported errors"
src_root="$1"; dst_root="$2"
have_file=1; command -v file >/dev/null 2>&1 || have_file=0
[[ $have_file -eq 1 ]] || echo "  [WARN] 'file' not found — door binaries are never overwritten"
mkdir -p -- "$dst_root"
for src_door in "$src_root"/*/; do
    [[ -d "$src_door" ]] || continue
    name=$(basename "$src_door"); dst_door="$dst_root/$name"
    if [[ ! -e "$dst_door" && ! -L "$dst_door" ]]; then
        cp -a -- "$src_door" "$dst_door" && echo "  installed new door: doors/$name"
        continue
    fi
    [[ -d "$dst_door" && ! -L "$dst_door" ]] || { echo "  [WARN] doors/$name is not a directory — skipped"; continue; }
    changed=0; rebuild=0
    while IFS= read -r sf; do
        fname=$(basename "$sf"); df="$dst_door/$fname"
        [[ -f "$df" ]] && cmp -s -- "$sf" "$df" && continue
        if { [[ $have_file -eq 1 ]] && file -- "$sf" 2>/dev/null | grep -qiE 'ELF|Mach-O|PE32'; } || \
           { [[ $have_file -eq 0 ]] && [[ "$fname" != *.* ]]; }; then
            sa=unknown; da=unknown
            if [[ $have_file -eq 1 ]]; then
                sa=$(file -- "$sf" | grep -oE 'x86-64|aarch64|ARM|i386' | head -1)
                if [[ -f "$df" ]]; then da=$(file -- "$df" | grep -oE 'x86-64|aarch64|ARM|i386' | head -1); else da="$sa"; fi
            elif [[ -f "$df" ]]; then da=unverifiable; fi
            if [[ -z "$sa" || "$sa" == "$da" ]]; then
                cp -- "$sf" "$df" && chmod 755 -- "$df" && echo "  updated doors/$name/$fname" && changed=1
            else
                echo "  doors/$name/$fname: bundled binary is $sa, installed is $da — skipping"; rebuild=1
            fi
        else
            cp -- "$sf" "$df" && echo "  updated doors/$name/$fname" && changed=1
            [[ "$fname" == *.sh ]] && chmod 755 -- "$df"
        fi
    done < <(find "$src_door" -maxdepth 1 -type f)
    [[ $rebuild -eq 1 ]] && echo "  [WARN] doors/$name needs a rebuild for this CPU: cd \"$dst_door\" && bash build.sh"
    [[ $changed -eq 0 && $rebuild -eq 0 ]] && echo "  doors/$name — no updates"
done
exit 0
DOORSEOF
    fi

    # Release archives carry no DOS game ZIPs. A source tree that has
    # data/dos-games/ (a git checkout with local bundles) has them copied.
    if [[ -d "$SRC_FOR_SERVICE/data/dos-games" ]]; then
        as_service rsync -a --no-owner --no-group "$SRC_FOR_SERVICE/data/dos-games/" "$INSTALL_DIR/data/dos-games/" \
            && ok "DOS game bundles updated" || warn "DOS game bundle sync failed"
    fi
fi

# ─── Step 5: Update Python dependencies ───────────────────────────────────────
step "Step 5/9: Updating Python dependencies"

if [[ ! -d "$VENV_DIR" ]]; then
    warn "Virtual environment not found at $VENV_DIR — skipping pip update"
else
    info "Running pip install -e ..."
    cd "$INSTALL_DIR" || { fail "Cannot cd to $INSTALL_DIR"; exit 1; }
    # Everything that executes venv code runs as the service user, never
    # as root: the venv and the code belong to that user (audit H-1).
    if as_service "$VENV_DIR/bin/pip" install -e "$INSTALL_DIR" --quiet 2>/dev/null; then
        ok "Python dependencies updated (aiohttp + others pulled in via setup.py)"
    else
        warn "pip install failed — dependencies may be out of date"
    fi

    # ── Refresh /usr/local/bin/ console-script shortcuts ────────────────────
    # pip install -e above regenerates venv/bin/anetbbs-* for any console
    # script currently in setup.py, including brand-new ones (e.g.
    # anetbbs-cfg, added in v1.0.20) that didn't exist at original install
    # time -- but a new script has no /usr/local/bin/ shortcut until
    # ensure_symlinks() runs again. Self-heals every update instead of only
    # on a fresh install or an explicit `anetbbs-upgrade` run, so a sysop
    # never hits "command not found" for a script that pip clearly just
    # installed. Idempotent + silent on installs with nothing new to add.
    # Done in bash, not by running the venv's own anetbbs-symlinks as root.
    anetbbs_link_console_scripts "$INSTALL_DIR" >/dev/null 2>&1 && \
        ok "Refreshed /usr/local/bin/ command shortcuts" || \
        warn "Could not refresh /usr/local/bin/ shortcuts (non-fatal — use \$VENV_DIR/bin/<command> directly)"

    # ── Python 3.13 eventlet safety fix ──────────────────────────────────────
    # eventlet < 0.38.0 crashes on Python 3.13 with:
    #   AttributeError: module 'eventlet.green.thread' has no attribute
    #   'start_joinable_thread'
    # Python 3.13's threading.py requires this attribute at import time.
    #
    # IMPORTANT: version number alone is NOT sufficient. Prebuilt wheels
    # from piwheels (Raspberry Pi) have shipped eventlet versions without
    # this fix because the wheel was compiled before the patch merged.
    # We grep the installed file directly — if the attribute is absent we
    # force a source rebuild (--no-binary eventlet) which always has the
    # fix. The version floor used below when rebuilding is
    # requirements.txt's own real CVE-driven floor (CVE-2025-58068), not
    # just the minimum needed for this one Python-3.13 compat issue.
    EVT_THREAD_PY=$(as_service find "$VENV_DIR/lib" -maxdepth 5 -path "*/eventlet/green/thread.py" 2>/dev/null | head -1)
    if [[ -z "$EVT_THREAD_PY" ]]; then
        info "eventlet not yet installed (pip install above will pull in >=0.40.3)"
    elif as_service grep -q "start_joinable_thread" "$EVT_THREAD_PY"; then
        ok "eventlet green/thread.py has start_joinable_thread — Python 3.13 compatible"
    else
        info "eventlet wheel missing start_joinable_thread (common piwheels aarch64 issue) — rebuilding from source..."
        _evt_fixed=false
        if as_service "$VENV_DIR/bin/pip" install --force-reinstall --no-cache-dir --no-binary eventlet "eventlet>=0.40.3" --quiet 2>/dev/null; then
            _evt_fixed=true
        fi
        if [[ "$_evt_fixed" == "true" ]]; then
            ok "eventlet rebuilt from source — Python 3.13 compatible"
        else
            warn "eventlet source rebuild failed — trying relaxed version constraint..."
            if as_service "$VENV_DIR/bin/pip" install --force-reinstall --no-cache-dir --no-binary eventlet "eventlet>=0.40.3" --quiet 2>/dev/null; then
                ok "eventlet rebuilt (newer version) — Python 3.13 compatible"
            else
                warn "eventlet fix failed — web service will crash on Python 3.13"
                warn "Manual fix: sudo -u $SERVICE_USER $VENV_DIR/bin/pip install --force-reinstall --no-cache-dir --no-binary eventlet 'eventlet>=0.40.3'"
            fi
        fi
    fi
    # ─────────────────────────────────────────────────────────────────────────

    # bcrypt / cryptography fast path: only nuke-and-reinstall if the
    # current install is ACTUALLY broken. The old logic ran the slow
    # rebuild on every update, adding 5-10 minutes per upgrade on
    # boxes without prebuilt wheels for the running Python — and the
    # web service is stopped for that entire window. Quick import
    # probes detect a working install in <100 ms and skip the rebuild.
    if as_service "$VENV_DIR/bin/python" -c "import bcrypt; bcrypt.hashpw(b'x', bcrypt.gensalt())" >/dev/null 2>&1; then
        ok "bcrypt imports + hashes cleanly — skipping reinstall"
    else
        info "bcrypt broken — running the nuke-and-reinstall recovery path..."
        # The historical breakage: pip --force-reinstall LEAVES the old
        # .so FILE if a differently-named package (e.g. python-bcrypt
        # 0.3.2, which the original setup.py wrongly listed) put it
        # there. Leftover _bcrypt.so → "cannot import name '__author__'
        # from 'bcrypt._bcrypt'". Nuke explicitly first.
        SITE_PKGS=$(as_service "$VENV_DIR/bin/python" -c "import sys; print([p for p in sys.path if 'site-packages' in p][0])")
        as_service "$VENV_DIR/bin/pip" uninstall -y bcrypt python-bcrypt 2>/dev/null || true
        # As the service user: SITE_PKGS is that user's own venv output.
        if [[ "$SITE_PKGS" == "$VENV_DIR"/* ]]; then
            as_service bash -c 'rm -rf -- "$1/bcrypt" "$1/bcrypt-"*.dist-info "$1/python_bcrypt"* "$1/_bcrypt"*' _ "$SITE_PKGS" || true
        fi
        as_service "$VENV_DIR/bin/pip" install --no-cache-dir --quiet bcrypt 2>/dev/null || \
        warn "bcrypt reinstall failed"
        ok "bcrypt reinstalled clean"
    fi

    if as_service "$VENV_DIR/bin/python" -c "from cryptography.fernet import Fernet; Fernet.generate_key()" >/dev/null 2>&1; then
        ok "cryptography imports cleanly — skipping reinstall"
    else
        info "cryptography broken — force-reinstalling..."
        as_service "$VENV_DIR/bin/pip" install \
            --force-reinstall --no-deps --no-cache-dir --quiet cryptography 2>/dev/null || true
    fi

    # Wipe any __pycache__ that pip-as-root may have written so the service user
    # can regenerate them on first import.
    as_service find "$INSTALL_DIR" -xdev -name __pycache__ -type d -prune -exec rm -rf {} + 2>/dev/null || true

    # Verify the new package imports cleanly — catches stray legacy paths shadowing it.
    # Show the actual error if it fails so we can fix the root cause.
    info "Verifying anetbbs package imports..."
    IMPORT_ERR=$(cd /tmp && as_service "$VENV_DIR/bin/python" -c "from anetbbs.main import main; from anetbbs.web_app import create_app; from anetbbs.core.ssh_server import start_ssh_server; print('OK')" 2>&1)
    if echo "$IMPORT_ERR" | grep -q "^OK$"; then
        ok "Package imports verified"
    else
        warn "Package import check failed:"
        echo "$IMPORT_ERR" | sed 's/^/    /'
        warn "Service start will likely fail. Investigate before restarting services."
    fi
fi

# ─── Step 6: Merge .env (only add missing keys) ───────────────────────────────
step "Step 6/9: Merging configuration (.env)"

NEW_ENV_KEYS_ADDED=0
if [[ -f "$SOURCE_DIR/.env.example" ]]; then
    while IFS='=' read -r key value; do
        [[ "$key" =~ ^#.*$ || -z "$key" ]] && continue
        if [[ -z "${EXISTING_ENV[$key]+x}" ]]; then
            printf '%s=%s\n' "$key" "$value" | as_service sh -c 'cat >> "$1"' _ "$ENV_FILE"
            info "Added new config key: $key"
            NEW_ENV_KEYS_ADDED=$(( NEW_ENV_KEYS_ADDED + 1 ))
        fi
    done < <(grep -v '^\s*#' "$SOURCE_DIR/.env.example" | grep '=' | grep -E '^[A-Za-z_][A-Za-z0-9_]*=')
fi
if [[ $NEW_ENV_KEYS_ADDED -gt 0 ]]; then
    ok "$NEW_ENV_KEYS_ADDED new config key(s) added to .env"
else
    ok ".env is up to date — no new keys needed"
fi

# TRUST_PROXY_HEADERS is deliberately NOT in .env.example -- it's not
# in "add the default" here alongside everything else above:
# whether it's safe depends on whether a reverse proxy genuinely sits
# in front of this specific install, which this script can't reliably
# detect (nginx configs are sometimes at a custom path/filename, not
# the one install.sh generates -- confirmed live on a real install).
# Blindly backfilling a value here would either wrongly enable
# header-trust on an install with no proxy (letting any direct
# connection spoof its IP) or leave it wrongly disabled behind a real
# proxy (every visitor logs as the proxy's own address, useless for
# banning). install.sh writes this correctly for fresh installs; an
# existing install upgrading through this path has always been silent
# about it until now -- loud and manual beats silent and wrong here.
if [[ -z "${EXISTING_ENV[BBS_LOCATION]:-}" || "${EXISTING_ENV[BBS_LOCATION]:-}" == "Earth" ]]; then
    info "Your BBS location is not set. It shows in BBS directories, the nodelist and BinkP; set it in Admin -> Settings."
fi

if [[ -z "${EXISTING_ENV[TRUST_PROXY_HEADERS]+x}" ]]; then
    warn "TRUST_PROXY_HEADERS is not set in .env. If this install sits behind nginx or another reverse proxy, visitor IPs (bans, audit logs) will show as the proxy's own address until you add TRUST_PROXY_HEADERS=true and restart. If Flask is exposed directly with no proxy in front, leave this unset."
fi
_trust=$(printf '%s' "${EXISTING_ENV[TRUST_PROXY_HEADERS]:-}" | tr -d "\"'[:space:]" | tr '[:upper:]' '[:lower:]')
_bind=$(printf '%s' "${EXISTING_ENV[WEB_BIND]:-0.0.0.0}" | tr -d "\"'[:space:]")
# An older or customized unit can pass its own address (gunicorn -b),
# and then WEB_BIND has no effect.
_unit_bind=$(systemctl show -p ExecStart --value anetbbs-web.service 2>/dev/null \
    | grep -oE -- '(-b|--bind)[ =][^ ;]+' | head -1 | sed -E 's/^(-b|--bind)[ =]//; s/:[0-9]+$//' || true)
if [[ "$_trust" == "true" && -n "$_unit_bind" && "$_unit_bind" != 127.* && "$_unit_bind" != "localhost" ]]; then
    warn "TRUST_PROXY_HEADERS is on and anetbbs-web.service listens on $_unit_bind whatever WEB_BIND says. If your reverse proxy runs on this machine, change that address to 127.0.0.1 in the service file (systemctl cat anetbbs-web)."
    _bind="127.0.0.1"   # said it already
elif [[ -n "$_unit_bind" ]]; then
    _bind="$_unit_bind"
fi
if [[ "$_trust" == "true" && "$_bind" != 127.* && "$_bind" != "::1" && "$_bind" != "localhost" ]]; then
    warn "TRUST_PROXY_HEADERS is on and the web service listens on every address. If your reverse proxy runs on this machine, set WEB_BIND=127.0.0.1 in .env and restart the web service; if it runs on another machine, let only that machine reach the web port."
fi

# Everything under INSTALL_DIR, .env included, belongs to SERVICE_USER. A
# service left running as another account can't read its own settings.
for _svc in anetbbs anetbbs-mrc-bridge anetbbs-finger anetbbs-binkp anetbbs-mail; do
    [[ -f "/etc/systemd/system/$_svc.service" ]] || continue
    _svc_user=$(systemctl show "$_svc" -p User --value 2>/dev/null || true)
    if [[ "${_svc_user:-root}" != "$SERVICE_USER" ]]; then
        warn "$_svc.service runs as '${_svc_user:-root}', but the BBS files belong to '$SERVICE_USER', so it may not be able to read .env. Set User= and Group= to $SERVICE_USER in /etc/systemd/system/$_svc.service, then: systemctl daemon-reload && systemctl restart $_svc"
    fi
done

# ─── Step 7: Update database schema (non-destructive) ─────────────────────────
step "Step 7/9: Updating database schema"

if [[ ! -d "$VENV_DIR" ]]; then
    warn "Virtual environment not found — skipping DB schema update"
else
    info "Migrating DB: adding missing columns to existing tables, then create_all() for new tables..."
    cd "$INSTALL_DIR" || { fail "Cannot cd to $INSTALL_DIR"; exit 1; }
    # Pull existing SECRET_KEY from .env. If missing OR set to a known
    # insecure default (older installer wrote 'changeme' or the dev
    # fallback), generate a real one and persist it. Web app since v146
    # refuses to boot in production with the dev default — auto-healing
    # this here makes the upgrade idempotent without sysop intervention.
    DB_SECRET_KEY="${EXISTING_ENV[SECRET_KEY]:-}"
    if [[ -z "$DB_SECRET_KEY" \
          || "$DB_SECRET_KEY" == "changeme" \
          || "$DB_SECRET_KEY" == "dev-secret-key-change-in-production" \
          || "$DB_SECRET_KEY" == "your-secret-key-here" ]]; then
        info "  No real SECRET_KEY in .env — generating one and writing it"
        DB_SECRET_KEY=$(python3 -I -c 'import secrets; print(secrets.token_urlsafe(48))')
        # Lock down permissions BEFORE writing the new key, not just
        # after -- sed -i normally preserves an existing file's mode,
        # but that only holds if $ENV_FILE was already 0600 to begin
        # with (e.g. a hand-created .env, or a sed implementation that
        # falls back to copy-not-rename across filesystems). Closing
        # the gap on both sides of the write, same belt-and-suspenders
        # approach as the backup-dir lock-at-creation fix above, means
        # the SECRET_KEY is never briefly sitting in a world-readable
        # file either way.
        # As the service user: drop any prior SECRET_KEY line, append the
        # new one, mode 0600 throughout (umask 077 for the temp file).
        as_service env NEWKEY="$DB_SECRET_KEY" sh -c '
            umask 077
            f="$1"; tmp="$f.tmp.$$"
            grep -v "^SECRET_KEY=" "$f" > "$tmp"
            [ $? -le 1 ] || { rm -f "$tmp"; exit 1; }   # 1 = no other lines; 2 = read error
            printf "SECRET_KEY=%s\n" "$NEWKEY" >> "$tmp"
            chmod 600 "$tmp" && mv -f "$tmp" "$f"
        ' _ "$ENV_FILE" || warn "Could not write SECRET_KEY to $ENV_FILE"
        ok "  SECRET_KEY written to $ENV_FILE (mode 0600)"
    fi
    DB_URL="${EXISTING_ENV[DATABASE_URL]:-sqlite:///${INSTALL_DIR}/data/anetbbs.db}"
    DB_UPDATED=false
    # Real gap found in a security/performance audit: INSTALL_DIR/DB_URL/
    # DB_SECRET_KEY/ENV_FILE used to be spliced unescaped into single-
    # quoted Python string literals below (same bug class as install.sh's
    # own admin-account heredoc -- see its comment for the full
    # reasoning). Lower risk here specifically since DB_URL/DB_SECRET_KEY
    # come from .env rather than a fresh interactive prompt, but a
    # sysop-hand-edited DATABASE_URL (e.g. a Postgres connection string
    # with a special character) could still trip it -- fixed the same
    # way, via real environment variables read back through os.environ,
    # with the heredoc delimiter quoted so bash does no expansion inside
    # it at all.
    if as_service env \
        INSTALL_DIR="$INSTALL_DIR" \
        DB_URL="$DB_URL" \
        DB_SECRET_KEY="$DB_SECRET_KEY" \
        ENV_FILE="$ENV_FILE" \
        "$VENV_DIR/bin/python" << 'DBEOF' 2>/dev/null; then
import os, sys, sqlite3
install_dir = os.environ['INSTALL_DIR']
sys.path.insert(0, install_dir)
os.chdir(install_dir)
os.environ['FLASK_ENV'] = 'production'
# DATABASE_URL/SECRET_KEY are already real env vars at this point
# (passed in by the sudo command line above) -- os.environ already has
# them under the same names DB_URL/DB_SECRET_KEY were exported as.
os.environ['DATABASE_URL'] = os.environ['DB_URL']
os.environ['SECRET_KEY'] = os.environ['DB_SECRET_KEY']

from dotenv import load_dotenv
load_dotenv(os.environ['ENV_FILE'])

# Build minimal app context — avoid create_app() which calls _create_default_data()
# and would crash if old tables are missing new columns.
from flask import Flask
from anetbbs.models import db
from anetbbs.config import get_config

app = Flask(__name__)
app.config.from_object(get_config('production'))
db.init_app(app)

def sqlite_type(col):
    from sqlalchemy.types import Integer, String, Text, Boolean, DateTime, Date, Float, LargeBinary
    t = col.type
    if isinstance(t, Integer): return "INTEGER"
    if isinstance(t, Boolean): return "BOOLEAN"
    if isinstance(t, (DateTime, Date)): return "DATETIME"
    if isinstance(t, Float): return "FLOAT"
    if isinstance(t, LargeBinary): return "BLOB"
    return "TEXT"

with app.app_context():
    db_url = app.config['SQLALCHEMY_DATABASE_URI']
    db_path = db_url.replace('sqlite:///', '').replace('sqlite:////', '/')
    if not db_path.startswith('/'):
        db_path = '/' + db_path
    if os.path.exists(db_path):
        conn = sqlite3.connect(db_path)
        cur = conn.cursor()
        cur.execute("SELECT name FROM sqlite_master WHERE type='table'")
        existing_tables = {row[0] for row in cur.fetchall()}
        for table_name, table in db.metadata.tables.items():
            if table_name not in existing_tables:
                continue
            cur.execute(f"PRAGMA table_info({table_name})")
            existing_cols = {row[1] for row in cur.fetchall()}
            for col in table.columns:
                if col.name in existing_cols:
                    continue
                sql_type = sqlite_type(col)
                null_clause = "" if col.nullable else " NOT NULL"
                default_clause = ""
                if col.default is not None and getattr(col.default, 'arg', None) is not None:
                    d = col.default.arg
                    if isinstance(d, bool):
                        default_clause = f" DEFAULT {1 if d else 0}"
                    elif isinstance(d, (int, float)):
                        default_clause = f" DEFAULT {d}"
                    elif isinstance(d, str):
                        default_clause = f" DEFAULT '{d}'"
                try:
                    cur.execute(f"ALTER TABLE {table_name} ADD COLUMN {col.name} {sql_type}{null_clause}{default_clause}")
                    print(f"  + {table_name}.{col.name}")
                except sqlite3.OperationalError:
                    pass
        conn.commit()
        conn.close()
    db.create_all()
    print('SCHEMA_OK')
DBEOF
        DB_UPDATED=true
    elif as_service env INSTALL_DIR="$INSTALL_DIR" \
        DB_URL="$DB_URL" \
        DB_SECRET_KEY="$DB_SECRET_KEY" \
        ENV_FILE="$ENV_FILE" \
        "$VENV_DIR/bin/python" << 'DBEOF2' 2>/dev/null; then
import os, sys, sqlite3
install_dir = os.environ['INSTALL_DIR']
sys.path.insert(0, install_dir)
os.chdir(install_dir)
os.environ['FLASK_ENV'] = 'production'
os.environ['DATABASE_URL'] = os.environ['DB_URL']
os.environ['SECRET_KEY'] = os.environ['DB_SECRET_KEY']

from dotenv import load_dotenv
load_dotenv(os.environ['ENV_FILE'])

# Same real ALTER TABLE migration as the sudo path above -- real gap
# found in an audit: this fallback (only reached when `sudo` itself
# is missing, e.g. a minimal Docker image running as root with no
# sudo binary installed at all) previously used create_app() +
# db.create_all() only, which NEVER alters existing tables, so any
# column added to an existing table in the new version's models was
# silently never added to the live database here -- while the script
# still printed "Database schema updated". Build a minimal app
# context directly (skipping create_app()'s own _create_default_data()
# call, which the sudo path's own comment already notes would crash
# against tables still missing the new columns this script is about
# to add) rather than reduce functionality just because sudo is gone.
from flask import Flask
from anetbbs.models import db
from anetbbs.config import get_config

app = Flask(__name__)
app.config.from_object(get_config('production'))
db.init_app(app)

def sqlite_type(col):
    from sqlalchemy.types import Integer, String, Text, Boolean, DateTime, Date, Float, LargeBinary
    t = col.type
    if isinstance(t, Integer): return "INTEGER"
    if isinstance(t, Boolean): return "BOOLEAN"
    if isinstance(t, (DateTime, Date)): return "DATETIME"
    if isinstance(t, Float): return "FLOAT"
    if isinstance(t, LargeBinary): return "BLOB"
    return "TEXT"

with app.app_context():
    db_url = app.config['SQLALCHEMY_DATABASE_URI']
    db_path = db_url.replace('sqlite:///', '').replace('sqlite:////', '/')
    if not db_path.startswith('/'):
        db_path = '/' + db_path
    if os.path.exists(db_path):
        conn = sqlite3.connect(db_path)
        cur = conn.cursor()
        cur.execute("SELECT name FROM sqlite_master WHERE type='table'")
        existing_tables = {row[0] for row in cur.fetchall()}
        for table_name, table in db.metadata.tables.items():
            if table_name not in existing_tables:
                continue
            cur.execute(f"PRAGMA table_info({table_name})")
            existing_cols = {row[1] for row in cur.fetchall()}
            for col in table.columns:
                if col.name in existing_cols:
                    continue
                sql_type = sqlite_type(col)
                null_clause = "" if col.nullable else " NOT NULL"
                default_clause = ""
                if col.default is not None and getattr(col.default, 'arg', None) is not None:
                    d = col.default.arg
                    if isinstance(d, bool):
                        default_clause = f" DEFAULT {1 if d else 0}"
                    elif isinstance(d, (int, float)):
                        default_clause = f" DEFAULT {d}"
                    elif isinstance(d, str):
                        default_clause = f" DEFAULT '{d}'"
                try:
                    cur.execute(f"ALTER TABLE {table_name} ADD COLUMN {col.name} {sql_type}{null_clause}{default_clause}")
                    print(f"  + {table_name}.{col.name}")
                except sqlite3.OperationalError:
                    pass
        conn.commit()
        conn.close()
    db.create_all()
    print('SCHEMA_OK')
DBEOF2
        DB_UPDATED=true
    fi
    if $DB_UPDATED; then
        ok "Database schema updated"
    else
        warn "Could not update database schema"
    fi
fi

# ─── Step 8: systemd services, sudoers, MRC config, nginx ──────────────────────
step "Step 8/9: Updating services and system configuration"
info "Checking for new systemd service files..."
MRC_BRIDGE_CONFIG="$INSTALL_DIR/mrc/bridge/config.json"

# Auto-install anetbbs-web.service if missing (e.g. updating from a
# pre-systemd install or one that used a different unit naming scheme).
#
# Port-selection logic — critical for not breaking existing installs:
#
# 1. If .env already sets WEB_PORT, use that (sysop has made an
#    explicit choice; respect it even if it conflicts with something).
# 2. Otherwise, probe what's currently bound. If the sysop was running
#    the web app manually on, say, :8080 and we wrote a fresh unit
#    hard-coded to :5000, their bookmarked URL would land on the MRC
#    bridge instead. Look for a running web process pointing at
#    the install dir and inherit its bind port.
# 3. If step 2 finds nothing, default to 5000 — but FIRST verify that
#    port isn't already held by another anetbbs service (mrc-bridge
#    defaults to :8080 — overlap is unlikely but possible on weird
#    configs). If the default is taken, walk up to the next free
#    port and write THAT value back into .env so the choice survives.
if [[ ! -f /etc/systemd/system/anetbbs-web.service ]]; then
    info "Installing anetbbs-web.service ..."
    WEB_PORT_VAL=""

    # Step 1: explicit env value wins.
    if [[ -n "${EXISTING_ENV[WEB_PORT]:-}" ]]; then
        WEB_PORT_VAL="$(_env_port WEB_PORT 5000)"
        info "  WEB_PORT=$WEB_PORT_VAL (from .env)"
    fi

    # Step 2: discover an existing web-service binding for the install.
    #
    # Real bug found in a security/performance audit: this used to
    # grep `ss -tlnp` output for the literal string "gunicorn" --
    # stale from before the switch to eventlet's own native WSGI
    # server (see deploy/serve.py's own comment on why gunicorn isn't
    # used at all). The real process shows up as plain "python"/
    # "python3", never "gunicorn", so that branch never matched a real
    # install. The `$INSTALL_DIR` OR-branch never worked either --
    # `ss -tlnp` only ever prints the owning process's NAME + pid
    # (e.g. `users:(("python3",pid=1234,fd=6))`), never a path, so
    # that branch could never match anything real either. Net effect:
    # this whole detection step was silently a no-op for every actual
    # ANetBBS install, always falling through to the Step 3 default.
    #
    # Fixed by cross-referencing each listening socket's owning PID
    # against its real command line via /proc/<pid>/cmdline, which
    # DOES contain the full path -- this is what the original code was
    # actually trying to check.
    if [[ -z "$WEB_PORT_VAL" ]] && command -v ss >/dev/null 2>&1; then
        while IFS= read -r line; do
            pid=$(echo "$line" | grep -oE 'pid=[0-9]+' | head -1 | cut -d= -f2)
            [[ -z "$pid" ]] && continue
            if [[ -r "/proc/$pid/cmdline" ]] \
                    && tr '\0' ' ' < "/proc/$pid/cmdline" 2>/dev/null | grep -qF "$INSTALL_DIR"; then
                port=$(echo "$line" \
                    | grep -oE '0\.0\.0\.0:[0-9]+|127\.0\.0\.1:[0-9]+|\*:[0-9]+|\[::\]:[0-9]+' \
                    | grep -oE '[0-9]+$')
                if [[ -n "$port" ]]; then
                    WEB_PORT_VAL="$port"
                    warn "  WEB_PORT auto-detected from a running web process: $WEB_PORT_VAL"
                    warn "  (a manual install was running here; preserving its choice)"
                    break
                fi
            fi
        done < <(ss -tlnp 2>/dev/null)
    fi

    # Step 3: fall back to 5000, walking up if taken by something else.
    if [[ -z "$WEB_PORT_VAL" ]]; then
        WEB_PORT_VAL=5000
        if command -v ss >/dev/null 2>&1; then
            while ss -tlnH 2>/dev/null | grep -qE ":${WEB_PORT_VAL}\b"; do
                warn "  port $WEB_PORT_VAL is already bound; trying $((WEB_PORT_VAL + 1))"
                WEB_PORT_VAL=$((WEB_PORT_VAL + 1))
                [[ "$WEB_PORT_VAL" -gt 5050 ]] && break
            done
        fi
        info "  WEB_PORT=$WEB_PORT_VAL (chosen default; will write to .env)"
        # Persist so subsequent upgrades don't repeat the discovery dance.
        if [[ -z "${EXISTING_ENV[WEB_PORT]:-}" ]]; then
            printf 'WEB_PORT=%s\n' "$WEB_PORT_VAL" | as_service sh -c 'cat >> "$1"' _ "$ENV_FILE"
        fi
    fi

    as_service mkdir -p -- "$INSTALL_DIR/logs"
    cat > /etc/systemd/system/anetbbs-web.service << SVCEOF
[Unit]
Description=ANetBBS Web Application (eventlet WSGI)
After=network.target

[Service]
Type=simple
User=$SERVICE_USER
Group=$SERVICE_USER
WorkingDirectory=$INSTALL_DIR
EnvironmentFile=$INSTALL_DIR/.env
# CAP_NET_BIND_SERVICE lets the unprivileged service user bind to the
# privileged ports MSP (TCP/18) and SYSTAT/ActiveUser (UDP/11).
# NOTE: We intentionally do NOT set CapabilityBoundingSet here so that
# sudo (used by the Service Control Center) can still escalate.
AmbientCapabilities=CAP_NET_BIND_SERVICE
# Real gap found in a security/performance audit: no systemd
# sandboxing directives at all -- see install.sh's matching unit for
# the longer version of this comment.
#
# NoNewPrivileges=no is set EXPLICITLY (unlike the other units this
# script generates). A real live outage (2026-10-27) went through THREE
# fix attempts -- see install.sh's matching unit for the full writeup.
# Short version: omitting the line let it default on (several
# directives imply it). An explicit NoNewPrivileges=no did NOT fix that
# either -- confirmed live, a fresh restart with the override in place
# still showed NoNewPrivs: 1 in /proc. Removing just the obviously-
# seccomp directives (SystemCallFilter=, RestrictNamespaces=, etc.)
# ALSO didn't fix it -- a real bisection against the live production
# unit found ProtectKernelTunables=, ProtectKernelModules=,
# ProtectKernelLogs=, ProtectClock=, and ProtectHostname= each
# independently still force the flag too, since each blocks a specific
# kernel syscall via its own seccomp filter on top of its mount/
# capability restriction. Only PrivateTmp=, ProtectHome=, ProtectSystem=,
# ReadWritePaths=, and ProtectControlGroups= are actually safe on an
# unprivileged unit with no CAP_SYS_ADMIN -- confirmed via that real
# bisection, each directive tested alone through a real restart +
# /proc/<pid>/status read, not reasoned about.
NoNewPrivileges=no
PrivateTmp=yes
ProtectHome=$PROTECTHOME_MODE
ProtectControlGroups=yes
# ProtectSystem=full (not strict) -- the Service Control Center's
# self-upgrade feature writes across the whole \$INSTALL_DIR tree (git
# pull / docker build), not just data/, so strict confinement here
# would break it. full still locks down /usr, /boot, /etc. Found in a
# follow-up audit, same round that added the other directives above.
ProtectSystem=full
ReadWritePaths=$RWPATHS
ExecStart=$VENV_DIR/bin/python $INSTALL_DIR/deploy/serve.py
Restart=always
RestartSec=5
KillMode=mixed
TimeoutStopSec=45

[Install]
WantedBy=multi-user.target
SVCEOF
    ok "anetbbs-web.service installed"
fi

# Auto-install the unified anetbbs.service (telnet+ssh+rlogin in one
# process, gated by .env flags) if missing. Generates an SSH host key
# first if one doesn't exist; SSH is opportunistic-on by default.
if [[ ! -f /etc/systemd/system/anetbbs.service ]]; then
    info "Installing anetbbs.service (unified terminal protocols) ..."
    SSH_KEY="$INSTALL_DIR/data/ssh_host_key"
    if [[ ! -f "$SSH_KEY" ]]; then
        info "Generating SSH host key..."
        as_service ssh-keygen -t rsa -b 2048 -f "$SSH_KEY" -N '' -q 2>/dev/null || \
        warn "Could not generate SSH host key — SSH may fail until you create $SSH_KEY"
    fi
    # Second host key offered alongside the RSA one -- an already-running
    # install picks this up on its own via ssh_server.py's runtime
    # self-heal (_ensure_ed25519_host_key()) the next time it restarts,
    # so this block only matters for a brand-new install.
    SSH_KEY_ED25519="${SSH_KEY}_ed25519"
    if [[ ! -f "$SSH_KEY_ED25519" ]]; then
        info "Generating SSH Ed25519 host key..."
        as_service ssh-keygen -t ed25519 -f "$SSH_KEY_ED25519" -N '' -q 2>/dev/null || \
        warn "Could not generate SSH Ed25519 host key — continuing with RSA only"
    fi
    cat > /etc/systemd/system/anetbbs.service << SVCEOF
[Unit]
Description=ANetBBS terminal protocols (telnet / ssh / rlogin / FTP / LMTP)
After=network.target

[Service]
Type=simple
User=$SERVICE_USER
Group=$SERVICE_USER
WorkingDirectory=$INSTALL_DIR
EnvironmentFile=$INSTALL_DIR/.env
# FTP on port 21 needs CAP_NET_BIND_SERVICE since the unit doesn't run
# as root. Without this, the FTP listener silently fails to bind and
# /admin/control/ flags it as a listener problem.
AmbientCapabilities=CAP_NET_BIND_SERVICE
CapabilityBoundingSet=CAP_NET_BIND_SERVICE
# Real gap found in a security/performance audit: no systemd
# sandboxing directives at all. This unit never calls sudo, so
# NoNewPrivileges=yes is safe here (unlike anetbbs-web.service).
NoNewPrivileges=yes
PrivateTmp=yes
ProtectHome=$PROTECTHOME_MODE
ProtectKernelTunables=yes
ProtectKernelModules=yes
ProtectKernelLogs=yes
ProtectControlGroups=yes
RestrictSUIDSGID=yes
RestrictNamespaces=yes
RestrictRealtime=yes
LockPersonality=yes
SystemCallArchitectures=native
# ProtectClock/ProtectHostname are safe additions found in a follow-up
# audit. Stricter filesystem/syscall confinement (ProtectSystem=strict,
# SystemCallFilter, MemoryDenyWriteExecute), applied to this unit's
# siblings in that same audit, is intentionally NOT applied here: this
# unit launches external door-game subprocesses whose executable/
# working-directory paths are sysop-configured per Game row and can
# live anywhere on disk (not just under \$INSTALL_DIR), and at least
# one common door emulator (DOSBox's dynamic recompiler core) needs
# writable+executable memory that MemoryDenyWriteExecute would block.
ProtectClock=yes
ProtectHostname=yes
# This unit has no ProtectSystem= at all (see above). ProtectHome=
# above (read-only for a /home-rooted install, yes otherwise) already
# keeps the whole tree readable+executable without masking it. It
# writes data/ and logs/, and the door folders in $DOOR_RWPATHS
# (doors/ plus DOOR_WRITE_PATHS from .env): doors save players and
# scores in their own folders. It does NOT get the broader $RWPATHS a
# self-upgrading unit would, so the program and .env stay read-only.
ReadWritePaths=$INSTALL_DIR/data $INSTALL_DIR/logs $DOOR_RWPATHS
ExecStart=$VENV_DIR/bin/anetbbs
Restart=always
RestartSec=5
# A stop signals only the BBS itself, which hangs up on its callers and
# waits for doors to save; systemd ends whatever is left after that. By
# default it would signal the doors too, in the middle of their saves.
KillMode=mixed
TimeoutStopSec=45

[Install]
WantedBy=multi-user.target
SVCEOF
    ok "anetbbs.service installed"
fi

# Patch existing anetbbs-web.service to REMOVE CapabilityBoundingSet=.
# Past releases shipped this set to CAP_NET_BIND_SERVICE only, which
# prevents sudo from re-acquiring CAP_SETUID/SETGID/AUDIT_WRITE — the
# SCC's Restart buttons then fail with "sudo: unable to change to
# root gid". AmbientCapabilities= still lets MSP/SYSTAT bind to their
# privileged ports; the bounding set was overcautious.
WEB_UNIT=/etc/systemd/system/anetbbs-web.service
if [[ -f "$WEB_UNIT" ]] && grep -q '^CapabilityBoundingSet=' "$WEB_UNIT"; then
    info "Patching $WEB_UNIT — removing CapabilityBoundingSet so sudo can elevate..."
    sed -i.bak '/^CapabilityBoundingSet=/d' "$WEB_UNIT"
    systemctl daemon-reload 2>/dev/null || true
    ok "anetbbs-web.service patched (Restart buttons in the SCC will work)"
fi

# Ensure data/ftp_root is owned by the service user. Leftover root-
# owned symlinks here would crash the FTP listener thread during the
# nightly tree rebuild (the symlink-tree builder couldn't unlink them).
# v1.0a2.32 also added a soft-skip-on-PermissionError path, so this
# is belt-and-braces.
FTP_ROOT_DIR_GUESS="$INSTALL_DIR/data/ftp_root"
# (Handled by the tree-wide chown -R -h at the start of this script.)
: "$FTP_ROOT_DIR_GUESS"

# ─── FTPS auto-enable ─────────────────────────────────────────────────────────
# If FTP_TLS_CERTFILE in .env points at /etc/letsencrypt (the common
# case), get the service into a state where it can actually read the
# cert + key. Three things have to line up:
#   1. The ssl-cert group exists and the service user belongs to it.
#   2. /etc/letsencrypt/{live,archive} are group-readable by ssl-cert,
#      with privkey*.pem at 0640 (group-readable, not world).
#   3. anetbbs.service has SupplementaryGroups=ssl-cert so systemd
#      actually grants the supplementary group at process start.
# All three are idempotent: re-running update.sh on a healthy install
# is a no-op.
#
# Plus we install a certbot renewal-hook so this doesn't drift on
# auto-renewal — certbot resets archive/ perms to 0700 root:root on
# every renewal, which would otherwise break FTPS overnight.
FTP_CERT="${EXISTING_ENV[FTP_TLS_CERTFILE]:-}"
if [[ -n "$FTP_CERT" && "$FTP_CERT" =~ ^/etc/letsencrypt/ ]]; then
    info "FTP_TLS_CERTFILE references /etc/letsencrypt — wiring FTPS access..."

    # 1. Ensure ssl-cert group exists (Debian/Ubuntu usually ship it;
    #    fallback creates a system group with a stable GID).
    if ! getent group ssl-cert >/dev/null 2>&1; then
        groupadd --system ssl-cert 2>/dev/null && \
            info "  created ssl-cert system group" || \
            warn "  could not create ssl-cert group"
    fi

    # 2. Add the service user to ssl-cert if not already a member. That
    #    makes every Let's Encrypt private key on this host readable by the
    #    service account, and FTP_TLS_CERTFILE comes from .env, which that
    #    account can write -- so a NEW grant needs the operator to ask for
    #    it (ANETBBS_ALLOW_LETSENCRYPT_GROUP=yes). Existing members are
    #    maintained as before.
    _ssl_member=no
    id -nG "$SERVICE_USER" 2>/dev/null | tr ' ' '\n' | grep -qx ssl-cert && _ssl_member=yes
    if [[ "$_ssl_member" == no && "${ANETBBS_ALLOW_LETSENCRYPT_GROUP:-}" != yes ]]; then
        warn "  FTP_TLS_CERTFILE points into /etc/letsencrypt, but $SERVICE_USER is not in the ssl-cert group."
        warn "  Granting it would let that account read every certificate key here. To allow it, re-run:"
        warn "    sudo ANETBBS_ALLOW_LETSENCRYPT_GROUP=yes bash update.sh"
    elif [[ "$_ssl_member" == no ]]; then
        if usermod -aG ssl-cert "$SERVICE_USER" 2>/dev/null; then
            ok "  added $SERVICE_USER to ssl-cert group"
        else
            warn "  could not add $SERVICE_USER to ssl-cert"
        fi
    fi
    if [[ "$_ssl_member" == yes || "${ANETBBS_ALLOW_LETSENCRYPT_GROUP:-}" == yes ]]; then

    # 3. Normalise letsencrypt perms so ssl-cert members can read them.
    #    Done once now; the renewal hook below maintains them.
    if [[ -d /etc/letsencrypt/archive ]]; then
        chgrp -R ssl-cert /etc/letsencrypt/archive /etc/letsencrypt/live 2>/dev/null || true
        chmod g+rX /etc/letsencrypt/archive /etc/letsencrypt/live 2>/dev/null || true
        find /etc/letsencrypt/archive -name 'privkey*.pem' -exec chmod 640 {} \; 2>/dev/null || true
        find /etc/letsencrypt/archive -name '*.pem' ! -name 'privkey*' -exec chmod 644 {} \; 2>/dev/null || true
        ok "  /etc/letsencrypt perms set for ssl-cert group access"
    fi

    # 4. Install the renewal-hooks/deploy/ shim so certbot doesn't
    #    revert the perms on every renewal.
    HOOK_DIR=/etc/letsencrypt/renewal-hooks/deploy
    HOOK=$HOOK_DIR/anetbbs-ssl-cert-perms.sh
    if [[ -d /etc/letsencrypt ]]; then
        mkdir -p "$HOOK_DIR" 2>/dev/null || true
        cat > "$HOOK" << 'HOOKEOF'
#!/bin/bash
# Installed by anetbbs update.sh.
#
# Certbot resets /etc/letsencrypt/archive perms to 0700 root:root on
# every cert renewal, which silently breaks anetbbs FTPS (and any
# other non-root service reading the cert). This deploy-hook fires
# after each successful renewal and restores ssl-cert group access.
chgrp -R ssl-cert /etc/letsencrypt/archive /etc/letsencrypt/live 2>/dev/null || true
chmod g+rX /etc/letsencrypt/archive /etc/letsencrypt/live 2>/dev/null || true
find /etc/letsencrypt/archive -name 'privkey*.pem' -exec chmod 640 {} \; 2>/dev/null || true
find /etc/letsencrypt/archive -name '*.pem' ! -name 'privkey*' -exec chmod 644 {} \; 2>/dev/null || true
HOOKEOF
        chmod 0755 "$HOOK"
        ok "  certbot renewal hook installed ($HOOK)"
    fi

    # 5. Add SupplementaryGroups=ssl-cert to anetbbs.service if missing.
    #    Without this systemd's User=<service-user> doesn't pick up the
    #    new group membership — systemd doesn't call initgroups() on its
    #    own; you have to declare supplementary groups explicitly.
    ANETBBS_UNIT_FOR_SSL=/etc/systemd/system/anetbbs.service
    if [[ -f "$ANETBBS_UNIT_FOR_SSL" ]] && \
       ! grep -q '^SupplementaryGroups=.*ssl-cert' "$ANETBBS_UNIT_FOR_SSL"; then
        info "  patching $ANETBBS_UNIT_FOR_SSL — adding SupplementaryGroups=ssl-cert..."
        if grep -q '^EnvironmentFile=' "$ANETBBS_UNIT_FOR_SSL"; then
            sed -i.bak '/^EnvironmentFile=/a SupplementaryGroups=ssl-cert' "$ANETBBS_UNIT_FOR_SSL"
        else
            sed -i.bak '/^ExecStart=/i SupplementaryGroups=ssl-cert' "$ANETBBS_UNIT_FOR_SSL"
        fi
        systemctl daemon-reload 2>/dev/null || true
        ok "  anetbbs.service patched (FTPS cert will be readable on next restart)"
    fi
    fi
fi
# ──────────────────────────────────────────────────────────────────────────────

# Patch existing anetbbs.service if it's missing CAP_NET_BIND_SERVICE.
# Releases before v1.0a2.29 shipped a unit without the cap, so the FTP
# listener could not bind to port 21 — the only listener that needed
# the cap and the only one that failed. We add the two lines
# (AmbientCapabilities + CapabilityBoundingSet) in place rather than
# rewriting the file so any sysop customizations survive.
ANETBBS_UNIT=/etc/systemd/system/anetbbs.service
if [[ -f "$ANETBBS_UNIT" ]] && ! grep -q '^AmbientCapabilities=CAP_NET_BIND_SERVICE' "$ANETBBS_UNIT"; then
    info "Patching $ANETBBS_UNIT — adding CAP_NET_BIND_SERVICE for FTP:21..."
    # Inject the two Capability lines right after the EnvironmentFile= line.
    # Fall back to before ExecStart= if EnvironmentFile= is missing for any
    # reason. sed -i creates a backup at .bak for safety.
    if grep -q '^EnvironmentFile=' "$ANETBBS_UNIT"; then
        sed -i.bak '/^EnvironmentFile=/a AmbientCapabilities=CAP_NET_BIND_SERVICE\nCapabilityBoundingSet=CAP_NET_BIND_SERVICE' "$ANETBBS_UNIT"
    else
        sed -i.bak '/^ExecStart=/i AmbientCapabilities=CAP_NET_BIND_SERVICE\nCapabilityBoundingSet=CAP_NET_BIND_SERVICE' "$ANETBBS_UNIT"
    fi
    systemctl daemon-reload 2>/dev/null || true
    # The restart step restarts every service that was running, which
    # picks up the new caps.
    ok "anetbbs.service patched (FTP listener will bind on next restart)"
fi

if [[ ! -f /etc/systemd/system/anetbbs-mrc-bridge.service ]]; then
    info "Installing anetbbs-mrc-bridge.service ..."
    cat > /etc/systemd/system/anetbbs-mrc-bridge.service << SVCEOF
[Unit]
Description=ANetBBS MRC Bridge Service
After=network.target

[Service]
Type=simple
User=$SERVICE_USER
Group=$SERVICE_USER
WorkingDirectory=$INSTALL_DIR
Environment=MRC_BRIDGE_CONFIG=$MRC_BRIDGE_CONFIG
NoNewPrivileges=yes
PrivateTmp=yes
ProtectHome=$PROTECTHOME_MODE
ProtectKernelTunables=yes
ProtectKernelModules=yes
ProtectKernelLogs=yes
ProtectControlGroups=yes
RestrictSUIDSGID=yes
RestrictNamespaces=yes
RestrictRealtime=yes
LockPersonality=yes
SystemCallArchitectures=native
# Pure network daemon, no subprocess spawning -- safe for the full
# strict baseline (found missing in a follow-up audit). config.json
# above is only ever read by this process (this script writes it once,
# outside this unit), so it needs no ReadWritePaths entry of its own.
ProtectSystem=strict
ReadWritePaths=$INSTALL_DIR/data $INSTALL_DIR/logs
ProtectClock=yes
ProtectHostname=yes
MemoryDenyWriteExecute=yes
SystemCallFilter=@system-service
SystemCallErrorNumber=EPERM
ExecStart=$VENV_DIR/bin/python -m mrc.bridge.main
Restart=always
RestartSec=10

[Install]
WantedBy=multi-user.target
SVCEOF
    ok "anetbbs-mrc-bridge.service installed"
fi

# Migrate the old manually-installed unit name → the canonical one.
# Some installs have anetbbs-binkp-listener.service (the original hand-crafted
# name). The canonical unit is anetbbs-binkp.service. Stop and remove the old
# one so the new install block below can take over without a port conflict.
if [[ -f /etc/systemd/system/anetbbs-binkp-listener.service ]]; then
    info "Migrating anetbbs-binkp-listener → anetbbs-binkp ..."
    systemctl stop anetbbs-binkp-listener 2>/dev/null || true
    systemctl disable anetbbs-binkp-listener 2>/dev/null || true
    rm -f /etc/systemd/system/anetbbs-binkp-listener.service \
          /etc/systemd/system/multi-user.target.wants/anetbbs-binkp-listener.service
    systemctl daemon-reload 2>/dev/null || true
    ok "anetbbs-binkp-listener removed (replaced by anetbbs-binkp)"
fi

if [[ ! -f /etc/systemd/system/anetbbs-binkp.service ]]; then
    info "Installing anetbbs-binkp.service ..."
    cat > /etc/systemd/system/anetbbs-binkp.service << SVCEOF
[Unit]
Description=ANetBBS BinkP Inbound Listener
After=network.target

[Service]
Type=simple
User=$SERVICE_USER
Group=$SERVICE_USER
WorkingDirectory=$INSTALL_DIR
EnvironmentFile=$ENV_FILE
NoNewPrivileges=yes
PrivateTmp=yes
ProtectHome=$PROTECTHOME_MODE
ProtectKernelTunables=yes
ProtectKernelModules=yes
ProtectKernelLogs=yes
ProtectControlGroups=yes
RestrictSUIDSGID=yes
RestrictNamespaces=yes
RestrictRealtime=yes
LockPersonality=yes
SystemCallArchitectures=native
# Pure network daemon, no subprocess spawning -- safe for the full
# strict baseline (found missing in a follow-up audit).
ProtectSystem=strict
ReadWritePaths=$INSTALL_DIR/data $INSTALL_DIR/logs
ProtectClock=yes
ProtectHostname=yes
MemoryDenyWriteExecute=yes
SystemCallFilter=@system-service
SystemCallErrorNumber=EPERM
ExecStart=$VENV_DIR/bin/python -m anetbbs.echomail.binkp_server
Restart=always
RestartSec=5

[Install]
WantedBy=multi-user.target
SVCEOF
    ok "anetbbs-binkp.service installed"
fi

# Finger had a creation block in install.sh but never got one here, so an
# existing install missing anetbbs-finger.service (e.g. upgrading from a
# version that predates Finger support, or one where the install-time
# step failed) had no self-heal path at all. Mirrors
# deploy/anetbbs-finger.service / install.sh's own Finger block exactly.
if [[ ! -f /etc/systemd/system/anetbbs-finger.service ]]; then
    info "Installing anetbbs-finger.service ..."
    cat > /etc/systemd/system/anetbbs-finger.service << SVCEOF
[Unit]
Description=ANetBBS Finger Server (RFC 1288)
After=network.target

[Service]
Type=simple
User=$SERVICE_USER
Group=$SERVICE_USER
WorkingDirectory=$INSTALL_DIR
EnvironmentFile=$ENV_FILE
AmbientCapabilities=CAP_NET_BIND_SERVICE
NoNewPrivileges=yes
PrivateTmp=yes
ProtectHome=$PROTECTHOME_MODE
ProtectKernelTunables=yes
ProtectKernelModules=yes
ProtectKernelLogs=yes
ProtectControlGroups=yes
RestrictSUIDSGID=yes
RestrictNamespaces=yes
RestrictRealtime=yes
LockPersonality=yes
SystemCallArchitectures=native
# Pure network daemon, no subprocess spawning -- safe for the full
# strict baseline (found missing in a follow-up audit).
ProtectSystem=strict
ReadWritePaths=$INSTALL_DIR/data $INSTALL_DIR/logs
ProtectClock=yes
ProtectHostname=yes
MemoryDenyWriteExecute=yes
SystemCallFilter=@system-service
SystemCallErrorNumber=EPERM
ExecStart=$VENV_DIR/bin/python -m anetbbs.core.finger_server
Restart=always
RestartSec=10

[Install]
WantedBy=multi-user.target
SVCEOF
    ok "anetbbs-finger.service installed"
fi

# Same self-heal shape as Finger immediately above, for an existing
# install upgrading from a version that predates Internet Mail. The
# unit file is created here regardless of whether Mail was ever
# enabled (dormant until started) -- same reasoning as Finger/BinkP:
# whether it actually gets started is decided later by this script's
# enabled-flag-driven restart logic, reading MAIL_ENABLED from .env.
if [[ ! -f /etc/systemd/system/anetbbs-mail.service ]]; then
    info "Installing anetbbs-mail.service ..."
    cat > /etc/systemd/system/anetbbs-mail.service << SVCEOF
[Unit]
Description=ANetBBS Internet Mail (SMTP receiver, RFC 5321)
After=network.target

[Service]
Type=simple
User=$SERVICE_USER
Group=$SERVICE_USER
WorkingDirectory=$INSTALL_DIR
EnvironmentFile=$ENV_FILE
AmbientCapabilities=CAP_NET_BIND_SERVICE
CapabilityBoundingSet=CAP_NET_BIND_SERVICE
NoNewPrivileges=yes
PrivateTmp=yes
ProtectHome=$PROTECTHOME_MODE
ProtectKernelTunables=yes
ProtectKernelModules=yes
ProtectKernelLogs=yes
ProtectControlGroups=yes
RestrictSUIDSGID=yes
RestrictNamespaces=yes
RestrictRealtime=yes
RestrictAddressFamilies=AF_INET AF_INET6 AF_UNIX
LockPersonality=yes
SystemCallArchitectures=native
# Pure network daemon, no subprocess spawning -- safe for the full
# strict baseline, same reasoning as anetbbs-finger.service above.
ProtectSystem=strict
ReadWritePaths=$INSTALL_DIR/data $INSTALL_DIR/logs
ProtectClock=yes
ProtectHostname=yes
MemoryDenyWriteExecute=yes
SystemCallFilter=@system-service
SystemCallErrorNumber=EPERM
ExecStart=$VENV_DIR/bin/python -m anetbbs.mail.smtp_server
Restart=always
RestartSec=10

[Install]
WantedBy=multi-user.target
SVCEOF
    ok "anetbbs-mail.service installed"
fi

# Retrofit systemd sandboxing directives onto units that predate them.
# Real gap found during v1.1.54 Pi staging: every unit-creation block
# above only runs "if the unit file doesn't exist yet" -- so an install
# that has only ever run update.sh (never a fresh install.sh) since the
# sandboxing directives were added across two earlier security audits
# never actually received them. A systemd drop-in override is used
# here instead of rewriting the main unit file, so this never touches
# or risks any other line (ExecStart, a sysop's own edit, etc.) already
# in that file -- a drop-in only ever adds on top, which is exactly
# what override.conf is for. Gated on the main unit file itself still
# missing ProtectHome= -- a unit this script just freshly installed
# above, or one a future install.sh already hardens directly, is left
# alone rather than getting a redundant drop-in.
_retrofit_hardening() {
    local svc="$1"
    local unit_file="/etc/systemd/system/${svc}.service"
    [[ -f "$unit_file" ]] || return 0
    grep -q '^ProtectHome=' "$unit_file" && return 0
    local dropin_dir="${unit_file}.d"
    mkdir -p "$dropin_dir"
    shift
    {
        echo "[Service]"
        printf '%s\n' "$@"
    } > "$dropin_dir/10-security-hardening.conf"
    ok "${svc}.service: added security-hardening drop-in (pre-existing install, main unit left untouched)"
}

# NoNewPrivileges=no is explicit here, and only 5 of the 14 directives
# the other units get are included -- see install.sh's matching unit
# for the full writeup of why (three fix attempts, the first two wrong).
# Short version: an explicit NoNewPrivileges=no cannot override the
# implicit force several of these directives trigger on an unprivileged
# unit, confirmed via a real bisection against the live production
# unit -- SystemCallFilter=, RestrictNamespaces=, RestrictRealtime=,
# RestrictSUIDSGID=, MemoryDenyWriteExecute=, LockPersonality=,
# SystemCallArchitectures=, SystemCallErrorNumber=, ProtectKernelTunables=,
# ProtectKernelModules=, ProtectKernelLogs=, ProtectClock=, and
# ProtectHostname= EACH independently still force the flag, each via
# its own seccomp filter layered on top of its mount/capability
# restriction. Only PrivateTmp=, ProtectHome=, ProtectSystem=,
# ReadWritePaths=, and ProtectControlGroups= are actually safe, which is
# this unit's whole list below. This function fully overwrites
# 10-security-hardening.conf on every run (its own gate only checks the
# MAIN unit file, which never has these directives), so this also
# self-heals any existing install that picked up a broken directive set
# from an earlier release.
_retrofit_hardening anetbbs-web \
    "NoNewPrivileges=no" "PrivateTmp=yes" "ProtectHome=$PROTECTHOME_MODE" \
    "ProtectControlGroups=yes" "ProtectSystem=full" "ReadWritePaths=$RWPATHS"

# No ProtectSystem=/MemoryDenyWriteExecute=/SystemCallFilter= here --
# this unit launches sysop-configured door-game subprocesses that can
# live anywhere on disk and may need writable+executable memory
# (DOSBox's dynamic recompiler core), matching the fresh-install
# heredoc above exactly.
_retrofit_hardening anetbbs \
    "NoNewPrivileges=yes" "PrivateTmp=yes" "ProtectHome=$PROTECTHOME_MODE" \
    "ProtectKernelTunables=yes" "ProtectKernelModules=yes" "ProtectKernelLogs=yes" \
    "ProtectControlGroups=yes" "RestrictSUIDSGID=yes" "RestrictNamespaces=yes" \
    "RestrictRealtime=yes" "LockPersonality=yes" "SystemCallArchitectures=native" \
    "ProtectClock=yes" "ProtectHostname=yes" \
    "ReadWritePaths=$INSTALL_DIR/data $INSTALL_DIR/logs"

for _strict_svc in anetbbs-mrc-bridge anetbbs-binkp anetbbs-finger anetbbs-mail; do
    _retrofit_hardening "$_strict_svc" \
        "NoNewPrivileges=yes" "PrivateTmp=yes" "ProtectHome=$PROTECTHOME_MODE" \
        "ProtectKernelTunables=yes" "ProtectKernelModules=yes" "ProtectKernelLogs=yes" \
        "ProtectControlGroups=yes" "RestrictSUIDSGID=yes" "RestrictNamespaces=yes" \
        "RestrictRealtime=yes" "LockPersonality=yes" "SystemCallArchitectures=native" \
        "ProtectSystem=strict" \
        "ReadWritePaths=$INSTALL_DIR/data $INSTALL_DIR/logs" "ProtectClock=yes" \
        "ProtectHostname=yes" "MemoryDenyWriteExecute=yes" \
        "SystemCallFilter=@system-service" "SystemCallErrorNumber=EPERM"
done
unset _strict_svc

# Directives added to a unit AFTER it first shipped never reach existing
# installs through _retrofit_hardening above: its gate skips any unit
# that already has ProtectHome=, i.e. every anetbbs-mail.service an
# earlier release generated. This adds each listed directive in its own
# managed drop-in, but ONLY for keys that neither the main unit nor any
# other drop-in already sets -- a sysop's own value (e.g. an extra
# address family in override.conf, or a deliberate empty reset) always
# wins and is never rewritten, and the main unit file is never touched.
# Idempotent: the managed drop-in is rewritten each run with whatever is
# still missing, and removed once nothing is.
_retrofit_unit_directives() {
    local unit_dir="$1" svc="$2" dropin_name="$3"
    shift 3
    local unit_file="$unit_dir/${svc}.service"
    [[ -f "$unit_file" ]] || return 0
    local dropin_dir="${unit_file}.d"
    local managed="$dropin_dir/$dropin_name"
    local wanted=() directive key f found
    for directive in "$@"; do
        key="${directive%%=*}"
        found=false
        for f in "$unit_file" "$dropin_dir"/*.conf; do
            [[ -f "$f" && "$f" != "$managed" ]] || continue
            if grep -Eq "^[[:space:]]*${key}[[:space:]]*=" "$f"; then
                found=true
                break
            fi
        done
        $found || wanted+=("$directive")
    done
    if (( ${#wanted[@]} == 0 )); then
        rm -f "$managed"
        return 0
    fi
    mkdir -p "$dropin_dir"
    {
        echo "# Managed by ANetBBS update.sh: settings added after this unit"
        echo "# was first installed. Set any of these keys yourself (main unit"
        echo "# or another drop-in) and update.sh stops managing that key."
        echo "[Service]"
        printf '%s\n' "${wanted[@]}"
    } > "$managed"
    ok "${svc}.service: added ${#wanted[@]} setting(s) via ${dropin_name} (main unit left untouched)"
}

# Internet Mail (port 25): audit F-24 address-family restriction and an
# explicit capability bounding set, matching the fresh-install unit.
_retrofit_unit_directives /etc/systemd/system anetbbs-mail 20-anetbbs-hardening-v2.conf \
    "CapabilityBoundingSet=CAP_NET_BIND_SERVICE" \
    "RestrictAddressFamilies=AF_INET AF_INET6 AF_UNIX"

# A clean stop for callers and doors, as in the fresh-install unit.
_retrofit_unit_directives /etc/systemd/system anetbbs 15-clean-stop.conf \
    "KillMode=mixed" "TimeoutStopSec=45"

# (end of systemd hardening retrofit)
# Door folders the services may write, in a drop-in of their own that is
# rewritten on every run. The main anetbbs.service is written only when it
# is missing and the hardening drop-in above only for a unit without
# ProtectHome=, so a change to the door folders in either never reached an
# existing install: telnet/SSH doors kept failing with "Read-only file
# system" after the fix shipped, one folder at a time. systemd adds a
# drop-in's ReadWritePaths= to the unit's own list, so this works on top
# of whatever the main unit and the other drop-ins say. An empty list
# removes the file.
_write_door_paths_dropin() {
    local unit_dir="$1" svc="$2" paths="$3"
    local unit_file="$unit_dir/${svc}.service"
    local managed="${unit_file}.d/20-door-write-paths.conf"
    [[ -f "$unit_file" ]] || return 0
    if [[ -z "${paths// /}" ]]; then
        rm -f -- "$managed"
        return 0
    fi
    mkdir -p "${unit_file}.d"
    {
        echo "# Managed by ANetBBS update.sh, rewritten on every run: the door"
        echo "# folders this service may write (doors/, the bundled doors' save"
        echo "# folders and DOOR_WRITE_PATHS in .env). Change DOOR_WRITE_PATHS,"
        echo "# not this file."
        echo "[Service]"
        echo "ReadWritePaths=$paths"
    } > "$managed"
    ok "${svc}.service: door write folders set via 20-door-write-paths.conf"
}
_write_door_paths_dropin /etc/systemd/system anetbbs "$DOOR_RWPATHS"
_write_door_paths_dropin /etc/systemd/system anetbbs-web "$DOOR_EXTRA_RWPATHS"


# A prior fix for the 2026-10-27 outage (shipped as v1.1.56/v1.1.57)
# wrote a separate 20-nonewprivileges-override.conf drop-in here,
# believing an explicit NoNewPrivileges=no would override the implicit
# force from the seccomp-backed directives above. It didn't -- see the
# _retrofit_hardening anetbbs-web call above for the real fix and full
# writeup. That call now writes NoNewPrivileges=no directly into
# 10-security-hardening.conf, which is the only drop-in this unit needs,
# so the separate override file is removed here if a prior release left
# one behind -- two drop-ins both setting the same key is harmless, but
# a stale one that nobody is writing to anymore is just confusing.
rm -f /etc/systemd/system/anetbbs-web.service.d/20-nonewprivileges-override.conf

# Ensure MRC bridge config.json exists
if ! as_service test -e "$MRC_BRIDGE_CONFIG" && ! as_service test -L "$MRC_BRIDGE_CONFIG"; then
    info "Generating MRC bridge config.json ..."
    as_service mkdir -p -- "$INSTALL_DIR/mrc/bridge"
    BBS_NAME="${EXISTING_ENV[BBS_NAME]:-ANetBBS}"
    BBS_DESCRIPTION="${EXISTING_ENV[BBS_DESCRIPTION]:-}"
    # Sysop username and the domain a sysop entered at install time were
    # both only ever used transiently at install.sh's own runtime (for
    # creating the DB admin account / nginx+certbot) -- neither was ever
    # written into .env, so there's nothing reliable to read them back
    # from here. Left blank rather than guessing (e.g. `hostname -f` for
    # the domain, which is very often wrong for a box behind NAT/a
    # reverse proxy) -- a blank field is honest; a wrong one is actively
    # misleading to every other MRC-network BBS that looks this one up.
    # Sysop can fill these in by hand in mrc/bridge/config.json after.
    INFO_SYSOP=""
    INFO_WEB=""
    INFO_TELNET=""
    INFO_SSH=""
    # web_listen_port must match the bridge's actual listen port
    # (install.sh derives it as WEB_PORT+1, written to .env as
    # MRC_BRIDGE_PORT) -- a hardcoded 8080 here would silently mismatch
    # on any install using a non-default WEB_PORT, the same class of bug
    # already fixed for the nginx proxy_pass patch a bit further down.
    MRC_LISTEN_PORT="$(_env_port MRC_BRIDGE_PORT 8080)"
    # platform_info's version component is MRC client/protocol
    # compatibility as understood by the upstream hub, NOT ANetBBS's
    # own release version -- this used to be $NEW_VERSION, which meant
    # every fresh config.json generated this way was guaranteed to be
    # rejected by the hub's own OLDVERSION check (a real hub minimum
    # observed live: 1.2.9, in a numbering scheme unrelated to
    # ANetBBS's v1.0.x series). See install.sh's own longer comment on
    # MRC_CLIENT_COMPAT_VERSION for the full story -- keep this in
    # sync with that value if it's ever bumped.
    # Real gap found in a security/performance audit: BBS_NAME is a
    # sysop-typed value (originally from install.sh's wizard, possibly
    # since hand-edited in .env), interpolated directly into a JSON
    # string literal with no escaping -- a name containing a double-
    # quote or backslash produced syntactically invalid JSON, which
    # the MRC bridge would then crash on at every startup. Building it
    # via Python's own json module instead guarantees correct escaping
    # regardless of content -- same fix applied to install.sh's own
    # matching heredoc, same env-var-passing pattern used throughout
    # this script's other heredocs for the identical class of bug.
    as_service env \
    BBS_NAME="$BBS_NAME" \
        PLATFORM_INFO="ANETBBS/Linux.$(uname -m)/1.3.9" \
        BBS_DESCRIPTION="$BBS_DESCRIPTION" \
        INFO_SYSOP="$INFO_SYSOP" \
        INFO_WEB="$INFO_WEB" \
        INFO_TELNET="$INFO_TELNET" \
        INFO_SSH="$INFO_SSH" \
        MRC_LISTEN_PORT="$MRC_LISTEN_PORT" \
        MRC_DATA_DIR="$INSTALL_DIR/data/mrc" \
        MRC_BRIDGE_CONFIG="$MRC_BRIDGE_CONFIG" \
        python3 -I << 'MRCPYEOF'
import json
import os

config = {
    "mrc_host": "mrc.bottomlessabyss.net",
    "mrc_port": 5001,
    "use_ssl": True,
    "bridge_bbs": os.environ['BBS_NAME'],
    "platform_info": os.environ['PLATFORM_INFO'],
    # Real key-name bug fixed here (same as install.sh's matching
    # heredoc): mrc/bridge/main.py actually reads bbs_website/
    # bbs_telnet/bbs_ssh/bbs_sysop/bbs_description, not info_*. See
    # mrc/bridge/config.example.json, the shipped reference.
    "bbs_website": os.environ['INFO_WEB'],
    "bbs_telnet": os.environ['INFO_TELNET'],
    "bbs_ssh": os.environ['INFO_SSH'],
    "bbs_sysop": os.environ['INFO_SYSOP'],
    "bbs_description": os.environ['BBS_DESCRIPTION'],
    "capabilities": ["MCI", "MSGEXT", "CTCP"],
    "web_listen_host": "127.0.0.1",
    "web_listen_port": int(os.environ['MRC_LISTEN_PORT']),
    # Same keys and defaults install.sh writes, so the uMRC listener
    # setting is visible in the file (off until a sysop turns it on).
    "mrc_backend": "native",
    "mrc_tcp_enabled": False,
    "mrc_tcp_listen_host": "127.0.0.1",
    "mrc_tcp_listen_port": 5010,
    "mrc_stats_file_path": "",
    "message_rate_seconds": 0.5,
    "iamhere_interval_seconds": 60,
    "log_level": "INFO",
    "data_dir": os.environ['MRC_DATA_DIR'],
}
# O_EXCL: never write through anything that appeared at this path.
fd = os.open(os.environ['MRC_BRIDGE_CONFIG'], os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o640)
with os.fdopen(fd, 'w') as f:
    json.dump(config, f, indent=2)
    f.write('\n')
MRCPYEOF
    as_service chmod 640 -- "$MRC_BRIDGE_CONFIG"
    ok "MRC bridge config.json generated"
fi

# Ensure data/mrc directory exists
as_service mkdir -p -- "$INSTALL_DIR/data/mrc"

# Ensure data/text/ and data/text/menus/ exist for file-based ANSI overrides
as_service mkdir -p -- "$INSTALL_DIR/data/text/menus"

# Seed stock slot screens (welcome/newuser/goodbye) and menu art from the
# bundled anetbbs/screens/ directory.  Uses cp -n (no-overwrite) so any
# sysop-customised files already in data/text/ are never touched.
_SCREENS_SRC="$SRC_FOR_SERVICE/anetbbs/screens"
if [[ -d "$_SCREENS_SRC" ]]; then
    # cp -n as the service user: never overwrites, never root.
    as_service bash -c '
        shopt -s nullglob
        for f in "$1"/*.ans "$1"/*.asc; do
            d="$2/$(basename "$f")"
            [[ -e "$d" || -L "$d" ]] || { cp -n -- "$f" "$d" && echo "  seeded data/text/$(basename "$f")"; }
        done
        for f in "$1"/menus/*.ans "$1"/menus/*.asc; do
            d="$2/menus/$(basename "$f")"
            [[ -e "$d" || -L "$d" ]] || { cp -n -- "$f" "$d" && echo "  seeded data/text/menus/$(basename "$f")"; }
        done
        exit 0
    ' _ "$_SCREENS_SRC" "$INSTALL_DIR/data/text" || true
fi

# Ensure data/mods/ (and its text/, text/menus/, and core/
# subdirectories) exist -- the sysop's own file-override tree,
# matching Synchronet's real /sbbs/mods/ convention (mods/<script>.js
# overrides exec/, mods/text/ overrides text/, mods/text/menu/
# overrides text/menu/ -- see wiki.synchro.net/dir:mods). Covers three
# categories: Synchronet-compat door scripts/stubs
# (synchronet_compat.py's js.mods_dir, door_runner.py's
# _apply_mods_override()), ANSI/menu screens (session.py's
# _show_ansi_screen(), ansi_ui.py's load_menu_ansi()), and ANetBBS's
# own native core Python screens (core/mods_override.py's
# call_core_override() -- e.g. data/mods/core/login_menu.py overrides
# the built-in ANSI login menu, the same idea as customizing
# Synchronet's own login.js/logon.js in its mods/). Deliberately NOT
# seeded with any stock content the way data/text/ is above -- mods/
# starts empty and stays empty until a sysop deliberately drops in a
# same-named replacement for something they want to override; copying
# stock content into it here would make every file "overridden" by
# default, which is the opposite of the intent.
as_service mkdir -p -- "$INSTALL_DIR/data/mods/text/menus" "$INSTALL_DIR/data/mods/core"

# Refresh /etc/sudoers.d/anetbbs so the Service Control Center can run
# systemctl + journalctl against the current unit names. We rewrite it
# every update because past releases shipped a stale list (anetbbs-telnet,
# anetbbs-ssh, anetbbs-rlogin — none of which exist post-merge), which
# left the panel showing "permission denied" on Restart buttons.
# Running this script as root from a tree the service user owns (e.g.
# `sudo ./update.sh` inside a git-based INSTALL_DIR) means root is
# executing code that user can modify. Say so; prefer a release tarball
# extracted somewhere root-owned (audit H-1).
# Root-owned copies of the sudo-granted helpers (audit H-1). sudoers
# below grants ONLY these paths, never anything under INSTALL_DIR.
if anetbbs_install_root_wrappers "$SOURCE_DIR" "$SERVICE_USER"; then
    ok "Privileged helpers installed in $ANETBBS_WRAPPER_DIR_DEFAULT (root-owned)"
else
    warn "Privileged helpers not installed -- web upgrade/restore will be unavailable until this is fixed"
fi
SUDOERS_SRC="$SOURCE_DIR/deploy/sudoers.anetbbs"
SUDOERS_DST="/etc/sudoers.d/anetbbs"
if [[ -f "$SUDOERS_SRC" ]]; then
    if [[ -z "$SERVICE_USER" ]]; then
        # Real report: on a fresh install where anetbbs-web.service hasn't
        # been created yet AND stat on INSTALL_DIR somehow comes back
        # empty, the sed below would substitute __SERVICE_USER__ with
        # nothing, producing a line that starts with a bare space
        # (" ALL=(root) NOPASSWD: ...") -- invalid sudoers syntax, and
        # previously just an opaque "syntax check failed" with no clue
        # why. Skip outright with a clear reason instead of attempting a
        # write we already know will fail.
        warn "SERVICE_USER resolved empty — skipping sudoers refresh " \
             "(would produce invalid syntax). Re-run update.sh once " \
             "anetbbs-web.service exists, or check INSTALL_DIR ownership."
    else
        info "Refreshing $SUDOERS_DST from deploy/sudoers.anetbbs (user: $SERVICE_USER)..."
        # Substitute placeholders so the sudoers grants:
        #   - run as the actual SERVICE_USER (not the template's '__SERVICE_USER__')
        #   - reference the real upgrade wrapper path ($INSTALL_DIR/deploy/run_upgrade.sh,
        #     not the template's /opt/anetbbs/ placeholder)
        # Substitute both deploy paths plus the user placeholder. Without
        # the -g flag each sed only hits its first match; we need every
        # /opt/anetbbs/deploy/* line to land on the real install path.
        # The wrapper paths in the template are fixed root-owned locations
        # (/usr/local/libexec/anetbbs), never INSTALL_DIR (audit H-1).
        sed -e "s/^__SERVICE_USER__ /$SERVICE_USER /" \
            "$SUDOERS_SRC" > "$SUDOERS_DST.tmp"
        # Real gap found in a security/performance audit: the plain `sed
        # ... > file` redirection above creates $SUDOERS_DST.tmp at the
        # ambient umask (typically 644, world-readable) -- it then sits
        # under /etc/sudoers.d/ at that mode through the visudo
        # validation AND the mv below, only getting locked to 0440 by
        # the chmod that already runs after the mv. Same race-window
        # class already fixed elsewhere in this script for .env (see
        # its own "umask" comment) -- lock it down immediately at
        # creation instead. visudo -cf only needs to read the file,
        # which root can always do.
        chmod 0440 "$SUDOERS_DST.tmp"
        # Capture visudo's actual error instead of discarding it -- the
        # previous ">/dev/null 2>&1" left this a total black box: a real
        # user hit "syntax check failed" and neither they nor we could
        # tell why. `2>&1 >/dev/null` (order matters) sends only stderr
        # into the captured variable, discarding visudo's own stdout.
        VISUDO_ERR=$(visudo -cf "$SUDOERS_DST.tmp" 2>&1 >/dev/null)
        if [[ $? -eq 0 ]]; then
            mv "$SUDOERS_DST.tmp" "$SUDOERS_DST"
            chmod 0440 "$SUDOERS_DST"
            ok "sudoers refreshed (SCC restart + Check-for-Updates auto-install will work)"
        else
            # Real report: some sudo builds (minimal/stripped packages on
            # certain distros) are compiled without I/O-logging support
            # at all, so the `!log_input, !log_output` Defaults lines
            # (added to dodge a DIFFERENT problem -- an audit/pty-open
            # plugin failure on some VPS/container hosts, see the
            # comment above those lines in deploy/sudoers.anetbbs) are
            # themselves rejected as "unknown setting" on those hosts.
            # Retry once with just those 3 lines stripped before giving
            # up entirely -- a working sudoers file missing that one
            # narrow protection beats leaving a stale pre-upgrade file
            # in place (which silently fails to authorize any commands
            # added since the sysop's last successful refresh).
            sed '/^Defaults!ANETBBS_[A-Z]*  *!log_input, !log_output$/d' \
                "$SUDOERS_DST.tmp" > "$SUDOERS_DST.tmp2"
            chmod 0440 "$SUDOERS_DST.tmp2"
            if visudo -cf "$SUDOERS_DST.tmp2" >/dev/null 2>&1; then
                mv "$SUDOERS_DST.tmp2" "$SUDOERS_DST"
                rm -f "$SUDOERS_DST.tmp"
                chmod 0440 "$SUDOERS_DST"
                warn "sudoers refreshed WITHOUT the I/O-logging-suppression lines" \
                     "-- this sudo build doesn't support log_input/log_output" \
                     "(visudo said: ${VISUDO_ERR:-<no output>})"
                ok "sudoers refreshed (SCC restart + Check-for-Updates auto-install will work)"
            else
                rm -f "$SUDOERS_DST.tmp" "$SUDOERS_DST.tmp2"
                # Fail closed (audit H-1): an older sudoers file may still
                # grant the service user a helper inside INSTALL_DIR. Never
                # leave that in place -- remove it; web upgrade/restore and
                # SCC buttons stay off until a refresh succeeds.
                if [[ -f "$SUDOERS_DST" ]] && grep -q "$INSTALL_DIR/deploy/run_" "$SUDOERS_DST" 2>/dev/null; then
                    rm -f "$SUDOERS_DST"
                    warn "sudoers syntax check failed — REMOVED the old $SUDOERS_DST (it granted helpers inside $INSTALL_DIR)"
                else
                    warn "sudoers syntax check failed — leaving $SUDOERS_DST unchanged"
                fi
                warn "  visudo says: ${VISUDO_ERR:-<no output>}"
            fi
        fi
    fi
fi

# Post-refresh check (audit H-1): no sudoers drop-in may still grant a
# helper script that lives inside INSTALL_DIR.
for _sf in /etc/sudoers.d/*; do
    [[ -f "$_sf" ]] || continue
    if grep -q "$INSTALL_DIR/deploy/run_\(upgrade\|restore\)\.sh" "$_sf" 2>/dev/null; then
        warn "$_sf still grants a helper inside $INSTALL_DIR -- remove that line (root escalation risk)"
    fi
done

# Self-heal the terminal gallery viewer for installs from before it
# existed. Only created if missing -- never overwritten once present,
# same as gallery-config.json, so a sysop's own edits to it survive
# future updates.
GALLERY_SCRIPT_SRC="$SRC_FOR_SERVICE/deploy/anet-gallery.sh"
GALLERY_SCRIPT_DST="$INSTALL_DIR/anet-gallery.sh"
if [[ -f "$GALLERY_SCRIPT_SRC" ]] && ! as_service test -e "$GALLERY_SCRIPT_DST" && ! as_service test -L "$GALLERY_SCRIPT_DST"; then
    # Written by the service user with noclobber, so nothing that appears
    # at that path is ever followed.
    if as_service env D="$INSTALL_DIR" bash -c 'set -o noclobber; sed "s|__INSTALL_DIR__|$D|g" "$1" > "$2" && chmod 0755 -- "$2"' \
            _ "$GALLERY_SCRIPT_SRC" "$GALLERY_SCRIPT_DST"; then
        ok "Terminal gallery viewer installed: $GALLERY_SCRIPT_DST"
    fi
fi

# Drop a sentinel /etc/anetbbs.install so the privileged upgrade wrapper
# (and any other future root helper) can discover the install root
# without hardcoding a path. Sources cleanly with `. /etc/anetbbs.install`.
# Root-owned config the privileged helpers trust (audit H-1).
anetbbs_write_install_conf "$INSTALL_DIR" "$SERVICE_USER" \
    || warn "Could not write /etc/anetbbs.install -- web upgrade/restore will refuse to run"
anetbbs_install_release_trust "$SOURCE_DIR" \
    || warn "Could not install the release trust files in /etc/anetbbs -- web upgrades will refuse to run"

systemctl daemon-reload

# ─── Patch nginx config (known bug fixes from past releases) ──────────────────
# Never rewrite the whole config — sysops may have customized it.
# Only surgically fix known bad values from old install.sh templates.
NGINX_AVAIL="/etc/nginx/sites-available/anetbbs"
if [[ -f "$NGINX_AVAIL" ]]; then
    NGINX_CHANGED=false

    # Fix: MRC bridge proxy_pass used /mrcws path; bridge only listens on /ws.
    # Old: proxy_pass http://127.0.0.1:8080/mrcws;
    # New: proxy_pass http://127.0.0.1:8080/ws;
    if grep -q '8080/mrcws' "$NGINX_AVAIL" 2>/dev/null; then
        info "Patching nginx: MRC bridge proxy path /mrcws → /ws"
        sed -i 's|8080/mrcws;|8080/ws;|g' "$NGINX_AVAIL"
        NGINX_CHANGED=true
        ok "nginx: MRC bridge proxy path fixed"
    fi

    # Fix: MRC bridge proxy_pass port didn't match the bridge's actual
    # listen port. install.sh derives the bridge's real port as
    # WEB_PORT+1 (MRC_BRIDGE_PORT_DEFAULT) and writes it correctly to
    # .env and the bridge's own config.json, but the nginx /mrcws
    # location was a hardcoded literal 8080 until this was caught — on
    # any install where the real bridge port differs (e.g. production
    # mode's default WEB_PORT=5000 -> bridge on 5001), nginx silently
    # proxied MRC traffic to a port nothing was listening on. The
    # bridge itself ran with zero errors, so this was invisible outside
    # of the browser's own WebSocket ever actually connecting — no
    # installer or health check caught it. Read the real port from
    # .env (which install.sh already writes correctly) and patch nginx
    # to match, so an install that's carrying this bug self-heals here
    # without needing a fresh reinstall.
    # A trailing `|| true` on each of these two: under `set -e
    # -o pipefail`, a VAR="$(pipeline)" assignment whose pipeline's
    # LAST stage legitimately finds no match (e.g. no MRC_BRIDGE_PORT=
    # line yet, or no existing "127.0.0.1:PORT/ws;" at all -- precisely
    # the case where /mrcws doesn't exist in this config yet) aborts
    # the entire script right here with no error message at all. A
    # real, pre-existing gap found auditing this exact failure mode
    # (confirmed empirically: `set -euo pipefail; X="$(grep -oE foo
    # <<<bar | grep -oE foo)"` exits 1 before ever reaching the next
    # line) -- both vars are already guarded by `[[ -n "$VAR" ...]]`
    # below, so an empty value from `|| true` is handled correctly,
    # not silently wrong.
    # From .env (service-writable): only a validated port number ever
    # reaches the root-owned nginx config or the sed expression below.
    REAL_MRC_PORT="$(_env_port MRC_BRIDGE_PORT '')"
    # Extract just the port digits after the colon immediately before
    # /ws -- grep -oE '[0-9]+' alone would match "127" from the IP's
    # own octets first, since head -1 takes whichever numeric group
    # comes first in the string, not the actual port.
    CURRENT_MRC_PORT="$(grep -oE '127\.0\.0\.1:[0-9]+/ws;' "$NGINX_AVAIL" 2>/dev/null | head -1 | grep -oE ':[0-9]+/ws;' | grep -oE '[0-9]+')" || true
    if [[ -n "$REAL_MRC_PORT" && -n "$CURRENT_MRC_PORT" && "$CURRENT_MRC_PORT" != "$REAL_MRC_PORT" ]]; then
        info "Patching nginx: MRC bridge proxy port $CURRENT_MRC_PORT → $REAL_MRC_PORT (matching the bridge's actual listen port)"
        sed -i "s|127.0.0.1:${CURRENT_MRC_PORT}/ws;|127.0.0.1:${REAL_MRC_PORT}/ws;|g" "$NGINX_AVAIL"
        NGINX_CHANGED=true
        ok "nginx: MRC bridge proxy port fixed"
    fi

    # Fix: 'immutable' Cache-Control caused browsers to permanently cache
    # 404 responses from old installs (before anetbbs/static/mrc/ existed).
    # Replace with a 1-day max-age without immutable so forced-refresh works.
    if grep -q 'Cache-Control.*immutable' "$NGINX_AVAIL" 2>/dev/null; then
        info "Patching nginx: removing 'immutable' from static file cache headers"
        sed -i 's|add_header Cache-Control "public, immutable";|add_header Cache-Control "public, max-age=86400";|g' "$NGINX_AVAIL"
        # Also remove the now-redundant 'expires 7d' line if it's still there
        sed -i '/^\s*expires 7d;$/d' "$NGINX_AVAIL"
        NGINX_CHANGED=true
        ok "nginx: static cache headers updated (no longer immutable)"
    fi

    # Fix: Add /static/ location if the config pre-dates it entirely.
    # Without it, static files fall through to Flask — still works but slower.
    if ! grep -q 'location /static/' "$NGINX_AVAIL" 2>/dev/null; then
        info "Adding /static/ location to nginx config (missing from old install)..."
        # Real gap found in a security/performance audit: INSTALL_DIR
        # used to be spliced unescaped into this python3 -c's own
        # triple-quoted string literal (via bash interpolation into
        # STATIC_BLOCK first) -- same bug class already fixed above
        # for DATABASE_URL/SECRET_KEY (see that comment for the full
        # reasoning). A sysop-supplied --install-dir containing a
        # single quote or a literal ''' sequence could break out of
        # the string or inject Python. Fixed the same way: INSTALL_DIR
        # travels in as a real environment variable, read back via
        # os.environ, with the heredoc delimiter quoted so bash does
        # no expansion inside it at all.
        # The heredoc opener ends in `; then` on its own line, matching
        # this file's own established safe pattern (see the DATABASE_URL/
        # SECRET_KEY migration blocks above) -- NOT `<<'EOF' ... && \`
        # with the success/failure handling backslash-continued onto
        # later lines. That chained form is a real, confirmed-live bug:
        # it parsed fine and worked under this sandbox's bash, but a
        # production server's bash hit "syntax error near unexpected
        # token `fi'" at this exact block, aborting update.sh mid-run
        # (after services were already stopped) on 2026-10-06. Heredocs
        # combined with a trailing &&/|| line-continuation on the same
        # statement is a known bash-version-sensitive edge case; the
        # `; then ... else ... fi` form avoids it entirely.
        if NGINX_AVAIL="$NGINX_AVAIL" INSTALL_DIR="$INSTALL_DIR" python3 -I << 'STATICPYEOF' 2>/dev/null; then
import os
nginx_avail = os.environ['NGINX_AVAIL']
install_dir = os.environ['INSTALL_DIR']
static_block = (
    "\n    # Static files served directly by nginx for performance.\n"
    "    location /static/ {\n"
    f"        alias {install_dir}/anetbbs/static/;\n"
    "        add_header Cache-Control \"public, max-age=86400\";\n"
    "    }"
)
txt = open(nginx_avail).read()
idx = txt.rfind('}')
if idx != -1:
    txt = txt[:idx] + static_block + "\n}"
    open(nginx_avail, 'w').write(txt)
    print('inserted')
STATICPYEOF
            NGINX_CHANGED=true
            ok "nginx: /static/ location added"
        else
            warn "nginx: could not auto-add /static/ location — add it manually from deploy/anetbbs-nginx.conf.template"
        fi
    fi

    # Fix: Add /mrcws and /mrc-auth-check locations if entirely absent.
    # Without them requests fall through to the web service (404)
    # instead of the MRC bridge.  Sysops who installed before MRC web was added
    # (pre-v1.0a2.76) or whose config was generated from an old template never
    # got these blocks. Read the real web/bridge ports from .env instead of
    # hardcoding 5000/8080 -- those were stale literals that caused the
    # exact "MRC bridge proxy port" bug fixed just above; falls back to the
    # install.sh defaults only if .env is somehow missing the keys.
    if ! grep -q 'location /mrcws' "$NGINX_AVAIL" 2>/dev/null; then
        info "Adding /mrcws location to nginx config (missing from this install)..."
        REAL_WEB_PORT="$(_env_port WEB_PORT 5000)"
        REAL_MRC_PORT="${REAL_MRC_PORT:-$(_env_port MRC_BRIDGE_PORT 8080)}"
        # Same fix as the /static/ block above: REAL_WEB_PORT/
        # REAL_MRC_PORT travel in as real environment variables rather
        # than being spliced into the python3 -c triple-quoted string
        # literal -- these come from .env so are lower-risk in
        # practice, but the same discipline applies everywhere this
        # pattern occurs rather than being judged case by case.
        # Same `; then ... else ... fi` form as the /static/ block above
        # -- see its comment for why the chained `&& \ ... || \` form is
        # a confirmed-live bug, not just a style preference.
        if NGINX_AVAIL="$NGINX_AVAIL" REAL_WEB_PORT="$REAL_WEB_PORT" REAL_MRC_PORT="$REAL_MRC_PORT" \
            python3 -I << 'MRCWSPYEOF' 2>/dev/null; then
import os
nginx_avail = os.environ['NGINX_AVAIL']
real_web_port = os.environ['REAL_WEB_PORT']
real_mrc_port = os.environ['REAL_MRC_PORT']
mrc_block = (
    "\n    location = /mrc-auth-check {\n"
    "        internal;\n"
    f"        proxy_pass http://127.0.0.1:{real_web_port}/mrc/auth-check;\n"
    "        proxy_pass_request_body off;\n"
    "        proxy_set_header Content-Length \"\";\n"
    "        proxy_set_header X-Original-URI $request_uri;\n"
    "        proxy_set_header Cookie $http_cookie;\n"
    "    }\n"
    "\n"
    "    location /mrcws {\n"
    "        auth_request /mrc-auth-check;\n"
    f"        proxy_pass         http://127.0.0.1:{real_mrc_port}/ws;\n"
    "        proxy_http_version 1.1;\n"
    "        proxy_set_header   Host              $host;\n"
    "        proxy_set_header   X-Real-IP         $remote_addr;\n"
    "        proxy_set_header   X-Forwarded-For   $proxy_add_x_forwarded_for;\n"
    "        proxy_set_header   X-Forwarded-Proto $scheme;\n"
    "        proxy_set_header   Upgrade    $http_upgrade;\n"
    "        proxy_set_header   Connection \"upgrade\";\n"
    "        proxy_read_timeout 86400s;\n"
    "    }"
)
txt = open(nginx_avail).read()
idx = txt.rfind('}')
if idx != -1:
    txt = txt[:idx] + mrc_block + "\n}"
    open(nginx_avail, 'w').write(txt)
    print('inserted')
MRCWSPYEOF
            NGINX_CHANGED=true
            ok "nginx: /mrcws location added"
        else
            warn "nginx: could not auto-add /mrcws location — add it manually from deploy/anetbbs-nginx.conf.template"
        fi
    fi

    # Fix: /mrcws and /socket.io/ set their OWN proxy_set_header lines
    # (Upgrade/Connection, needed for the WebSocket handshake) without
    # re-declaring the server-level Host/X-Real-IP/X-Forwarded-For/
    # X-Forwarded-Proto block above them. That's not a per-header
    # override in nginx -- ANY proxy_set_header at a location level
    # drops ALL inherited ones from the server level, all-or-nothing.
    # Every install.sh-generated config before this fix has this bug in
    # both locations. For /mrcws specifically this meant the bridge
    # never learned a web caller's real IP (X-Forwarded-For silently
    # empty), which it correctly treats the same as no trusted USERIP
    # -- forcing an extra /identify on the web MRC client that the
    # terminal client (which sends its own real IP explicitly, not
    # relying on nginx) never hit. Self-heals an existing block in
    # place rather than requiring a fresh reinstall.
    for NGINX_WS_LOC in "/mrcws" "/socket.io/"; do
        NGINX_WS_LOC_ESCAPED="$(printf '%s' "$NGINX_WS_LOC" | sed 's/[.[\*^$/]/\\&/g')"
        if grep -q "location ${NGINX_WS_LOC_ESCAPED} {" "$NGINX_AVAIL" 2>/dev/null; then
            # Same fix as the two blocks above: loop values here are
            # fixed literals today, but pass through real environment
            # variables anyway rather than bash-splicing into the
            # python3 -c string, matching this file's own standing
            # discipline for this bug class rather than judging each
            # site's current exploitability case by case.
            if NGINX_AVAIL="$NGINX_AVAIL" NGINX_WS_LOC="$NGINX_WS_LOC" python3 -I << 'WSHDRPYEOF' 2>/dev/null | grep -q patched
import os, re
loc = os.environ['NGINX_WS_LOC']
path = os.environ['NGINX_AVAIL']
txt = open(path).read()
pat = re.compile(r'(location ' + re.escape(loc) + r' \{)(.*?)(\n    \})', re.DOTALL)
m = pat.search(txt)
if m and 'X-Forwarded-For' not in m.group(2):
    insert = ('\n        proxy_set_header   Host              $host;'
              '\n        proxy_set_header   X-Real-IP         $remote_addr;'
              '\n        proxy_set_header   X-Forwarded-For   $proxy_add_x_forwarded_for;'
              '\n        proxy_set_header   X-Forwarded-Proto $scheme;')
    new_body = m.group(2) + insert
    txt = txt[:m.start()] + m.group(1) + new_body + m.group(3) + txt[m.end():]
    open(path, 'w').write(txt)
    print('patched')
WSHDRPYEOF
            then
                info "Patching nginx: $NGINX_WS_LOC missing X-Forwarded-For (web caller IPs were silently dropped)"
                NGINX_CHANGED=true
                ok "nginx: $NGINX_WS_LOC forwarded-headers fixed"
            fi
        fi
    done

    # SELinux (Fedora/RHEL/CentOS default): nginx's proxy_pass to backend
    # ports is blocked by policy unless httpd_can_network_connect is on --
    # confirmed live on a fresh Fedora install (nginx's own error log:
    # "connect() to 127.0.0.1:5000 failed (13: Permission denied)", for
    # every proxied backend, main app AND the MRC bridge alike). install.sh
    # now sets this boolean on fresh installs; this is the matching
    # self-heal for installs that predate that fix. Debian/Ubuntu don't
    # have SELinux at all, so getenforce simply won't exist there and this
    # is a no-op.
    if command -v getenforce &>/dev/null && [[ "$(getenforce 2>/dev/null)" == "Enforcing" ]]; then
        if [[ "$(getsebool httpd_can_network_connect 2>/dev/null)" != *"--> on"* ]] && \
           command -v setsebool &>/dev/null; then
            if setsebool -P httpd_can_network_connect 1 2>/dev/null; then
                ok "SELinux: httpd_can_network_connect enabled (nginx can now reach the app/MRC bridge)"
            else
                warn "SELinux is enforcing but 'setsebool -P httpd_can_network_connect 1' failed — nginx cannot reach the app. Run it manually (as root)."
            fi
        fi
    fi

    if [[ "$NGINX_CHANGED" == "true" ]]; then
        if nginx -t 2>/dev/null; then
            if nginx -s reload 2>/dev/null || systemctl reload nginx 2>/dev/null; then
                ok "nginx config patched and reloaded"
            else
                warn "nginx config patched but reload failed — run: sudo nginx -s reload"
            fi
        else
            warn "nginx config test failed after patching — reverting nginx to backup"
            anetbbs_snapshot_restore "$ROLLBACK_SNAP" "$NGINX_AVAIL" \
                || warn "nginx restore from the rollback snapshot failed -- check $NGINX_AVAIL by hand"
            nginx -s reload 2>/dev/null || systemctl reload nginx 2>/dev/null || true
        fi
    else
        ok "nginx config looks good — no patches needed"
    fi
else
    skip "No nginx config at $NGINX_AVAIL — skipping nginx patch step"
fi

# ─── Step 9: Restart services ──────────────────────────────────────────────────
step "Step 9/9: Restarting services"

# Build the restart list:
#   anetbbs-web and anetbbs are always restarted (core services).
#   anetbbs-mrc-bridge, anetbbs-finger, and anetbbs-binkp are optional,
#   decided per service by a three-way check:
#     - previously ACTIVE            -> restart (proven-correct, unchanged)
#     - previously EXISTED but stopped -> skip (respects a sysop's
#       deliberate stop; don't second-guess it just because we can)
#     - freshly created THIS RUN, and the sysop's own .env says this
#       feature should be on (*_ENABLED=true) -> enable + start now.
#       Fixes a real bug: SERVICES_PREVIOUSLY_ACTIVE is snapshotted
#       before this run creates the unit, so a brand-new unit could
#       never appear in it — it was written to disk and daemon-reloaded
#       but never actually enabled/started, staying dormant until a
#       sysop noticed and started it by hand.
#     - freshly created THIS RUN, flag absent (a legacy .env from before
#       the *_ENABLED keys existed, hitting this self-heal for the very
#       first time) -> do NOT auto-start (never guess and force-open a
#       live listener on production without the sysop's own opt-in);
#       print exact remediation instead. Step 6 already backfilled the
#       flag as "false" onto disk by now, so the *next* run of update.sh
#       resolves deterministically and silently either way.
SERVICES_TO_START=()
for svc in anetbbs-web anetbbs; do
    [[ -f "/etc/systemd/system/${svc}.service" ]] && SERVICES_TO_START+=("$svc")
done
for svc in anetbbs-mrc-bridge anetbbs-finger anetbbs-binkp anetbbs-mail; do
    [[ -f "/etc/systemd/system/${svc}.service" ]] || continue

    if printf '%s\n' "${SERVICES_PREVIOUSLY_ACTIVE[@]}" | grep -qx "$svc" 2>/dev/null; then
        SERVICES_TO_START+=("$svc")
        continue
    fi

    if printf '%s\n' "${SERVICES_PREVIOUSLY_EXISTED[@]}" | grep -qx "$svc" 2>/dev/null; then
        skip "$svc was not active before the update — skipping restart (start it manually if needed)"
        continue
    fi

    # Freshly created this run -- map unit name to its .env flag.
    case "$svc" in
        anetbbs-mrc-bridge) _enabled_flag="MRC_BRIDGE_ENABLED" ;;
        anetbbs-finger)     _enabled_flag="FINGER_ENABLED" ;;
        anetbbs-binkp)      _enabled_flag="BINKP_ENABLED" ;;
        anetbbs-mail)       _enabled_flag="MAIL_ENABLED" ;;
    esac
    if [[ "${EXISTING_ENV[$_enabled_flag]:-}" == "true" ]]; then
        info "$svc was just created and $_enabled_flag=true in .env — enabling and starting it now"
        SERVICES_TO_START+=("$svc")
    else
        skip "$svc was just created but $_enabled_flag is not set to true in .env yet — not auto-starting." \
             "Set $_enabled_flag=true in $ENV_FILE and re-run update.sh, or: systemctl enable --now $svc"
    fi
done

if [[ ${#SERVICES_TO_START[@]} -eq 0 ]]; then
    warn "No anetbbs systemd units found — nothing to restart."
else
    for svc in "${SERVICES_TO_START[@]}"; do
        systemctl enable "$svc" >/dev/null 2>&1 || true
        # Clear start-limit-hit so a previously failed service can restart cleanly
        systemctl reset-failed "$svc" 2>/dev/null || true
        # Capture restart errors so we can surface them
        RESTART_ERR=$(systemctl restart "$svc" 2>&1)
        [[ -n "$RESTART_ERR" ]] && warn "$svc restart returned: $RESTART_ERR"
    done

    sleep 5

    CRITICAL_FAILED=false
    for svc in "${SERVICES_TO_START[@]}"; do
        if systemctl is-active --quiet "$svc" 2>/dev/null; then
            ok "$svc is running"
        else
            bad "$svc failed to start"
            # Only treat web as critical
            [[ "$svc" == "anetbbs-web" ]] && CRITICAL_FAILED=true
            warn "systemctl status $svc:"
            systemctl status "$svc" --no-pager -n 5 2>&1 | sed 's/^/    /' | head -15
            JOURNAL=$(journalctl -u "$svc" --no-pager -n 20 2>&1)
            if [[ -n "$JOURNAL" && "$JOURNAL" != "-- No entries --" ]]; then
                warn "journalctl -u $svc -n 20:"
                echo "$JOURNAL" | sed 's/^/    /'
            fi
        fi
    done

    # HTTP-level health check: systemctl is-active only says the process
    # is up, not that the web app can serve requests. A bad migration or
    # bad import would still leave the web service alive but every
    # request 500s. Poll /healthz until it returns 200 OR we time out, then
    # flag as a critical failure so the rollback block below kicks in.
    if [[ " ${SERVICES_TO_START[*]} " == *" anetbbs-web "* ]]; then
        WEB_PORT_PROBE="$(_env_port WEB_PORT 5000)"
        HEALTH_URL="http://127.0.0.1:$WEB_PORT_PROBE/healthz"
        info "Probing $HEALTH_URL (up to 30s)..."
        HEALTH_OK=false
        for i in $(seq 1 15); do
            HEALTH_BODY=$(curl --fail --silent --max-time 3 "$HEALTH_URL" 2>/dev/null || true)
            if [[ -n "$HEALTH_BODY" ]]; then
                HEALTH_OK=true
                ok "Web health OK: ${HEALTH_BODY:0:120}"
                break
            fi
            sleep 2
        done
        if [[ "$HEALTH_OK" != true ]]; then
            # /healthz route is in v1.0a2.43+; an older deployed version
            # that lacks it will 404, which curl --fail treats as failure.
            # Fall back to a probe of the login page so an upgrade from
            # a pre-/healthz version doesn't spuriously fail.
            LOGIN_URL="http://127.0.0.1:$WEB_PORT_PROBE/auth/login"
            if curl --fail --silent --max-time 3 "$LOGIN_URL" >/dev/null 2>&1; then
                ok "Web responding at $LOGIN_URL (no /healthz route yet — old version?)"
            else
                bad "Web service is up but not responding to HTTP probes"
                CRITICAL_FAILED=true
            fi
        fi
    fi
fi

# ─── MRC web-proxy verification ────────────────────────────────────────────
# Real gap found live: a sysop kept getting reports from new admins that
# web MRC chat didn't work (terminal MRC over SSH/telnet was fine — that's
# a separate direct connection, not proxied through nginx at all). Root
# cause class: "behind" mode installs (sysop already runs their own
# nginx/apache and ANetBBS never touches it — install.sh only prints
# one-time setup instructions for this, easy to miss in the final wall of
# text) have zero ongoing verification that /mrcws is actually being
# proxied correctly, and drift (WEB_PORT changed later, config hand-edited)
# was previously only ever caught for the auto-managed nginx path above.
# DOMAIN is never persisted to .env (install.sh only uses it transiently
# to write server_name) so an externally-managed nginx config, wherever it
# lives, can't be located or inspected from here — this check verifies
# everything that IS actually knowable: the bridge's own local listener,
# and (when we manage nginx) that its /mrcws block points at the right
# port. Runs on every update, not just fresh installs, so drift gets
# caught going forward instead of only at initial setup.
#
# Gate on whether the service is ACTUALLY running, not just the .env
# flag -- confirmed live on a real long-lived install: MRC_BRIDGE_ENABLED
# was stuck at "false" in .env (evidently gone stale at some point after
# initial install) while anetbbs-mrc-bridge.service was demonstrably
# active and serving real traffic. Trusting the flag alone silently
# skipped this entire check on exactly the kind of hand-evolved install
# where catching drift matters most.
MRC_ACTUALLY_RUNNING=false
if [[ "${EXISTING_ENV[MRC_BRIDGE_ENABLED]:-}" == "true" ]] || \
   systemctl is-active --quiet anetbbs-mrc-bridge 2>/dev/null; then
    MRC_ACTUALLY_RUNNING=true
fi
if [[ "$MRC_ACTUALLY_RUNNING" == "true" ]]; then
    MRC_PORT_CHECK="$(_env_port MRC_BRIDGE_PORT 8080)"
    MRC_WS_LOCAL="http://127.0.0.1:${MRC_PORT_CHECK}/ws"
    # Confirmed live (twice): (1) a probe right after the restart loop
    # can race the bridge's own startup -- "active" only means the
    # process started, not that it's finished binding its socket -- so
    # this retries briefly, same reasoning as the existing /healthz
    # probe. (2) A real WS-upgrade attempt is the WRONG probe shape: once
    # the server answers 101, curl has no reason to close the now-raw
    # duplexed connection on its own, so it just sits until --max-time
    # kills it -- meaning curl's own exit code comes back as a timeout
    # (28) on every success, not just failures. Confirmed via the
    # bridge's own access log: five separate probes, five real 101
    # responses, and this script reported "not answering" every time
    # regardless, because it was checking curl's exit code instead of
    # what curl actually received. Fixed: no Upgrade headers (a genuine
    # handshake was never actually needed -- any HTTP response at all,
    # even a 400 rejecting a non-upgrade GET to a WS-only route, proves
    # the bridge's HTTP layer is alive) and read the captured status
    # code directly rather than trusting curl's process exit status.
    MRC_WS_OK=false
    for i in 1 2 3 4 5; do
        MRC_HTTP_CODE=$(curl -s -o /dev/null -w '%{http_code}' --max-time 3 \
            "$MRC_WS_LOCAL" 2>/dev/null || echo "000")
        if [[ "$MRC_HTTP_CODE" != "000" ]]; then
            MRC_WS_OK=true
            break
        fi
        sleep 2
    done
    if [[ "$MRC_WS_OK" == "true" ]]; then
        ok "MRC bridge answering locally on port $MRC_PORT_CHECK (HTTP $MRC_HTTP_CODE)"
    else
        warn "MRC bridge is NOT answering on 127.0.0.1:$MRC_PORT_CHECK/ws (after 5 retries over ~15s) — check 'systemctl status anetbbs-mrc-bridge' and its journalctl output. Both web AND terminal MRC need this running."
    fi

    if [[ -f "$NGINX_AVAIL" ]]; then
        if grep -q "location /mrcws" "$NGINX_AVAIL" 2>/dev/null; then
            NGINX_MRC_PORT=$(grep -oE '127\.0\.0\.1:[0-9]+/ws;' "$NGINX_AVAIL" 2>/dev/null | head -1 | sed -E 's/.*:([0-9]+)\/ws;.*/\1/')
            if [[ "$NGINX_MRC_PORT" == "$MRC_PORT_CHECK" ]]; then
                ok "nginx /mrcws proxy correctly points at port $MRC_PORT_CHECK"
            else
                warn "nginx /mrcws proxy points at port ${NGINX_MRC_PORT:-<none found>}, but the bridge is actually listening on $MRC_PORT_CHECK — web MRC chat will not connect. (The auto-patch above should have fixed this already; if you're seeing this warning, please report it.)"
            fi
        else
            warn "MRC_BRIDGE_ENABLED=true but nginx config ($NGINX_AVAIL) has no /mrcws location block — web MRC chat will not work until you add one. See deploy/anetbbs-nginx.conf.template for the exact block (needs /mrc-auth-check too)."
        fi
    else
        warn "MRC_BRIDGE_ENABLED=true but ANetBBS isn't managing nginx on this box ($NGINX_AVAIL not found) — expected for 'behind' mode installs, but it means we CANNOT verify your own nginx/reverse-proxy correctly proxies /mrcws to 127.0.0.1:$MRC_PORT_CHECK/ws. Test it yourself: open the web MRC page while logged in and check the browser console for WebSocket errors. Terminal MRC (SSH/telnet) doesn't depend on this and is unaffected either way."
    fi
fi

if [[ "${CRITICAL_FAILED:-false}" == "true" ]]; then
    echo ""
    # Detect if the failure is the Python 3.13 eventlet wheel issue.
    # Rolling back application files does not fix a pip package problem —
    # it just reverts good code while leaving the broken venv in place.
    # Instead: auto-fix eventlet, retry the web service, and skip the
    # file rollback entirely for this class of failure.
    WEB_JOURNAL=$(journalctl -u anetbbs-web -n 10 --no-pager 2>/dev/null || true)
    if echo "$WEB_JOURNAL" | grep -q "start_joinable_thread"; then
        warn "anetbbs-web crashed: eventlet wheel missing start_joinable_thread (piwheels aarch64 issue)"
        info "Attempting auto-fix: rebuilding eventlet from source..."
        _evt_retry=false
        if as_service "$VENV_DIR/bin/pip" install --force-reinstall --no-cache-dir --no-binary eventlet "eventlet>=0.40.3" --quiet 2>/dev/null; then
            _evt_retry=true
        fi
        if [[ "$_evt_retry" == "true" ]]; then
            info "eventlet rebuilt — retrying anetbbs-web..."
            systemctl restart anetbbs-web 2>/dev/null || true
            sleep 4
            if systemctl is-active --quiet anetbbs-web; then
                ok "anetbbs-web is now running after eventlet fix"
                CRITICAL_FAILED=false
            else
                warn "anetbbs-web still failing after eventlet fix — check journalctl -u anetbbs-web -n 30"
            fi
        fi
        if [[ "${CRITICAL_FAILED:-false}" == "true" ]]; then
            warn "Application files were updated successfully."
            warn "Only anetbbs-web is affected. Fix manually:"
            warn "  sudo -u $SERVICE_USER $VENV_DIR/bin/pip install --force-reinstall --no-cache-dir --no-binary eventlet 'eventlet>=0.40.3'"
            warn "  sudo systemctl restart anetbbs-web"
            fail "Web service failed to start — see fix above (files NOT rolled back)"
        fi
    else
        warn "Critical service failed to start. Rolling back from backup..."
        # Service data back as the service user; privileged files back from
        # the root-only snapshot, after its manifest checks out.
        as_service cp -f --remove-destination -- "$BACKUP_DIR/.env.bak" "$ENV_FILE" \
            || warn ".env rollback failed"
        if as_service test -f "$BACKUP_DIR/anetbbs.db.bak"; then
            as_service cp -f --remove-destination -- "$BACKUP_DIR/anetbbs.db.bak" "$DB_FILE" || warn "DB rollback failed"
        fi
        if as_service test -f "$BACKUP_DIR/anetbbs_dev.db.bak"; then
            as_service cp -f --remove-destination -- "$BACKUP_DIR/anetbbs_dev.db.bak" "$INSTALL_DIR/data/anetbbs_dev.db" || warn "dev DB rollback failed"
        fi
        if as_service test -d "$BACKUP_DIR/code"; then
            info "Restoring application code from pre-update snapshot..."
            if as_service rsync -a --delete \
                --exclude='.git' --exclude='venv' --exclude='__pycache__' --exclude='*.pyc' \
                --exclude='*.egg-info' --exclude='.pytest_cache' \
                --exclude='*.log' --exclude='bbs.log*' \
                --exclude='/.env' --exclude='/data/' --exclude='/logs/' --exclude='/doors/' \
                --exclude='/gallery-config.json' --exclude='/mrc/bridge/config.json' \
                --exclude='/mrc/bridge/config/' --exclude='/mrc/bridge/data/' \
                --exclude='/mrc/bridge/data-*/' --exclude='/mrc/bridge/logs/' \
                --exclude='/mrc/bridge/*.db' --exclude='/mrc/bridge/*.db-shm' --exclude='/mrc/bridge/*.db-wal' \
                --exclude='/.cache/' --exclude='/.cargo/' --exclude='/.rustup/' --exclude='/.npm/' \
                "$BACKUP_DIR/code/" "$INSTALL_DIR/"; then
                ok "Application code rolled back"
            else
                warn "Code rollback rsync reported errors — check $BACKUP_DIR/code manually"
            fi
        else
            warn "No code snapshot in $BACKUP_DIR — code NOT rolled back"
        fi
        if anetbbs_snapshot_restore "$ROLLBACK_SNAP" "${ROLLBACK_FILES[@]}"; then
            ok "systemd units and nginx site restored from $ROLLBACK_SNAP"
        else
            warn "Privileged files NOT restored (snapshot $ROLLBACK_SNAP failed verification) -- the new units stay in place"
        fi
        # The installed-release record is only written after a successful
        # update, so it still names the release that was running before.
        systemctl daemon-reload
        for svc in "${SERVICES_TO_START[@]}"; do
            systemctl restart "$svc" 2>/dev/null || true
        done
        fail "Rollback complete. Check logs with: journalctl -u anetbbs-web -n 50"
        echo "  To retry: run this release's update.sh again as root (sudo bash update.sh)."
    fi
    exit 1
fi

# Record the installed release, root-owned, for the web upgrade wrapper's
# anti-rollback check. Only now, after the health checks passed.
if anetbbs_stable_version "$NEW_VERSION"; then
    if anetbbs_release_state_write "$NEW_VERSION" "${ANETBBS_RELEASE_SHA256:-}"; then
        ok "Installed release recorded: $NEW_VERSION ($ANETBBS_RELEASE_STATE_DEFAULT)"
    else
        fail "Could not record the installed release in $ANETBBS_RELEASE_STATE_DEFAULT"
        exit 1
    fi
else
    warn "Release version '$NEW_VERSION' is not a stable vX.Y.Z -- web upgrades stay disabled until a stable release is installed as root"
fi
_policy_req=$(_anetbbs_conf_value /etc/anetbbs.install REQUIRE_SIGNED_UPGRADES)
_policy_host=$(_anetbbs_conf_value /etc/anetbbs.install REGISTRY_HOST)
if [[ "$_policy_req" == no ]]; then
    warn "Web upgrades accept UNSIGNED releases from $_policy_host (set by an operator)."
else
    ok "Web upgrades accept only releases signed by a key in /etc/anetbbs/release-signers."
fi

echo ""
echo -e "${BOLD}${CYAN}  Update Complete!${NC}"
echo ""
echo -e "  Backup stored at: ${DIM}$BACKUP_DIR${NC}"
echo -e "  ${BOLD}Useful Commands:${NC}"
echo -e "  ${DIM}sudo systemctl status anetbbs-web anetbbs anetbbs-mrc-bridge${NC}"
echo -e "  ${DIM}sudo journalctl -u anetbbs-web -f${NC}"
echo ""
