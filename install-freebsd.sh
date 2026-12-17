#!/bin/sh
#
# ANetBBS installer for FreeBSD (tested on FreeBSD 15.1 amd64).
#
#   sh install-freebsd.sh               interactive install, as root
#   sh install-freebsd.sh --defaults    accept every default
#   sh install-freebsd.sh --force       also rewrite .env and the database
#   sh install-freebsd.sh --uninstall   remove an install
#   sh install-freebsd.sh --ports       re-apply the low-port grant after
#                                       changing a port below 1024 in .env
#
# The FreeBSD counterpart of install.sh: same questions, same .env, same
# admin account, with FreeBSD's own tools -- pkg, pw, rc.d services run
# by daemon(8), sysrc, newsyslog, and mac_portacl(4) so the BBS can use
# ports below 1024 without running as root. The program never runs as
# root; root only installs packages and system files.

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

SOURCE_DIR=$(cd "$(dirname "$0")" && pwd)
PYTHON=/usr/local/bin/python3.12
MRC_CLIENT_COMPAT_VERSION="1.3.9"   # the MRC hub's own numbering, see install.sh
RC_DIR=/usr/local/etc/rc.d
SUDOERS_FILE=/usr/local/etc/sudoers.d/anetbbs
NEWSYSLOG_FILE=/usr/local/etc/newsyslog.conf.d/anetbbs.conf
NGINX_SITE=/usr/local/etc/nginx/anetbbs.conf
NGINX_CONF=/usr/local/etc/nginx/nginx.conf
LE_DIR=/usr/local/etc/letsencrypt
SERVICES="anetbbs_web anetbbs anetbbs_mrc_bridge anetbbs_finger anetbbs_binkp anetbbs_mail"

DEF_BBS_NAME="ANetBBS"
DEF_BBS_DESC="A Modern BBS System"
DEF_SERVICE_USER="anetbbs"
DEF_INSTALL_DIR="/usr/local/anetbbs"
DEF_DOMAIN="localhost"
DEF_WEB_PORT=5000
DEF_TELNET_PORT=2233
DEF_SSH_PORT=2234
DEF_ENABLE_TELNET="y"
DEF_ENABLE_SSH="y"
DEF_ENABLE_NGINX="y"
DEF_ENABLE_SSL="n"

lower() { printf '%s' "$1" | tr '[:upper:]' '[:lower:]'; }

# Run a command as the service user (never as root), with its own HOME.
as_service() { sudo -u "$SERVICE_USER" -H -- "$@"; }

# ---------------------------------------------------------------- checks

if [ "$(id -u)" -ne 0 ]; then
    fail "This installer must be run as root."
    echo "  Run: sh install-freebsd.sh   (as root, or with sudo)"
    exit 1
fi
if [ "$(uname -s)" != FreeBSD ]; then
    fail "This is the FreeBSD installer. On Linux, run install.sh."
    exit 1
fi

USE_DEFAULTS=false
FORCE_OVERWRITE=false
MODE=install
for arg in "$@"; do
    case "$arg" in
        --defaults)  USE_DEFAULTS=true ;;
        --force)     FORCE_OVERWRITE=true ;;
        --uninstall) MODE=uninstall ;;
        --ports)     MODE=ports ;;
        -h|--help)   sed -n '3,16p' "$0"; exit 0 ;;
        *) fail "Unknown option: $arg"; exit 1 ;;
    esac
done

ask() {   # ask VAR "prompt" default
    if $USE_DEFAULTS; then
        eval "$1=\$3"
    else
        printf '  %s [%s]: ' "$2" "$3"
        read -r _in
        [ -n "$_in" ] || _in=$3
        eval "$1=\$_in"
    fi
}
ask_yn() {   # ask_yn VAR "prompt" y|n
    ask "$1" "$2" "$3"
    eval "_v=\$$1"
    case "$(lower "$_v")" in y|yes) eval "$1=y" ;; *) eval "$1=n" ;; esac
}
ask_secret() {   # ask_secret VAR "prompt" -- blank means generate one
    if $USE_DEFAULTS; then eval "$1="; return; fi
    while :; do
        printf '  %s (leave blank to auto-generate): ' "$2"
        stty -echo; read -r _p1; stty echo; echo
        if [ -z "$_p1" ]; then eval "$1="; return; fi
        printf '  Confirm password: '
        stty -echo; read -r _p2; stty echo; echo
        if [ "$_p1" = "$_p2" ]; then eval "$1=\$_p1"; return; fi
        warn "Passwords didn't match. Try again."
    done
}

# rc.conf value, with a default.
rcvar() { _v=$(sysrc -n "$1" 2>/dev/null); [ -n "$_v" ] && echo "$_v" || echo "$2"; }

# The rc.d grant of low ports (mac_portacl): ports from .env, applied
# through the anetbbs_portacl rc.d script. Never lowers FreeBSD's own
# root-only check unless mac_portacl is enforcing (the script checks).
apply_low_ports() {   # apply_low_ports ENV_FILE
    _on=-
    for _s in $SERVICES; do
        case "$(sysrc -n "${_s}_enable" 2>/dev/null)" in [Yy][Ee][Ss]) _on="$_on $_s" ;; esac
    done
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
    install -o root -g wheel -m 555 "$SOURCE_DIR/deploy/freebsd/rc.d/anetbbs_portacl" "$RC_DIR/anetbbs_portacl"
    sysrc -q -f /boot/loader.conf mac_portacl_load=YES >/dev/null
    sysrc -q anetbbs_portacl_enable=YES anetbbs_portacl_ports="$_ports" >/dev/null
    [ "$SERVICE_USER" = anetbbs ] || sysrc -q anetbbs_service_user="$SERVICE_USER" >/dev/null
    if service anetbbs_portacl restart >/dev/null; then   # its errors still show
        ok "$SERVICE_USER may bind: $_ports"
        set_status portacl ok
    else
        bad "Could not grant the low ports ($_ports): those listeners will fail to start"
        set_status portacl fail
        return 1
    fi
}

# ---------------------------------------------------------------- --ports

if [ "$MODE" = ports ]; then
    INSTALL_DIR=$(rcvar anetbbs_dir "$DEF_INSTALL_DIR")
    SERVICE_USER=$(rcvar anetbbs_service_user "$DEF_SERVICE_USER")
    [ -f "$INSTALL_DIR/.env" ] || { fail "No $INSTALL_DIR/.env"; exit 1; }
    step "Low ports for $SERVICE_USER from $INSTALL_DIR/.env"
    apply_low_ports "$INSTALL_DIR/.env" || exit 1
    echo "  Restart the services that use them, e.g.: service anetbbs restart"
    exit 0
fi

# ---------------------------------------------------------------- --uninstall

if [ "$MODE" = uninstall ]; then
    printf '%s%s== ANetBBS -- UNINSTALL ==%s\n\n' "$BOLD" "$RED" "$NC"
    printf 'Service user [%s]: ' "$(rcvar anetbbs_service_user anetbbs)"; read -r UNI_USER
    UNI_USER=${UNI_USER:-$(rcvar anetbbs_service_user anetbbs)}
    printf 'Install directory [%s]: ' "$(rcvar anetbbs_dir "$DEF_INSTALL_DIR")"; read -r UNI_DIR
    UNI_DIR=${UNI_DIR:-$(rcvar anetbbs_dir "$DEF_INSTALL_DIR")}
    REAL_UNI_DIR=$(realpath "$UNI_DIR" 2>/dev/null || echo "$UNI_DIR")
    case "$REAL_UNI_DIR" in
        ""|/|/root|/home|/usr/home|/etc|/usr|/usr/local|/bin|/sbin|/lib|/libexec|/boot|/var|/tmp|/dev|/proc|/usr/local/etc|/opt|/srv|/mnt|/media)
            fail "Refusing to uninstall: '$REAL_UNI_DIR' is a system directory."; exit 1 ;;
    esac
    if [ ! -e "$REAL_UNI_DIR/anetbbs/__init__.py" ] && [ ! -e "$REAL_UNI_DIR/VERSION" ]; then
        warn "'$REAL_UNI_DIR' doesn't look like an ANetBBS install."
        printf 'Delete it anyway? Type the FULL path to confirm: '; read -r _c
        [ "$_c" = "$REAL_UNI_DIR" ] || { echo "Aborted."; exit 0; }
    fi
    echo
    warn "This will PERMANENTLY delete: $REAL_UNI_DIR"
    printf 'Type the full path above to confirm removal: '; read -r _c
    [ "$_c" = "$REAL_UNI_DIR" ] || { echo "Aborted (path did not match)."; exit 0; }
    info "Stopping and removing services..."
    for s in $SERVICES; do
        [ -f "$RC_DIR/$s" ] && service "$s" onestop >/dev/null 2>&1
        sysrc -q -x "${s}_enable" >/dev/null 2>&1
        rm -f "$RC_DIR/$s"
    done
    if [ -f "$RC_DIR/anetbbs_portacl" ]; then
        service anetbbs_portacl onestop >/dev/null 2>&1   # removes only this user's rules
        rm -f "$RC_DIR/anetbbs_portacl"
        _rest=$(sysctl -n security.mac.portacl.rules 2>/dev/null)
        [ -n "$_rest" ] || sysrc -q -f /boot/loader.conf -x mac_portacl_load >/dev/null 2>&1
    fi
    sysrc -q -x anetbbs_dir anetbbs_service_user anetbbs_portacl_enable anetbbs_portacl_ports >/dev/null 2>&1
    info "Removing nginx site, sudo rule and log rotation..."
    if [ -f "$NGINX_SITE" ]; then
        rm -f "$NGINX_SITE"
        sed -i '' '/^[[:space:]]*include anetbbs.conf;/d' "$NGINX_CONF" 2>/dev/null
        service nginx onestatus >/dev/null 2>&1 && service nginx reload >/dev/null 2>&1
    fi
    rm -f "$SUDOERS_FILE" "$NEWSYSLOG_FILE"
    rm -rf /var/run/anetbbs
    info "Removing install directory (service logs in /var/log/anetbbs are kept)..."
    rm -rf -- "$REAL_UNI_DIR"
    for n in anetbbs anetbbs-web anetbbs-install anetbbs-upgrade anetbbs-symlinks \
             anetbbs-cleanup anetbbs-cfg anetbbs-monitor anetbbs-console; do
        case "$(readlink "/usr/local/bin/$n" 2>/dev/null)" in
            "$REAL_UNI_DIR"/*) rm -f "/usr/local/bin/$n" ;;
        esac
    done
    info "Removing system user..."
    id "$UNI_USER" >/dev/null 2>&1 && pw userdel -n "$UNI_USER" 2>/dev/null
    info "ANetBBS has been uninstalled. /var/log/anetbbs was left for you to keep or delete."
    exit 0
fi

# ---------------------------------------------------------------- questions

printf '%s%s' "$BOLD" "$CYAN"
echo "=================================================="
echo "        ANetBBS installer for FreeBSD"
echo "=================================================="
printf '%s\n' "$NC"
. /etc/os-release 2>/dev/null
OS_PRETTY="FreeBSD $(freebsd-version -u 2>/dev/null || uname -r) $(uname -m)"
info "Detected: $OS_PRETTY"
case "$(uname -m):$(freebsd-version -u 2>/dev/null)" in
    amd64:15.*) ;;
    *) warn "Tested on FreeBSD 15.1 amd64. Other versions and arm64 are not tested yet." ;;
esac
if [ "$(sysctl -n security.jail.jailed 2>/dev/null)" = 1 ]; then
    warn "Running in a jail: ports below 1024 can only be granted on the host (mac_portacl)."
fi

printf '\n%s  -- Install Mode --%s\n' "$BOLD" "$NC"
echo "  production  = Full public BBS with HTTPS. We install nginx + a"
echo "                Let's Encrypt cert on YOUR domain. Needs ports"
echo "                80/443 reachable from the internet."
echo ""
echo "  behind      = You already run another web server that owns"
echo "                ports 80/443. ANetBBS binds 0.0.0.0:8080 --"
echo "                reverse-proxy to it from your existing server."
echo ""
echo "  test        = Local sandbox. ANetBBS binds 127.0.0.1:8080 -- only"
echo "                reachable from this box itself (or an SSH tunnel)."
echo ""
ask INSTALL_MODE "Install mode (production/behind/test)" "production"
INSTALL_MODE=$(lower "$INSTALL_MODE")
case "$INSTALL_MODE" in
    test)
        DEF_DOMAIN=localhost; DEF_ENABLE_NGINX=n; DEF_ENABLE_SSL=n; DEF_ENABLE_MSP=n
        DEF_ENABLE_FINGER=n; DEF_ENABLE_BINKP=n; DEF_ENABLE_MAIL=n; DEF_WEB_PORT=8080
        WEB_BIND=127.0.0.1 ;;
    behind)
        DEF_DOMAIN=localhost; DEF_ENABLE_NGINX=n; DEF_ENABLE_SSL=n; DEF_ENABLE_MSP=n
        DEF_ENABLE_FINGER=n; DEF_ENABLE_BINKP=y; DEF_ENABLE_MAIL=n; DEF_WEB_PORT=8080
        WEB_BIND=0.0.0.0 ;;
    *)
        [ "$INSTALL_MODE" = production ] || warn "Unrecognized mode '$INSTALL_MODE' -- using production"
        INSTALL_MODE=production
        DEF_ENABLE_NGINX=y; DEF_ENABLE_SSL=y; DEF_ENABLE_MSP=y; DEF_ENABLE_FINGER=y
        DEF_ENABLE_BINKP=y; DEF_ENABLE_MAIL=n; DEF_WEB_PORT=5000; WEB_BIND=0.0.0.0 ;;
esac

printf '\n%s  -- BBS Settings --%s\n' "$BOLD" "$NC"
ask BBS_NAME     "BBS Name"        "$DEF_BBS_NAME"
ask BBS_DESC     "BBS Description" "$DEF_BBS_DESC"
ask BBS_LOCATION "BBS Location (e.g. city, state/region, country)" ""

printf '\n%s  -- System Settings --%s\n' "$BOLD" "$NC"
ask SERVICE_USER "System service user" "$DEF_SERVICE_USER"
ask INSTALL_DIR  "Install directory"   "$DEF_INSTALL_DIR"
case "$INSTALL_DIR" in /*) ;; *) fail "Install directory must be an absolute path."; exit 1 ;; esac
case "$SERVICE_USER" in
    root|toor|daemon|operator|bin|tty|kmem|games|news|man|sshd|smmsp|mailnull|bind|unbound|proxy|_pflogd|_dhcp|uucp|pop|auditdistd|www|nobody|_ypldap|hast|tests|_tss)
        fail "'$SERVICE_USER' is a system account; pick a dedicated user (default: anetbbs)."; exit 1 ;;
esac

printf '\n%s  -- Sysop Admin Account --%s\n' "$BOLD" "$NC"
ask SYSOP_NAME "Sysop username (your handle / login)" "$BBS_NAME Sysop"
ADMIN_USER=$SYSOP_NAME
ask_secret ADMIN_PASS "Sysop password"
if [ -z "$ADMIN_PASS" ]; then
    ADMIN_PASS=$(openssl rand -base64 16 | tr -d '\n=/+' | cut -c1-20)
    [ -n "$ADMIN_PASS" ] || { fail "Could not generate an admin password."; exit 1; }
    ADMIN_PASS_GENERATED=true
    info "  Auto-generated admin password."
else
    ADMIN_PASS_GENERATED=false
fi

printf '\n%s  -- Network Settings --%s\n' "$BOLD" "$NC"
ask DOMAIN      "Domain / hostname" "$DEF_DOMAIN"
ask WEB_PORT    "Web port"          "$DEF_WEB_PORT"
ask TELNET_PORT "Telnet port"       "$DEF_TELNET_PORT"
ask SSH_PORT    "SSH port"          "$DEF_SSH_PORT"
for _p in "$WEB_PORT" "$TELNET_PORT" "$SSH_PORT"; do
    case "$_p" in ''|*[!0-9]*) fail "Not a port number: $_p"; exit 1 ;; esac
done
if [ "$SSH_PORT" = 22 ] && sockstat -4l -6l 2>/dev/null | awk '{print $6}' | grep -q '[:.]22$'; then
    warn "Port 22 is already in use (FreeBSD's own sshd). Pick another SSH port for the BBS."
fi
MRC_BRIDGE_PORT_DEFAULT=$((WEB_PORT + 1))

printf '\n%s  -- Services to Enable --%s\n' "$BOLD" "$NC"
ask_yn ENABLE_TELNET "Enable Telnet server? (y/n)" "$DEF_ENABLE_TELNET"
ask_yn ENABLE_SSH    "Enable SSH server? (y/n)"    "$DEF_ENABLE_SSH"
ask_yn ENABLE_NGINX  "Enable nginx reverse proxy? (y/n)" "$DEF_ENABLE_NGINX"
ask_yn ENABLE_MRC    "Install MRC bridge service (inter-BBS chat)? (y/n)" "y"
MRC_BACKEND=native
if [ "$ENABLE_MRC" = y ]; then
    echo "  (The 'mystic' MRC backend runs a Linux-only program, so FreeBSD uses the native bridge.)"
fi
ask_yn ENABLE_MSP    "Enable inter-BBS Instant Messaging (MSP/SYSTAT, privileged ports 18/11)? (y/n)" "$DEF_ENABLE_MSP"
ask_yn ENABLE_FINGER "Enable Finger service (RFC 1288, privileged port 79)? (y/n)" "$DEF_ENABLE_FINGER"
ask_yn ENABLE_BINKP  "Enable BinkP listener for FidoNet inbound mail (port 24554)? (y/n)" "$DEF_ENABLE_BINKP"
ask_yn ENABLE_MAIL   "Enable Internet Mail (SMTP receiver, PRIVILEGED PORT 25)? Directly internet-facing; see docs/40-internet-mail.md first. (y/n)" "$DEF_ENABLE_MAIL"
ENABLE_SSL=n
if [ "$DOMAIN" != localhost ] && [ "$ENABLE_NGINX" = y ] && [ "$INSTALL_MODE" = production ]; then
    ask_yn ENABLE_SSL "Enable SSL via Let's Encrypt? (y/n)" "$DEF_ENABLE_SSL"
fi

printf '\n%s  -- Optional Components --%s\n' "$BOLD" "$NC"
ask_yn INSTALL_DOSBOX "Install DOSBox-staging for DOS door games? (y/n)" "n"
ask_yn INSTALL_CLAMAV "Install ClamAV for upload virus scanning? (y/n)" "n"
ask_yn INSTALL_LHASA  "Install lhasa for .lzh archive description extraction? (y/n)" "n"
ask_yn INSTALL_SIXEL  "Install chafa + libsixel for terminal image viewing (RSS reader + Image Gallery)? (y/n)" "n"
echo "  (dosemu2 and the Mystic BBS runtime are Linux programs: not offered on FreeBSD.)"

SECRET_KEY=$(openssl rand -hex 32)
[ -n "$SECRET_KEY" ] || { fail "Could not generate SECRET_KEY."; exit 1; }

yesno() { [ "$1" = y ] && echo "${2:-Enabled}" || echo "Disabled"; }
printf '\n%s%s  Installation Summary%s\n' "$BOLD" "$CYAN" "$NC"
echo "  Mode:            $INSTALL_MODE"
echo "  BBS Name:        $BBS_NAME"
echo "  Description:     $BBS_DESC"
echo "  Location:        ${BBS_LOCATION:-(not set)}"
echo "  System User:     $SERVICE_USER"
echo "  Install Dir:     $INSTALL_DIR"
echo "  Admin User:      $ADMIN_USER"
if $ADMIN_PASS_GENERATED; then echo "  Admin Password:  $ADMIN_PASS (auto-generated)"; else echo "  Admin Password:  ********"; fi
echo "  Domain:          $DOMAIN"
echo "  Web Port:        $WEB_PORT (bind $WEB_BIND)"
echo "  Telnet:          $(yesno "$ENABLE_TELNET" "Enabled (port $TELNET_PORT)")"
echo "  SSH:             $(yesno "$ENABLE_SSH" "Enabled (port $SSH_PORT)")"
echo "  nginx:           $(yesno "$ENABLE_NGINX")"
echo "  SSL:             $(yesno "$ENABLE_SSL")"
echo "  Inter-BBS IM:    $(yesno "$ENABLE_MSP" "Enabled (MSP/18, SYSTAT/11)")"
echo "  Finger:          $(yesno "$ENABLE_FINGER" "Enabled (port 79)")"
echo "  BinkP:           $(yesno "$ENABLE_BINKP" "Enabled (port 24554)")"
echo "  Internet Mail:   $(yesno "$ENABLE_MAIL" "Enabled (port 25)")"
echo "  OS:              $OS_PRETTY"
if [ "$ENABLE_MSP" = y ] || [ "$ENABLE_FINGER" = y ] || [ "$ENABLE_MAIL" = y ] \
        || [ "$WEB_PORT" -lt 1024 ] || [ "$TELNET_PORT" -lt 1024 ] || [ "$SSH_PORT" -lt 1024 ]; then
    echo ""
    echo "  Ports below 1024: FreeBSD lets only root open them, and the BBS never"
    echo "  runs as root. The installer grants $SERVICE_USER exactly the low ports it"
    echo "  needs with mac_portacl(4):"
    echo "    - /boot/loader.conf:   mac_portacl_load=\"YES\""
    echo "    - /etc/rc.conf:        anetbbs_portacl_enable=\"YES\", anetbbs_portacl_ports=\"...\""
    echo "    - rc.d script anetbbs_portacl sets the rules at boot, keeping any"
    echo "      rules you already have, and only lowers"
    echo "      net.inet.ip.portrange.reservedhigh once mac_portacl is enforcing."
fi
echo ""
if ! $USE_DEFAULTS; then
    printf '  Proceed with installation? [Y/n]: '; read -r GO
    case "$(lower "$GO")" in n|no) echo "Aborted."; exit 0 ;; esac
fi

# ---------------------------------------------------------------- 1. pkg

step "Step 1/9: Preparing pkg"
if ! pkg -N >/dev/null 2>&1; then
    env ASSUME_ALWAYS_YES=yes pkg bootstrap -f >/dev/null 2>&1 || { fail "pkg bootstrap failed"; exit 1; }
fi
if pkg update -q; then ok "Package catalogue up to date"; else warn "pkg update failed -- trying with the cached catalogue"; fi

# Installs what is missing and leaves installed packages alone: upgrading
# the sysop's packages is pkg upgrade's job, not this installer's.
pkg_install() {   # pkg_install NAME... ; 0 if all are installed afterwards
    _missing=""
    for _n in "$@"; do pkg info -e "$_n" || _missing="$_missing $_n"; done
    [ -z "$_missing" ] && return 0
    pkg install -y -q $_missing >/dev/null 2>&1
}

# ---------------------------------------------------------------- 2. required

step "Step 2/9: Installing required packages"
# Pillow and cryptography have no FreeBSD wheels: pip builds them, which
# needs the image libraries and rust present first.
REQUIRED_PKGS="python312 py312-sqlite3 git rsync lrzsz sudo rust libffi jpeg-turbo freetype2 webp"
REQUIRED_FAILED=""
for p in $REQUIRED_PKGS; do
    if pkg_install "$p"; then ok "$p"; else bad "$p -- FAILED"; REQUIRED_FAILED="$REQUIRED_FAILED $p"; fi
done
if [ -n "$REQUIRED_FAILED" ]; then
    fail "These REQUIRED packages could not be installed:$REQUIRED_FAILED"
    echo "  Check pkg: pkg update -f && pkg upgrade, then re-run this installer."
    exit 1
fi
set_status required_pkgs ok

# ---------------------------------------------------------------- 3. optional

step "Step 3/9: Installing optional packages"
if pkg_install node npm; then ok "node + npm (JavaScript door games)"; else warn "node/npm failed -- JavaScript doors won't run"; fi
if [ "$ENABLE_NGINX" = y ]; then
    if pkg_install nginx; then ok "nginx"; set_status nginx_pkg ok
    else warn "nginx failed to install. You can set up a reverse proxy manually later."; set_status nginx_pkg fail; fi
fi
if [ "$ENABLE_SSL" = y ]; then
    if pkg_install py312-certbot py312-certbot-nginx; then ok "certbot + nginx plugin"
    else warn "certbot failed to install -- SSL will be skipped"; ENABLE_SSL=n; fi
fi
if [ "$INSTALL_DOSBOX" = y ]; then
    if pkg_install dosbox-staging; then ok "dosbox-staging"
    elif pkg_install dosbox; then ok "dosbox"
    else warn "DOSBox failed to install"; fi
fi
if [ "$INSTALL_CLAMAV" = y ]; then
    if pkg_install clamav; then
        sysrc -q clamav_freshclam_enable=YES clamav_clamd_enable=YES >/dev/null
        service clamav_freshclam start >/dev/null 2>&1
        ok "clamav (signatures download in the background; clamd starts once they arrive)"
    else warn "ClamAV failed to install"; fi
fi
if [ "$INSTALL_LHASA" = y ]; then
    if pkg_install lhasa; then ok "lhasa"; else warn "lhasa failed to install"; fi
fi
if [ "$INSTALL_SIXEL" = y ]; then
    if pkg_install chafa libsixel; then ok "chafa + libsixel"; set_status terminal_images ok
    else warn "chafa/libsixel failed to install"; set_status terminal_images fail; fi
fi

# ---------------------------------------------------------------- trust check

# Same rule as install.sh (audit H-1): root must not install over files
# the service account controls, since root then trusts them.
_untrusted=""
if [ -e "$INSTALL_DIR" ] && [ "$SOURCE_DIR" != "$INSTALL_DIR" ]; then
    if [ -L "$INSTALL_DIR" ] || [ "$(stat -f %u "$INSTALL_DIR")" != 0 ]; then
        _untrusted="$INSTALL_DIR is not owned by root"
    elif [ -n "$(find "$INSTALL_DIR" -mindepth 1 ! -uid 0 -print 2>/dev/null | head -1)" ]; then
        _untrusted="$INSTALL_DIR already contains files not owned by root"
    fi
fi
if id "$SERVICE_USER" >/dev/null 2>&1 && pgrep -U "$SERVICE_USER" >/dev/null 2>&1; then
    _untrusted="${_untrusted:+$_untrusted; }processes are running as $SERVICE_USER"
fi
if id "$SERVICE_USER" >/dev/null 2>&1; then
    _svc_gid=$(id -g "$SERVICE_USER")
    if [ -n "$(find "$SOURCE_DIR" \( -user "$SERVICE_USER" -o -perm -0002 -o \( -perm -0020 -group "$_svc_gid" \) \) -print 2>/dev/null | head -1)" ]; then
        _untrusted="${_untrusted:+$_untrusted; }this installer ($SOURCE_DIR) can be modified by $SERVICE_USER"
    fi
fi
if [ -n "$_untrusted" ] && [ "${ANETBBS_REINSTALL_TRUSTS_SERVICE_ACCOUNT:-}" != yes ]; then
    fail "Refusing to install as root: $_untrusted."
    echo "  To upgrade an existing installation, run the new release's update-freebsd.sh as root."
    echo "  To reinstall over it anyway, accepting that the service account could take"
    echo "  over root through files it controls, re-run with:"
    echo "    ANETBBS_REINSTALL_TRUSTS_SERVICE_ACCOUNT=yes sh install-freebsd.sh"
    exit 1
elif [ -n "$_untrusted" ]; then
    warn "Reinstalling over a tree the service account controls ($_untrusted) -- operator override set."
fi

# ---------------------------------------------------------------- 4. user

step "Step 4/9: Creating system user and directories"
if id "$SERVICE_USER" >/dev/null 2>&1; then
    info "User '$SERVICE_USER' already exists."
else
    pw useradd -n "$SERVICE_USER" -c "ANetBBS" -d "$INSTALL_DIR" -s /usr/sbin/nologin -w no ||
        { fail "Could not create user '$SERVICE_USER'"; exit 1; }
    ok "Created system user: $SERVICE_USER"
fi
mkdir -p "$INSTALL_DIR"
ok "Install directory: $INSTALL_DIR"

# ---------------------------------------------------------------- 5. files

step "Step 5/9: Deploying application files"
if [ "$SOURCE_DIR" != "$INSTALL_DIR" ]; then
    info "Copying files from $SOURCE_DIR to $INSTALL_DIR ..."
    rsync -a --exclude='.git' --exclude='venv' --exclude='__pycache__' \
          --exclude='*.pyc' --exclude='data/*.db' \
          --exclude='/mrc/bridge/config.json' \
          --exclude='/mrc/bridge/config/' \
          --exclude='/mrc/bridge/data-*/' \
          "$SOURCE_DIR/" "$INSTALL_DIR/" || { fail "Copying files failed"; exit 1; }
    ok "Files deployed"
else
    info "Already running from the install directory."
fi
for d in data data/uploads data/avatars data/games data/dos-games data/echomail data/mrc \
         data/text data/text/menus data/mods data/mods/text data/mods/text/menus data/mods/core \
         logs anetbbs/logs; do
    mkdir -p "$INSTALL_DIR/$d"
done
ok "Data directories created"
chown -R "$SERVICE_USER":"$SERVICE_USER" "$INSTALL_DIR"
chmod -R u+rwX "$INSTALL_DIR"
chmod 755 "$INSTALL_DIR" "$INSTALL_DIR/data" "$INSTALL_DIR/logs"
[ -d "$INSTALL_DIR/anetbbs/games/sbbs_stubs" ] && chmod -R g+rX,o+rX "$INSTALL_DIR/anetbbs/games/sbbs_stubs"
[ -d "$INSTALL_DIR/doors" ] && chmod -R g+rwX "$INSTALL_DIR/doors"
ok "Ownership and permissions set to $SERVICE_USER"
set_status files ok

# ---------------------------------------------------------------- 6. python

step "Step 6/9: Setting up Python environment"
VENV_DIR="$INSTALL_DIR/venv"
if [ ! -d "$VENV_DIR" ]; then
    as_service "$PYTHON" -m venv "$VENV_DIR" || { fail "Could not create the Python virtual environment."; exit 1; }
    ok "Virtual environment created"
else
    info "Virtual environment already exists."
fi
as_service "$VENV_DIR/bin/pip" install --upgrade pip --quiet 2>/dev/null
info "Installing ANetBBS Python dependencies (FreeBSD builds some from source: several minutes)..."
PIP_LOG=$(mktemp -t anetbbs-pip)
cd "$INSTALL_DIR" || exit 1
if as_service env CPPFLAGS=-I/usr/local/include LDFLAGS=-L/usr/local/lib \
        "$VENV_DIR/bin/pip" install --prefer-binary -e "$INSTALL_DIR" >"$PIP_LOG" 2>&1; then
    ok "Python dependencies installed"
    set_status python ok
else
    fail "pip install failed -- last lines:"
    tail -25 "$PIP_LOG" | sed 's/^/    /'
    set_status python fail
fi
rm -f "$PIP_LOG"
if [ "$(get_status python)" = ok ]; then
    if as_service "$VENV_DIR/bin/python" -c "from anetbbs.main import main; from anetbbs.web_app import create_app" >/dev/null 2>&1; then
        ok "anetbbs package verified"
    else
        fail "anetbbs package failed to import"
        set_status python fail
    fi
fi
for n in anetbbs anetbbs-web anetbbs-install anetbbs-upgrade anetbbs-symlinks \
         anetbbs-cleanup anetbbs-cfg anetbbs-monitor anetbbs-console; do
    [ -e "$VENV_DIR/bin/$n" ] && ln -sfn "$VENV_DIR/bin/$n" "/usr/local/bin/$n"
done
ok "Sysop console tools linked into /usr/local/bin"

# ---------------------------------------------------------------- 7. config

step "Step 7/9: Generating configuration"
ENV_FILE="$INSTALL_DIR/.env"
tf() { [ "$1" = y ] && echo true || echo false; }
if [ -f "$ENV_FILE" ] && ! $FORCE_OVERWRITE; then
    info ".env already exists -- keeping it (use --force to overwrite)"
    skip ".env preserved"
else
    BBS_DOMAIN=${DOMAIN%.}
    case "$(lower "$BBS_DOMAIN")" in
        localhost|*.localhost|127.0.0.1|0.0.0.0|::1|'[::1]'|::|'[::]') BBS_DOMAIN="" ;;
    esac
    DOSBOX_BIN=$(command -v dosbox-staging || command -v dosbox || echo /usr/local/bin/dosbox-staging)
    NODE_BIN=$(command -v node || echo /usr/local/bin/node)
    rm -f "$ENV_FILE"
    (
    umask 177
    cat > "$ENV_FILE" <<ENVEOF
# ANetBBS Configuration
# Generated by install-freebsd.sh on $(date)

# Environment
FLASK_ENV=production

# Security
SECRET_KEY=$SECRET_KEY
# true only when the web interface is served over HTTPS; with true a
# browser drops the session cookie on plain HTTP and login fails.
SESSION_COOKIE_SECURE=$(tf "$ENABLE_SSL")

# Database -- absolute path so it works from any working directory
DATABASE_URL=sqlite:///${INSTALL_DIR}/data/anetbbs.db

# Telnet Server
TELNET_ENABLED=$(tf "$ENABLE_TELNET")
TELNET_HOST=0.0.0.0
TELNET_PORT=$TELNET_PORT

# SSH Server
SSH_ENABLED=$(tf "$ENABLE_SSH")
SSH_HOST=0.0.0.0
SSH_PORT=$SSH_PORT
SSH_HOST_KEY_FILE=${INSTALL_DIR}/data/ssh_host_key

# rlogin (disabled). Port 513 is below 1024: after enabling it, run
# install-freebsd.sh --ports as root so the BBS may bind it.
RLOGIN_ENABLED=false
RLOGIN_HOST=0.0.0.0
RLOGIN_PORT=513

# PETSCII (Commodore 64/128 terminals) -- off by default
PETSCII40_ENABLED=false
PETSCII40_HOST=0.0.0.0
PETSCII40_PORT=6400
PETSCII80_ENABLED=false
PETSCII80_HOST=0.0.0.0
PETSCII80_PORT=6401

# Web Server (WEB_BIND is what deploy/serve.py binds)
WEB_HOST=0.0.0.0
WEB_BIND=$WEB_BIND
WEB_PORT=$WEB_PORT

# Trust X-Forwarded-* from the reverse proxy: only true when this
# installer put nginx in front. See docs/SECURITY.md before changing it.
TRUST_PROXY_HEADERS=$(tf "$ENABLE_NGINX")

# Application
BBS_NAME=$BBS_NAME
BBS_DESCRIPTION=$BBS_DESC
BBS_LOCATION=$BBS_LOCATION
BBS_DOMAIN=$BBS_DOMAIN
SYSOP_NAME=$SYSOP_NAME

# Inter-BBS Instant Messaging (MSP / RFC 1312, ports 18 TCP + 11 UDP)
MSP_ENABLED=$(tf "$ENABLE_MSP")
SYSTAT_ENABLED=$(tf "$ENABLE_MSP")

# Logging
LOG_LEVEL=INFO

# Games
GAMES_ENABLED=true
GAMES_MAX_NODES=10
GAMES_SESSION_TIMEOUT=3600
DOSBOX_PATH=$DOSBOX_BIN
DOSEMU_PATH=
NODEJS_PATH=$NODE_BIN
MYSTIC_PYTHON_PATH=
MYSTIC_BBS_PATH=
MYSTIC_MPLC_PATH=

# Echomail
ECHOMAIL_ENABLED=true
ECHOMAIL_POLL_ENABLED=true
ECHOMAIL_ORIGIN_LINE=$BBS_NAME - $BBS_DESC
ECHOMAIL_TEAR_LINE=--- $BBS_NAME

# MRC Bridge
MRC_BRIDGE_HOST=localhost
MRC_BRIDGE_PORT=$MRC_BRIDGE_PORT_DEFAULT
MRC_BRIDGE_USE_SSL=false
MRC_BRIDGE_WS_PATH=/mrcws
# Which services this install runs (also the rc.d services enabled)
BINKP_ENABLED=$(tf "$ENABLE_BINKP")
FINGER_ENABLED=$(tf "$ENABLE_FINGER")
MAIL_ENABLED=$(tf "$ENABLE_MAIL")
MRC_BRIDGE_ENABLED=$(tf "$ENABLE_MRC")
ENVEOF
    )
    chown "$SERVICE_USER":"$SERVICE_USER" "$ENV_FILE"
    chmod 600 "$ENV_FILE"
    ok ".env generated"
fi

SSH_KEY_FILE="$INSTALL_DIR/data/ssh_host_key"
if [ "$ENABLE_SSH" = y ]; then
    [ -f "$SSH_KEY_FILE" ] || as_service ssh-keygen -t rsa -b 2048 -f "$SSH_KEY_FILE" -N "" -q
    [ -f "${SSH_KEY_FILE}_ed25519" ] || as_service ssh-keygen -t ed25519 -f "${SSH_KEY_FILE}_ed25519" -N "" -q
    for k in "$SSH_KEY_FILE" "${SSH_KEY_FILE}_ed25519"; do
        [ -f "$k" ] && chmod 600 "$k" && chmod 644 "$k.pub" 2>/dev/null
    done
    ok "SSH host keys present"
fi
as_service touch "$INSTALL_DIR/logs/anetbbs.log"

MRC_CONFIG_FILE="$INSTALL_DIR/mrc/bridge/config.json"
if ! as_service test -e "$MRC_CONFIG_FILE" && ! as_service test -L "$MRC_CONFIG_FILE"; then
    as_service mkdir -p "$INSTALL_DIR/mrc/bridge"
    if [ "$DOMAIN" = localhost ]; then INFO_WEB=""
    elif [ "$ENABLE_SSL" = y ]; then INFO_WEB="https://$DOMAIN"
    else INFO_WEB="http://$DOMAIN"; fi
    if [ "$DOMAIN" = localhost ] || [ "$ENABLE_TELNET" != y ]; then INFO_TELNET=""; else INFO_TELNET="$DOMAIN:$TELNET_PORT"; fi
    if [ "$DOMAIN" = localhost ] || [ "$ENABLE_SSH" != y ]; then INFO_SSH=""; else INFO_SSH="$DOMAIN:$SSH_PORT"; fi
    as_service env MRC_BACKEND="$MRC_BACKEND" BBS_NAME="$BBS_NAME" \
        PLATFORM_INFO="ANETBBS/FreeBSD.$(uname -m)/$MRC_CLIENT_COMPAT_VERSION" \
        INFO_WEB="$INFO_WEB" INFO_TELNET="$INFO_TELNET" INFO_SSH="$INFO_SSH" \
        ADMIN_USER="$ADMIN_USER" BBS_DESC="$BBS_DESC" \
        MRC_BRIDGE_PORT="$MRC_BRIDGE_PORT_DEFAULT" MRC_DATA_DIR="$INSTALL_DIR/data/mrc" \
        MRC_CONFIG_FILE="$MRC_CONFIG_FILE" "$PYTHON" -I <<'MRCPYEOF'
import json, os
config = {
    "mrc_backend": os.environ['MRC_BACKEND'],
    "mrc_host": "mrc.bottomlessabyss.net",
    "mrc_port": 5001,
    "use_ssl": True,
    "bridge_bbs": os.environ['BBS_NAME'],
    "platform_info": os.environ['PLATFORM_INFO'],
    "bbs_website": os.environ['INFO_WEB'],
    "bbs_telnet": os.environ['INFO_TELNET'],
    "bbs_ssh": os.environ['INFO_SSH'],
    "bbs_sysop": os.environ['ADMIN_USER'],
    "bbs_description": os.environ['BBS_DESC'],
    "capabilities": ["MCI", "MSGEXT", "CTCP"],
    "web_listen_host": "127.0.0.1",
    "web_listen_port": int(os.environ['MRC_BRIDGE_PORT']),
    "mrc_tcp_enabled": False,
    "mrc_tcp_listen_host": "127.0.0.1",
    "mrc_tcp_listen_port": 5010,
    "mrc_stats_file_path": "",
    "message_rate_seconds": 0.5,
    "iamhere_interval_seconds": 60,
    "log_level": "INFO",
    "data_dir": os.environ['MRC_DATA_DIR'],
}
fd = os.open(os.environ['MRC_CONFIG_FILE'], os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o640)
with os.fdopen(fd, 'w') as f:
    json.dump(config, f, indent=2)
    f.write('\n')
MRCPYEOF
    ok "MRC bridge config.json generated (sysop: $ADMIN_USER, BBS: $BBS_NAME)"
else
    skip "mrc/bridge/config.json preserved (delete it and re-run to regenerate)"
fi

DB_FILE="$INSTALL_DIR/data/anetbbs.db"
if [ -f "$DB_FILE" ] && $FORCE_OVERWRITE; then
    DB_BAK="$DB_FILE.bak.$(date +%Y%m%d%H%M%S)"
    as_service cp "$DB_FILE" "$DB_BAK"
    as_service rm -f "$DB_FILE" "$DB_FILE-journal" "$DB_FILE-wal" "$DB_FILE-shm"
    ok "Old database backed up to $(basename "$DB_BAK"); a fresh one will be created"
elif [ -f "$DB_FILE" ]; then
    info "Existing database found -- keeping it (missing tables are added)"
fi

ADMIN_PRESERVED=false
if [ "$(get_status python)" != ok ]; then
    warn "Skipping admin account setup -- the Python environment failed to install."
else
    PY_FORCE=$($FORCE_OVERWRITE && echo True || echo False)
    # The app's own start-up logging goes here, shown only if this fails.
    ADMIN_LOG=$(mktemp -t anetbbs-admin)
    # ANETBBS_SCHEMA_MIGRATE_ONLY: a one-shot script -- create_app() starts
    # none of the service's background threads (pollers, MSP listeners).
    ADMIN_RESULT=$(as_service env ANETBBS_SCHEMA_MIGRATE_ONLY=1 PYTHONWARNINGS=ignore \
        INSTALL_DIR="$INSTALL_DIR" ADMIN_USER="$ADMIN_USER" \
        ADMIN_PASS="$ADMIN_PASS" DOMAIN="$DOMAIN" ENV_FILE="$ENV_FILE" \
        PY_FORCE_OVERWRITE="$PY_FORCE" "$VENV_DIR/bin/python" 2>"$ADMIN_LOG" <<'ADMINEOF'
import os, sys
install_dir = os.environ['INSTALL_DIR']
admin_user = os.environ['ADMIN_USER']
admin_pass = os.environ['ADMIN_PASS']
domain = os.environ['DOMAIN']
sys.path.insert(0, install_dir)
os.chdir(install_dir)
os.environ['FLASK_ENV'] = 'production'
os.environ['DATABASE_URL'] = 'sqlite:///' + os.path.join(install_dir, 'data', 'anetbbs.db')
from dotenv import load_dotenv
load_dotenv(os.environ['ENV_FILE'])
from anetbbs.web_app import create_app
from anetbbs.models import db, User
force_overwrite = os.environ['PY_FORCE_OVERWRITE'] == 'True'
app = create_app('production')
os.umask(0o177)
with app.app_context():
    db.create_all()
    user = User.query.filter_by(username=admin_user).first()
    if user is None:
        user = User(username=admin_user, email=f'{admin_user}@{domain}', is_admin=True)
        user.set_password(admin_pass)
        db.session.add(user)
        db.session.commit()
        print('CREATED')
    elif force_overwrite:
        user.set_password(admin_pass)
        user.is_admin = True
        db.session.commit()
        print('UPDATED')
    else:
        print('PRESERVED')
    if admin_user != 'admin':
        stray = User.query.filter_by(username='admin', is_admin=True).first()
        if stray is not None and stray.last_login is None:
            db.session.delete(stray)
            db.session.commit()
            # its password file, like the Windows setup does
            try:
                os.remove(os.path.join(install_dir, 'data', 'admin_password.txt'))
            except OSError:
                pass
            print('STRAY_ADMIN_REMOVED')
ADMINEOF
    )
    ADMIN_RC=$?
    if [ $ADMIN_RC -eq 0 ]; then
        case "$ADMIN_RESULT" in
            *PRESERVED*) ADMIN_PRESERVED=true
                         ok "Existing sysop account preserved ($ADMIN_USER) -- password NOT changed (use --force to reset it)" ;;
            *)           ok "Admin account configured ($ADMIN_USER)" ;;
        esac
        case "$ADMIN_RESULT" in *STRAY_ADMIN_REMOVED*)
            ok "Removed an unused, auto-generated 'admin' fallback account" ;; esac
    else
        bad "Could not configure the admin account:"
        tail -25 "$ADMIN_LOG" | sed 's/^/    /'
        echo "    Fix the error above, then re-run this installer."
    fi
    rm -f "$ADMIN_LOG"
fi
chown -R "$SERVICE_USER":"$SERVICE_USER" "$INSTALL_DIR/data"
chmod 755 "$INSTALL_DIR/data"
# SQLite gives a new -wal/-shm the database's mode, but these can already
# exist from the setup step above (created while the database was still
# 644), and they hold the same data: lock them down too.
chmod 600 "$INSTALL_DIR"/data/*.db "$INSTALL_DIR"/data/*.db-wal "$INSTALL_DIR"/data/*.db-shm 2>/dev/null
set_status config ok

# ---------------------------------------------------------------- 8. services

step "Step 8/9: Installing rc.d services"
for s in $SERVICES; do
    [ -f "$RC_DIR/$s" ] && service "$s" onestop >/dev/null 2>&1
done
install -d -o root -g wheel -m 755 /var/run/anetbbs
install -d -o root -g "$SERVICE_USER" -m 750 /var/log/anetbbs
[ "$INSTALL_DIR" = "$DEF_INSTALL_DIR" ] && sysrc -q -x anetbbs_dir >/dev/null 2>&1 || sysrc -q anetbbs_dir="$INSTALL_DIR" >/dev/null
[ "$SERVICE_USER" = "$DEF_SERVICE_USER" ] && sysrc -q -x anetbbs_service_user >/dev/null 2>&1 || sysrc -q anetbbs_service_user="$SERVICE_USER" >/dev/null

# The services this install runs, like install.sh's systemd units.
WANTED="anetbbs_web"
{ [ "$ENABLE_TELNET" = y ] || [ "$ENABLE_SSH" = y ]; } && WANTED="$WANTED anetbbs"
[ "$ENABLE_MRC" = y ]    && WANTED="$WANTED anetbbs_mrc_bridge"
[ "$ENABLE_FINGER" = y ] && WANTED="$WANTED anetbbs_finger"
[ "$ENABLE_BINKP" = y ]  && WANTED="$WANTED anetbbs_binkp"
[ "$ENABLE_MAIL" = y ]   && WANTED="$WANTED anetbbs_mail"
for s in $SERVICES; do
    case " $WANTED " in
        *" $s "*)
            install -o root -g wheel -m 555 "$SOURCE_DIR/deploy/freebsd/rc.d/$s" "$RC_DIR/$s"
            sysrc -q "${s}_enable=YES" >/dev/null
            ok "$s" ;;
        *)
            sysrc -q -x "${s}_enable" >/dev/null 2>&1
            rm -f "$RC_DIR/$s" ;;
    esac
done

# The web admin's start/stop/restart buttons: exactly these commands.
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

install -d -m 755 /usr/local/etc/newsyslog.conf.d
sed "s/anetbbs:anetbbs/$SERVICE_USER:$SERVICE_USER/" "$SOURCE_DIR/deploy/freebsd/newsyslog.anetbbs.conf" > "$NEWSYSLOG_FILE"
chmod 644 "$NEWSYSLOG_FILE"
ok "Log rotation ($NEWSYSLOG_FILE)"

apply_low_ports "$ENV_FILE"

if [ "$(get_status python)" != ok ]; then
    warn "Not starting services -- the Python environment is not installed."
else
    for s in $WANTED; do service "$s" start >/dev/null 2>&1; done
    sleep 5
    for s in $WANTED; do
        if service "$s" status >/dev/null 2>&1; then
            ok "$s is running"; set_status "$s" ok
        else
            bad "$s failed to start -- last log lines:"; set_status "$s" fail
            _u=$(echo "$s" | tr _ -)
            tail -10 "/var/log/anetbbs/$_u.log" 2>/dev/null | sed 's/^/    /'
        fi
    done
fi

# ---------------------------------------------------------------- 9. nginx

step "Step 9/9: Configuring nginx & SSL"
if [ "$ENABLE_NGINX" = y ] && [ -x /usr/local/sbin/nginx ]; then
    cat > "$NGINX_SITE" <<NGINXEOF
# ANetBBS -- written by install-freebsd.sh
server {
    listen 80;
    server_name ${DOMAIN};
    client_max_body_size 100M;

    proxy_set_header Host              \$host;
    proxy_set_header X-Real-IP         \$remote_addr;
    proxy_set_header X-Forwarded-For   \$proxy_add_x_forwarded_for;
    proxy_set_header X-Forwarded-Proto \$scheme;

    location / {
        proxy_pass http://127.0.0.1:${WEB_PORT};
        proxy_read_timeout 300s;
    }

    location /socket.io/ {
        proxy_pass         http://127.0.0.1:${WEB_PORT}/socket.io/;
        proxy_http_version 1.1;
        proxy_set_header   Host              \$host;
        proxy_set_header   X-Real-IP         \$remote_addr;
        proxy_set_header   X-Forwarded-For   \$proxy_add_x_forwarded_for;
        proxy_set_header   X-Forwarded-Proto \$scheme;
        proxy_set_header   Upgrade    \$http_upgrade;
        proxy_set_header   Connection "upgrade";
        proxy_read_timeout 86400s;
    }

    # MRC Bridge WebSocket -- gated by the web app's login check
    location = /mrc-auth-check {
        internal;
        proxy_pass http://127.0.0.1:${WEB_PORT}/mrc/auth-check;
        proxy_pass_request_body off;
        proxy_set_header Content-Length "";
        proxy_set_header X-Original-URI \$request_uri;
        proxy_set_header Cookie \$http_cookie;
    }

    location /mrcws {
        auth_request /mrc-auth-check;
        proxy_pass         http://127.0.0.1:${MRC_BRIDGE_PORT_DEFAULT}/ws;
        proxy_http_version 1.1;
        proxy_set_header   Host              \$host;
        proxy_set_header   X-Real-IP         \$remote_addr;
        proxy_set_header   X-Forwarded-For   \$proxy_add_x_forwarded_for;
        proxy_set_header   X-Forwarded-Proto \$scheme;
        proxy_set_header   Upgrade    \$http_upgrade;
        proxy_set_header   Connection "upgrade";
        proxy_read_timeout 86400s;
    }

    location /static/ {
        alias ${INSTALL_DIR}/anetbbs/static/;
        add_header Cache-Control "public, max-age=86400";
    }
}
NGINXEOF
    if ! grep -q '^[[:space:]]*include anetbbs.conf;' "$NGINX_CONF"; then
        sed -i '' 's/^\(http[[:space:]]*{\)/\1\
    include anetbbs.conf;/' "$NGINX_CONF"
    fi
    # FreeBSD's stock nginx.conf has its own port-80 server; ours is
    # included first, so it is the default for this port.
    sysrc -q nginx_enable=YES >/dev/null
    if nginx -t >/dev/null 2>&1; then
        service nginx restart >/dev/null 2>&1 || service nginx start >/dev/null 2>&1
        ok "nginx configured and running ($NGINX_SITE)"
        set_status nginx ok
    else
        bad "nginx config test failed:"
        nginx -t 2>&1 | sed 's/^/    /'
        set_status nginx fail
    fi

    if [ "$ENABLE_SSL" = y ] && [ "$(get_status nginx)" = ok ] && command -v certbot >/dev/null; then
        if ! $USE_DEFAULTS; then
            echo ""
            echo "  About to request a Let's Encrypt certificate for: $DOMAIN"
            echo "  Let's Encrypt connects from the internet to http://$DOMAIN/ -- DNS must"
            echo "  point here and ports 80 and 443 must be forwarded to this machine."
            echo "  Each failed attempt uses up a rate-limit slot (5 per hour)."
            printf '  Ports forwarded and ready? Press Enter to continue, or Ctrl+C to abort. '
            read -r _
        fi
        if certbot --nginx -d "$DOMAIN" --non-interactive --agree-tos -m "admin@$DOMAIN" --redirect >/dev/null 2>&1; then
            ok "SSL certificate obtained"
            set_status ssl ok
            # Let the BBS read the certificate for FTPS (FTP_TLS_CERTFILE).
            pw groupshow ssl-cert >/dev/null 2>&1 || pw groupadd ssl-cert
            pw groupmod ssl-cert -m "$SERVICE_USER"
            HOOK_DIR="$LE_DIR/renewal-hooks/deploy"
            mkdir -p "$HOOK_DIR"
            cat > "$HOOK_DIR/anetbbs-ssl-cert-perms.sh" <<HOOKEOF
#!/bin/sh
chgrp -R ssl-cert $LE_DIR/archive $LE_DIR/live
chmod g+rX $LE_DIR/archive $LE_DIR/live
find $LE_DIR/archive -name 'privkey*.pem' -exec chmod 640 {} +
find $LE_DIR/archive -name '*.pem' ! -name 'privkey*' -exec chmod 644 {} +
HOOKEOF
            chmod 755 "$HOOK_DIR/anetbbs-ssl-cert-perms.sh"
            sh "$HOOK_DIR/anetbbs-ssl-cert-perms.sh"
            ok "Certificate readable by $SERVICE_USER (ssl-cert group); renewal hook installed"
            # Renewal: FreeBSD's periodic(8) runs certbot weekly once enabled.
            grep -q '^weekly_certbot_enable=' /etc/periodic.conf 2>/dev/null ||
                echo 'weekly_certbot_enable="YES"' >> /etc/periodic.conf
            ok "Weekly renewal enabled (periodic.conf: weekly_certbot_enable)"
            sed -i '' 's/^SESSION_COOKIE_SECURE=false/SESSION_COOKIE_SECURE=true/' "$ENV_FILE"
            service anetbbs_web restart >/dev/null 2>&1
            [ -f "$RC_DIR/anetbbs" ] && service anetbbs restart >/dev/null 2>&1
        else
            warn "certbot failed. Common causes: port 80 not forwarded here, DNS for"
            warn "$DOMAIN not pointing at your public IP yet, or a firewall blocking 80."
            warn "Once fixed, retry with: certbot --nginx -d $DOMAIN"
            set_status ssl fail
        fi
    fi
else
    skip "nginx not enabled or not installed"
fi

# ---------------------------------------------------------------- health

step "Running health checks"
sleep 2
if fetch -q -T 5 -o /dev/null "http://127.0.0.1:${WEB_PORT}/" 2>/dev/null; then
    ok "Web server responding on port $WEB_PORT"; set_status web_health ok
else
    bad "Web server not responding on port $WEB_PORT"; set_status web_health fail
fi
if [ "$ENABLE_MRC" = y ]; then
    _mrc_ok=false
    for _i in 1 2 3 4 5; do
        if sockstat -4l 2>/dev/null | awk '{print $6}' | grep -qx "127.0.0.1:${MRC_BRIDGE_PORT_DEFAULT}"; then
            _mrc_ok=true; break
        fi
        sleep 2
    done
    if $_mrc_ok; then ok "MRC bridge listening on 127.0.0.1:$MRC_BRIDGE_PORT_DEFAULT"
    else warn "MRC bridge is not listening on 127.0.0.1:$MRC_BRIDGE_PORT_DEFAULT -- see /var/log/anetbbs/anetbbs-mrc-bridge.log"; fi
fi

# ---------------------------------------------------------------- summary

show() {   # show KEY "label"
    case "$(get_status "$1")" in
        ok)   printf '  %sOK%s   %s\n' "$GREEN" "$NC" "$2" ;;
        fail) printf '  %sFAIL%s %s\n' "$RED" "$NC" "$2" ;;
        *)    printf '  %sskip%s %s\n' "$DIM" "$NC" "$2" ;;
    esac
}
printf '\n\n%s%s== Installation Complete ==%s\n\n' "$BOLD" "$CYAN" "$NC"
echo "  Mode: $INSTALL_MODE"
echo "  Components:"
show required_pkgs "System packages"
show files         "Application files"
show python        "Python environment"
show config        "Configuration (.env)"
show anetbbs_web   "Web server"
{ [ "$ENABLE_TELNET" = y ] || [ "$ENABLE_SSH" = y ]; } && show anetbbs "Terminal protocols"
[ "$ENABLE_MRC" = y ]    && show anetbbs_mrc_bridge "MRC bridge service"
[ "$ENABLE_FINGER" = y ] && show anetbbs_finger "Finger server"
[ "$ENABLE_BINKP" = y ]  && show anetbbs_binkp "BinkP mailer"
[ "$ENABLE_MAIL" = y ]   && show anetbbs_mail "Internet Mail (SMTP receiver)"
show portacl "Low-port grant (mac_portacl)"
[ "$INSTALL_SIXEL" = y ] && show terminal_images "Terminal image viewer (chafa/img2sixel)"
[ "$ENABLE_NGINX" = y ]  && show nginx "nginx reverse proxy"
[ "$ENABLE_SSL" = y ]    && show ssl "SSL certificate"
show web_health "Web health check"

if [ "$INSTALL_MODE" = test ]; then
    echo ""
    echo "  Note: TEST install -- the web service binds 127.0.0.1:${WEB_PORT}."
    echo "  From another machine: ssh -L ${WEB_PORT}:localhost:${WEB_PORT} you@<this-box>"
    echo "  then open http://localhost:${WEB_PORT}/ . Web MRC chat needs nginx (production mode)."
elif [ "$INSTALL_MODE" = behind ]; then
    echo ""
    echo "  Note: behind-another-server install -- the web service binds 0.0.0.0:${WEB_PORT}."
    echo "  Point your existing web server at http://127.0.0.1:${WEB_PORT}/ . Web MRC chat"
    echo "  also needs the /mrc-auth-check and /mrcws locations from"
    echo "  deploy/anetbbs-nginx.conf.template (bridge port ${MRC_BRIDGE_PORT_DEFAULT})."
fi
echo ""
echo "  Firewall: this installer does not change pf or ipfw. Open these ports"
echo "  if you run a firewall:"
if [ "$ENABLE_NGINX" = y ]; then echo "    80/tcp, 443/tcp (web)"; else echo "    $WEB_PORT/tcp (web)"; fi
[ "$ENABLE_TELNET" = y ] && echo "    $TELNET_PORT/tcp (telnet)"
[ "$ENABLE_SSH" = y ]    && echo "    $SSH_PORT/tcp (ssh)"
[ "$ENABLE_MSP" = y ]    && echo "    18/tcp, 11/udp (MSP / SYSTAT)"
[ "$ENABLE_FINGER" = y ] && echo "    79/tcp (finger)"
[ "$ENABLE_BINKP" = y ]  && echo "    24554/tcp (BinkP)"
[ "$ENABLE_MAIL" = y ]   && echo "    25/tcp (SMTP)"
echo "  FTP and PETSCII40/80 are off by default. After turning them on in .env,"
echo "  run install-freebsd.sh --ports for FTP's port 21 and open 21/tcp plus"
echo "  40000-40050/tcp (FTP passive data), or 6400/6401 for PETSCII."
echo ""
echo "  Access URLs:"
if [ "$ENABLE_NGINX" = y ] && [ "$(get_status nginx)" = ok ]; then
    if [ "$(get_status ssl)" = ok ]; then echo "    Web:     https://$DOMAIN"; else echo "    Web:     http://$DOMAIN"; fi
elif [ "$INSTALL_MODE" = test ]; then
    echo "    Web:     http://localhost:${WEB_PORT} (this box only)"
else
    echo "    Web:     http://$DOMAIN:$WEB_PORT"
fi
[ "$ENABLE_TELNET" = y ] && echo "    Telnet:  telnet $DOMAIN $TELNET_PORT"
[ "$ENABLE_SSH" = y ]    && echo "    SSH:     ssh -p $SSH_PORT $DOMAIN"
echo ""
echo "  Admin Login:"
echo "    Username:  $ADMIN_USER"
if $ADMIN_PRESERVED; then
    echo "    Password:  (unchanged -- an existing account with this username was kept)"
elif $ADMIN_PASS_GENERATED; then
    echo "    Password:  $ADMIN_PASS   (save this -- it won't be shown again!)"
else
    echo "    Password:  (the password you entered)"
fi
echo ""
echo "  File Locations:"
echo "    Install dir:    $INSTALL_DIR"
echo "    Configuration:  $INSTALL_DIR/.env"
echo "    Database:       $INSTALL_DIR/data/anetbbs.db"
echo "    Service logs:   /var/log/anetbbs/"
echo ""
echo "  Useful Commands:"
echo "    service anetbbs_web status        (also anetbbs, anetbbs_mrc_bridge, ...)"
echo "    tail -f /var/log/anetbbs/anetbbs-web.log"
echo "    sh $SOURCE_DIR/install-freebsd.sh --uninstall"
echo ""
printf '%s%s  Your BBS is ready! Log in to the web admin panel to configure%s\n' "$GREEN" "$BOLD" "$NC"
printf '%s%s  message boards, games, echomail, themes, and more.%s\n\n' "$GREEN" "$BOLD" "$NC"
