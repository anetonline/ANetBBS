# Shared by install-freebsd.sh and update-freebsd.sh (POSIX sh, sourced
# as root from the release folder after SOURCE_DIR is set).

PATH=/sbin:/bin:/usr/sbin:/usr/bin:/usr/local/sbin:/usr/local/bin
export PATH
umask 022

if [ -t 1 ]; then
    RED=$(printf '\033[0;31m'); GREEN=$(printf '\033[0;32m'); YELLOW=$(printf '\033[1;33m')
    CYAN=$(printf '\033[0;36m'); BOLD=$(printf '\033[1m'); DIM=$(printf '\033[2m'); NC=$(printf '\033[0m')
else
    RED=; GREEN=; YELLOW=; CYAN=; BOLD=; DIM=; NC=
fi
info() { printf '%s[INFO]%s  %s\n' "$GREEN" "$NC" "$*"; }
warn() { printf '%s[WARN]%s  %s\n' "$YELLOW" "$NC" "$*"; }
fail() { printf '%s[FAIL]%s  %s\n' "$RED" "$NC" "$*"; }
step() { printf '\n%s%s-- %s --%s\n' "$CYAN" "$BOLD" "$*" "$NC"; }
ok()   { printf '  %sOK%s   %s\n' "$GREEN" "$NC" "$*"; }
skip() { printf '  %sskip%s %s\n' "$YELLOW" "$NC" "$*"; }
bad()  { printf '  %sFAIL%s %s\n' "$RED" "$NC" "$*"; }

# Component results for the summary: set_status KEY ok|fail
set_status() { eval "STATUS_$(echo "$1" | tr -c 'a-zA-Z0-9\n' '_')=\$2"; }
get_status() { eval "echo \"\${STATUS_$(echo "$1" | tr -c 'a-zA-Z0-9\n' '_'):-}\""; }

PYTHON=/usr/local/bin/python3.12
RC_DIR=/usr/local/etc/rc.d
SUDOERS_FILE=/usr/local/etc/sudoers.d/anetbbs
NEWSYSLOG_FILE=/usr/local/etc/newsyslog.conf.d/anetbbs.conf
NGINX_SITE=/usr/local/etc/nginx/anetbbs.conf
NGINX_CONF=/usr/local/etc/nginx/nginx.conf
LE_DIR=/usr/local/etc/letsencrypt
SERVICES="anetbbs_web anetbbs anetbbs_mrc_bridge anetbbs_finger anetbbs_binkp anetbbs_mail"
DEF_SERVICE_USER="anetbbs"
DEF_INSTALL_DIR="/usr/local/anetbbs"
# Root-owned pieces of the web admin's upgrade and restore (the FreeBSD
# counterparts of Linux's /usr/local/libexec/anetbbs, /etc/anetbbs and
# /var/lib/anetbbs/release-state). The helpers read the install folder
# and service user from rc.conf (root's), never from anything the
# service user can change.
WRAPPER_DIR=/usr/local/libexec/anetbbs
TRUST_DIR=/usr/local/etc/anetbbs
INSTALL_CONF=$TRUST_DIR/install.conf
RELEASE_STATE=/var/db/anetbbs/release-state
REGISTRY_HOST_DEFAULT=bbs.a-net.fyi

lower() { printf '%s' "$1" | tr '[:upper:]' '[:lower:]'; }

# Run a command as the service user (never as root), with its own HOME.
as_service() { sudo -u "$SERVICE_USER" -H -- "$@"; }

# Installs what is missing and leaves installed packages alone: upgrading
# the sysop's packages is pkg upgrade's job, not ANetBBS's.
pkg_install() {   # pkg_install NAME... ; 0 if all are installed afterwards
    _missing=""
    for _n in "$@"; do pkg info -e "$_n" || _missing="$_missing $_n"; done
    [ -z "$_missing" ] && return 0
    pkg install -y -q $_missing >/dev/null 2>&1
}

# rc.conf value, with a default.
rcvar() { _v=$(sysrc -n "$1" 2>/dev/null); [ -n "$_v" ] && echo "$_v" || echo "$2"; }

rc_enabled() { case "$(sysrc -n "${1}_enable" 2>/dev/null)" in [Yy][Ee][Ss]) return 0 ;; esac; return 1; }

# Record a non-default install dir / service user in rc.conf, where the
# rc.d scripts read them; a default leaves nothing behind.
record_rcconf() {   # record_rcconf INSTALL_DIR SERVICE_USER
    if [ "$1" = "$DEF_INSTALL_DIR" ]; then sysrc -q -x anetbbs_dir >/dev/null 2>&1
    else sysrc -q anetbbs_dir="$1" >/dev/null; fi
    if [ "$2" = "$DEF_SERVICE_USER" ]; then sysrc -q -x anetbbs_service_user >/dev/null 2>&1
    else sysrc -q anetbbs_service_user="$2" >/dev/null; fi
}

install_rc_script() {   # install_rc_script NAME
    install -o root -g wheel -m 555 "$SOURCE_DIR/deploy/freebsd/rc.d/$1" "$RC_DIR/$1"
}

# The web admin's start/stop/restart buttons: exactly these commands.
install_sudoers() {
    _sudo_tmp=$(mktemp -t anetbbs-sudoers)
    sed "s/^anetbbs ALL=/$SERVICE_USER ALL=/" "$SOURCE_DIR/deploy/freebsd/sudoers.anetbbs" > "$_sudo_tmp"
    if visudo -cf "$_sudo_tmp" >/dev/null 2>&1; then
        install -d -m 750 /usr/local/etc/sudoers.d
        install -o root -g wheel -m 440 "$_sudo_tmp" "$SUDOERS_FILE"
        ok "sudo rule for the web admin's service buttons ($SUDOERS_FILE)"
    else
        bad "sudoers rule failed visudo's check -- the web admin's service buttons won't work"
    fi
    rm -f "$_sudo_tmp"
}

install_newsyslog() {
    install -d -m 755 /usr/local/etc/newsyslog.conf.d
    sed "s/anetbbs:anetbbs/$SERVICE_USER:$SERVICE_USER/" \
        "$SOURCE_DIR/deploy/freebsd/newsyslog.anetbbs.conf" > "$NEWSYSLOG_FILE"
    chmod 644 "$NEWSYSLOG_FILE"
    ok "Log rotation ($NEWSYSLOG_FILE)"
}

# The low-port grant (mac_portacl): ports from .env and the enabled
# services, applied through the anetbbs_portacl rc.d script, which never
# lowers FreeBSD's own root-only check unless mac_portacl is enforcing.
apply_low_ports() {   # apply_low_ports ENV_FILE
    _on=-
    for _s in $SERVICES; do rc_enabled "$_s" && _on="$_on $_s"; done
    _ports=$("$PYTHON" -I "$SOURCE_DIR/anetbbs/portacl.py" ports "$1" $_on) || {
        bad "could not read the ports from $1"; return 1; }
    if [ -z "$_ports" ]; then
        if [ -f "$RC_DIR/anetbbs_portacl" ]; then
            service anetbbs_portacl onestop >/dev/null 2>&1
            sysrc -q -x anetbbs_portacl_enable anetbbs_portacl_ports >/dev/null 2>&1
            rm -f "$RC_DIR/anetbbs_portacl"
        fi
        ok "No ports below 1024 in use: nothing to grant"
        set_status portacl ok
        return 0
    fi
    install_rc_script anetbbs_portacl
    sysrc -q -f /boot/loader.conf mac_portacl_load=YES >/dev/null
    sysrc -q anetbbs_portacl_enable=YES anetbbs_portacl_ports="$_ports" >/dev/null
    if service anetbbs_portacl restart >/dev/null; then   # its errors still show
        ok "$SERVICE_USER may bind: $_ports"
        set_status portacl ok
    else
        bad "Could not grant the low ports ($_ports): those listeners will fail to start"
        set_status portacl fail
        return 1
    fi
}

# Up to ~30 s for the web service's /healthz on WEB_PORT to answer (it
# takes several seconds to start); the reply is left in $_body.
web_healthy() {
    for _i in 1 2 3 4 5 6 7 8 9 10 11 12 13 14 15; do
        if _body=$(fetch -q -T 3 -o - "http://127.0.0.1:$WEB_PORT/healthz" 2>/dev/null) && [ -n "$_body" ]; then
            return 0
        fi
        sleep 2
    done
    return 1
}

# ------------------------------------------------ web upgrade and restore

# A regular file (not a link) owned by root, not group/world writable.
root_file_ok() {
    [ -f "$1" ] && [ ! -L "$1" ] && [ "$(stat -f %u "$1")" = 0 ] \
        && [ $(( 0$(stat -f %Lp "$1") & 022 )) -eq 0 ]
}
stable_version() { printf '%s\n' "$1" | grep -qxE 'v[0-9]{1,4}\.[0-9]{1,4}\.[0-9]{1,4}'; }
conf_value() { { grep -m1 "^$2=" "$1" 2>/dev/null || true; } | cut -d= -f2- | tr -d "\"'"; }

# Install the root-run helpers sudo lets the web admin call. Every folder
# from WRAPPER_DIR up to / must be root's, or the service user could swap
# a helper that root then runs.
install_root_wrappers() {
    install -d -o root -g wheel -m 0755 "$WRAPPER_DIR" || return 1
    _p=$WRAPPER_DIR
    while :; do
        if [ -L "$_p" ] || [ "$(stat -f %u "$_p")" != 0 ] || [ $(( 0$(stat -f %Lp "$_p") & 022 )) -ne 0 ]; then
            bad "$_p is not a root-owned folder only root can change -- web upgrade and restore stay off"
            return 1
        fi
        [ "$_p" = / ] && break
        _p=$(dirname "$_p")
    done
    for _w in run_upgrade.sh run_restore.sh; do
        _src="$SOURCE_DIR/deploy/freebsd/$_w"
        if [ ! -f "$_src" ] || [ -L "$_src" ]; then
            bad "missing $_src -- web upgrade and restore stay off"; return 1
        fi
        install -o root -g wheel -m 0755 "$_src" "$WRAPPER_DIR/.$_w.new" \
            && mv -f "$WRAPPER_DIR/.$_w.new" "$WRAPPER_DIR/$_w" || return 1
    done
    ok "Web upgrade and restore helpers ($WRAPPER_DIR)"
}

# The upgrade policy the helper trusts, kept by root. Signed releases are
# required unless the operator, as root, ran with
# ANETBBS_REQUIRE_SIGNED_UPGRADES=no (kept on later runs only when an
# operator set it). REGISTRY_HOST is the one host an unsigned release may
# come from when signatures are not required.
write_install_conf() {
    _host=""; _req=""; _by=""
    if root_file_ok "$INSTALL_CONF"; then
        _host=$(conf_value "$INSTALL_CONF" REGISTRY_HOST)
        _req=$(conf_value "$INSTALL_CONF" REQUIRE_SIGNED_UPGRADES)
        _by=$(conf_value "$INSTALL_CONF" REQUIRE_SIGNED_SET_BY)
    fi
    [ -n "${ANETBBS_REGISTRY_HOST:-}" ] && _host=$ANETBBS_REGISTRY_HOST
    [ -n "$_host" ] || _host=$REGISTRY_HOST_DEFAULT
    if ! printf '%s\n' "$_host" | grep -qxE '[A-Za-z0-9.-]+(:[0-9]+)?'; then
        warn "Invalid REGISTRY_HOST '$_host' -- using $REGISTRY_HOST_DEFAULT"; _host=$REGISTRY_HOST_DEFAULT
    fi
    if [ -n "${ANETBBS_REQUIRE_SIGNED_UPGRADES:-}" ]; then
        if [ "$ANETBBS_REQUIRE_SIGNED_UPGRADES" = no ]; then _req=no; else _req=yes; fi
        _by=operator
    elif [ "$_req" = no ] && [ "$_by" = operator ]; then
        :
    else
        _req=yes; _by=default
    fi
    install -d -o root -g wheel -m 0755 "$TRUST_DIR" || return 1
    _tmp="$INSTALL_CONF.tmp.$$"
    {
        echo "# Written by install-freebsd.sh / update-freebsd.sh (root). Trusted by"
        echo "# the web upgrade helper. Do not edit; re-run update-freebsd.sh."
        echo "REGISTRY_HOST=$_host"
        echo "REQUIRE_SIGNED_UPGRADES=$_req"
        echo "REQUIRE_SIGNED_SET_BY=$_by"
    } > "$_tmp" && chown root:wheel "$_tmp" && chmod 0644 "$_tmp" && mv -f "$_tmp" "$INSTALL_CONF"
}

# The release trust files from deploy/: trusted signing keys, revoked
# keys and never-install digests. A file with no entries removes the
# installed copy, so a later release can withdraw a key.
install_release_trust() {
    install -d -o root -g wheel -m 0755 "$TRUST_DIR" || return 1
    for _f in release-signers release-revoked-keys release-denylist; do
        _src="$SOURCE_DIR/deploy/$_f"
        { [ -f "$_src" ] && [ ! -L "$_src" ]; } || continue
        if ! grep -qv '^[[:space:]]*\(#\|$\)' "$_src"; then
            rm -f "$TRUST_DIR/$_f"; continue
        fi
        install -o root -g wheel -m 0644 "$_src" "$TRUST_DIR/.$_f.new" \
            && mv -f "$TRUST_DIR/.$_f.new" "$TRUST_DIR/$_f" || return 1
    done
}

# Record the installed release where only root can change it; the web
# upgrade helper installs only releases newer than this.
release_state_read() {
    root_file_ok "$RELEASE_STATE" || return 1
    _v=$(conf_value "$RELEASE_STATE" INSTALLED_VERSION)
    stable_version "$_v" && printf '%s\n' "$_v"
}
release_state_write() {   # release_state_write VERSION [SHA256]
    stable_version "$1" || return 1
    _sha=${2:-}
    printf '%s\n' "$_sha" | grep -qxE '[0-9a-f]{64}' || _sha=""
    install -d -o root -g wheel -m 0755 "$(dirname "$RELEASE_STATE")" || return 1
    _tmp="$(dirname "$RELEASE_STATE")/.release-state.$$"
    {
        echo "# Written by install-freebsd.sh / update-freebsd.sh (root)."
        echo "INSTALLED_VERSION=$1"
        echo "INSTALLED_SHA256=$_sha"
        echo "RECORDED_AT=$(date -u +%Y-%m-%dT%H:%M:%SZ)"
    } > "$_tmp" && chown root:wheel "$_tmp" && chmod 0644 "$_tmp" && mv -f "$_tmp" "$RELEASE_STATE"
}

# Everything the web admin's upgrade and restore need, after the sudo rule.
setup_web_upgrade() {
    install_root_wrappers || return 0
    write_install_conf || warn "Could not write $INSTALL_CONF -- web upgrades will refuse to run"
    install_release_trust || warn "Could not install the release trust files in $TRUST_DIR -- web upgrades will refuse to run"
    if [ "$(conf_value "$INSTALL_CONF" REQUIRE_SIGNED_UPGRADES)" = no ]; then
        warn "Web upgrades accept UNSIGNED releases from $(conf_value "$INSTALL_CONF" REGISTRY_HOST) (set by an operator)."
    else
        ok "Web upgrades accept only releases signed by a key in $TRUST_DIR/release-signers."
    fi
}

# Once the new release is up: record it (the web upgrade helper checks
# this). Returns non-zero only when recording a stable version failed.
record_release() {   # record_release VERSION
    if ! stable_version "$1"; then
        warn "Release version '$1' is not a stable vX.Y.Z -- web upgrades stay off until one is installed"
        return 0
    fi
    if release_state_write "$1" "${ANETBBS_RELEASE_SHA256:-}"; then
        ok "Installed release recorded: $1 ($RELEASE_STATE)"
    else
        bad "Could not record the installed release in $RELEASE_STATE"; return 1
    fi
}
