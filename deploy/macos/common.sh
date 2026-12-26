# Shared by install-macos.sh and update-macos.sh (bash 3.2, macOS's own),
# sourced as root from the release folder after SOURCE_DIR is set.
#
# macOS counterparts of the FreeBSD pieces: launchd (one LaunchDaemon per
# service), a hidden service account made with dscl, Homebrew for the
# packages (run as the Mac's admin user, never as root), and no low-port
# grant: macOS lets any account listen on 0.0.0.0 below 1024.

BREW_PREFIX=/opt/homebrew
BREW=$BREW_PREFIX/bin/brew
PATH=$BREW_PREFIX/bin:$BREW_PREFIX/sbin:/usr/bin:/bin:/usr/sbin:/sbin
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

PYTHON=$BREW_PREFIX/opt/python@3.12/bin/python3.12
PLIST_DIR=/Library/LaunchDaemons
LOG_DIR=/Library/Logs/anetbbs
SUDOERS_FILE=/etc/sudoers.d/anetbbs
NGINX_CONF=$BREW_PREFIX/etc/nginx/nginx.conf
NGINX_SITE=$BREW_PREFIX/etc/nginx/servers/anetbbs.conf
LE_DIR=/etc/letsencrypt
# The names are the Linux/FreeBSD service names (see anetbbs/launchd.py).
SERVICES="anetbbs-web anetbbs anetbbs-mrc-bridge anetbbs-finger anetbbs-binkp anetbbs-mail"
# Not controlled from the web admin: log trimming, nginx, certificate renewal.
LOGROTATE_LABEL=anetbbs-logrotate
NGINX_LABEL=anetbbs-nginx
CERTBOT_LABEL=anetbbs-certbot-renew
DEF_SERVICE_USER="_anetbbs"
DEF_INSTALL_DIR="/usr/local/anetbbs"
# Root-owned pieces of the web admin's upgrade and restore. The helpers
# read the install folder and service user from INSTALL_CONF (root's),
# never from anything the service user can change.
WRAPPER_DIR=/usr/local/libexec/anetbbs
TRUST_DIR=/usr/local/etc/anetbbs
INSTALL_CONF=$TRUST_DIR/install.conf
RELEASE_STATE=/var/db/anetbbs/release-state
REGISTRY_HOST_DEFAULT=bbs.a-net.fyi

lower() { printf '%s' "$1" | tr '[:upper:]' '[:lower:]'; }

# Run a command as the service user (never as root), with its own HOME.
# sudo keeps the caller's working directory, and on macOS that is often
# one the service account may not enter (home folders are 750, and so is
# a release unpacked in one): Homebrew's rsync then fails outright with
# "getcwd(): Permission denied". So the command runs from / unless the
# caller deliberately moved into the install folder or /tmp itself.
as_service() {
    case "$PWD/" in
        "${INSTALL_DIR:-/nonexistent}"/*|/tmp/|/private/tmp/)
            sudo -u "$SERVICE_USER" -H -- "$@" ;;
        *)  (cd / && sudo -u "$SERVICE_USER" -H -- "$@") ;;
    esac
}

# Homebrew refuses to run as root: run it as the account that owns it.
BREW_USER=$(stat -f %Su "$BREW_PREFIX" 2>/dev/null || true)
as_brew() { (cd / && sudo -u "$BREW_USER" -H -- "$BREW" "$@"); }

# Homebrew must already be installed; this never installs it.
require_homebrew() {
    if [ "$(uname -m)" != arm64 ]; then
        fail "ANetBBS on macOS needs an Apple Silicon Mac (M1 or later)."
        echo "  Intel Macs are not supported: Homebrew no longer builds packages for"
        echo "  them (Tier 3 since Homebrew 7.0) and ends Intel support in September 2027."
        exit 1
    fi
    if [ ! -x "$BREW" ] || [ -z "$BREW_USER" ] || [ "$BREW_USER" = root ]; then
        fail "Homebrew is required, at $BREW_PREFIX, installed by your own (admin) account."
        echo "  Install it from https://brew.sh as yourself (not with sudo), then re-run:"
        echo "    sudo bash $0"
        exit 1
    fi
}

# Installs what is missing and leaves installed formulae alone: upgrading
# them is brew upgrade's job, not this installer's.
brew_install() {   # brew_install FORMULA... ; 0 if all are installed afterwards
    _missing=""
    for _n in "$@"; do as_brew list --formula "$_n" >/dev/null 2>&1 || _missing="$_missing $_n"; done
    [ -z "$_missing" ] && return 0
    HOMEBREW_NO_INSTALL_CLEANUP=1 HOMEBREW_NO_ENV_HINTS=1 as_brew install --quiet $_missing >/dev/null 2>&1
}

# ------------------------------------------------ the service account

# A hidden system account (no login, no home of its own) with a group of
# the same name, like the accounts macOS's own daemons use.
create_service_user() {   # create_service_user NAME INSTALL_DIR
    if id "$1" >/dev/null 2>&1; then
        info "User '$1' already exists."
        return 0
    fi
    _id=""
    for _c in $(seq 300 499); do
        if ! dscl . -list /Users UniqueID | awk '{print $2}' | grep -qx "$_c" \
           && ! dscl . -list /Groups PrimaryGroupID | awk '{print $2}' | grep -qx "$_c"; then
            _id=$_c; break
        fi
    done
    [ -n "$_id" ] || { fail "No free account id between 300 and 499 for '$1'"; return 1; }
    dscl . -create "/Groups/$1" PrimaryGroupID "$_id" &&
    dscl . -create "/Groups/$1" RealName "ANetBBS" &&
    dscl . -create "/Users/$1" UniqueID "$_id" &&
    dscl . -create "/Users/$1" PrimaryGroupID "$_id" &&
    dscl . -create "/Users/$1" UserShell /usr/bin/false &&
    dscl . -create "/Users/$1" NFSHomeDirectory "$2" &&
    dscl . -create "/Users/$1" RealName "ANetBBS" &&
    dscl . -create "/Users/$1" IsHidden 1 &&
    dscl . -create "/Users/$1" Password '*' || { fail "Could not create user '$1'"; return 1; }
    ok "Created hidden system user: $1 (id $_id)"
}

delete_service_user() {   # delete_service_user NAME
    id "$1" >/dev/null 2>&1 || return 0
    dscl . -delete "/Users/$1" 2>/dev/null
    dscl . -delete "/Groups/$1" 2>/dev/null
}

# ------------------------------------------------ launchd services

svc_loaded() { launchctl print "system/$1" >/dev/null 2>&1; }

svc_running() {   # loaded and has a pid
    launchctl print "system/$1" 2>/dev/null | grep -qE '^[[:space:]]*pid = [0-9]+'
}

svc_stop() {   # bootout, then wait (up to ~50 s) until launchd lets it go
    svc_loaded "$1" || return 0
    launchctl bootout "system/$1" >/dev/null 2>&1
    for _i in $(seq 1 50); do svc_loaded "$1" || return 0; sleep 1; done
    return 1
}

svc_start() {   # bootstrap the installed plist (kickstart if already loaded)
    if svc_loaded "$1"; then
        launchctl kickstart "system/$1" >/dev/null 2>&1
    else
        launchctl bootstrap system "$PLIST_DIR/$1.plist" >/dev/null 2>&1
    fi
}

svc_restart() {
    if svc_loaded "$1"; then launchctl kickstart -k "system/$1" >/dev/null 2>&1
    else svc_start "$1"; fi
}

# What each service runs, after the venv's python (as on FreeBSD).
svc_program() {
    case "$1" in
        anetbbs)            echo "$INSTALL_DIR/venv/bin/anetbbs" ;;
        anetbbs-web)        echo "$INSTALL_DIR/deploy/serve.py" ;;
        anetbbs-mrc-bridge) echo "-m mrc.bridge.main" ;;
        anetbbs-finger)     echo "-m anetbbs.core.finger_server" ;;
        anetbbs-binkp)      echo "-m anetbbs.echomail.binkp_server" ;;
        anetbbs-mail)       echo "-m anetbbs.mail.smtp_server" ;;
    esac
}

_xml() { printf '%s' "$1" | sed -e 's/&/\&amp;/g' -e 's/</\&lt;/g' -e 's/>/\&gt;/g'; }
_strings() { for _a in "$@"; do printf '    <string>%s</string>\n' "$(_xml "$_a")"; done; }

# The LaunchDaemon for one service. launchd runs it as the service user:
# the program never runs as root. launchd opens the log as that user too,
# so LOG_DIR belongs to the service user (a root-owned folder makes the
# job fail with EX_CONFIG before it starts). envexec.py loads .env, like
# systemd's EnvironmentFile=.
write_plist() {   # write_plist UNIT
    _unit=$1
    _py="$INSTALL_DIR/venv/bin/python"
    case "$_unit" in
        anetbbs) set -- "$_py" "$INSTALL_DIR/deploy/macos/envexec.py" "$INSTALL_DIR/.env" -- "$(svc_program anetbbs)" ;;
        anetbbs-web) set -- "$_py" "$INSTALL_DIR/deploy/macos/envexec.py" "$INSTALL_DIR/.env" -- "$_py" "$(svc_program anetbbs-web)" ;;
        *) set -- "$_py" "$INSTALL_DIR/deploy/macos/envexec.py" "$INSTALL_DIR/.env" -- "$_py" $(svc_program "$_unit") ;;
    esac
    _throttle=10
    case "$_unit" in anetbbs|anetbbs-web) _throttle=5 ;; esac
    _extra=""
    [ "$_unit" = anetbbs-mrc-bridge ] && _extra="    <key>MRC_BRIDGE_CONFIG</key><string>$(_xml "$INSTALL_DIR/mrc/bridge/config.json")</string>
"
    _tmp="$PLIST_DIR/.$_unit.plist.new"
    cat > "$_tmp" <<PLISTEOF
<?xml version="1.0" encoding="UTF-8"?>
<!DOCTYPE plist PUBLIC "-//Apple//DTD PLIST 1.0//EN" "http://www.apple.com/DTDs/PropertyList-1.0.dtd">
<!-- Written by install-macos.sh / update-macos.sh. Re-run update-macos.sh
     rather than editing: it rewrites this file. -->
<plist version="1.0">
<dict>
  <key>Label</key><string>$_unit</string>
  <key>ProgramArguments</key>
  <array>
$(_strings "$@")
  </array>
  <key>UserName</key><string>$(_xml "$SERVICE_USER")</string>
  <key>GroupName</key><string>$(_xml "$SERVICE_USER")</string>
  <key>WorkingDirectory</key><string>$(_xml "$INSTALL_DIR")</string>
  <key>EnvironmentVariables</key>
  <dict>
    <key>PATH</key><string>$BREW_PREFIX/bin:$BREW_PREFIX/sbin:/usr/bin:/bin:/usr/sbin:/sbin</string>
    <key>HOME</key><string>$(_xml "$INSTALL_DIR")</string>
    <key>LANG</key><string>en_US.UTF-8</string>
${_extra}  </dict>
  <key>RunAtLoad</key><true/>
  <key>KeepAlive</key><true/>
  <key>ThrottleInterval</key><integer>$_throttle</integer>
  <key>ExitTimeOut</key><integer>45</integer>
  <key>SoftResourceLimits</key><dict><key>NumberOfFiles</key><integer>8192</integer></dict>
  <key>HardResourceLimits</key><dict><key>NumberOfFiles</key><integer>8192</integer></dict>
  <key>StandardOutPath</key><string>$LOG_DIR/$_unit.log</string>
  <key>StandardErrorPath</key><string>$LOG_DIR/$_unit.log</string>
</dict>
</plist>
PLISTEOF
    if plutil -lint -s "$_tmp" >/dev/null 2>&1; then
        chown root:wheel "$_tmp" && chmod 644 "$_tmp" && mv -f "$_tmp" "$PLIST_DIR/$_unit.plist"
    else
        rm -f "$_tmp"; bad "launchd file for $_unit failed plutil's check"; return 1
    fi
}

# The log folder: the service user's (launchd opens each log as that
# user), readable by the admin group so the Mac's admins can read logs.
prepare_log_dir() {
    install -d -o "$SERVICE_USER" -g admin -m 750 "$LOG_DIR"
    for _u in $SERVICES; do
        _f="$LOG_DIR/$_u.log"
        if [ -L "$_f" ]; then rm -f "$_f"; fi
    done
}

# Hourly log trimming, run as the service user (it only touches its own
# logs): a log over 10 MB is copied and emptied in place, keeping 7
# compressed copies. launchd opens the logs in append mode, so the
# service keeps writing at the new end without a restart.
install_logrotate() {
    _tmp="$PLIST_DIR/.$LOGROTATE_LABEL.plist.new"
    cat > "$_tmp" <<PLISTEOF
<?xml version="1.0" encoding="UTF-8"?>
<!DOCTYPE plist PUBLIC "-//Apple//DTD PLIST 1.0//EN" "http://www.apple.com/DTDs/PropertyList-1.0.dtd">
<!-- Written by install-macos.sh / update-macos.sh. -->
<plist version="1.0">
<dict>
  <key>Label</key><string>$LOGROTATE_LABEL</string>
  <key>ProgramArguments</key>
  <array>
$(_strings /bin/sh "$INSTALL_DIR/deploy/macos/rotate_logs.sh" "$LOG_DIR")
  </array>
  <key>UserName</key><string>$(_xml "$SERVICE_USER")</string>
  <key>GroupName</key><string>$(_xml "$SERVICE_USER")</string>
  <key>StartInterval</key><integer>3600</integer>
  <key>RunAtLoad</key><true/>
  <key>LowPriorityIO</key><true/>
</dict>
</plist>
PLISTEOF
    if plutil -lint -s "$_tmp" >/dev/null 2>&1; then
        chown root:wheel "$_tmp" && chmod 644 "$_tmp" && mv -f "$_tmp" "$PLIST_DIR/$LOGROTATE_LABEL.plist"
        svc_stop "$LOGROTATE_LABEL"
        launchctl bootstrap system "$PLIST_DIR/$LOGROTATE_LABEL.plist" >/dev/null 2>&1
        ok "Log trimming: hourly, at 10 MB, 7 copies ($LOG_DIR)"
    else
        rm -f "$_tmp"; bad "log trimming job failed plutil's check"
    fi
}

# The web admin's start/stop/restart buttons: exactly these commands, the
# ones anetbbs/launchd.py's change_command() produces.
install_sudoers() {
    _sudo_tmp=$(mktemp -t anetbbs-sudoers)
    sed "s/^_anetbbs ALL=/$SERVICE_USER ALL=/" "$SOURCE_DIR/deploy/macos/sudoers.anetbbs" > "$_sudo_tmp"
    if visudo -cf "$_sudo_tmp" >/dev/null 2>&1; then
        install -d -o root -g wheel -m 755 /etc/sudoers.d
        install -o root -g wheel -m 440 "$_sudo_tmp" "$SUDOERS_FILE"
        ok "sudo rule for the web admin's service buttons ($SUDOERS_FILE)"
    else
        bad "sudoers rule failed visudo's check -- the web admin's service buttons won't work"
    fi
    rm -f "$_sudo_tmp"
}

# Up to ~30 s for the web service's /healthz on WEB_PORT to answer (it
# takes several seconds to start); the reply is left in $_body.
web_healthy() {
    for _i in $(seq 1 15); do
        if _body=$(curl -fsS --max-time 3 "http://127.0.0.1:$WEB_PORT/healthz" 2>/dev/null) && [ -n "$_body" ]; then
            return 0
        fi
        sleep 2
    done
    return 1
}

listening() {   # listening HOST:PORT -- something listens there (TCP)
    lsof -nP -iTCP -sTCP:LISTEN 2>/dev/null | awk '{print $9}' | grep -qx "$1"
}

# ------------------------------------------------ web upgrade and restore

# A regular file (not a link) owned by root, not group/world writable.
root_file_ok() {
    [ -f "$1" ] && [ ! -L "$1" ] && [ "$(stat -f %u "$1")" = 0 ] \
        && [ $(( 0$(stat -f %Lp "$1") & 022 )) -eq 0 ]
}
stable_version() { printf '%s\n' "$1" | grep -qxE 'v[0-9]{1,4}\.[0-9]{1,4}\.[0-9]{1,4}'; }
conf_value() { { grep -m1 "^$2=" "$1" 2>/dev/null || true; } | cut -d= -f2- | tr -d "\"'"; }

# The install folder and service user of an existing install (root's
# record), with defaults.
recorded_install_dir() {
    _v=""; root_file_ok "$INSTALL_CONF" && _v=$(conf_value "$INSTALL_CONF" INSTALL_DIR)
    echo "${_v:-$DEF_INSTALL_DIR}"
}
recorded_service_user() {
    _v=""; root_file_ok "$INSTALL_CONF" && _v=$(conf_value "$INSTALL_CONF" SERVICE_USER)
    echo "${_v:-$DEF_SERVICE_USER}"
}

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
        _src="$SOURCE_DIR/deploy/macos/$_w"
        if [ ! -f "$_src" ] || [ -L "$_src" ]; then
            bad "missing $_src -- web upgrade and restore stay off"; return 1
        fi
        install -o root -g wheel -m 0755 "$_src" "$WRAPPER_DIR/.$_w.new" \
            && mv -f "$WRAPPER_DIR/.$_w.new" "$WRAPPER_DIR/$_w" || return 1
    done
    ok "Web upgrade and restore helpers ($WRAPPER_DIR)"
}

# What the root helpers trust, kept by root: the install folder, the
# service user and the upgrade policy. Signed releases are required
# unless the operator, as root, ran with ANETBBS_REQUIRE_SIGNED_UPGRADES=no
# (kept on later runs only when an operator set it). REGISTRY_HOST is the
# one host an unsigned release may come from when signatures are not
# required.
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
        echo "# Written by install-macos.sh / update-macos.sh (root). Trusted by the"
        echo "# web upgrade and restore helpers. Do not edit; re-run update-macos.sh."
        echo "INSTALL_DIR=$INSTALL_DIR"
        echo "SERVICE_USER=$SERVICE_USER"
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
        echo "# Written by install-macos.sh / update-macos.sh (root)."
        echo "INSTALLED_VERSION=$1"
        echo "INSTALLED_SHA256=$_sha"
        echo "RECORDED_AT=$(date -u +%Y-%m-%dT%H:%M:%SZ)"
    } > "$_tmp" && chown root:wheel "$_tmp" && chmod 0644 "$_tmp" && mv -f "$_tmp" "$RELEASE_STATE"
}

# Everything the web admin's upgrade and restore need, after the sudo rule.
setup_web_upgrade() {
    install_root_wrappers || return 0
    write_install_conf || warn "Could not write $INSTALL_CONF -- web upgrades and restores will refuse to run"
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
