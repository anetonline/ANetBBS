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

lower() { printf '%s' "$1" | tr '[:upper:]' '[:lower:]'; }

# Run a command as the service user (never as root), with its own HOME.
as_service() { sudo -u "$SERVICE_USER" -H -- "$@"; }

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
