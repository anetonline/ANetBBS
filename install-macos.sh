#!/bin/bash
#
# ANetBBS installer for macOS (Apple Silicon; tested on macOS 15 and 26).
#
#   sudo bash install-macos.sh               interactive install
#   sudo bash install-macos.sh --defaults    accept every default
#   sudo bash install-macos.sh --force       also rewrite .env and the database
#   sudo bash install-macos.sh --uninstall   remove an install
#   sudo bash install-macos.sh --service NAME on|off
#                                  start or stop running one service
#                                  (finger, binkp, mail, mrc-bridge,
#                                  anetbbs) on an existing install
#
# The macOS counterpart of install.sh: same questions, same .env, same
# admin account, with macOS's own tools -- Homebrew for the packages
# (installed beforehand by you, and run as you, never as root), a hidden
# service account, one launchd LaunchDaemon per service, and launchd's
# own logs, trimmed hourly. The program never runs as root; root only
# installs system files. Intel Macs are not supported.

SOURCE_DIR=$(cd "$(dirname "$0")" && pwd)
. "$SOURCE_DIR/deploy/macos/common.sh" || { echo "missing deploy/macos/common.sh" >&2; exit 1; }
RSYNC=$BREW_PREFIX/bin/rsync   # by full path: sudo resets PATH, and /usr/bin/rsync is a different program
MRC_CLIENT_COMPAT_VERSION="1.3.9"   # the MRC hub's own numbering, see install.sh

DEF_BBS_NAME="ANetBBS"
DEF_BBS_DESC="A Modern BBS System"
DEF_DOMAIN="localhost"
DEF_WEB_PORT=5000
DEF_TELNET_PORT=2233
DEF_SSH_PORT=2234
DEF_ENABLE_TELNET="y"
DEF_ENABLE_SSH="y"
DEF_ENABLE_NGINX="y"
DEF_ENABLE_SSL="n"

# ---------------------------------------------------------------- checks

if [ "$(id -u)" -ne 0 ]; then
    fail "This installer must be run as root."
    echo "  Run: sudo bash install-macos.sh"
    exit 1
fi
if [ "$(uname -s)" != Darwin ]; then
    fail "This is the macOS installer. On Linux, run install.sh; on FreeBSD, install-freebsd.sh."
    exit 1
fi
require_homebrew

USE_DEFAULTS=false
FORCE_OVERWRITE=false
MODE=install
while [ $# -gt 0 ]; do
    case "$1" in
        --defaults)  USE_DEFAULTS=true ;;
        --force)     FORCE_OVERWRITE=true ;;
        --uninstall) MODE=uninstall ;;
        --service)
            MODE=service; SVC_NAME=${2:-}; SVC_STATE=${3:-}
            [ $# -ge 3 ] || { fail "Usage: --service NAME on|off"; exit 1; }
            shift 2 ;;
        -h|--help)   sed -n '3,19p' "$0"; exit 0 ;;
        *) fail "Unknown option: $1"; exit 1 ;;
    esac
    shift
done

# ---------------------------------------------------------------- --service

# One optional service on or off after the install (FreeBSD does this
# with sysrc). Its LaunchDaemon is written or removed, and for finger,
# BinkP and mail the .env setting that records the choice is updated, so
# the web admin shows the right ports. The web service is always on.
if [ "$MODE" = service ]; then
    case "$SVC_NAME" in
        anetbbs|terminal) SVC=anetbbs; FLAG= ;;
        finger|anetbbs-finger) SVC=anetbbs-finger; FLAG=FINGER_ENABLED ;;
        binkp|anetbbs-binkp) SVC=anetbbs-binkp; FLAG=BINKP_ENABLED ;;
        mail|anetbbs-mail) SVC=anetbbs-mail; FLAG=MAIL_ENABLED ;;
        mrc|mrc-bridge|anetbbs-mrc-bridge) SVC=anetbbs-mrc-bridge; FLAG= ;;
        *) fail "Unknown service '$SVC_NAME' (finger, binkp, mail, mrc-bridge or anetbbs)"; exit 1 ;;
    esac
    case "$SVC_STATE" in on|off) ;; *) fail "Say on or off, not '$SVC_STATE'"; exit 1 ;; esac
    INSTALL_DIR=$(recorded_install_dir); SERVICE_USER=$(recorded_service_user)
    root_file_ok "$INSTALL_CONF" && [ -f "$INSTALL_DIR/.env" ] \
        || { fail "No ANetBBS install recorded in $INSTALL_CONF"; exit 1; }
    if [ -n "$FLAG" ]; then
        _v=false; [ "$SVC_STATE" = on ] && _v=true
        # As the service account: it owns .env.
        if as_service grep -q "^$FLAG=" "$INSTALL_DIR/.env"; then
            as_service sed -i '' "s/^$FLAG=.*/$FLAG=$_v/" "$INSTALL_DIR/.env"
        else
            printf '%s=%s\n' "$FLAG" "$_v" | as_service tee -a "$INSTALL_DIR/.env" >/dev/null
        fi
        ok "$FLAG=$_v in .env"
    fi
    if [ "$SVC_STATE" = on ]; then
        prepare_log_dir
        write_plist "$SVC" || { fail "Could not write the $SVC LaunchDaemon"; exit 1; }
        svc_stop "$SVC"; svc_start "$SVC"; sleep 5
        if svc_running "$SVC"; then ok "$SVC is running and starts at boot"
        else
            bad "$SVC did not start -- last log lines:"
            tail -10 "$LOG_DIR/$SVC.log" 2>/dev/null | sed 's/^/    /'; exit 1
        fi
        case "$SVC" in
            anetbbs-finger) echo "  Forward 79/tcp to this Mac for finger from outside." ;;
            anetbbs-binkp)  echo "  Forward 24554/tcp to this Mac for inbound BinkP." ;;
            anetbbs-mail)   echo "  Forward 25/tcp to this Mac, and read docs/19-email.md first." ;;
        esac
    else
        svc_stop "$SVC"; rm -f "$PLIST_DIR/$SVC.plist"
        ok "$SVC stopped and will not start at boot"
    fi
    # The web admin reads the flags when it starts.
    [ -n "$FLAG" ] && svc_restart anetbbs-web
    exit 0
fi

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
        read -rs _p1; echo   # -s: not echoed (works without a terminal too)
        if [ -z "$_p1" ]; then eval "$1="; return; fi
        printf '  Confirm password: '
        read -rs _p2; echo
        if [ "$_p1" = "$_p2" ]; then eval "$1=\$_p1"; return; fi
        warn "Passwords didn't match. Try again."
    done
}

# ---------------------------------------------------------------- --uninstall

if [ "$MODE" = uninstall ]; then
    printf '%s%s== ANetBBS -- UNINSTALL ==%s\n\n' "$BOLD" "$RED" "$NC"
    printf 'Service user [%s]: ' "$(recorded_service_user)"; read -r UNI_USER
    UNI_USER=${UNI_USER:-$(recorded_service_user)}
    printf 'Install directory [%s]: ' "$(recorded_install_dir)"; read -r UNI_DIR
    UNI_DIR=${UNI_DIR:-$(recorded_install_dir)}
    REAL_UNI_DIR=$(realpath "$UNI_DIR" 2>/dev/null || echo "$UNI_DIR")
    case "$REAL_UNI_DIR" in
        ""|/|/Users|/Users/*/|/var/root|/etc|/private|/private/etc|/private/var|/private/tmp|/usr|/usr/local|/bin|/sbin|/System|/Library|/Applications|/opt|/opt/homebrew|/var|/tmp|/dev|/Volumes)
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
    for s in $SERVICES $LOGROTATE_LABEL $NGINX_LABEL $CERTBOT_LABEL; do
        svc_stop "$s"
        rm -f "$PLIST_DIR/$s.plist"
    done
    info "Removing nginx site, sudo rule, web helpers and logs..."
    if [ -f "$NGINX_SITE" ]; then
        rm -f "$NGINX_SITE"
        launchctl print system/homebrew.mxcl.nginx >/dev/null 2>&1 && "$BREW_PREFIX/bin/nginx" -s reload >/dev/null 2>&1
    fi
    rm -f "$SUDOERS_FILE" /var/run/anetbbs-upgrade.lock /var/run/anetbbs-restore.lock
    rm -rf "$LOG_DIR" /var/log/anetbbs /var/db/anetbbs "$WRAPPER_DIR" "$TRUST_DIR"
    info "Removing install directory..."
    rm -rf -- "$REAL_UNI_DIR"
    for n in anetbbs anetbbs-web anetbbs-install anetbbs-upgrade anetbbs-symlinks \
             anetbbs-cleanup anetbbs-cfg anetbbs-admin anetbbs-monitor anetbbs-console; do
        case "$(readlink "/usr/local/bin/$n" 2>/dev/null)" in
            "$REAL_UNI_DIR"/*) rm -f "/usr/local/bin/$n" ;;
        esac
    done
    info "Removing system user..."
    delete_service_user "$UNI_USER"
    # The certificate and the ssl-cert group may serve other sites, so they stay.
    rm -f "$LE_DIR/renewal-hooks/deploy/anetbbs-ssl-cert-perms.sh"
    info "ANetBBS has been uninstalled."
    echo "  Left in place: Homebrew and the formulae this installer added (brew uninstall"
    echo "  them yourself if nothing else uses them)."
    if [ -d "$LE_DIR/live" ]; then
        echo "  Also left: the Let's Encrypt certificate(s) in $LE_DIR and the ssl-cert group."
        echo "  To remove a certificate: sudo certbot delete --cert-name <domain>"
    fi
    exit 0
fi

# ---------------------------------------------------------------- questions

printf '%s%s' "$BOLD" "$CYAN"
echo "=================================================="
echo "        ANetBBS installer for macOS"
echo "=================================================="
printf '%s\n' "$NC"
OS_PRETTY="macOS $(sw_vers -productVersion 2>/dev/null) $(uname -m)"
info "Detected: $OS_PRETTY (Homebrew at $BREW_PREFIX, owned by $BREW_USER)"
case "$(sw_vers -productVersion 2>/dev/null)" in
    15.*|26.*) ;;
    *) warn "Tested on macOS 15 and 26. Other versions are not tested yet." ;;
esac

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
ask SERVICE_USER "System service user (hidden account)" "$DEF_SERVICE_USER"
ask INSTALL_DIR  "Install directory"   "$DEF_INSTALL_DIR"
if ! printf '%s\n' "$INSTALL_DIR" | grep -qxE '/[A-Za-z0-9._/-]+'; then
    fail "Install directory must be a plain absolute path (letters, digits, . _ - /)."; exit 1
fi
if ! printf '%s\n' "$SERVICE_USER" | grep -qxE '_?[a-z][a-z0-9_-]{0,30}'; then
    fail "'$SERVICE_USER' is not a valid account name (lower case, e.g. _anetbbs)."; exit 1
fi
# An existing account is used only if it is a hidden service account
# (id 300-499, no login shell): never a person's account or one of macOS's own.
if id "$SERVICE_USER" >/dev/null 2>&1; then
    _uid=$(id -u "$SERVICE_USER")
    _shell=$(dscl . -read "/Users/$SERVICE_USER" UserShell 2>/dev/null | awk '{print $2}')
    if [ "$_uid" -lt 300 ] || [ "$_uid" -gt 499 ] || [ "$_shell" != /usr/bin/false ]; then
        fail "'$SERVICE_USER' already exists and is not a hidden ANetBBS service account (id $_uid, shell ${_shell:-none})."
        echo "  Pick another name (default: $DEF_SERVICE_USER)."; exit 1
    fi
fi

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
if [ "$SSH_PORT" = 22 ] && lsof -nP -iTCP:22 -sTCP:LISTEN >/dev/null 2>&1; then
    warn "Port 22 is already in use (macOS Remote Login). Pick another SSH port for the BBS."
fi
MRC_BRIDGE_PORT_DEFAULT=$((WEB_PORT + 1))

printf '\n%s  -- Services to Enable --%s\n' "$BOLD" "$NC"
ask_yn ENABLE_TELNET "Enable Telnet server? (y/n)" "$DEF_ENABLE_TELNET"
ask_yn ENABLE_SSH    "Enable SSH server? (y/n)"    "$DEF_ENABLE_SSH"
ask_yn ENABLE_NGINX  "Enable nginx reverse proxy? (y/n)" "$DEF_ENABLE_NGINX"
ask_yn ENABLE_MRC    "Install MRC bridge service (inter-BBS chat)? (y/n)" "y"
MRC_BACKEND=native
if [ "$ENABLE_MRC" = y ]; then
    echo "  (The 'mystic' MRC backend runs a Linux-only program, so macOS uses the native bridge.)"
fi
ask_yn ENABLE_MSP    "Enable inter-BBS Instant Messaging (MSP/SYSTAT, privileged ports 18/11)? (y/n)" "$DEF_ENABLE_MSP"
ask_yn ENABLE_FINGER "Enable Finger service (RFC 1288, privileged port 79)? (y/n)" "$DEF_ENABLE_FINGER"
ask_yn ENABLE_BINKP  "Enable BinkP listener for FidoNet inbound mail (port 24554)? (y/n)" "$DEF_ENABLE_BINKP"
ask_yn ENABLE_MAIL   "Enable Internet Mail (SMTP receiver, PRIVILEGED PORT 25)? Directly internet-facing; see docs/19-email.md first. (y/n)" "$DEF_ENABLE_MAIL"
# With nginx in front, the web service listens on this machine only, so
# visitors always arrive through nginx. MODE_WEB_BIND is kept in case
# nginx fails to install below.
MODE_WEB_BIND=$WEB_BIND
if [ "$ENABLE_NGINX" = y ]; then WEB_BIND=127.0.0.1; fi
ENABLE_SSL=n
if [ "$DOMAIN" != localhost ] && [ "$ENABLE_NGINX" = y ] && [ "$INSTALL_MODE" = production ]; then
    ask_yn ENABLE_SSL "Enable SSL via Let's Encrypt? (y/n)" "$DEF_ENABLE_SSL"
fi

printf '\n%s  -- Optional Components --%s\n' "$BOLD" "$NC"
ask_yn INSTALL_DOSBOX "Install DOSBox-staging for DOS door games? (y/n)" "n"
ask_yn INSTALL_CLAMAV "Install ClamAV for upload virus scanning? (y/n)" "n"
ask_yn INSTALL_LHASA  "Install lhasa for .lzh archive description extraction? (y/n)" "n"
ask_yn INSTALL_SIXEL  "Install chafa + libsixel for terminal image viewing (RSS reader + Image Gallery)? (y/n)" "n"
echo "  (dosemu2 and the Mystic BBS runtime are Linux programs: not offered on macOS.)"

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
echo "  Homebrew:        formulae installed as $BREW_USER"
echo ""
if ! $USE_DEFAULTS; then
    printf '  Proceed with installation? [Y/n]: '; read -r GO
    case "$(lower "$GO")" in n|no) echo "Aborted."; exit 0 ;; esac
fi

# ---------------------------------------------------------------- 1. brew

step "Step 1/9: Checking Homebrew"
ok "Homebrew $(as_brew --version 2>/dev/null | head -1 | awk '{print $2}') at $BREW_PREFIX (run as $BREW_USER)"
info "Formulae this installer needs are installed with brew as $BREW_USER; nothing installed is upgraded."

# ---------------------------------------------------------------- 2. required

step "Step 2/9: Installing required formulae"
REQUIRED_PKGS="python@3.12 rsync lrzsz"
REQUIRED_FAILED=""
for p in $REQUIRED_PKGS; do
    if brew_install "$p"; then ok "$p"; else bad "$p -- FAILED"; REQUIRED_FAILED="$REQUIRED_FAILED $p"; fi
done
if [ -n "$REQUIRED_FAILED" ]; then
    fail "These REQUIRED formulae could not be installed:$REQUIRED_FAILED"
    echo "  Try it yourself, as $BREW_USER: brew install$REQUIRED_FAILED -- then re-run this installer."
    exit 1
fi
[ -x "$PYTHON" ] || { fail "python@3.12 is installed but $PYTHON is missing"; exit 1; }
set_status required_pkgs ok

# ---------------------------------------------------------------- 3. optional

step "Step 3/9: Installing optional formulae"
if brew_install node; then ok "node (JavaScript door games)"; else warn "node failed -- JavaScript doors won't run"; fi
if [ "$ENABLE_NGINX" = y ]; then
    if brew_install nginx; then ok "nginx"; set_status nginx_pkg ok
    else
        warn "nginx failed to install. You can set up a reverse proxy manually later."; set_status nginx_pkg fail
        # No proxy and no HTTPS: the web service is reached directly.
        ENABLE_NGINX=n; ENABLE_SSL=n; WEB_BIND=$MODE_WEB_BIND
    fi
fi
if [ "$ENABLE_SSL" = y ]; then
    if brew_install certbot; then ok "certbot"
    else warn "certbot failed to install -- SSL will be skipped"; ENABLE_SSL=n; fi
fi
if [ "$INSTALL_DOSBOX" = y ]; then
    if brew_install dosbox-staging; then ok "dosbox-staging"
    else warn "DOSBox failed to install"; fi
fi
if [ "$INSTALL_CLAMAV" = y ]; then
    if brew_install clamav; then
        ok "clamav (run 'freshclam' once as $BREW_USER to download the signatures)"
    else warn "ClamAV failed to install"; fi
fi
if [ "$INSTALL_LHASA" = y ]; then
    if brew_install lhasa; then ok "lhasa"; else warn "lhasa failed to install"; fi
fi
if [ "$INSTALL_SIXEL" = y ]; then
    if brew_install chafa libsixel; then ok "chafa + libsixel"; set_status terminal_images ok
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
    echo "  To upgrade an existing installation, run the new release's update-macos.sh with sudo."
    echo "  To reinstall over it anyway, accepting that the service account could take"
    echo "  over root through files it controls, re-run with:"
    echo "    sudo ANETBBS_REINSTALL_TRUSTS_SERVICE_ACCOUNT=yes bash install-macos.sh"
    exit 1
elif [ -n "$_untrusted" ]; then
    warn "Reinstalling over a tree the service account controls ($_untrusted) -- operator override set."
fi

# ---------------------------------------------------------------- 4. user

step "Step 4/9: Creating system user and directories"
create_service_user "$SERVICE_USER" "$INSTALL_DIR" || exit 1
mkdir -p "$INSTALL_DIR"
ok "Install directory: $INSTALL_DIR"

# ---------------------------------------------------------------- 5. files

step "Step 5/9: Deploying application files"
if [ "$SOURCE_DIR" != "$INSTALL_DIR" ]; then
    info "Copying files from $SOURCE_DIR to $INSTALL_DIR ..."
    "$RSYNC" -a --exclude='.git' --exclude='venv' --exclude='__pycache__' \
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
info "Installing ANetBBS Python dependencies..."
PIP_LOG=$(mktemp -t anetbbs-pip)
cd "$INSTALL_DIR" || exit 1
if as_service "$VENV_DIR/bin/pip" install --prefer-binary -e "$INSTALL_DIR" >"$PIP_LOG" 2>&1; then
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
install -d -o root -g wheel -m 755 /usr/local/bin   # not there on a new Apple Silicon Mac
for n in anetbbs anetbbs-web anetbbs-install anetbbs-upgrade anetbbs-symlinks \
         anetbbs-cleanup anetbbs-cfg anetbbs-admin anetbbs-monitor anetbbs-console; do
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
    DOSBOX_BIN=$(command -v dosbox-staging || command -v dosbox || echo "$BREW_PREFIX/bin/dosbox-staging")
    NODE_BIN=$(command -v node || echo "$BREW_PREFIX/bin/node")
    rm -f "$ENV_FILE"
    (
    umask 177
    cat > "$ENV_FILE" <<ENVEOF
# ANetBBS Configuration
# Generated by install-macos.sh on $(date)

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

# rlogin (disabled). macOS lets the service account listen below 1024 on
# every address (0.0.0.0), not on one address such as 127.0.0.1.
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
# Which services this install runs (also the LaunchDaemons installed)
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
        PLATFORM_INFO="ANETBBS/macOS.$(uname -m)/$MRC_CLIENT_COMPAT_VERSION" \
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

step "Step 8/9: Installing launchd services"
for s in $SERVICES; do svc_stop "$s"; done
install -d -o root -g "$SERVICE_USER" -m 750 /var/log/anetbbs
prepare_log_dir

# The services this install runs, like install.sh's systemd units.
WANTED="anetbbs-web"
{ [ "$ENABLE_TELNET" = y ] || [ "$ENABLE_SSH" = y ]; } && WANTED="$WANTED anetbbs"
[ "$ENABLE_MRC" = y ]    && WANTED="$WANTED anetbbs-mrc-bridge"
[ "$ENABLE_FINGER" = y ] && WANTED="$WANTED anetbbs-finger"
[ "$ENABLE_BINKP" = y ]  && WANTED="$WANTED anetbbs-binkp"
[ "$ENABLE_MAIL" = y ]   && WANTED="$WANTED anetbbs-mail"
for s in $SERVICES; do
    case " $WANTED " in
        *" $s "*) write_plist "$s" && ok "$s" ;;
        *)        rm -f "$PLIST_DIR/$s.plist" ;;
    esac
done

install_sudoers
setup_web_upgrade
install_logrotate

if [ "$(get_status python)" != ok ]; then
    warn "Not starting services -- the Python environment is not installed."
else
    for s in $WANTED; do svc_start "$s"; done
    sleep 5
    for s in $WANTED; do
        if svc_running "$s"; then
            ok "$s is running"; set_status "$s" ok
        else
            bad "$s failed to start -- last log lines:"; set_status "$s" fail
            tail -10 "$LOG_DIR/$s.log" 2>/dev/null | sed 's/^/    /'
        fi
    done
fi

# ---------------------------------------------------------------- 9. nginx

step "Step 9/9: Configuring nginx & SSL"
NGINX_BIN=$BREW_PREFIX/bin/nginx
ACME_DIR=/var/db/anetbbs/acme   # Let's Encrypt's challenge files (root's, readable)

# The locations both the plain and the HTTPS site serve.
nginx_locations() {
    cat <<LOCEOF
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
LOCEOF
}

# write_nginx_site plain|tls -- Homebrew's nginx.conf already loads
# servers/*, so nothing else in it changes.
write_nginx_site() {
    install -d -m 755 "$(dirname "$NGINX_SITE")"
    _tmp="$NGINX_SITE.new.$$"
    {
        echo "# ANetBBS -- written by install-macos.sh"
        if [ "$1" = tls ]; then
            cat <<SITEEOF
server {
    listen 80;
    server_name ${DOMAIN};
    location /.well-known/acme-challenge/ { root ${ACME_DIR}; }
    location / { return 301 https://\$host\$request_uri; }
}

server {
    listen 443 ssl;
    http2 on;
    server_name ${DOMAIN};
    ssl_certificate     ${LE_DIR}/live/${DOMAIN}/fullchain.pem;
    ssl_certificate_key ${LE_DIR}/live/${DOMAIN}/privkey.pem;
    ssl_protocols TLSv1.2 TLSv1.3;
SITEEOF
        else
            cat <<SITEEOF
server {
    listen 80;
    server_name ${DOMAIN};
    location /.well-known/acme-challenge/ { root ${ACME_DIR}; }
SITEEOF
        fi
        nginx_locations
        echo "}"
    } > "$_tmp" && chmod 644 "$_tmp" && mv -f "$_tmp" "$NGINX_SITE"
}

# nginx runs as root (it needs ports 80 and 443) and its workers as
# nobody. A Mac that already runs Homebrew's nginx as a system service
# (sudo brew services) keeps it; otherwise the anetbbs-nginx
# LaunchDaemon runs it.
if launchctl print system/homebrew.mxcl.nginx >/dev/null 2>&1; then NGINX_OWNER=brew; else NGINX_OWNER=anetbbs; fi
nginx_reload() {
    if [ "$NGINX_OWNER" = brew ]; then "$NGINX_BIN" -s reload >/dev/null 2>&1
    elif svc_loaded "$NGINX_LABEL"; then launchctl kickstart -k "system/$NGINX_LABEL" >/dev/null 2>&1
    else launchctl bootstrap system "$PLIST_DIR/$NGINX_LABEL.plist" >/dev/null 2>&1; fi
}
write_nginx_daemon() {
    _tmp="$PLIST_DIR/.$NGINX_LABEL.plist.new"
    cat > "$_tmp" <<PLISTEOF
<?xml version="1.0" encoding="UTF-8"?>
<!DOCTYPE plist PUBLIC "-//Apple//DTD PLIST 1.0//EN" "http://www.apple.com/DTDs/PropertyList-1.0.dtd">
<!-- Written by install-macos.sh: Homebrew's nginx in front of ANetBBS. -->
<plist version="1.0">
<dict>
  <key>Label</key><string>$NGINX_LABEL</string>
  <key>ProgramArguments</key>
  <array>
$(_strings "$NGINX_BIN" -g "daemon off;")
  </array>
  <key>RunAtLoad</key><true/>
  <key>KeepAlive</key><true/>
  <key>ThrottleInterval</key><integer>10</integer>
  <key>StandardErrorPath</key><string>/var/log/anetbbs/nginx.log</string>
</dict>
</plist>
PLISTEOF
    plutil -lint -s "$_tmp" >/dev/null 2>&1 && chown root:wheel "$_tmp" && chmod 644 "$_tmp" \
        && mv -f "$_tmp" "$PLIST_DIR/$NGINX_LABEL.plist"
}

if [ "$ENABLE_NGINX" = y ] && [ -x "$NGINX_BIN" ]; then
    install -d -o root -g wheel -m 755 /var/db/anetbbs "$ACME_DIR"
    write_nginx_site plain
    if "$NGINX_BIN" -t >/dev/null 2>&1; then
        [ "$NGINX_OWNER" = anetbbs ] && write_nginx_daemon
        nginx_reload
        _up=false
        for _i in $(seq 1 10); do listening "*:80" && { _up=true; break; }; sleep 1; done
        if $_up; then
            ok "nginx configured and running ($NGINX_SITE)"; set_status nginx ok
        else
            bad "nginx is not listening on port 80 -- see /var/log/anetbbs/nginx.log"; set_status nginx fail
        fi
    else
        bad "nginx config test failed:"
        "$NGINX_BIN" -t 2>&1 | sed 's/^/    /'
        set_status nginx fail
    fi

    if [ "$ENABLE_SSL" = y ] && [ "$(get_status nginx)" = ok ] && [ -x "$BREW_PREFIX/bin/certbot" ]; then
        if ! $USE_DEFAULTS; then
            echo ""
            echo "  About to request a Let's Encrypt certificate for: $DOMAIN"
            echo "  Let's Encrypt connects from the internet to http://$DOMAIN/ -- DNS must"
            echo "  point here and ports 80 and 443 must be forwarded to this Mac."
            echo "  Each failed attempt uses up a rate-limit slot (5 per hour)."
            printf '  Ports forwarded and ready? Press Enter to continue, or Ctrl+C to abort. '
            read -r _
        fi
        if "$BREW_PREFIX/bin/certbot" certonly --webroot -w "$ACME_DIR" -d "$DOMAIN" \
                --non-interactive --agree-tos -m "admin@$DOMAIN" >/dev/null 2>&1; then
            ok "SSL certificate obtained"
            # Let the BBS read the certificate for FTPS (FTP_TLS_CERTFILE).
            dscl . -read /Groups/ssl-cert >/dev/null 2>&1 || dseditgroup -o create ssl-cert
            dseditgroup -o edit -a "$SERVICE_USER" -t user ssl-cert
            HOOK_DIR="$LE_DIR/renewal-hooks/deploy"
            mkdir -p "$HOOK_DIR"
            cat > "$HOOK_DIR/anetbbs-ssl-cert-perms.sh" <<HOOKEOF
#!/bin/sh
chgrp -R ssl-cert $LE_DIR/archive $LE_DIR/live
chmod g+rX $LE_DIR/archive $LE_DIR/live
find $LE_DIR/archive -name 'privkey*.pem' -exec chmod 640 {} +
find $LE_DIR/archive -name '*.pem' ! -name 'privkey*' -exec chmod 644 {} +
$NGINX_BIN -s reload 2>/dev/null || true
HOOKEOF
            chmod 755 "$HOOK_DIR/anetbbs-ssl-cert-perms.sh"
            sh "$HOOK_DIR/anetbbs-ssl-cert-perms.sh"
            ok "Certificate readable by $SERVICE_USER (ssl-cert group); renewal hook installed"
            write_nginx_site tls
            if "$NGINX_BIN" -t >/dev/null 2>&1; then
                nginx_reload; ok "nginx now serves HTTPS and redirects HTTP to it"; set_status ssl ok
            else
                bad "nginx rejected the HTTPS site:"; "$NGINX_BIN" -t 2>&1 | sed 's/^/    /'
                write_nginx_site plain; nginx_reload; set_status ssl fail
            fi
            # Renewal: certbot renew daily (it renews only near expiry).
            _tmp="$PLIST_DIR/.$CERTBOT_LABEL.plist.new"
            cat > "$_tmp" <<PLISTEOF
<?xml version="1.0" encoding="UTF-8"?>
<!DOCTYPE plist PUBLIC "-//Apple//DTD PLIST 1.0//EN" "http://www.apple.com/DTDs/PropertyList-1.0.dtd">
<!-- Written by install-macos.sh: daily Let's Encrypt renewal check. -->
<plist version="1.0">
<dict>
  <key>Label</key><string>$CERTBOT_LABEL</string>
  <key>ProgramArguments</key>
  <array>
$(_strings "$BREW_PREFIX/bin/certbot" renew --quiet)
  </array>
  <key>StartCalendarInterval</key><dict><key>Hour</key><integer>3</integer><key>Minute</key><integer>$((RANDOM % 60))</integer></dict>
  <key>StandardErrorPath</key><string>/var/log/anetbbs/certbot-renew.log</string>
</dict>
</plist>
PLISTEOF
            if plutil -lint -s "$_tmp" >/dev/null 2>&1; then
                chown root:wheel "$_tmp"; chmod 644 "$_tmp"; mv -f "$_tmp" "$PLIST_DIR/$CERTBOT_LABEL.plist"
                svc_stop "$CERTBOT_LABEL"; launchctl bootstrap system "$PLIST_DIR/$CERTBOT_LABEL.plist" >/dev/null 2>&1
                ok "Daily renewal check ($CERTBOT_LABEL)"
            fi
            if [ "$(get_status ssl)" = ok ]; then
                sed -i '' 's/^SESSION_COOKIE_SECURE=false/SESSION_COOKIE_SECURE=true/' "$ENV_FILE"
                svc_restart anetbbs-web
                [ -f "$PLIST_DIR/anetbbs.plist" ] && svc_restart anetbbs
            fi
        else
            warn "certbot failed. Common causes: port 80 not forwarded here, DNS for"
            warn "$DOMAIN not pointing at your public IP yet, or a firewall blocking 80."
            warn "Once fixed, re-run: sudo bash install-macos.sh (it keeps .env and the database)"
            set_status ssl fail
        fi
    fi
else
    skip "nginx not enabled or not installed"
fi

# ---------------------------------------------------------------- health

step "Running health checks"
record_release "$(tr -d '[:space:]' < "$SOURCE_DIR/VERSION" 2>/dev/null)" || warn "Web upgrades stay off until update-macos.sh records the installed release"
if web_healthy; then
    ok "Web server responding on port $WEB_PORT"; set_status web_health ok
else
    bad "Web server not responding on port $WEB_PORT"; set_status web_health fail
fi
if [ "$ENABLE_MRC" = y ]; then
    _mrc_ok=false
    for _i in 1 2 3 4 5; do
        if listening "127.0.0.1:${MRC_BRIDGE_PORT_DEFAULT}"; then
            _mrc_ok=true; break
        fi
        sleep 2
    done
    if $_mrc_ok; then ok "MRC bridge listening on 127.0.0.1:$MRC_BRIDGE_PORT_DEFAULT"
    else warn "MRC bridge is not listening on 127.0.0.1:$MRC_BRIDGE_PORT_DEFAULT -- see $LOG_DIR/anetbbs-mrc-bridge.log"; fi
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
show anetbbs-web   "Web server"
{ [ "$ENABLE_TELNET" = y ] || [ "$ENABLE_SSH" = y ]; } && show anetbbs "Terminal protocols"
[ "$ENABLE_MRC" = y ]    && show anetbbs-mrc-bridge "MRC bridge service"
[ "$ENABLE_FINGER" = y ] && show anetbbs-finger "Finger server"
[ "$ENABLE_BINKP" = y ]  && show anetbbs-binkp "BinkP mailer"
[ "$ENABLE_MAIL" = y ]   && show anetbbs-mail "Internet Mail (SMTP receiver)"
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
echo "  Firewall: this installer does not change the macOS firewall. With it on"
echo "  (System Settings > Network > Firewall), allow incoming connections for"
_fw="$(readlink -f "$INSTALL_DIR/venv/bin/python" 2>/dev/null || echo "$PYTHON")"
[ "$ENABLE_NGINX" = y ] && _fw="$_fw and $BREW_PREFIX/bin/nginx"
echo "  $_fw."
echo "  On your router, forward these ports to this Mac:"
if [ "$ENABLE_NGINX" = y ]; then echo "    80/tcp, 443/tcp (web)"; else echo "    $WEB_PORT/tcp (web)"; fi
[ "$ENABLE_TELNET" = y ] && echo "    $TELNET_PORT/tcp (telnet)"
[ "$ENABLE_SSH" = y ]    && echo "    $SSH_PORT/tcp (ssh)"
[ "$ENABLE_MSP" = y ]    && echo "    18/tcp, 11/udp (MSP / SYSTAT)"
[ "$ENABLE_FINGER" = y ] && echo "    79/tcp (finger)"
[ "$ENABLE_BINKP" = y ]  && echo "    24554/tcp (BinkP)"
[ "$ENABLE_MAIL" = y ]   && echo "    25/tcp (SMTP)"
echo "  FTP and PETSCII40/80 are off by default. After turning them on in .env,"
echo "  forward 21/tcp plus 40000-40050/tcp (FTP passive data), or 6400/6401 for PETSCII."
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
echo "    Service logs:   $LOG_DIR/"
echo ""
echo "  Useful Commands:"
echo "    sudo launchctl print system/anetbbs-web          (also anetbbs, anetbbs-mrc-bridge, ...)"
echo "    sudo launchctl kickstart -k system/anetbbs-web   (restart)"
echo "    sudo tail -f $LOG_DIR/anetbbs-web.log"
echo "    sudo bash $SOURCE_DIR/install-macos.sh --uninstall"
echo ""
printf '%s%s  Your BBS is ready! Log in to the web admin panel to configure%s\n' "$GREEN" "$BOLD" "$NC"
printf '%s%s  message boards, games, echomail, themes, and more.%s\n\n' "$GREEN" "$BOLD" "$NC"
