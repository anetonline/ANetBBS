#!/bin/sh
#
# run_upgrade.sh (macOS) -- root-run helper behind the web admin's
# Upgrade button. Installed root:wheel 0755 as
# /usr/local/libexec/anetbbs/run_upgrade.sh by install-macos.sh /
# update-macos.sh; sudoers lets the service user run it, and only it.
#
#   run_upgrade.sh <vX.Y.Z> <url> <sha256> [<sig-url>]
#
# The macOS counterpart of deploy/run_upgrade.sh, with the same rules:
#   - everything it trusts is root's: the install folder, service user and
#     policy come from /usr/local/etc/anetbbs/install.conf,
#     the installed release from /var/db/anetbbs/release-state, the keys
#     from /usr/local/etc/anetbbs/release-signers;
#   - it installs only a stable release newer than the one installed;
#   - the archive must match the sha256 the web admin was offered and,
#     when signatures are required (the default), carry a signature from
#     a trusted, unrevoked key;
#   - then it runs the release's own update-macos.sh, which backs up
#     and rolls back by itself.
# It detaches first (its own session), because update-macos.sh restarts
# the web service that called it. Progress: /var/log/anetbbs/upgrade.log.

set -eu
PATH=/usr/bin:/bin:/usr/sbin:/sbin
export PATH
# Start from /, never the caller's folder: the service-account commands
# below may not be allowed into it (macOS home folders are 750).
cd /
umask 022

TRUST_DIR=/usr/local/etc/anetbbs
CONF=$TRUST_DIR/install.conf
STATE=/var/db/anetbbs/release-state
WORK_DIR=/var/db/anetbbs
LOCK=/var/run/anetbbs-upgrade.lock
LOG_DIR=/var/log/anetbbs
UPGRADE_LOG=$LOG_DIR/upgrade.log
RUN_ID="${ANETBBS_UPGRADE_RUN_ID:-}"

log()  { printf '[upgrade] %s\n' "$*"; }
fail() {
    printf '[upgrade] FAIL: %s\n' "$*" >&2
    [ -z "$RUN_ID" ] || printf '[upgrade] result=fail run_id=%s\n' "$RUN_ID" >&2
    exit 1
}
_root_file() {   # a regular file, not a link, root's, not group/world writable
    [ -f "$1" ] && [ ! -L "$1" ] && [ "$(stat -f %u "$1")" = 0 ] \
        && [ $(( 0$(stat -f %Lp "$1") & 022 )) -eq 0 ]
}
_kv() { { grep -m1 "^$2=" "$1" || true; } | cut -d= -f2- | tr -d "\"'"; }
_stable() { printf '%s\n' "$1" | grep -qxE 'v[0-9]{1,4}\.[0-9]{1,4}\.[0-9]{1,4}'; }
_vcmp() {   # -1 / 0 / 1 for two stable versions
    awk -v a="${1#v}" -v b="${2#v}" 'BEGIN { split(a, x, "."); split(b, y, ".")
        for (i = 1; i <= 3; i++) { if (x[i] + 0 < y[i] + 0) { print -1; exit } if (x[i] + 0 > y[i] + 0) { print 1; exit } }
        print 0 }'
}
_url_scheme() {   # _url_scheme URL SUFFIX -> https | http (loopback only), or fails
    case "$1" in *[\ \;\&\|\`\$\<\>\"\'\\@]*) return 1 ;; esac
    case "$1" in
        https://*"$2") echo https ;;
        http://localhost/*"$2"|http://localhost:[0-9]*/*"$2"|http://127.0.0.1/*"$2"|http://127.0.0.1:[0-9]*/*"$2"|http://\[::1\]/*"$2"|http://\[::1\]:[0-9]*/*"$2") echo http ;;
        *) return 1 ;;
    esac
}
_url_host() { _s=${1#*://}; printf '%s' "${_s%%/*}"; }

[ "$(id -u)" = 0 ] || fail "must run as root (through sudo)"
[ "$(uname -s)" = Darwin ] || fail "this is the macOS helper"

_root_file "$CONF" || fail "$CONF missing, not root's, or writable by others -- run update-macos.sh once as root"
INSTALL_DIR=$(_kv "$CONF" INSTALL_DIR)
SERVICE_USER=$(_kv "$CONF" SERVICE_USER)
printf '%s\n' "$INSTALL_DIR" | grep -qxE '/[A-Za-z0-9._/-]+' || fail "INSTALL_DIR in $CONF is not a plain path"
printf '%s\n' "$SERVICE_USER" | grep -qxE '[a-z_][a-z0-9_-]*' || fail "SERVICE_USER in $CONF is invalid"
[ -d "$INSTALL_DIR" ] || fail "install folder $INSTALL_DIR does not exist"
REGISTRY_HOST=$(_kv "$CONF" REGISTRY_HOST)
REQUIRE_SIGNED=$(_kv "$CONF" REQUIRE_SIGNED_UPGRADES)
[ "$REQUIRE_SIGNED" = no ] || REQUIRE_SIGNED=yes
[ -n "$REGISTRY_HOST" ] || REGISTRY_HOST=bbs.a-net.fyi
printf '%s\n' "$REGISTRY_HOST" | grep -qxE '[A-Za-z0-9.-]+(:[0-9]+)?' || fail "REGISTRY_HOST in $CONF is invalid"
SIGNERS=$TRUST_DIR/release-signers
REVOKED=$TRUST_DIR/release-revoked-keys
DENYLIST=$TRUST_DIR/release-denylist

[ $# -eq 3 ] || [ $# -eq 4 ] || fail "usage: $0 <version> <url> <sha256> [<sig-url>]"
VERSION=$1; URL=$2; SHA=$3; SIG_URL=${4:-}
_stable "$VERSION" || fail "version $VERSION is not a stable vX.Y.Z release (others install only from a shell: sudo bash update-macos.sh)"
URL_SCHEME=$(_url_scheme "$URL" .tar.gz) \
    || fail "url $URL must be a .tar.gz over https (plain http only to this machine's loopback; no shell metacharacters or '@')"
URL_HOST=$(_url_host "$URL")
printf '%s\n' "$URL_HOST" | grep -qxE '([A-Za-z0-9.-]+|\[::1\])(:[0-9]+)?' || fail "url host '$URL_HOST' is not a plain host[:port]"
printf '%s\n' "$SHA" | grep -qxE '[0-9a-fA-F]{64}' || fail "sha256 $SHA is not 64 hex characters"
SHA_LC=$(printf '%s' "$SHA" | tr '[:upper:]' '[:lower:]')
SIG_SCHEME=""
if [ -n "$SIG_URL" ]; then
    SIG_SCHEME=$(_url_scheme "$SIG_URL" .tar.gz.sig) \
        || fail "signature url $SIG_URL must be https (or loopback http), end in .tar.gz.sig, and contain no shell metacharacters or '@'"
fi
command -v curl >/dev/null 2>&1 || fail "curl is required for web upgrades"

_root_file "$STATE" || fail "no trusted record of the installed release ($STATE) -- run update-macos.sh once as root"
INSTALLED=$(_kv "$STATE" INSTALLED_VERSION)
_stable "$INSTALLED" || fail "$STATE has no valid INSTALLED_VERSION -- run update-macos.sh once as root"
[ "$(_vcmp "$VERSION" "$INSTALLED")" = 1 ] \
    || fail "version $VERSION is not newer than the installed $INSTALLED -- reinstalls and downgrades run from a shell as root"

if [ -f "$DENYLIST" ] || [ -L "$DENYLIST" ]; then
    _root_file "$DENYLIST" || fail "$DENYLIST is not root's -- refusing"
    if grep -oE '^[0-9a-fA-F]{64}' "$DENYLIST" | grep -qix "$SHA_LC"; then
        fail "release $SHA_LC is on the denylist"
    fi
fi
HAVE_SIGNERS=no
if _root_file "$SIGNERS" && grep -qv '^[[:space:]]*\(#\|$\)' "$SIGNERS"; then HAVE_SIGNERS=yes; fi
HAVE_REVOKED=no
if [ -f "$REVOKED" ] || [ -L "$REVOKED" ]; then
    _root_file "$REVOKED" || fail "$REVOKED is not root's -- refusing"
    HAVE_REVOKED=yes
fi
if [ "$REQUIRE_SIGNED" = yes ]; then
    [ "$HAVE_SIGNERS" = yes ] || fail "signed upgrades are required but $SIGNERS lists no trusted key"
    [ -n "$SIG_URL" ] || fail "signed upgrades are required and no signature was offered"
    MODE=signed
elif [ -n "$SIG_URL" ] && [ "$HAVE_SIGNERS" = yes ]; then
    MODE=signed
else
    [ "$URL_HOST" = "$REGISTRY_HOST" ] \
        || fail "url host '$URL_HOST' does not match REGISTRY_HOST '$REGISTRY_HOST' -- refusing an unsigned download from an unexpected origin"
    MODE=unsigned
fi

# Detach: the caller (the web service) is restarted by update-macos.sh,
# and launchd stops the whole process group of a job it stops. A new
# session (setsid) keeps this running. The lock is held for the whole run
# by the detached copy (shlock clears a lock whose process is gone).
if [ -z "${ANETBBS_UPGRADE_DETACHED:-}" ]; then
    if [ -f "$LOCK" ] && kill -0 "$(cat "$LOCK" 2>/dev/null)" 2>/dev/null; then
        fail "another upgrade is already running"
    fi
    install -d -o root -g "$SERVICE_USER" -m 0750 "$LOG_DIR"
    [ ! -L "$UPGRADE_LOG" ] || fail "$UPGRADE_LOG is a link"
    RUN_ID="$(date -u +%Y%m%dT%H%M%SZ)-$$-$(od -An -N4 -tx4 /dev/urandom | tr -d ' ')"
    : > "$UPGRADE_LOG"
    chmod 0644 "$UPGRADE_LOG"
    log "run_id=$RUN_ID" >> "$UPGRADE_LOG"
    log "run_id=$RUN_ID detaching; progress in $UPGRADE_LOG"
    ANETBBS_UPGRADE_DETACHED=1 ANETBBS_UPGRADE_RUN_ID="$RUN_ID" \
        /usr/bin/perl -MPOSIX -e 'POSIX::setsid(); exec @ARGV or exit 127' \
        /bin/sh "$0" "$@" >> "$UPGRADE_LOG" 2>&1 < /dev/null &
    exit 0
fi
[ -n "$RUN_ID" ] || RUN_ID="detached-$$"
shlock -f "$LOCK" -p $$ || fail "another upgrade is already running"

log "version=$VERSION  installed=$INSTALLED  mode=$MODE  url=$URL  sha=$(printf '%s' "$SHA_LC" | cut -c1-16)..."
log "install folder: $INSTALL_DIR"
install -d -o root -g wheel -m 0755 "$WORK_DIR"
TMP=$(mktemp -d "$WORK_DIR/upgrade.XXXXXX") || fail "could not make a work folder in $WORK_DIR"
trap 'rm -rf "$TMP"; rm -f "$LOCK"' EXIT
TARBALL="$TMP/ANetBBS-$VERSION.tar.gz"

_curl() {   # _curl SCHEME MAXTIME OUT URL [extra curl args...]
    _scheme=$1; _maxt=$2; _out=$3; _url=$4; shift 4
    if [ "$_scheme" = https ]; then
        set -- --proto =https --proto-redir =https --location --max-redirs 3 "$@"
    else
        set -- --proto =http --max-redirs 0 "$@"
    fi
    curl --fail --silent --show-error --connect-timeout 15 --max-time "$_maxt" "$@" -o "$_out" "$_url"
}

log "downloading"
_curl "$URL_SCHEME" 600 "$TARBALL" "$URL" || fail "download failed"
ACTUAL=$(shasum -a 256 "$TARBALL" | cut -d' ' -f1)
[ "$ACTUAL" = "$SHA_LC" ] || fail "sha256 mismatch -- expected $SHA_LC, got $ACTUAL"
log "sha256 verified"

if [ "$MODE" = signed ]; then
    SIGFILE="$TMP/release.sig"
    _curl "$SIG_SCHEME" 60 "$SIGFILE" "$SIG_URL" --max-filesize 65536 || fail "signature download failed"
    if [ "$HAVE_REVOKED" = yes ]; then
        set -- -r "$REVOKED"
    else
        set --
    fi
    ssh-keygen -Y verify -f "$SIGNERS" -I anetbbs-release -n anetbbs-release \
        -s "$SIGFILE" "$@" < "$TARBALL" >/dev/null 2>&1 \
        || fail "release signature did NOT verify against $SIGNERS (unknown or revoked key, or altered archive) -- refusing to install"
    log "release signature verified"
fi

EXTRACT="$TMP/ext"
mkdir -m 0700 "$EXTRACT"
log "extracting"
tar -xzf "$TARBALL" -C "$EXTRACT" --no-same-owner || fail "tar extract failed"
TOP="ANetBBS-$VERSION"
[ "$(find "$EXTRACT" -mindepth 1 -maxdepth 1 | wc -l | tr -d ' ')" = 1 ] || fail "archive must contain exactly one top-level entry"
INNER="$EXTRACT/$TOP"
{ [ -d "$INNER" ] && [ ! -L "$INNER" ]; } || fail "archive top-level folder is not $TOP"
{ [ -f "$INNER/VERSION" ] && [ ! -L "$INNER/VERSION" ]; } || fail "archive has no VERSION file"
INNER_VERSION=$(tr -d '[:space:]' < "$INNER/VERSION")
[ "$INNER_VERSION" = "$VERSION" ] || fail "archive VERSION '$INNER_VERSION' does not match requested $VERSION"
{ [ -f "$INNER/update-macos.sh" ] && [ ! -L "$INNER/update-macos.sh" ]; } \
    || fail "archive has no update-macos.sh (this release does not support macOS)"
log "archive identity verified: $TOP"

log "running update-macos.sh"
cd "$INNER"
ANETBBS_UPGRADE_RUN=1 ANETBBS_EXPECTED_VERSION="$VERSION" ANETBBS_RELEASE_SHA256="$SHA_LC" \
    /bin/bash update-macos.sh --install-dir "$INSTALL_DIR" || fail "update-macos.sh exited non-zero"
_root_file "$STATE" && [ "$(_kv "$STATE" INSTALLED_VERSION)" = "$VERSION" ] \
    || fail "update-macos.sh finished but did not record $VERSION as installed"
log "upgrade to $VERSION complete"
log "result=ok run_id=$RUN_ID"
