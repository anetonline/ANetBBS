#!/usr/bin/env bash
# ═══════════════════════════════════════════════════════════════════════════════
# ANetBBS — All-in-One Install Wizard
# https://github.com/anetonline/anetbbs
#
# Usage:
#   sudo bash install.sh              # Interactive install
#   sudo bash install.sh --uninstall  # Remove ANetBBS
#   sudo bash install.sh --defaults   # Install with all defaults (non-interactive)
#   sudo bash install.sh --force      # Overwrite existing .env and database
# ═══════════════════════════════════════════════════════════════════════════════

# ─── Color helpers ─────────────────────────────────────────────────────────────
RED='\033[0;31m'; GREEN='\033[0;32m'; YELLOW='\033[1;33m'; CYAN='\033[0;36m'
BOLD='\033[1m'; DIM='\033[2m'; NC='\033[0m'

info()  { echo -e "${GREEN}[INFO]${NC}  $*"; }
warn()  { echo -e "${YELLOW}[WARN]${NC}  $*"; }
fail()  { echo -e "${RED}[FAIL]${NC}  $*"; }
step()  { echo -e "\n${CYAN}${BOLD}── $* ──${NC}"; }
ok()    { echo -e "  ${GREEN}✅ $*${NC}"; }
skip()  { echo -e "  ${YELLOW}⏭  $*${NC}"; }
bad()   { echo -e "  ${RED}❌ $*${NC}"; }

# Track what succeeded for final summary
declare -A STATUS

# ─── Defaults ──────────────────────────────────────────────────────────────────
DEF_BBS_NAME="ANetBBS"
DEF_BBS_DESC="A Modern BBS System"
DEF_SERVICE_USER="anetbbs"
DEF_INSTALL_DIR="/opt/anetbbs"
DEF_DOMAIN="localhost"
DEF_WEB_PORT=5000
DEF_TELNET_PORT=2233
DEF_SSH_PORT=2234
DEF_ENABLE_TELNET="y"
DEF_ENABLE_SSH="y"
DEF_ENABLE_NGINX="y"
DEF_ENABLE_SSL="n"

# ─── Source directory (where install.sh lives) ─────────────────────────────────
SOURCE_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
# Root-side helpers shared with the other installer script (audit H-1).
# shellcheck source=deploy/privileged_helpers.sh
. "$SOURCE_DIR/deploy/privileged_helpers.sh"
as_service() { anetbbs_as_service "$SERVICE_USER" "$@"; }
# MRC client/protocol version sent to the hub in platform_info. This is
# the hub's numbering (it rejects clients below its minimum with
# OLDVERSION; 1.2.9 was observed live), not ANetBBS's own release
# version, so never derive it from the VERSION file. 1.3.9 matches the
# reference client (anetmrc v1.3.9).
MRC_CLIENT_COMPAT_VERSION="1.3.9"

# ═══════════════════════════════════════════════════════════════════════════════
# ROOT CHECK
# ═══════════════════════════════════════════════════════════════════════════════
# Must run before UNINSTALL below, not after it -- real gap found in an
# audit: every uninstall command (systemctl stop/disable, rm -rf the
# install dir, userdel) was reachable and would run to completion (with
# permission errors either suppressed via `|| true` or left as unchecked
# stderr) even when invoked without root, and the script still printed
# "ANetBBS has been uninstalled." and exited 0 regardless -- a sysop
# could run --uninstall, see a clean success message, and the BBS would
# still be fully installed and running.
if [[ "$EUID" -ne 0 ]]; then
    fail "This installer must be run as root."
    echo "  Run: sudo bash install.sh"
    exit 1
fi

# ═══════════════════════════════════════════════════════════════════════════════
# UNINSTALL
# ═══════════════════════════════════════════════════════════════════════════════
if [[ "${1:-}" == "--uninstall" ]]; then
    echo -e "${BOLD}${RED}"
    echo "╔══════════════════════════════════════════════╗"
    echo "║         ANetBBS — UNINSTALL                  ║"
    echo "╚══════════════════════════════════════════════╝"
    echo -e "${NC}"

    read -rp "Service user [anetbbs]: " UNI_USER
    UNI_USER="${UNI_USER:-anetbbs}"
    read -rp "Install directory [/opt/anetbbs]: " UNI_DIR
    UNI_DIR="${UNI_DIR:-/opt/anetbbs}"

    # Real gap found in a security/performance audit: UNI_DIR was a
    # bare sysop-typed value handed straight to `rm -rf` as root with
    # no validation at all -- a fat-fingered path (a stray "/", a
    # missing subdirectory component, an accidentally-pasted unrelated
    # path) or a resolved symlink pointing somewhere unexpected would
    # be recursively deleted with nothing more than a generic y/N
    # prompt that never even showed the sysop what path they were
    # about to destroy. realpath -m resolves symlinks/".."/relative
    # components (without requiring the path to already exist, so a
    # genuinely-missing-but-otherwise-fine install dir still works);
    # the blocklist below rejects the exact top-level FHS directories
    # (never a real ANetBBS install location, which always lives
    # nested under something like /opt/anetbbs); the "looks like a
    # real install" check catches everything else a resolved-but-wrong
    # path could still slip through; and requiring the sysop to
    # RE-TYPE the resolved path (not just y/N) means a fat-fingered
    # value gets confirmed against what will ACTUALLY be deleted, not
    # against whatever they originally, possibly incorrectly, typed.
    REAL_UNI_DIR="$(realpath -m -- "$UNI_DIR" 2>/dev/null || echo "$UNI_DIR")"
    case "$REAL_UNI_DIR" in
        ""|"/"|"/root"|"/root/"|"/home"|"/home/"|"/etc"|"/etc/"|"/usr"|"/usr/"| \
        "/bin"|"/bin/"|"/sbin"|"/sbin/"|"/lib"|"/lib/"|"/lib64"|"/lib64/"| \
        "/boot"|"/boot/"|"/var"|"/var/"|"/opt"|"/opt/"|"/tmp"|"/tmp/"| \
        "/dev"|"/dev/"|"/proc"|"/proc/"|"/sys"|"/sys/"|"/run"|"/run/"| \
        "/srv"|"/srv/"|"/mnt"|"/mnt/"|"/media"|"/media/")
            fail "Refusing to uninstall: '$REAL_UNI_DIR' is a top-level system directory, not an ANetBBS install location."
            exit 1
            ;;
    esac
    if [[ ! -e "$REAL_UNI_DIR/anetbbs/__init__.py" && ! -e "$REAL_UNI_DIR/VERSION" ]]; then
        warn "'$REAL_UNI_DIR' doesn't look like an ANetBBS install (no anetbbs/ package or VERSION file found there)."
        read -rp "Delete it anyway? Type the FULL path to confirm: " DOUBLE_CONFIRM
        if [[ "$DOUBLE_CONFIRM" != "$REAL_UNI_DIR" ]]; then
            echo "Aborted."
            exit 0
        fi
    fi

    echo
    warn "This will PERMANENTLY delete: $REAL_UNI_DIR"
    read -rp "Type the full path above to confirm removal: " CONFIRM
    if [[ "$CONFIRM" != "$REAL_UNI_DIR" ]]; then
        echo "Aborted (path did not match)."
        exit 0
    fi

    info "Stopping and removing services..."
    for svc in anetbbs-web anetbbs anetbbs-telnet anetbbs-ssh anetbbs-mrc-bridge anetbbs-finger anetbbs-binkp anetbbs-mail; do
        systemctl stop    "$svc" 2>/dev/null || true
        systemctl disable "$svc" 2>/dev/null || true
        rm -f "/etc/systemd/system/${svc}.service"
        # The drop-ins update.sh manages. A sysop's own overrides (systemctl
        # edit) stay; the folder goes only when nothing else is left in it.
        _dropins="/etc/systemd/system/${svc}.service.d"
        if [ -d "$_dropins" ]; then
            rm -f "$_dropins/10-security-hardening.conf" "$_dropins/20-anetbbs-hardening-v2.conf" \
                  "$_dropins/20-door-write-paths.conf" "$_dropins/20-nonewprivileges-override.conf"
            rmdir "$_dropins" 2>/dev/null \
                || warn "Kept $_dropins: it holds files ANetBBS didn't write (your own overrides)."
        fi
    done
    systemctl daemon-reload

    info "Removing nginx config..."
    rm -f /etc/nginx/sites-enabled/anetbbs
    rm -f /etc/nginx/sites-available/anetbbs
    systemctl reload nginx 2>/dev/null || true

    # Privileged helpers, their root-owned config and the sudoers grant,
    # but only when they belong to the install being removed.
    info "Removing sudo grant and privileged helpers..."
    if [ -f /etc/anetbbs.install ] && grep -qxF "INSTALL_DIR=$REAL_UNI_DIR" /etc/anetbbs.install; then
        rm -f /etc/sudoers.d/anetbbs /etc/anetbbs.install
        rm -rf /usr/local/libexec/anetbbs /etc/anetbbs /var/log/anetbbs /var/lib/anetbbs
    elif [ ! -f /etc/anetbbs.install ] && [ -f /etc/sudoers.d/anetbbs ] \
            && grep -qF "$REAL_UNI_DIR/deploy/" /etc/sudoers.d/anetbbs; then
        rm -f /etc/sudoers.d/anetbbs      # grant from a release before v1.1.76
    else
        warn "/etc/anetbbs.install and the sudoers grant belong to another install (or are absent); left in place"
    fi

    info "Removing install directory..."
    rm -rf -- "$REAL_UNI_DIR"

    info "Removing system user..."
    id "$UNI_USER" &>/dev/null && userdel "$UNI_USER" 2>/dev/null || true

    info "ANetBBS has been uninstalled."
    exit 0
fi

# ═══════════════════════════════════════════════════════════════════════════════
# CLI FLAGS
# ═══════════════════════════════════════════════════════════════════════════════
# Parsed here, BEFORE OS/package-manager detection below -- real gap
# found in an audit: the "Could not detect your package manager"
# prompt (further down) used to run unconditionally, before this was
# ever parsed, so the documented non-interactive `--defaults` path
# blocked on an interactive `read` (and then auto-aborted on a closed/
# redirected stdin, e.g. a Docker build) on any OS not in the
# hardcoded case list below -- exactly the situation a non-interactive
# install is most likely to hit.
USE_DEFAULTS=false
FORCE_OVERWRITE=false
[[ "${1:-}" == "--defaults" ]] && USE_DEFAULTS=true
[[ "${1:-}" == "--force" || "${2:-}" == "--force" ]] && FORCE_OVERWRITE=true

# ═══════════════════════════════════════════════════════════════════════════════
# SYSTEMD CHECK
# ═══════════════════════════════════════════════════════════════════════════════
# This installer manages ANetBBS entirely as systemd units (Step 8 below).
# Without systemctl, every service-install/enable/start call would just fail
# with "command not found", scattered across 9 steps with no clear signal
# of the real cause. Fail fast with one clear message instead.
#
# Checking `command -v systemctl` alone isn't enough -- real gap found
# in an audit: some Docker images have the systemd PACKAGE (and its
# systemctl binary) layered in without systemd actually running as
# PID 1, so that check false-passes and the script only fails ~10
# minutes later, opaquely, at the Step 8 service-install/start calls.
# `/run/systemd/system` only exists when systemd is genuinely active
# as the running init system -- the standard, widely-used test for
# this exact distinction.
if ! command -v systemctl >/dev/null 2>&1 || [[ ! -d /run/systemd/system ]]; then
    fail "systemd is not running — ANetBBS's install/update scripts require it."
    echo "  This system (or container) doesn't appear to have systemd as its init."
    echo "  See docker/ for a container-based deployment that doesn't need it."
    exit 1
fi

# ═══════════════════════════════════════════════════════════════════════════════
# OS DETECTION
# ═══════════════════════════════════════════════════════════════════════════════
step "Detecting operating system"

OS_ID="unknown"
OS_ID_LIKE=""
OS_VERSION=""
OS_PRETTY=""
PKG_MANAGER="unknown"

if [[ -f /etc/os-release ]]; then
    . /etc/os-release
    OS_ID="${ID,,}"
    OS_ID_LIKE="${ID_LIKE,,}"
    OS_VERSION="${VERSION_ID:-}"
    OS_PRETTY="${PRETTY_NAME:-$OS_ID $OS_VERSION}"
fi

case "$OS_ID" in
    ubuntu|debian|linuxmint|pop|elementary|zorin|kali|raspbian)
        PKG_MANAGER="apt"
        ;;
    rhel|centos|rocky|almalinux|ol)
        if command -v dnf &>/dev/null; then
            PKG_MANAGER="dnf"
        elif command -v yum &>/dev/null; then
            PKG_MANAGER="yum"
        fi
        ;;
    fedora)
        PKG_MANAGER="dnf"
        ;;
    alpine)
        PKG_MANAGER="apk"
        ;;
    arch|manjaro|endeavouros)
        PKG_MANAGER="pacman"
        ;;
    opensuse*|sles)
        PKG_MANAGER="zypper"
        ;;
    *)
        # Not in the explicit list above -- fall back to ID_LIKE
        # (also present in /etc/os-release) for distro derivatives that
        # don't rebrand their own ID, e.g. many Debian/Ubuntu/Raspberry
        # Pi OS respins, RHEL clones, and Arch-based distros not
        # individually named above. Checks the most specific package
        # manager it can still confirm is actually present rather than
        # assuming from the ID_LIKE string alone.
        case "$OS_ID_LIKE" in
            *debian*|*ubuntu*)
                command -v apt-get &>/dev/null && PKG_MANAGER="apt"
                ;;
            *rhel*|*fedora*)
                if command -v dnf &>/dev/null; then
                    PKG_MANAGER="dnf"
                elif command -v yum &>/dev/null; then
                    PKG_MANAGER="yum"
                fi
                ;;
            *arch*)
                command -v pacman &>/dev/null && PKG_MANAGER="pacman"
                ;;
            *suse*)
                command -v zypper &>/dev/null && PKG_MANAGER="zypper"
                ;;
        esac
        ;;
esac

info "Detected: ${BOLD}$OS_PRETTY${NC}"
info "Package manager: ${BOLD}$PKG_MANAGER${NC}"

if [[ "$PKG_MANAGER" == "unknown" ]]; then
    warn "Could not detect your package manager."
    warn "You may need to install dependencies manually."
    if $USE_DEFAULTS; then
        warn "--defaults given -- continuing without prompting."
    else
        read -rp "Continue anyway? [y/N]: " CONT
        [[ "${CONT,,}" != "y" ]] && { echo "Aborted."; exit 1; }
    fi
fi

# ═══════════════════════════════════════════════════════════════════════════════
# PYTHON VERSION CHECK
# ═══════════════════════════════════════════════════════════════════════════════
PYTHON_CMD=""
for cmd in python3.12 python3.11 python3.10 python3; do
    if command -v "$cmd" &>/dev/null; then
        PY_VER=$("$cmd" -c 'import sys; print(f"{sys.version_info.major}.{sys.version_info.minor}")' 2>/dev/null)
        PY_MAJOR=$(echo "$PY_VER" | cut -d. -f1)
        PY_MINOR=$(echo "$PY_VER" | cut -d. -f2)
        if [[ "$PY_MAJOR" -ge 3 ]] && [[ "$PY_MINOR" -ge 9 ]]; then
            PYTHON_CMD="$cmd"
            break
        fi
    fi
done

if [[ -n "$PYTHON_CMD" ]]; then
    info "Found Python: ${BOLD}$PYTHON_CMD ($PY_VER)${NC}"
else
    info "Python 3.10+ not yet installed — will install during setup."
fi

# ═══════════════════════════════════════════════════════════════════════════════
# INTERACTIVE WIZARD
# ═══════════════════════════════════════════════════════════════════════════════
# USE_DEFAULTS/FORCE_OVERWRITE are parsed earlier now (see "CLI FLAGS"
# above the systemd check) so the unknown-package-manager prompt above
# can respect --defaults too.

echo ""
echo -e "${BOLD}${CYAN}"
echo "╔══════════════════════════════════════════════════════════════╗"
echo "║                                                              ║"
echo "║              █████╗ ███╗   ██╗███████╗████████╗              ║"
echo "║             ██╔══██╗████╗  ██║██╔════╝╚══██╔══╝              ║"
echo "║             ███████║██╔██╗ ██║█████╗     ██║                 ║"
echo "║             ██╔══██║██║╚██╗██║██╔══╝     ██║                 ║"
echo "║             ██║  ██║██║ ╚████║███████╗   ██║                 ║"
echo "║             ╚═╝  ╚═╝╚═╝  ╚═══╝╚══════╝   ╚═╝                 ║"
echo "║                                                              ║"
echo "║              ANetBBS — Installation Wizard                   ║"
echo "║                                                              ║"
echo "╚══════════════════════════════════════════════════════════════╝"
echo -e "${NC}"
echo -e "${DIM}  This wizard will set up your BBS from scratch.${NC}"
echo -e "${DIM}  Press Enter to accept [defaults] shown in brackets.${NC}"
echo ""

# Real gap found in a security audit: all three of these used to
# build a string like `eval "$var_name=\"\${input:-$default}\""` and
# eval it -- $input is raw terminal text (BBS Name, Description,
# Sysop username, Domain, etc. all go through ask()), so a value
# containing a double-quote, backtick, or $(...) broke out of the
# assignment and executed as shell code, running as root since this
# script runs via sudo. `printf -v` is bash's built-in safe indirect
# assignment -- it assigns the literal value to the named variable
# without ever treating it as shell code, no eval needed.
ask() {
    local var_name="$1" prompt="$2" default="$3"
    if $USE_DEFAULTS; then
        printf -v "$var_name" '%s' "$default"
    else
        read -rp "  $prompt [$default]: " input
        printf -v "$var_name" '%s' "${input:-$default}"
    fi
}

ask_yn() {
    local var_name="$1" prompt="$2" default="$3"
    if $USE_DEFAULTS; then
        printf -v "$var_name" '%s' "$default"
    else
        read -rp "  $prompt [$default]: " input
        input="${input:-$default}"
        printf -v "$var_name" '%s' "${input,,}"
    fi
}

ask_secret() {
    local var_name="$1" prompt="$2"
    if $USE_DEFAULTS; then
        printf -v "$var_name" '%s' ""
        return
    fi
    local input confirm
    while true; do
        echo -en "  $prompt (leave blank to auto-generate): "
        read -rs input
        echo ""
        if [[ -z "$input" ]]; then
            # Blank = auto-generate, no confirmation needed.
            printf -v "$var_name" '%s' ""
            return
        fi
        echo -en "  Confirm password: "
        read -rs confirm
        echo ""
        if [[ "$input" == "$confirm" ]]; then
            printf -v "$var_name" '%s' "$input"
            return
        fi
        warn "Passwords didn't match. Try again."
    done
}

echo -e "${BOLD}  ── Install Mode ──${NC}"
echo "  production  = Full public BBS with HTTPS. We install nginx + a"
echo "                Let's Encrypt cert on YOUR domain. Needs ports"
echo "                80/443 reachable from the internet. Pick this if"
echo "                ANetBBS is the only web server on this box."
echo ""
echo "  behind      = You already run another BBS / web server that owns"
echo "                ports 80/443 (Synchronet, Mystic, etc.). ANetBBS"
echo "                ANetBBS binds 0.0.0.0:8080 — reverse-proxy to it"
echo "                from your existing nginx/apache. We don't touch"
echo "                your web-server config."
echo ""
echo "  test        = Local sandbox. ANetBBS binds 127.0.0.1:8080 — only"
echo "                reachable from this box itself (or via SSH tunnel)."
echo "                No port exposed to the LAN, no public web at all."
echo "                Telnet/SSH/MRC still work normally for trying"
echo "                ANetBBS out."
echo ""
ask INSTALL_MODE    "Install mode (production/behind/test)" "production"
INSTALL_MODE="${INSTALL_MODE,,}"
if [[ "$INSTALL_MODE" != "production" && "$INSTALL_MODE" != "behind" && "$INSTALL_MODE" != "test" ]]; then
    warn "Unrecognized mode '$INSTALL_MODE' — defaulting to production"
    INSTALL_MODE="production"
fi
# Apply mode-derived defaults to the prompts below. Sysop can still
# override anything explicitly later in the wizard.
case "$INSTALL_MODE" in
    test)
        DEF_DOMAIN="localhost"
        DEF_ENABLE_NGINX="n"
        DEF_ENABLE_SSL="n"
        DEF_ENABLE_MSP="n"
        DEF_ENABLE_FINGER="n"
        DEF_ENABLE_BINKP="n"
        DEF_ENABLE_MAIL="n"
        DEF_WEB_PORT=8080
        WEB_BIND="127.0.0.1"   # localhost-only, invisible to LAN
        ;;
    behind)
        DEF_DOMAIN="localhost"
        DEF_ENABLE_NGINX="n"
        DEF_ENABLE_SSL="n"
        # Privileged-port services + BinkP can still run alongside the
        # other BBS as long as ports aren't already taken; sysop opts in.
        DEF_ENABLE_MSP="n"
        DEF_ENABLE_FINGER="n"
        DEF_ENABLE_BINKP="y"
        DEF_ENABLE_MAIL="n"
        DEF_WEB_PORT=8080
        WEB_BIND="0.0.0.0"     # reachable so sysop's other nginx can proxy in
        ;;
    *)
        DEF_ENABLE_NGINX="y"
        DEF_ENABLE_SSL="y"
        DEF_ENABLE_MSP="y"
        DEF_ENABLE_FINGER="y"
        DEF_ENABLE_BINKP="y"
        # Deliberately "n" even in production, unlike the other
        # privileged-port services above -- port 25 is a dramatically
        # hotter, directly-internet-facing target than Finger/MSP, and
        # needs an MX record + a confirmed-unblocked port before it's
        # worth turning on. The sysop opts in explicitly.
        DEF_ENABLE_MAIL="n"
        DEF_WEB_PORT=5000
        WEB_BIND="0.0.0.0"
        ;;
esac
echo ""

echo -e "${BOLD}  ── BBS Settings ──${NC}"
ask BBS_NAME        "BBS Name"              "$DEF_BBS_NAME"
ask BBS_DESC        "BBS Description"       "$DEF_BBS_DESC"
# Shown in BBS directories, the nodelist, BinkP's LOC line and inter-BBS
# messages. Free text; blank is allowed and can be set later in
# Admin -> Settings.
ask BBS_LOCATION    "BBS Location (e.g. city, state/region, country)" ""
echo ""

echo -e "${BOLD}  ── System Settings ──${NC}"
ask SERVICE_USER    "System service user"    "$DEF_SERVICE_USER"
ask INSTALL_DIR     "Install directory"      "$DEF_INSTALL_DIR"
echo ""

echo -e "${BOLD}  ── Sysop Admin Account ──${NC}"
ask SYSOP_NAME      "Sysop username (your handle / login)"   "$BBS_NAME Sysop"
ADMIN_USER="$SYSOP_NAME"
ask_secret ADMIN_PASS "Sysop password"

# Auto-generate password if blank
if [[ -z "$ADMIN_PASS" ]]; then
    ADMIN_PASS=$(openssl rand -base64 16 2>/dev/null || python3 -c "import secrets; print(secrets.token_urlsafe(16))" 2>/dev/null || head -c 24 /dev/urandom | base64 | tr -d '/+=' | head -c 16)
    # If openssl/python3/base64 are ALL missing (e.g. a truly minimal
    # image before Step 1/2 has installed anything yet), the whole
    # fallback chain above can silently evaluate to an empty string --
    # found in an audit. Fail loudly rather than shipping an admin
    # account with a blank password.
    if [[ -z "$ADMIN_PASS" ]]; then
        fail "Could not generate an admin password (openssl, python3, and base64 all unavailable)."
        echo "  Re-run with one of those installed, or enter a password manually when prompted."
        exit 1
    fi
    ADMIN_PASS_GENERATED=true
    info "  Auto-generated admin password."
else
    ADMIN_PASS_GENERATED=false
fi

echo ""
echo -e "${BOLD}  ── Network Settings ──${NC}"
ask DOMAIN          "Domain / hostname"      "$DEF_DOMAIN"
ask WEB_PORT        "Web port"               "$DEF_WEB_PORT"
ask TELNET_PORT     "Telnet port"            "$DEF_TELNET_PORT"
ask SSH_PORT        "SSH port"               "$DEF_SSH_PORT"
echo ""

# MRC bridge default port is derived from WEB_PORT+1, not a fixed 8080 --
# test/behind modes default WEB_PORT itself to 8080, so a fixed MRC
# default would collide with the web service (both trying to bind the same
# port) whenever the sysop leaves both at their defaults. Computed here
# (unconditionally, right after WEB_PORT is finalized) rather than
# inside the .env-generation block below, since that block is skipped
# entirely on a re-run where .env already exists but the MRC config.json
# generation further down still runs independently.
MRC_BRIDGE_PORT_DEFAULT=$((WEB_PORT + 1))

echo -e "${BOLD}  ── Services to Enable ──${NC}"
ask_yn ENABLE_TELNET "Enable Telnet server? (y/n)"   "$DEF_ENABLE_TELNET"
ask_yn ENABLE_SSH    "Enable SSH server? (y/n)"       "$DEF_ENABLE_SSH"
ask_yn ENABLE_NGINX  "Enable nginx reverse proxy? (y/n)" "$DEF_ENABLE_NGINX"
ask_yn ENABLE_MRC    "Install MRC bridge service (inter-BBS chat)? (y/n)" "y"
if [[ "$ENABLE_MRC" == "y" ]]; then
    ask MRC_BACKEND "MRC connection backend: 'native' (ANetBBS's own bridge) or 'mystic' (runs the real vendored Mystic BBS multiplexer client as a subprocess instead)" "native"
else
    MRC_BACKEND="native"
fi
ask_yn ENABLE_MSP    "Enable inter-BBS Instant Messaging (MSP/SYSTAT, privileged ports 18/11)? (y/n)" "$DEF_ENABLE_MSP"
ask_yn ENABLE_FINGER "Enable Finger service (RFC 1288, privileged port 79)? (y/n)" "$DEF_ENABLE_FINGER"
ask_yn ENABLE_BINKP  "Enable BinkP listener for FidoNet inbound mail (port 24554)? (y/n)" "$DEF_ENABLE_BINKP"
ask_yn ENABLE_MAIL   "Enable Internet Mail (SMTP receiver, PRIVILEGED PORT 25)? This is a dramatically hotter, directly internet-facing target than Finger/MSP above, and many cloud VPS providers block port 25 by default (inbound and/or outbound) -- confirm with your host AND set up an MX record before saying yes here. (y/n)" "$DEF_ENABLE_MAIL"

# With nginx in front, the web service listens on this machine only, so
# visitors always arrive through nginx. MODE_WEB_BIND is kept in case
# nginx fails to install below.
MODE_WEB_BIND="$WEB_BIND"
[[ "$ENABLE_NGINX" == "y" ]] && WEB_BIND="127.0.0.1"

ENABLE_SSL="n"
if [[ "$DOMAIN" != "localhost" ]] && [[ "$ENABLE_NGINX" == "y" ]]; then
    ask_yn ENABLE_SSL "Enable SSL via Let's Encrypt? (y/n)" "$DEF_ENABLE_SSL"
fi

# In test or behind-another-server mode, refuse SSL even if user said
# yes — there's no public domain to certify against (test), or the
# certbot challenge would conflict with the sysop's existing web server
# on port 80 (behind). Sysop can run certbot manually later if they
# want HTTPS on the front-facing nginx instead.
if [[ "$INSTALL_MODE" == "test" || "$INSTALL_MODE" == "behind" ]]; then
    if [[ "$ENABLE_SSL" == "y" ]]; then
        warn "$INSTALL_MODE mode: forcing ENABLE_SSL=n."
        ENABLE_SSL="n"
    fi
fi

echo ""
echo -e "${BOLD}  ── Optional Components ──${NC}"
ask_yn INSTALL_DOSBOX "Install DOSBox-staging for DOS door games? (y/n)"      "n"
ask_yn INSTALL_DOSEMU "Install dosemu2 for door_dosemu game type (e.g. TW2002-style doors needing a real FOSSIL/COM1)? (y/n)" "n"
ask_yn INSTALL_CLAMAV "Install ClamAV for upload virus scanning? (y/n)"        "n"
ask_yn INSTALL_LHASA  "Install lhasa for .lzh archive description extraction? (y/n)" "n"
ask_yn INSTALL_SIXEL  "Install chafa + libsixel-bin for terminal image viewing (RSS reader + Image Gallery)? (y/n)" "n"
ask_yn INSTALL_MYSTIC "Install Mystic BBS runtime + mplc compiler (.mps door support)? (y/n)" "n"
# UFW: only meaningful in production mode (test mode is local-only)
if [[ "$INSTALL_MODE" == "production" ]]; then
    ask_yn CONFIGURE_UFW  "Configure UFW firewall (open BBS ports)? (y/n)"     "n"
else
    CONFIGURE_UFW="n"
fi

# ─── Generate SECRET_KEY ───────────────────────────────────────────────────────
SECRET_KEY=$(openssl rand -hex 32 2>/dev/null || python3 -c "import secrets; print(secrets.token_hex(32))" 2>/dev/null || head -c 64 /dev/urandom | xxd -p | tr -d '\n' | head -c 64)
# Same silent-empty-string risk as ADMIN_PASS above (openssl/python3/
# xxd all missing) -- a blank Flask SECRET_KEY is a silent security
# problem (session/CSRF tokens become forgeable), not a loud one, so
# this must fail instead of writing an empty value into .env.
if [[ -z "$SECRET_KEY" ]]; then
    fail "Could not generate SECRET_KEY (openssl, python3, and xxd all unavailable)."
    echo "  Re-run with one of those installed."
    exit 1
fi

# ═══════════════════════════════════════════════════════════════════════════════
# CONFIRMATION
# ═══════════════════════════════════════════════════════════════════════════════
echo ""
echo -e "${BOLD}${CYAN}┌──────────────────────────────────────────────────┐${NC}"
echo -e "${BOLD}${CYAN}│         Installation Summary                     │${NC}"
echo -e "${BOLD}${CYAN}└──────────────────────────────────────────────────┘${NC}"
echo -e "  Mode:            ${BOLD}${INSTALL_MODE}${NC}"
echo -e "  BBS Name:        ${BOLD}$BBS_NAME${NC}"
echo -e "  Description:     ${BOLD}$BBS_DESC${NC}"
echo -e "  Location:        ${BOLD}${BBS_LOCATION:-(not set)}${NC}"
echo -e "  System User:     ${BOLD}$SERVICE_USER${NC}"
echo -e "  Install Dir:     ${BOLD}$INSTALL_DIR${NC}"
echo -e "  Admin User:      ${BOLD}$ADMIN_USER${NC}"
echo -e "  Admin Password:  ${BOLD}$(if $ADMIN_PASS_GENERATED; then echo "$ADMIN_PASS (auto-generated)"; else echo "********"; fi)${NC}"
echo -e "  Domain:          ${BOLD}$DOMAIN${NC}"
echo -e "  Web Port:        ${BOLD}$WEB_PORT${NC} (bind ${WEB_BIND})"
echo -e "  Telnet:          ${BOLD}$([ "$ENABLE_TELNET" = "y" ] && echo "Enabled (port $TELNET_PORT)" || echo "Disabled")${NC}"
echo -e "  SSH:             ${BOLD}$([ "$ENABLE_SSH" = "y" ] && echo "Enabled (port $SSH_PORT)" || echo "Disabled")${NC}"
echo -e "  nginx:           ${BOLD}$([ "$ENABLE_NGINX" = "y" ] && echo "Enabled" || echo "Disabled")${NC}"
echo -e "  SSL:             ${BOLD}$([ "$ENABLE_SSL" = "y" ] && echo "Enabled" || echo "Disabled")${NC}"
echo -e "  Inter-BBS IM:    ${BOLD}$([ "$ENABLE_MSP" = "y" ] && echo "Enabled (MSP/18, SYSTAT/11)" || echo "Disabled")${NC}"
echo -e "  Finger:          ${BOLD}$([ "$ENABLE_FINGER" = "y" ] && echo "Enabled (port 79)" || echo "Disabled")${NC}"
echo -e "  BinkP:           ${BOLD}$([ "$ENABLE_BINKP" = "y" ] && echo "Enabled (port 24554)" || echo "Disabled")${NC}"
echo -e "  Internet Mail:   ${BOLD}$([ "$ENABLE_MAIL" = "y" ] && echo "Enabled (port 25)" || echo "Disabled")${NC}"
echo -e "  Mystic .mps:     ${BOLD}$([ "$INSTALL_MYSTIC" = "y" ] && echo "Will download" || echo "Skipped")${NC}"
echo -e "  OS:              ${BOLD}$OS_PRETTY${NC}"
echo ""

if ! $USE_DEFAULTS; then
    read -rp "  Proceed with installation? [Y/n]: " GO
    [[ "${GO,,}" == "n" ]] && { echo "Aborted."; exit 0; }
fi

echo ""

# ═══════════════════════════════════════════════════════════════════════════════
# PACKAGE INSTALLATION HELPERS
# ═══════════════════════════════════════════════════════════════════════════════

heal_apt() {
    info "Healing package manager state..."
    dpkg --configure -a 2>/dev/null || true
    apt-get --fix-broken install -y 2>/dev/null || true
    apt-get update -qq 2>/dev/null || true
}

install_one_pkg() {
    local pkg="$1"
    case "$PKG_MANAGER" in
        apt)
            DEBIAN_FRONTEND=noninteractive apt-get install -y -qq "$pkg" 2>/dev/null
            ;;
        dnf)
            dnf install -y -q "$pkg" 2>/dev/null
            ;;
        yum)
            yum install -y -q "$pkg" 2>/dev/null
            ;;
        pacman)
            pacman -S --noconfirm --needed "$pkg" 2>/dev/null
            ;;
        zypper)
            zypper install -y -n "$pkg" 2>/dev/null
            ;;
        apk)
            apk add --no-cache "$pkg" 2>/dev/null
            ;;
        *)
            return 1
            ;;
    esac
}

pkg_name() {
    local generic="$1"
    case "$PKG_MANAGER" in
        apt)
            case "$generic" in
                python3)         echo "python3" ;;
                python3-venv)    echo "python3-venv" ;;
                python3-pip)     echo "python3-pip" ;;
                python3-dev)     echo "python3-dev" ;;
                build-essential) echo "build-essential" ;;
                rsync)           echo "rsync" ;;
                git)             echo "git" ;;
                curl)            echo "curl" ;;
                nodejs)          echo "nodejs" ;;
                npm)             echo "npm" ;;
                nginx)           echo "nginx" ;;
                certbot)         echo "certbot" ;;
                certbot-nginx)   echo "python3-certbot-nginx" ;;
                dosbox)          echo "dosbox" ;;
                openssh-client)  echo "openssh-client" ;;
                libffi-dev)      echo "libffi-dev" ;;
                libsixel-bin)    echo "libsixel-bin" ;;
                *)               echo "$generic" ;;
            esac
            ;;
        dnf|yum)
            case "$generic" in
                python3)         echo "python3" ;;
                python3-venv)    echo "python3" ;;
                python3-pip)     echo "python3-pip" ;;
                python3-dev)     echo "python3-devel" ;;
                build-essential) echo "gcc gcc-c++ make" ;;
                rsync)           echo "rsync" ;;
                git)             echo "git" ;;
                curl)            echo "curl" ;;
                nodejs)          echo "nodejs" ;;
                npm)             echo "npm" ;;
                nginx)           echo "nginx" ;;
                certbot)         echo "certbot" ;;
                certbot-nginx)   echo "python3-certbot-nginx" ;;
                dosbox)          echo "dosbox" ;;
                openssh-client)  echo "openssh-clients" ;;
                libffi-dev)      echo "libffi-devel" ;;
                libsixel-bin)    echo "libsixel" ;;
                *)               echo "$generic" ;;
            esac
            ;;
        pacman)
            case "$generic" in
                python3)         echo "python" ;;
                python3-venv)    echo "python" ;;
                python3-pip)     echo "python-pip" ;;
                python3-dev)     echo "python" ;;
                build-essential) echo "base-devel" ;;
                rsync)           echo "rsync" ;;
                git)             echo "git" ;;
                curl)            echo "curl" ;;
                nodejs)          echo "nodejs" ;;
                npm)             echo "npm" ;;
                nginx)           echo "nginx" ;;
                certbot)         echo "certbot" ;;
                certbot-nginx)   echo "certbot-nginx" ;;
                dosbox)          echo "dosbox" ;;
                openssh-client)  echo "openssh" ;;
                libffi-dev)      echo "libffi" ;;
                libsixel-bin)    echo "libsixel" ;;
                *)               echo "$generic" ;;
            esac
            ;;
        zypper)
            # openSUSE/SLES. Previously fell through to the generic
            # Debian-style names below (wrong on every entry that
            # actually differs) -- these package names are best-effort,
            # not verified against a real openSUSE box in this
            # environment; report any mismatch upstream.
            case "$generic" in
                python3)         echo "python3" ;;
                python3-venv)    echo "python3" ;;
                python3-pip)     echo "python3-pip" ;;
                python3-dev)     echo "python3-devel" ;;
                build-essential) echo "gcc gcc-c++ make" ;;
                rsync)           echo "rsync" ;;
                git)             echo "git" ;;
                curl)            echo "curl" ;;
                nodejs)          echo "nodejs" ;;
                npm)             echo "npm" ;;
                nginx)           echo "nginx" ;;
                certbot)         echo "certbot" ;;
                certbot-nginx)   echo "python3-certbot-nginx" ;;
                dosbox)          echo "dosbox" ;;
                openssh-client)  echo "openssh" ;;
                libffi-dev)      echo "libffi-devel" ;;
                libsixel-bin)    echo "libsixel" ;;
                *)               echo "$generic" ;;
            esac
            ;;
        apk)
            # Alpine. Also best-effort, matching the zypper block's own
            # caveat above -- these follow Alpine's well-documented
            # naming conventions (py3-* split packages, build-base as
            # the gcc/make/libc-dev meta-package) but aren't verified
            # against a real Alpine box in this environment.
            case "$generic" in
                python3)         echo "python3" ;;
                python3-venv)    echo "py3-venv" ;;
                python3-pip)     echo "py3-pip" ;;
                python3-dev)     echo "python3-dev" ;;
                build-essential) echo "build-base" ;;
                rsync)           echo "rsync" ;;
                git)             echo "git" ;;
                curl)            echo "curl" ;;
                nodejs)          echo "nodejs" ;;
                npm)             echo "npm" ;;
                nginx)           echo "nginx" ;;
                certbot)         echo "certbot" ;;
                certbot-nginx)   echo "certbot-nginx" ;;
                dosbox)          echo "dosbox" ;;
                openssh-client)  echo "openssh-client" ;;
                libffi-dev)      echo "libffi-dev" ;;
                libsixel-bin)    echo "libsixel" ;;
                *)               echo "$generic" ;;
            esac
            ;;
        *)
            echo "$generic"
            ;;
    esac
}

# Disk-space pre-flight check. update.sh gained this after a sysop's disk
# hit zero mid-update and corrupted the install; a fresh install can fail
# the exact same way (package installs + venv + rsynced source all write
# real bytes before anything is recoverable). INSTALL_DIR itself may not
# exist yet, so check its parent directory's filesystem instead.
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
        echo "  Free up space first, then re-run install.sh. Refusing to proceed:"
        echo "  running out of space mid-install can leave a half-configured system."
        exit 1
    fi
    ok "$label: $((avail_kb / 1024))MB free"
}
_INSTALL_PARENT="$INSTALL_DIR"
while [[ ! -d "$_INSTALL_PARENT" && "$_INSTALL_PARENT" != "/" ]]; do
    _INSTALL_PARENT=$(dirname "$_INSTALL_PARENT")
done
_check_free_space "$_INSTALL_PARENT" "install filesystem"

# ═══════════════════════════════════════════════════════════════════════════════
# STEP 1: HEAL & UPDATE PACKAGE MANAGER
# ═══════════════════════════════════════════════════════════════════════════════
step "Step 1/9: Preparing package manager"

case "$PKG_MANAGER" in
    apt)
        heal_apt
        info "Updating package lists..."
        apt-get update -qq 2>/dev/null || warn "apt-get update had warnings (continuing)"
        ok "APT ready"
        ;;
    dnf)
        info "Refreshing dnf cache..."
        dnf makecache -q 2>/dev/null || true
        ok "DNF ready"
        ;;
    yum)
        info "Refreshing yum cache..."
        yum makecache -q 2>/dev/null || true
        ok "YUM ready"
        ;;
    pacman)
        info "Refreshing pacman databases..."
        pacman -Sy --noconfirm 2>/dev/null || true
        ok "Pacman ready"
        ;;
    zypper)
        info "Refreshing zypper repositories..."
        zypper --non-interactive refresh 2>/dev/null || true
        ok "Zypper ready"
        ;;
    apk)
        info "Refreshing apk package index..."
        apk update -q 2>/dev/null || true
        ok "APK ready"
        ;;
    *)
        warn "Unrecognized package manager ($PKG_MANAGER) — skipping cache refresh."
        ;;
esac

# ═══════════════════════════════════════════════════════════════════════════════
# STEP 2: INSTALL REQUIRED PACKAGES
# ═══════════════════════════════════════════════════════════════════════════════
step "Step 2/9: Installing required system packages"

REQUIRED_PKGS=(python3 python3-venv python3-pip python3-dev build-essential libffi-dev rsync git curl openssh-client lrzsz)
# Alpine's base image ships BusyBox's adduser/addgroup applets, not the
# GNU-compatible useradd/groupadd/usermod this script uses everywhere
# below (STEP 4 and the ssl-cert group handling near the end) --
# BusyBox's flag syntax isn't compatible with those calls as written.
# Rather than forking every user/group-management call site into a
# BusyBox-vs-GNU branch (real risk of introducing bugs into a script
# that already works correctly everywhere else), install Alpine's
# `shadow` package, which provides genuine GNU-compatible useradd/
# groupadd/usermod/userdel -- a common, well-established pattern for
# Alpine images that need conventional Linux user management.
[[ "$PKG_MANAGER" == "apk" ]] && REQUIRED_PKGS+=(shadow)
REQUIRED_FAILED=()

for generic in "${REQUIRED_PKGS[@]}"; do
    actual=$(pkg_name "$generic")
    for p in $actual; do
        if install_one_pkg "$p"; then
            ok "$p"
        else
            if [[ "$PKG_MANAGER" == "apt" ]]; then
                heal_apt
                if install_one_pkg "$p"; then
                    ok "$p (installed after repair)"
                else
                    REQUIRED_FAILED+=("$p")
                    bad "$p — FAILED"
                fi
            else
                REQUIRED_FAILED+=("$p")
                bad "$p — FAILED"
            fi
        fi
    done
done

if [[ ${#REQUIRED_FAILED[@]} -gt 0 ]]; then
    echo ""
    fail "The following REQUIRED packages could not be installed:"
    for p in "${REQUIRED_FAILED[@]}"; do
        echo -e "    ${RED}• $p${NC}"
    done
    echo ""
    fail "Please fix your system package manager and try again."
    case "$PKG_MANAGER" in
        apt)
            echo -e "  On Ubuntu/Debian try:"
            echo -e "    ${CYAN}sudo dpkg --configure -a${NC}"
            echo -e "    ${CYAN}sudo apt --fix-broken install${NC}"
            echo -e "    ${CYAN}sudo apt update${NC}"
            ;;
        dnf|yum)
            echo -e "  On Fedora/RHEL try:"
            echo -e "    ${CYAN}sudo $PKG_MANAGER clean all${NC}"
            echo -e "    ${CYAN}sudo $PKG_MANAGER makecache${NC}"
            ;;
        pacman)
            echo -e "  On Arch try:"
            echo -e "    ${CYAN}sudo pacman -Syyu${NC}"
            ;;
        zypper)
            echo -e "  On openSUSE try:"
            echo -e "    ${CYAN}sudo zypper refresh${NC}"
            echo -e "    ${CYAN}sudo zypper --non-interactive install -y${NC}"
            ;;
        *)
            echo -e "  Unrecognized package manager ($PKG_MANAGER) — fix your system"
            echo -e "  package manager manually, then re-run this installer."
            ;;
    esac
    echo -e "  Then re-run: ${CYAN}sudo bash install.sh${NC}"
    exit 1
fi

STATUS[required_pkgs]="ok"

# Re-detect Python after install
if [[ -z "$PYTHON_CMD" ]]; then
    for cmd in python3.12 python3.11 python3.10 python3; do
        if command -v "$cmd" &>/dev/null; then
            PYTHON_CMD="$cmd"
            break
        fi
    done
fi

if [[ -z "$PYTHON_CMD" ]]; then
    fail "Python3 is still not available after installation. Cannot continue."
    exit 1
fi

info "Using Python: $($PYTHON_CMD --version)"

# ═══════════════════════════════════════════════════════════════════════════════
# STEP 3: INSTALL OPTIONAL PACKAGES
# ═══════════════════════════════════════════════════════════════════════════════
step "Step 3/9: Installing optional packages"

for generic in nodejs npm; do
    actual=$(pkg_name "$generic")
    if install_one_pkg "$actual"; then
        ok "$actual"
    else
        skip "$actual — not available (games requiring Node.js won't work, but BBS will run fine)"
    fi
done

if [[ "$ENABLE_NGINX" == "y" ]]; then
    actual=$(pkg_name "nginx")
    if install_one_pkg "$actual"; then
        ok "$actual"
        STATUS[nginx_pkg]="ok"
    else
        warn "nginx failed to install. You can set up a reverse proxy manually later."
        STATUS[nginx_pkg]="fail"
        # No proxy and no HTTPS: the web service is reached directly.
        ENABLE_NGINX="n"
        ENABLE_SSL="n"
        WEB_BIND="$MODE_WEB_BIND"
    fi
fi

if [[ "$ENABLE_SSL" == "y" ]]; then
    actual_certbot=$(pkg_name "certbot")
    actual_plugin=$(pkg_name "certbot-nginx")
    CERTBOT_OK=false

    if install_one_pkg "$actual_certbot" && install_one_pkg "$actual_plugin"; then
        ok "certbot (via $PKG_MANAGER)"
        CERTBOT_OK=true
    else
        warn "certbot failed via $PKG_MANAGER, trying snap..."
        if command -v snap &>/dev/null || install_one_pkg "snapd"; then
            snap install core 2>/dev/null || true
            if snap install --classic certbot 2>/dev/null; then
                ln -sf /snap/bin/certbot /usr/bin/certbot 2>/dev/null || true
                ok "certbot (via snap)"
                CERTBOT_OK=true
            fi
        fi
    fi

    if ! $CERTBOT_OK; then
        warn "certbot could not be installed. SSL will be skipped."
        warn "You can set up SSL manually later with: certbot --nginx -d $DOMAIN"
        ENABLE_SSL="n"
    fi
fi

if [[ "$INSTALL_DOSBOX" == "y" ]]; then
    # Prefer dosbox-staging (better TCP nullmodem support); fall back to vanilla.
    if install_one_pkg "dosbox-staging" 2>/dev/null; then
        ok "dosbox-staging"
    elif install_one_pkg "$(pkg_name "dosbox")"; then
        ok "dosbox (vanilla)"
    else
        skip "DOSBox — door games using DOSBox won't work"
    fi
fi

if [[ "$INSTALL_DOSEMU" == "y" ]]; then
    # dosemu2 is natively apt-packageable on Debian/Ubuntu. It is NOT in
    # Fedora/RHEL's default repos (needs RPM Fusion or a COPR), is
    # AUR-only on Arch (not in the official repos at all), and its
    # openSUSE packaging status is unclear. Rather than silently doing
    # nothing or claiming success it didn't achieve, this always
    # attempts the native package name first (works on apt, predictably
    # fails elsewhere) and, on failure, prints exact per-distro
    # follow-up guidance instead of a generic "skip" -- a sysop on
    # Fedora/Arch/openSUSE needs to know WHERE to get it, not just that
    # this installer couldn't. Deliberately does NOT attempt to build an
    # AUR package as root inside an unattended installer.
    if install_one_pkg "dosemu2" 2>/dev/null; then
        ok "dosemu2"
    else
        case "$PKG_MANAGER" in
            dnf|yum)
                skip "dosemu2 — not in Fedora/RHEL default repos. Enable RPM Fusion" \
                     "or a COPR providing dosemu2, then: sudo $PKG_MANAGER install dosemu2"
                ;;
            pacman)
                skip "dosemu2 — AUR-only on Arch, not in the official repos. Install" \
                     "an AUR helper (yay/paru) then: yay -S dosemu2"
                ;;
            zypper)
                skip "dosemu2 — not confirmed in openSUSE default repos. Check the" \
                     "Packman repo, or build from source: https://github.com/dosemu2/dosemu2"
                ;;
            *)
                skip "dosemu2 — door_dosemu games (e.g. TW2002-style doors) won't work" \
                     "until it's installed manually for your distro"
                ;;
        esac
    fi
fi

if [[ "$INSTALL_CLAMAV" == "y" ]]; then
    if install_one_pkg "clamav" && install_one_pkg "clamav-daemon"; then
        ok "clamav + clamav-daemon"
        # First freshclam can take a minute; do it in the background so install
        # doesn't block. Service starts when ready.
        systemctl enable --now clamav-freshclam 2>/dev/null || true
        systemctl enable --now clamav-daemon 2>/dev/null || true
    else
        skip "ClamAV — virus scan on uploads will be silently disabled"
    fi
fi

if [[ "$INSTALL_LHASA" == "y" ]]; then
    if install_one_pkg "lhasa"; then
        ok "lhasa (.lzh archive support)"
    else
        skip "lhasa — FILE_ID.DIZ extraction from .lzh archives won't work"
    fi
fi

if [[ "$INSTALL_SIXEL" == "y" ]]; then
    sixel_ok=false
    actual=$(pkg_name "libsixel-bin")
    if install_one_pkg "$actual"; then
        ok "$actual (img2sixel — sixel images in terminal RSS reader/Gallery)"
        sixel_ok=true
    else
        skip "libsixel — sixel rendering will be skipped (chafa fallback only)"
    fi
    chafa_ok=false
    actual=$(pkg_name "chafa")
    if install_one_pkg "$actual"; then
        ok "$actual (Unicode-block image rendering — works in any terminal)"
        chafa_ok=true
    else
        skip "chafa — terminal Gallery viewer will fall back to sixel-only"
    fi
    if $sixel_ok || $chafa_ok; then
        STATUS[terminal_images]="ok"
    else
        STATUS[terminal_images]="fail"
    fi
fi

# ─── Optional: Mystic BBS runtime + mplc compiler ────────────────────────────
# Mystic isn't apt-packaged. We download the official freeware tarball
# from mysticbbs.com and extract just the two binaries we need:
#   /opt/mystic/mystic   — runs compiled .mpx Pascal scripts
#   /opt/mystic/mplc     — compiles .mps source -> .mpx
# Soft-fails on download issues (no network, URL changed, etc.) so a
# headless install doesn't abort just because we couldn't fetch Mystic.
if [[ "$INSTALL_MYSTIC" == "y" ]]; then
    MYSTIC_DIR="/opt/mystic"
    BUNDLED_MYSTIC="$SOURCE_DIR/vendor/mystic"

    if [[ -x "$BUNDLED_MYSTIC/mystic" && -x "$BUNDLED_MYSTIC/mplc" ]]; then
        # Bundled inside the alpha tarball — copy the whole tree.
        # Mystic at runtime expects its data/menus/themes dirs next to the
        # binary, so we ship the full freeware install (~5 MB) rather than
        # just the two ELFs.
        info "Installing bundled Mystic BBS runtime + mplc compiler..."
        mkdir -p "$MYSTIC_DIR"
        cp -a "$BUNDLED_MYSTIC/." "$MYSTIC_DIR/"
        chmod +x "$MYSTIC_DIR/mystic" "$MYSTIC_DIR/mplc" 2>/dev/null || true
        ln -sf "$MYSTIC_DIR/mplc"   /usr/local/bin/mplc   2>/dev/null || true
        ln -sf "$MYSTIC_DIR/mystic" /usr/local/bin/mystic 2>/dev/null || true
        ok "mystic + mplc installed to $MYSTIC_DIR (from bundled copy)"
        STATUS[mystic]="ok"
        MYSTIC_INSTALLED="y"
    else
        # Fallback path — vendor/mystic missing (e.g. running from a slim
        # checkout). Pull the installer from mysticbbs.com.
        #
        # Real bug found live: this always fetched the x86_64 build
        # regardless of host architecture. On an ARM install (a Pi, most
        # obviously) that silently "succeeds" -- the archive downloads and
        # extracts fine -- but the resulting mystic/mplc binaries are
        # x86_64 ELFs that fail with "Exec format error" the instant
        # anything (door_mystic/door_mystic_mps) actually tries to run
        # them. Mystic BBS does publish real ARM builds (confirmed
        # against the actual mysticbbs.com downloads page) -- pick the
        # right one instead of assuming x86_64 unconditionally. armv7l
        # covers the 32-bit ARMHF build (Pi 1/2, ODROID); aarch64 covers
        # the 64-bit build (Pi 4+, Orange Pi 5). The ARM archives are
        # .zip (needs unzip), not .rar like the x86 ones.
        info "Bundled mystic not found — downloading Mystic BBS installer..."
        HOST_ARCH="$(uname -m)"
        case "$HOST_ARCH" in
            x86_64|amd64)
                MYSTIC_URL="https://mysticbbs.com/downloads/mys112a48_l64.rar"
                MYSTIC_ARCHIVE_TYPE="rar"
                ;;
            i686|i386)
                MYSTIC_URL="https://mysticbbs.com/downloads/mys112a48_l32.rar"
                MYSTIC_ARCHIVE_TYPE="rar"
                ;;
            aarch64|arm64)
                MYSTIC_URL="https://mysticbbs.com/downloads/mys112a48_p64.zip"
                MYSTIC_ARCHIVE_TYPE="zip"
                ;;
            armv7l|armhf|armv6l)
                MYSTIC_URL="https://mysticbbs.com/downloads/mys112a48_p32.zip"
                MYSTIC_ARCHIVE_TYPE="zip"
                ;;
            *)
                MYSTIC_URL=""
                MYSTIC_ARCHIVE_TYPE=""
                ;;
        esac

        if [[ -z "$MYSTIC_URL" ]]; then
            warn "Mystic — no known build for host architecture '$HOST_ARCH'."
            warn "       You can install manually later: drop mystic + mplc"
            warn "       binaries in $MYSTIC_DIR/ and re-run with MYSTIC_BBS_PATH set."
            STATUS[mystic]="fail"
        else
        # Real gap found in a security/performance audit: these used to
        # be fixed, predictable paths ("/tmp/mystic-runtime.$TYPE",
        # "/tmp/mystic-installer-$$" -- a PID is guessable/enumerable
        # via /proc, not a secret). This whole block runs as root, and
        # /tmp is world-writable, so a local attacker on a shared box
        # could pre-create either path as a symlink before install.sh
        # ever runs: curl's -o follows a symlink and would write the
        # downloaded archive through it to an arbitrary root-writable
        # target, and mkdir -p on an existing directory symlink would
        # silently stage (and then root-run ./install auto ... on) an
        # attacker-controlled directory. mktemp creates both atomically
        # with an unpredictable name, closing the pre-plant window --
        # matches the same mktemp-based fix pattern used elsewhere in
        # this codebase (deploy/run_upgrade.sh, build-release.sh). The
        # archive's file extension is cosmetic: unzip/unrar/7z below
        # all detect format from content, not from the filename, so a
        # plain mktemp template (no extension) is sufficient.
        TMP_ARCHIVE="$(mktemp /tmp/mystic-runtime.XXXXXX)"
        TMP_STAGE="$(mktemp -d /tmp/mystic-installer.XXXXXX)"

        if [[ "$MYSTIC_ARCHIVE_TYPE" == "rar" ]] && ! command -v unrar &>/dev/null; then
            info "Installing unrar (needed to extract Mystic archive)..."
            install_one_pkg unrar 2>/dev/null || install_one_pkg unrar-free 2>/dev/null || true
        elif [[ "$MYSTIC_ARCHIVE_TYPE" == "zip" ]] && ! command -v unzip &>/dev/null; then
            info "Installing unzip (needed to extract Mystic archive)..."
            install_one_pkg unzip 2>/dev/null || true
        fi

        mkdir -p "$MYSTIC_DIR"
        if curl -fsSL --connect-timeout 15 --max-time 180 \
                -o "$TMP_ARCHIVE" "$MYSTIC_URL" 2>/dev/null; then
            EXTRACT_OK=""
            if [[ "$MYSTIC_ARCHIVE_TYPE" == "zip" ]]; then
                if command -v unzip &>/dev/null; then
                    (cd "$TMP_STAGE" && unzip -q -o "$TMP_ARCHIVE" >/dev/null 2>&1) && EXTRACT_OK=1
                elif command -v 7z &>/dev/null; then
                    7z x -y -o"$TMP_STAGE" "$TMP_ARCHIVE" >/dev/null 2>&1 && EXTRACT_OK=1
                fi
            else
                if command -v unrar &>/dev/null; then
                    (cd "$TMP_STAGE" && unrar x -y "$TMP_ARCHIVE" >/dev/null 2>&1) && EXTRACT_OK=1
                elif command -v 7z &>/dev/null; then
                    7z x -y -o"$TMP_STAGE" "$TMP_ARCHIVE" >/dev/null 2>&1 && EXTRACT_OK=1
                fi
            fi
            # The archive contains a Mystic *installer* binary (./install),
            # not the runtime. Run it in unattended auto mode to extract
            # everything. Confirmed the ARM64 (.zip) archive uses the exact
            # same ./install auto <dir> overwrite convention as the x86_64
            # (.rar) one -- same installer, just built for the matching arch.
            if [[ -n "$EXTRACT_OK" && -x "$TMP_STAGE/install" ]]; then
                if (cd "$TMP_STAGE" && ./install auto "$MYSTIC_DIR" overwrite >/dev/null 2>&1); then
                    chmod +x "$MYSTIC_DIR/mystic" "$MYSTIC_DIR/mplc" 2>/dev/null || true
                    ln -sf "$MYSTIC_DIR/mplc"   /usr/local/bin/mplc   2>/dev/null || true
                    ln -sf "$MYSTIC_DIR/mystic" /usr/local/bin/mystic 2>/dev/null || true
                    if [[ -x "$MYSTIC_DIR/mystic" && -x "$MYSTIC_DIR/mplc" ]]; then
                        ok "mystic + mplc installed to $MYSTIC_DIR ($HOST_ARCH)"
                        STATUS[mystic]="ok"
                        MYSTIC_INSTALLED="y"
                    else
                        skip "Mystic — installer ran but mystic/mplc missing in $MYSTIC_DIR"
                    fi
                else
                    skip "Mystic — installer auto-run failed"
                fi
            elif [[ -n "$EXTRACT_OK" ]]; then
                skip "Mystic — no ./install binary inside the archive"
            else
                skip "Mystic — archive extract failed (need unrar/unzip or 7z)"
            fi
            rm -f "$TMP_ARCHIVE" 2>/dev/null || true
            rm -rf "$TMP_STAGE" 2>/dev/null || true
        else
            warn "Mystic — download from $MYSTIC_URL failed."
            warn "       You can install manually later: drop mystic + mplc"
            warn "       binaries in $MYSTIC_DIR/ and re-run with MYSTIC_BBS_PATH set."
            STATUS[mystic]="fail"
        fi
        fi
    fi
fi

# ═══════════════════════════════════════════════════════════════════════════════
# STEP 4: CREATE SYSTEM USER & DIRECTORIES
# ═══════════════════════════════════════════════════════════════════════════════
# ─── Trust boundary (audit H-1) ────────────────────────────────────────────────
# install.sh writes into INSTALL_DIR as root throughout. That is only safe
# while the service account has never controlled the tree. Re-running it
# over an existing installation would let anything that account planted
# there (symlinks, swapped directories) redirect root's writes, so that
# needs the operator's explicit say-so. Upgrades use update.sh.
_existing_untrusted=""
if [[ -e "$INSTALL_DIR" && "$SOURCE_DIR" != "$INSTALL_DIR" ]]; then
    if [[ -L "$INSTALL_DIR" || "$(stat -c %u "$INSTALL_DIR")" != 0 ]]; then
        _existing_untrusted="$INSTALL_DIR is not owned by root"
    elif [[ -n "$(find -P "$INSTALL_DIR" -mindepth 1 ! -uid 0 -print -quit 2>/dev/null)" ]]; then
        _existing_untrusted="$INSTALL_DIR already contains files not owned by root"
    fi
fi
if id "$SERVICE_USER" &>/dev/null && pgrep -u "$SERVICE_USER" >/dev/null 2>&1; then
    _existing_untrusted="${_existing_untrusted:+$_existing_untrusted; }processes are running as $SERVICE_USER"
fi
if ! anetbbs_tree_not_service_writable "$SOURCE_DIR" "$SERVICE_USER"; then
    _existing_untrusted="${_existing_untrusted:+$_existing_untrusted; }this installer ($SOURCE_DIR) can be modified by $SERVICE_USER"
fi
if [[ -n "$_existing_untrusted" && "${ANETBBS_REINSTALL_TRUSTS_SERVICE_ACCOUNT:-}" != yes ]]; then
    fail "Refusing to install as root: $_existing_untrusted."
    echo "  To upgrade an existing installation, run the new release's update.sh as root."
    echo "  To reinstall over it anyway, accepting that the service account could take"
    echo "  over root through files it controls, re-run with:"
    echo "    sudo ANETBBS_REINSTALL_TRUSTS_SERVICE_ACCOUNT=yes bash install.sh"
    exit 1
elif [[ -n "$_existing_untrusted" ]]; then
    warn "Reinstalling over a tree the service account controls ($_existing_untrusted) -- operator override set."
fi

step "Step 4/9: Creating system user and directories"

if id "$SERVICE_USER" &>/dev/null; then
    info "User '$SERVICE_USER' already exists."
else
    useradd -r -d "$INSTALL_DIR" -s /usr/sbin/nologin "$SERVICE_USER" 2>/dev/null || \
    useradd -r -d "$INSTALL_DIR" -s /bin/false "$SERVICE_USER" 2>/dev/null || \
    { fail "Could not create user '$SERVICE_USER'"; exit 1; }
    ok "Created system user: $SERVICE_USER"
fi

mkdir -p "$INSTALL_DIR"
ok "Install directory: $INSTALL_DIR"

# ═══════════════════════════════════════════════════════════════════════════════
# STEP 5: COPY APPLICATION FILES
# ═══════════════════════════════════════════════════════════════════════════════
step "Step 5/9: Deploying application files"

if [[ "$SOURCE_DIR" != "$INSTALL_DIR" ]]; then
    info "Copying files from $SOURCE_DIR to $INSTALL_DIR ..."
    # MRC bridge config + per-network configs + per-network data dirs are
    # intentionally excluded: they hold the *previous* sysop's BBS handle,
    # MRC server, and chat-profile state from whatever box built the
    # tarball. config.json is regenerated in step 7 from the wizard
    # inputs; per-network configs / data dirs are sysop-created at
    # runtime via the admin UI.
    rsync -a --exclude='.git' --exclude='venv' --exclude='__pycache__' \
          --exclude='*.pyc' --exclude='data/*.db' \
          --exclude='/mrc/bridge/config.json' \
          --exclude='/mrc/bridge/config/' \
          --exclude='/mrc/bridge/data-*/' \
          "$SOURCE_DIR/" "$INSTALL_DIR/"
    ok "Files deployed"
else
    info "Already running from install directory."
    ok "Files in place"
fi

# Create all data directories
for d in data data/uploads data/avatars data/games data/dos-games data/echomail data/mrc data/text data/text/menus data/mods data/mods/text data/mods/text/menus data/mods/core logs anetbbs/logs; do
    mkdir -p "$INSTALL_DIR/$d"
done
ok "Data directories created"

# Set ownership with proper permissions — service user must be able
# to write to data/, logs/, and the entire install tree.
# Note: anetbbs/core, anetbbs/features, and anetbbs/main.py are real files in the
# repo now — no symlink or shim hacks needed.
chown -R "$SERVICE_USER":"$SERVICE_USER" "$INSTALL_DIR"
chmod -R u+rwX "$INSTALL_DIR"
chmod 755 "$INSTALL_DIR/data" "$INSTALL_DIR/logs"
# sbbs_stubs ships from a Synchronet install with mode 700 — anetbbs.js
# door scripts read these files at runtime, so they need to be readable
# by the service user even when the install dir is owned by the sysop.
if [[ -d "$INSTALL_DIR/anetbbs/games/sbbs_stubs" ]]; then
    chmod -R g+rX,o+rX "$INSTALL_DIR/anetbbs/games/sbbs_stubs"
fi
# Door save dirs: doors run as $SERVICE_USER and need to write here even
# if the door tree was dropped in by a sysop's regular account.
if [[ -d "$INSTALL_DIR/doors" ]]; then
    chmod -R g+rwX "$INSTALL_DIR/doors"
fi
ok "Ownership and permissions set to $SERVICE_USER"

STATUS[files]="ok"

# ═══════════════════════════════════════════════════════════════════════════════
# STEP 6: PYTHON VIRTUAL ENVIRONMENT & DEPENDENCIES
# ═══════════════════════════════════════════════════════════════════════════════
step "Step 6/9: Setting up Python environment"

VENV_DIR="$INSTALL_DIR/venv"

if [[ ! -d "$VENV_DIR" ]]; then
    info "Creating virtual environment..."
    # Created and populated as the service user, never as root (audit H-1).
    as_service "$PYTHON_CMD" -m venv "$VENV_DIR" 2>/dev/null || \
    { fail "Could not create Python virtual environment."; exit 1; }
    ok "Virtual environment created"
else
    info "Virtual environment already exists."
fi

info "Upgrading pip..."
as_service "$VENV_DIR/bin/pip" install --upgrade pip --quiet 2>/dev/null || true

info "Installing ANetBBS Python dependencies (this may take a minute)..."
cd "$INSTALL_DIR" || { fail "Cannot cd to $INSTALL_DIR"; exit 1; }
PIP_LOG=$(mktemp)
# --prefer-binary: use pre-built wheels when available (avoids source-compile
# failures on ARM64 / Pi where Rust/C toolchains may be incomplete).
if as_service "$VENV_DIR/bin/pip" install --prefer-binary -e "$INSTALL_DIR" 2>"$PIP_LOG"; then
    ok "Python dependencies installed"
    STATUS[python]="ok"
else
    if as_service "$VENV_DIR/bin/pip" install --prefer-binary "$INSTALL_DIR" 2>"$PIP_LOG"; then
        ok "Python dependencies installed (non-editable)"
        STATUS[python]="ok"
    else
        fail "pip install failed — output below:"
        cat "$PIP_LOG" | while read -r line; do echo -e "    ${DIM}$line${NC}"; done
        fail "Fix the dependency error above, then re-run install.sh."
        STATUS[python]="fail"
    fi
fi
rm -f "$PIP_LOG"

# Verify that the package actually imports cleanly. setup.py declares aiohttp
# as a dependency now, so a successful pip install above already pulled it in.
info "Verifying package imports..."
if as_service "$VENV_DIR/bin/python" -c "from anetbbs.main import main; from anetbbs.web_app import create_app; print('OK')" 2>/dev/null; then
    ok "anetbbs package verified (telnet, web entry points OK)"
else
    fail "anetbbs package failed to import — check logs above for ModuleNotFoundError"
    STATUS[python]="fail"
fi

# Fix ownership again after pip install (pip may have created files as root)
chown -R "$SERVICE_USER":"$SERVICE_USER" "$INSTALL_DIR"

# The interactive sysop console tools (anetbbs-cfg, anetbbs-monitor,
# etc.) only exist inside $VENV_DIR/bin -- real gap found live:
# SERVICE_USER is a no-shell system account (useradd -s
# /usr/sbin/nologin above), so it's never the account a sysop actually
# logs in as to run these, and no real login account's PATH includes
# the venv by default. update.sh already self-heals this on every
# update via anetbbs-symlinks (installer/symlinks.py's ensure_symlinks,
# symlinking the venv's console scripts into /usr/local/bin, already on
# every login user's PATH on every mainstream distro) -- a fresh
# install.sh run never called it at all, so a sysop's very first
# "anetbbs-monitor" on a brand new install was "command not found"
# with no clue the tool was sitting right there in the venv.
info "Linking sysop console tools onto PATH..."
anetbbs_link_console_scripts "$INSTALL_DIR" || warn "Could not link console tools into /usr/local/bin"

# ═══════════════════════════════════════════════════════════════════════════════
# STEP 7: GENERATE CONFIGURATION
# ═══════════════════════════════════════════════════════���═══════════════════════
step "Step 7/9: Generating configuration"

ENV_FILE="$INSTALL_DIR/.env"

if [[ -f "$ENV_FILE" ]] && ! $FORCE_OVERWRITE; then
    info ".env already exists — skipping (use --force to overwrite)"
    skip ".env preserved"
else
# ★ FIX 4: Use ABSOLUTE path for DATABASE_URL so the web service can always find
# the SQLite file regardless of its WorkingDirectory.
# Also set DATA_DIR explicitly so config.py resolves correctly.
# Real gap found in a security/performance audit: the file used to be
# created by the plain `cat >` below, landing at the default umask
# (typically 644) for the entire time this heredoc takes to write
# (SECRET_KEY and other values are still being substituted line by
# line) until the chmod 600 that used to run only at the very end of
# this block -- a real window during which the SECRET_KEY sat
# world-readable. Same fix philosophy as update.sh's backup-dir
# lock-at-creation fix below: born at the right mode via umask,
# instead of narrowed after the fact.
(
umask 177
# Keep the public identity separate from the bind address/install mode:
# test/behind installs can still be public through an existing proxy.
BBS_DOMAIN="${DOMAIN%.}"
case "${BBS_DOMAIN,,}" in
    localhost|*.localhost|127.0.0.1|0.0.0.0|::1|'[::1]'|::|'[::]') BBS_DOMAIN="" ;;
esac
cat > "$ENV_FILE" << ENVEOF
# ANetBBS Configuration
# Generated by install.sh on $(date)

# Environment
FLASK_ENV=production

# Security
SECRET_KEY=$SECRET_KEY
# Set to true only when the web interface is served over HTTPS (e.g. via nginx
# with TLS). Leaving false lets HTTP-only installs work; with true the browser
# silently drops the session cookie on plain HTTP, breaking login (CSRF error).
SESSION_COOKIE_SECURE=$( [[ "$ENABLE_SSL" == "y" ]] && echo "true" || echo "false" )

# Database — ABSOLUTE path so it works from any working directory
DATABASE_URL=sqlite:///${INSTALL_DIR}/data/anetbbs.db

# Telnet Server
TELNET_ENABLED=$( [ "$ENABLE_TELNET" = "y" ] && echo "true" || echo "false" )
TELNET_HOST=0.0.0.0
TELNET_PORT=$TELNET_PORT

# SSH Server
SSH_ENABLED=$( [ "$ENABLE_SSH" = "y" ] && echo "true" || echo "false" )
SSH_HOST=0.0.0.0
SSH_PORT=$SSH_PORT
SSH_HOST_KEY_FILE=${INSTALL_DIR}/data/ssh_host_key

# rlogin (disabled)
RLOGIN_ENABLED=false
RLOGIN_HOST=0.0.0.0
RLOGIN_PORT=513

# PETSCII (Commodore 64/128 terminal support, Phase 1 -- disabled by
# default; sysop opts in manually by editing .env, same as rlogin)
PETSCII40_ENABLED=false
PETSCII40_HOST=0.0.0.0
PETSCII40_PORT=6400
PETSCII80_ENABLED=false
PETSCII80_HOST=0.0.0.0
PETSCII80_PORT=6401

# Web Server
WEB_HOST=0.0.0.0
# WEB_BIND is what deploy/serve.py actually binds its eventlet/socketio
# listener to (WEB_HOST above is read by a different, unrelated code
# path) -- real bug found live: test mode's whole security promise
# ("web service binds 127.0.0.1 -- no port exposed to the LAN") was silently
# false because this line never existed, so serve.py always fell back to
# its own 0.0.0.0 default regardless of install mode.
WEB_BIND=$WEB_BIND
WEB_PORT=$WEB_PORT

# Trust X-Forwarded-For/X-Forwarded-Proto/X-Forwarded-Host from the
# reverse proxy in front of Flask (via Werkzeug's ProxyFix) so IP bans,
# country blocking, and login rate-limiting see the real visitor IP
# instead of nginx's own loopback address. Only ever set true here when
# THIS installer is also the one that set up nginx in front of the app
# AND opened only 80/443 in the firewall (never WEB_PORT itself) -- see
# the UFW section below. If you enabled nginx yourself after the fact,
# or you're running behind some other reverse proxy this installer
# didn't configure, set this to true by hand only once you've confirmed
# Flask itself is not directly reachable from outside — see
# docs/SECURITY.md's X-Forwarded-For section before changing this.
TRUST_PROXY_HEADERS=$([[ "$ENABLE_NGINX" == "y" ]] && echo true || echo false)

# Application
BBS_NAME=$BBS_NAME
BBS_DESCRIPTION=$BBS_DESC
BBS_LOCATION=$BBS_LOCATION
BBS_DOMAIN=$BBS_DOMAIN
SYSOP_NAME=$SYSOP_NAME

# Inter-BBS Instant Messaging (MSP / RFC 1312, ports 18 TCP + 11 UDP).
# Disabled here means the listener threads don't start; outbound /imsg/send
# from the web UI still works.
MSP_ENABLED=$([[ "$ENABLE_MSP" == "y" ]] && echo true || echo false)
SYSTAT_ENABLED=$([[ "$ENABLE_MSP" == "y" ]] && echo true || echo false)

# Logging
LOG_LEVEL=INFO

# Games
GAMES_ENABLED=true
GAMES_MAX_NODES=10
GAMES_SESSION_TIMEOUT=3600
# command -v with a fallback, matching NODEJS_PATH below -- these were
# previously hardcoded to /usr/bin/, which breaks on any distro that
# installs them elsewhere (e.g. dosbox-staging packaging quirks, non-
# merged-/usr layouts).
DOSBOX_PATH=$(command -v dosbox 2>/dev/null || echo "/usr/bin/dosbox")
DOSEMU_PATH=$(command -v dosemu 2>/dev/null || echo "/usr/bin/dosemu")
NODEJS_PATH=$(command -v node 2>/dev/null || echo "/usr/bin/node")
MYSTIC_PYTHON_PATH=
MYSTIC_BBS_PATH=$([[ "${MYSTIC_INSTALLED:-n}" == "y" ]] && echo "/opt/mystic/mystic" || echo "/usr/local/bin/mystic")
MYSTIC_MPLC_PATH=$([[ "${MYSTIC_INSTALLED:-n}" == "y" ]] && echo "/opt/mystic/mplc" || echo "")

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
# Bookkeeping only for install.sh/update.sh -- not read by the app itself.
# The standalone binkp/finger/mrc-bridge processes are gated purely by
# whether their systemd unit exists and is enabled, not by this value;
# it exists so update.sh can tell, on a self-heal run, whether a
# freshly-created unit should actually be started (see update.sh).
BINKP_ENABLED=$([[ "$ENABLE_BINKP" == "y" ]] && echo true || echo false)
FINGER_ENABLED=$([[ "$ENABLE_FINGER" == "y" ]] && echo true || echo false)
MAIL_ENABLED=$([[ "$ENABLE_MAIL" == "y" ]] && echo true || echo false)
MRC_BRIDGE_ENABLED=$([[ "$ENABLE_MRC" == "y" ]] && echo true || echo false)
ENVEOF
)

chown "$SERVICE_USER":"$SERVICE_USER" "$ENV_FILE"
chmod 600 "$ENV_FILE"
ok ".env generated"
fi

# ─── SSH Host Key ──────────────────────────────────────────────────────────────
SSH_KEY_FILE="$INSTALL_DIR/data/ssh_host_key"
SSH_KEY_FILE_ED25519="${SSH_KEY_FILE}_ed25519"
if [[ ! -f "$SSH_KEY_FILE" ]] && [[ "$ENABLE_SSH" == "y" ]]; then
    info "Generating SSH host key..."
    as_service ssh-keygen -t rsa -b 2048 -f "$SSH_KEY_FILE" -N "" -q 2>/dev/null || true
    ok "SSH host key generated"
fi
# Second host key, offered alongside the RSA one above (not a
# replacement -- existing known_hosts entries for the RSA key keep
# working) so modern SSH clients that prefer Ed25519 get it too.
if [[ ! -f "$SSH_KEY_FILE_ED25519" ]] && [[ "$ENABLE_SSH" == "y" ]]; then
    info "Generating SSH Ed25519 host key..."
    as_service ssh-keygen -t ed25519 -f "$SSH_KEY_FILE_ED25519" -N "" -q 2>/dev/null || true
    ok "SSH Ed25519 host key generated"
fi
# Always reassert ownership/mode — covers re-runs where the key was
# generated by an earlier shell user (e.g. sysop ran ssh-keygen by hand)
# and the service account can't read it.
for _key in "$SSH_KEY_FILE" "$SSH_KEY_FILE_ED25519"; do
    if [[ -f "$_key" ]]; then
        chown "$SERVICE_USER":"$SERVICE_USER" "$_key" "$_key.pub" 2>/dev/null || true
        chmod 600 "$_key" 2>/dev/null || true
        chmod 644 "$_key.pub" 2>/dev/null || true
    fi
done

# ─── Pre-create application log so the service user owns it from the start ────
APP_LOG_FILE="$INSTALL_DIR/logs/anetbbs.log"
touch "$APP_LOG_FILE" 2>/dev/null || true
chown "$SERVICE_USER":"$SERVICE_USER" "$APP_LOG_FILE" 2>/dev/null || true
chmod 664 "$APP_LOG_FILE" 2>/dev/null || true

# ─── MRC Bridge config.json ────────────────────────────────────────────────────
# Always generated from the install wizard inputs — never copied from the
# source tarball (Step 5's rsync excludes mrc/bridge/config.json) so that
# the sysop who built the tarball can't leak their own BBS info to a
# fresh installer. On re-runs the existing file is preserved.
MRC_CONFIG_FILE="$INSTALL_DIR/mrc/bridge/config.json"
if ! as_service test -e "$MRC_CONFIG_FILE" && ! as_service test -L "$MRC_CONFIG_FILE"; then
    info "Generating MRC bridge config from wizard inputs..."
    as_service mkdir -p -- "$INSTALL_DIR/mrc/bridge"
    # Build info_web: prefer https when SSL is on, http otherwise, and skip
    # the field entirely when the install is local-only (test mode).
    if [[ "$DOMAIN" == "localhost" ]]; then
        INFO_WEB=""
    elif [[ "$ENABLE_SSL" == "y" ]]; then
        INFO_WEB="https://$DOMAIN"
    else
        INFO_WEB="http://$DOMAIN"
    fi
    # Same "skip if not applicable" reasoning as INFO_WEB above, for the
    # telnet/ssh contact fields other MRC-network BBSes see on this
    # BBS's own /info lookup -- blank when the protocol isn't enabled
    # or this is a local-only install, a real host:port otherwise.
    if [[ "$DOMAIN" == "localhost" || "$ENABLE_TELNET" != "y" ]]; then
        INFO_TELNET=""
    else
        INFO_TELNET="$DOMAIN:$TELNET_PORT"
    fi
    if [[ "$DOMAIN" == "localhost" || "$ENABLE_SSH" != "y" ]]; then
        INFO_SSH=""
    else
        INFO_SSH="$DOMAIN:$SSH_PORT"
    fi
    # Real gap found in a security/performance audit: BBS_NAME/
    # ADMIN_USER/BBS_DESC/INFO_WEB are all wizard-prompted, sysop-typed
    # values, interpolated directly into JSON string literals with NO
    # escaping -- a BBS name or description containing a double-quote
    # or backslash (not unusual; "The "Final" Frontier BBS" is a
    # perfectly reasonable name to type) produced syntactically
    # invalid JSON, which the MRC bridge (mrc.bridge.main, reading this
    # file via json.load()) would then crash on at every startup.
    # Building it via Python's own json module instead guarantees
    # correct escaping for every value regardless of what characters
    # it contains -- the same env-var-passing pattern (never string-
    # interpolated into source) already used for install.sh's own
    # admin-account-setup heredocs, for the identical reason.
    as_service env MRC_BACKEND="$MRC_BACKEND" \
        BBS_NAME="$BBS_NAME" \
        PLATFORM_INFO="ANETBBS/Linux.$(uname -m)/$MRC_CLIENT_COMPAT_VERSION" \
        INFO_WEB="$INFO_WEB" \
        INFO_TELNET="$INFO_TELNET" \
        INFO_SSH="$INFO_SSH" \
        ADMIN_USER="$ADMIN_USER" \
        BBS_DESC="$BBS_DESC" \
        MRC_BRIDGE_PORT="$MRC_BRIDGE_PORT_DEFAULT" \
        MRC_DATA_DIR="$INSTALL_DIR/data/mrc" \
        MRC_CONFIG_FILE="$MRC_CONFIG_FILE" \
        python3 -I << 'MRCPYEOF'
import json
import os

config = {
    "mrc_backend": os.environ['MRC_BACKEND'],
    "mrc_host": "mrc.bottomlessabyss.net",
    "mrc_port": 5001,
    "use_ssl": True,
    "bridge_bbs": os.environ['BBS_NAME'],
    "platform_info": os.environ['PLATFORM_INFO'],
    # Real bug fixed here: mrc/bridge/main.py actually reads
    # bbs_website/bbs_telnet/bbs_ssh/bbs_sysop/bbs_description (see
    # mrc/bridge/config.example.json, the shipped reference) -- this
    # used to write info_web/info_sysop/info_desc instead, three wrong
    # key names plus two fields (telnet/ssh) never written at all, so
    # every fresh install's BBS info always showed blank to other
    # MRC-network BBSes looking this one up, regardless of what the
    # sysop entered in the wizard.
    "bbs_website": os.environ['INFO_WEB'],
    "bbs_telnet": os.environ['INFO_TELNET'],
    "bbs_ssh": os.environ['INFO_SSH'],
    "bbs_sysop": os.environ['ADMIN_USER'],
    "bbs_description": os.environ['BBS_DESC'],
    "capabilities": ["MCI", "MSGEXT", "CTCP"],
    "web_listen_host": "127.0.0.1",
    "web_listen_port": int(os.environ['MRC_BRIDGE_PORT']),
    # Real gap this closes: these 3 keys only ever existed in
    # config.example.json, the reference file nothing actually reads at
    # runtime -- this wizard-generated config.json is what the running
    # bridge reads, and mrc/bridge/main.py's own
    # self.config.get("mrc_tcp_enabled", False) silently defaults to
    # off when a key is simply absent (not an error, no log line), so
    # a sysop who wants to point umrc-client at this bridge had no way
    # to discover the setting even existed short of reading source or
    # the example file directly -- confirmed live: a fresh install's
    # umrc-client got ECONNREFUSED connecting to localhost:5010 with
    # nothing in the running config explaining why. Off by default,
    # matching config.example.json's own opt-in stance -- a sysop who
    # wants native umrc-client support just flips this to true and
    # restarts the mrc-bridge service.
    "mrc_tcp_enabled": False,
    "mrc_tcp_listen_host": "127.0.0.1",
    "mrc_tcp_listen_port": 5010,
    # Blank/disabled by default -- this is a per-install filesystem
    # path (wherever a sysop's own umrc-client door happens to live),
    # not something this installer has any way to know or manage; see
    # docs/27-mrc-chat.md's "Native umrc-client support" section for
    # exactly how to find the right value and turn this on.
    "mrc_stats_file_path": "",
    "message_rate_seconds": 0.5,
    "iamhere_interval_seconds": 60,
    "log_level": "INFO",
    "data_dir": os.environ['MRC_DATA_DIR'],
}
# O_EXCL: never write through anything that appeared at this path.
fd = os.open(os.environ['MRC_CONFIG_FILE'], os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o640)
with os.fdopen(fd, 'w') as f:
    json.dump(config, f, indent=2)
    f.write('\n')
MRCPYEOF
    as_service chmod 640 -- "$MRC_CONFIG_FILE"
    ok "MRC bridge config.json generated (sysop: $ADMIN_USER, BBS: $BBS_NAME)"
else
    info "MRC bridge config.json already exists — preserving"
    skip "mrc/bridge/config.json preserved (delete it and re-run to regenerate)"
fi

# ─── Database setup: preserve existing DB; only create fresh if none exists ───
DB_FILE="$INSTALL_DIR/data/anetbbs.db"
if [[ -f "$DB_FILE" ]] && ! $FORCE_OVERWRITE; then
    info "Existing database found — preserving data (db.create_all() will add any missing tables)"
    skip "Database preserved"
elif [[ -f "$DB_FILE" ]] && $FORCE_OVERWRITE; then
    DB_BAK="${DB_FILE}.bak.$(date +%Y%m%d%H%M%S)"
    info "Existing database found — backing up to $(basename "$DB_BAK") (--force)"
    cp "$DB_FILE" "$DB_BAK"
    rm -f "$DB_FILE" "${DB_FILE}-journal" "${DB_FILE}-wal" "${DB_FILE}-shm"
    ok "Old database backed up; a fresh database will be created"
fi

# ─── Set admin password via Python ─────────────────────────────────────────────
# Whether an existing admin account (matched by username typed into the
# wizard above) gets its password silently reset. Without this guard, any
# re-run of install.sh against an already-provisioned DB either quietly
# overwrote the real sysop's password (if the same username was retyped)
# or created a second, duplicate is_admin=True account (if it wasn't) --
# neither with any warning. Mirrors the .env/.db skip-unless---force
# pattern already used elsewhere in this same step.
PY_FORCE_OVERWRITE=$($FORCE_OVERWRITE && echo True || echo False)
ADMIN_PRESERVED=false
if [[ "${STATUS[python]:-}" != "ok" ]]; then
    warn "Skipping admin account setup — Python environment failed to install."
    warn "Fix the pip error above, then re-run: sudo bash $INSTALL_DIR/install.sh"
else
# ★ FIX 5: Ensure the data directory is writable by service user BEFORE we
# create the database, and run the admin setup as the SERVICE_USER so the
# SQLite file is created with correct ownership from the start.
info "Configuring sysop admin account..."
chown -R "$SERVICE_USER":"$SERVICE_USER" "$INSTALL_DIR/data"
chmod 755 "$INSTALL_DIR/data"

cd "$INSTALL_DIR" || { fail "Cannot cd to $INSTALL_DIR"; exit 1; }
# Real gap found in a security/performance audit: ADMIN_USER/ADMIN_PASS/
# DOMAIN/SECRET_KEY used to be spliced unescaped into single-quoted
# Python string literals below -- a value containing a single quote
# (a perfectly ordinary password like O'Brien!23) broke the script
# outright, and a deliberately crafted value could close the string
# and inject arbitrary Python, running as SERVICE_USER here (and as
# ROOT in the fallback attempt further down). Passed as real process
# environment variables instead (sudo's own `VAR=value command` form,
# which sets them for just this command regardless of env_reset) and
# read back via os.environ -- a shell value can never break out of an
# environment variable the way it can out of a source-code string
# literal. The heredoc delimiter is now quoted ('ADMINEOF') so bash
# does zero variable expansion inside it at all, closing the class of
# bug for good rather than just the specific variables found this time.
# ANETBBS_SCHEMA_MIGRATE_ONLY: a one-shot script -- create_app() starts
# none of the service's background threads (pollers, MSP listeners).
ADMIN_RESULT=$(as_service env ANETBBS_SCHEMA_MIGRATE_ONLY=1 PYTHONWARNINGS=ignore \
    INSTALL_DIR="$INSTALL_DIR" \
    ADMIN_USER="$ADMIN_USER" \
    ADMIN_PASS="$ADMIN_PASS" \
    DOMAIN="$DOMAIN" \
    SECRET_KEY="$SECRET_KEY" \
    ENV_FILE="$ENV_FILE" \
    PY_FORCE_OVERWRITE="$PY_FORCE_OVERWRITE" \
    "$VENV_DIR/bin/python" << 'ADMINEOF'
import os, sys
install_dir = os.environ['INSTALL_DIR']
admin_user = os.environ['ADMIN_USER']
admin_pass = os.environ['ADMIN_PASS']
domain = os.environ['DOMAIN']
sys.path.insert(0, install_dir)
os.chdir(install_dir)
os.environ['FLASK_ENV'] = 'production'
os.environ['DATABASE_URL'] = 'sqlite:///' + os.path.join(install_dir, 'data', 'anetbbs.db')
# SECRET_KEY itself is already a real env var at this point (passed in
# by the sudo command line above) -- nothing further to assign here.

from dotenv import load_dotenv
load_dotenv(os.environ['ENV_FILE'])

from anetbbs.web_app import create_app
from anetbbs.models import db, User, EchomailNetwork, EchoArea, EchomailMessage, EchomailReadStatus, EchomailPollLog

force_overwrite = os.environ['PY_FORCE_OVERWRITE'] == 'True'

app = create_app('production')
# Real gap found in a security/performance audit: db.create_all() below
# is what actually gives birth to anetbbs.db (holding password hashes,
# session tokens, private messages) -- it used to be created at
# whatever mode the ambient umask left it (typically 644, world-
# readable) and only locked down to 600 by a chmod much later in this
# script (search for "chmod 600" near the DB_FILE variable), leaving a
# real window where the freshly-created DB is readable by any local
# user. Same class of bug already fixed for the .env file (see its own
# "umask 177" comment above) -- same fix here: set the restrictive
# umask immediately before the file is born instead of chmod'ing after
# the fact. create_app() has already made every data-subdirectory it
# needs by this point (at the normal ambient umask), so this doesn't
# affect directory permissions, only the .db file(s) created from here on.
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

    # create_app() above already ran _create_default_data(), which
    # bootstraps a fallback account literally named "admin" (random
    # password, logged once) if NO admin existed yet -- on a truly
    # fresh install that fires before this script's own admin_user
    # creation above, leaving two full-admin accounts. Clean up that
    # fallback now if it's redundant: a different username than the one
    # just configured, and never actually used (last_login is NULL) --
    # never touches an "admin"-named account the sysop has actually
    # logged into, since that would mean it's the one they're using.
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
ADMIN_PRESERVED=false
if [[ $ADMIN_RC -eq 0 ]]; then
    case "$ADMIN_RESULT" in
        *PRESERVED*) ADMIN_PRESERVED=true
                     ok "Existing sysop account preserved ($ADMIN_USER) — password NOT changed (use --force to reset it)" ;;
        *)           ok "Admin account configured ($ADMIN_USER)" ;;
    esac
    [[ "$ADMIN_RESULT" == *STRAY_ADMIN_REMOVED* ]] && \
        ok "Removed an unused, auto-generated 'admin' fallback account (superseded by $ADMIN_USER)"
else
    # ★ FIX 5b: If running as service user fails, try as root then fix ownership
    warn "Retrying admin setup..."
    # Still as the service user, never as root (audit H-1): the venv and
    # the code it imports belong to that user.
    ADMIN_RESULT2=$(as_service env ANETBBS_SCHEMA_MIGRATE_ONLY=1 PYTHONWARNINGS=ignore \
        INSTALL_DIR="$INSTALL_DIR" \
        ADMIN_USER="$ADMIN_USER" \
        ADMIN_PASS="$ADMIN_PASS" \
        DOMAIN="$DOMAIN" \
        SECRET_KEY="$SECRET_KEY" \
        ENV_FILE="$ENV_FILE" \
        PY_FORCE_OVERWRITE="$PY_FORCE_OVERWRITE" \
        "$VENV_DIR/bin/python" << 'ADMINEOF2'
import os, sys
install_dir = os.environ['INSTALL_DIR']
admin_user = os.environ['ADMIN_USER']
admin_pass = os.environ['ADMIN_PASS']
domain = os.environ['DOMAIN']
sys.path.insert(0, install_dir)
os.chdir(install_dir)
os.environ['FLASK_ENV'] = 'production'
os.environ['DATABASE_URL'] = 'sqlite:///' + os.path.join(install_dir, 'data', 'anetbbs.db')
# SECRET_KEY itself is already a real env var at this point.

from dotenv import load_dotenv
load_dotenv(os.environ['ENV_FILE'])

from anetbbs.web_app import create_app
from anetbbs.models import db, User, EchomailNetwork, EchoArea, EchomailMessage, EchomailReadStatus, EchomailPollLog

force_overwrite = os.environ['PY_FORCE_OVERWRITE'] == 'True'

app = create_app('production')
# Real gap found in a security/performance audit: db.create_all() below
# is what actually gives birth to anetbbs.db (holding password hashes,
# session tokens, private messages) -- it used to be created at
# whatever mode the ambient umask left it (typically 644, world-
# readable) and only locked down to 600 by a chmod much later in this
# script (search for "chmod 600" near the DB_FILE variable), leaving a
# real window where the freshly-created DB is readable by any local
# user. Same class of bug already fixed for the .env file (see its own
# "umask 177" comment above) -- same fix here: set the restrictive
# umask immediately before the file is born instead of chmod'ing after
# the fact. create_app() has already made every data-subdirectory it
# needs by this point (at the normal ambient umask), so this doesn't
# affect directory permissions, only the .db file(s) created from here on.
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

    # See the matching comment in the first admin-setup attempt above --
    # create_app() may have bootstrapped a redundant fallback "admin"
    # account before admin_user was created; clean it up if unused.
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
ADMINEOF2
)
    ADMIN_RC2=$?
    if [[ $ADMIN_RC2 -eq 0 ]]; then
        case "$ADMIN_RESULT2" in
            *PRESERVED*) ADMIN_PRESERVED=true
                         ok "Existing sysop account preserved ($ADMIN_USER) — password NOT changed (use --force to reset it)" ;;
            *)           ok "Admin account configured ($ADMIN_USER)" ;;
        esac
        [[ "$ADMIN_RESULT2" == *STRAY_ADMIN_REMOVED* ]] && \
            ok "Removed an unused, auto-generated 'admin' fallback account (superseded by $ADMIN_USER)"
    else
        warn "Could not configure the admin account -- the fallback 'admin' account's password is in $INSTALL_DIR/data/admin_password.txt"
    fi
    # Fix ownership after root created the db
    chown -R "$SERVICE_USER":"$SERVICE_USER" "$INSTALL_DIR/data"
fi
fi  # end: STATUS[python] == ok guard

# ★ FIX 6: Final ownership + permissions sweep on data directory
# This catches both cases: db created as service user or as root
chown -R "$SERVICE_USER":"$SERVICE_USER" "$INSTALL_DIR/data"
chmod 755 "$INSTALL_DIR/data"
# Real gap found in a security/performance audit: the DB holds
# password hashes, session tokens, and private messages -- 644 in a
# 755 dir means any local unprivileged user on the box could read it
# outright. No process anywhere in this codebase needs group/world
# read access to it (the app runs as SERVICE_USER; every deploy/backup/
# restore script that touches it runs as root via sudo, which bypasses
# file permissions entirely) -- 644 was never a deliberate choice,
# just whatever the file happened to land at. See deploy/run_restore.sh
# for the matching fix on the restore-from-backup path.
# SQLite gives a new -wal/-shm the database's mode, but these can already
# exist from the setup step above (created while the database was still
# 644), and they hold the same data: lock them down too.
chmod 600 "$INSTALL_DIR/data"/*.db "$INSTALL_DIR/data"/*.db-wal "$INSTALL_DIR/data"/*.db-shm 2>/dev/null || true

STATUS[config]="ok"

# ═══════════════════════════════════════════════════════════════════════════════
# STEP 8: SYSTEMD SERVICES
# ═══════════════════════════════════════════════════════════════════════════════
step "Step 8/9: Installing systemd services"

# ★ FIX 7: Remove any stale service files from previous installs before writing
# fresh ones. This prevents old service files (e.g. from deploy/ templates that
# reference /opt/anetbbs/venv/bin/anetbbs console script) from persisting.
info "Cleaning up stale service files..."
# anetbbs-telnet + anetbbs-ssh are legacy split-protocol services that
# fought each other for ports because Ubuntu systemd's EnvironmentFile
# wins over Environment= (opposite of documented behavior). Replaced by
# a single anetbbs.service that reads .env and starts whichever of
# telnet/ssh/rlogin are enabled. Stop+disable+remove the legacy units
# on every install so the migration is clean.
for svc in anetbbs-web anetbbs anetbbs-telnet anetbbs-ssh anetbbs-mrc-bridge anetbbs-finger anetbbs-binkp anetbbs-mail; do
    systemctl stop "$svc" 2>/dev/null || true
    systemctl disable "$svc" 2>/dev/null || true
    rm -f "/etc/systemd/system/${svc}.service"
done
systemctl daemon-reload 2>/dev/null || true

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
# and all paths are absolute so services work regardless of cwd.
# The web service runs deploy/serve.py directly (reads WEB_BIND/WEB_PORT
# from .env). The telnet/SSH/rlogin service runs the anetbbs console
# script (matches what update.sh generates for the same unit).

# ─── Web service ────────────────────────────────────────────────────────────��──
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
# privileged ports MSP (TCP/18) and SYSTAT/ActiveUser (UDP/11). Without
# this, those listeners fail to bind and inter-BBS IM is broken silently.
# NOTE: We intentionally do NOT set CapabilityBoundingSet here so that
# sudo (used by the Service Control Center) can still escalate.
AmbientCapabilities=CAP_NET_BIND_SERVICE
# Real gap found in a security/performance audit: none of the units
# this script generates set ANY systemd sandboxing directives at all
# -- defense in depth if the Python process itself is ever compromised
# via a code-execution vulnerability.
#
# NoNewPrivileges=no is set EXPLICITLY here (unlike the other 4 units
# below, which omit it to let it default on). A real live outage
# (2026-10-27) went through THREE fix attempts before landing on the
# correct one -- worth recording all three so this doesn't get "fixed"
# back to a broken version by a future edit:
#
# Attempt 1 (WRONG, shipped as v1.1.56/v1.1.57): just omitting the
# NoNewPrivileges= line let it default on, because several hardening
# directives imply it. The fix added an explicit NoNewPrivileges=no to
# override that implication. This did NOT work -- confirmed live, by
# restarting the actual service and reading /proc/<pid>/status, with
# the override in place and a brand new PID, NoNewPrivs still read 1.
#
# Root cause: this is not a systemd *policy* default that an explicit
# setting can override. It's a hard KERNEL requirement. Installing a
# seccomp BPF filter via the seccomp(2)/prctl(PR_SET_SECCOMP) syscalls
# requires the calling process to either hold CAP_SYS_ADMIN or have the
# kernel's own no_new_privs bit already set -- and this service
# deliberately runs as an unprivileged user with no CAP_SYS_ADMIN
# (that's the whole point of a dropped-privilege service account). A
# real systemd commit ("core: set NoNewPrivileges for seccomp if we
# don't have CAP_SYS_ADMIN") hardcodes this: if a unit without
# CAP_SYS_ADMIN requests ANY seccomp-backed directive, systemd forces
# the kernel flag on regardless of what NoNewPrivileges= says. There is
# no config escape hatch -- the only fix is to not request a
# seccomp-backed directive on a unit that also needs to escalate
# privileges via sudo.
#
# Attempt 2 (STILL WRONG): removed the obviously-seccomp directives
# (SystemCallFilter=, SystemCallErrorNumber=, SystemCallArchitectures=,
# RestrictNamespaces=, RestrictRealtime=, RestrictSUIDSGID=,
# MemoryDenyWriteExecute=, LockPersonality=), on the assumption that
# every OTHER directive (the Protect*= family) was purely mount-
# namespace-based and therefore safe. This was also confirmed WRONG
# live, via a real bisection on production: ProtectKernelTunables=,
# ProtectKernelModules=, ProtectKernelLogs=, ProtectClock=, and
# ProtectHostname= EACH independently still forced the flag on too --
# each of them blocks a specific kernel syscall (sysctl, module load/
# unload, syslog, clock set, hostname set respectively) via its OWN
# seccomp filter, layered on top of its mount/capability restriction,
# which the systemd documentation does not make obvious up front.
#
# Attempt 3 (the actual fix, confirmed via a real bisection against the
# live production unit, each directive tested alone via a real restart
# + /proc/<pid>/status read, not reasoned about): only 5 of the
# original 14 hardening directives are actually safe on an unprivileged
# unit with no CAP_SYS_ADMIN -- PrivateTmp=, ProtectHome=, ProtectSystem=,
# ReadWritePaths=, and ProtectControlGroups= (confirmed: none of these
# five, alone or together, force the flag). Every other directive this
# script would otherwise apply is seccomp-backed in some way and must
# stay OFF this one unit. The OTHER 4 units (anetbbs, anetbbs-mrc-bridge,
# anetbbs-binkp, anetbbs-finger) never need sudo and keep the full set.
NoNewPrivileges=no
# PrivateTmp=yes is safe and reinforces this same audit's own /tmp
# symlink-attack fixes elsewhere (deploy/run_restore.sh, install.sh's
# Mystic-installer download) -- an isolated /tmp, not a restricted one.
PrivateTmp=yes
ProtectHome=$PROTECTHOME_MODE
ProtectControlGroups=yes
# ProtectSystem=full (not strict) -- the Service Control Center's
# self-upgrade feature writes across the whole \$INSTALL_DIR tree (git
# pull / docker build), not just data/, so strict confinement here
# would break it. full still locks down /usr, /boot, /etc. Found in a
# follow-up audit, same round that added the other directives above.
ProtectSystem=full
ReadWritePaths=$RWPATHS $DOOR_EXTRA_RWPATHS
ExecStart=$VENV_DIR/bin/python $INSTALL_DIR/deploy/serve.py
Restart=always
RestartSec=5
TimeoutStopSec=45
KillMode=mixed

[Install]
WantedBy=multi-user.target
SVCEOF
ok "anetbbs-web.service"

# ─── Terminal-protocol service (telnet/ssh/rlogin in one process) ──────────────
# A single anetbbs.service owns telnet (2233), ssh (2234), and rlogin
# (5132). Which protocols actually start is driven by the *_ENABLED
# flags in $INSTALL_DIR/.env — no Environment= directives in this unit
# because Ubuntu systemd treats EnvironmentFile as winning over them
# (opposite of documented behavior), so the unit had no way to override
# .env on the v1.0a release line. The collapsed design just trusts .env.
# This replaces the legacy anetbbs-telnet.service + anetbbs-ssh.service
# pair, which silently fought each other for ports.
#
# Always written, even if the sysop declines both Telnet and SSH here:
# this same unit also owns rlogin/FTP/PETSCII40/PETSCII80, which the
# wizard doesn't prompt for and can only be turned on later by hand-
# editing .env — without the unit file on disk, there'd be nothing to
# `systemctl enable --now` for those. update.sh already takes this same
# unconditional-if-missing approach for upgrades; this matches it for
# fresh installs.
cat > /etc/systemd/system/anetbbs.service << SVCEOF
[Unit]
Description=ANetBBS terminal protocols (telnet / ssh / rlogin)
After=network.target

[Service]
Type=simple
User=$SERVICE_USER
Group=$SERVICE_USER
WorkingDirectory=$INSTALL_DIR
EnvironmentFile=$INSTALL_DIR/.env
# FTP on port 21 needs CAP_NET_BIND_SERVICE since the unit doesn't run as
# root. Without this, a sysop who later sets FTP_ENABLED=true in .env
# gets a listener that silently fails to bind (update.sh's own migration
# block would self-heal this on the next upgrade, but a fresh install
# should just grant it up front rather than depend on that). Unlike
# anetbbs-web.service, nothing in this unit's own process ever calls
# sudo, so CapabilityBoundingSet can safely match the Ambient set here
# (matches what update.sh writes for the same unit).
AmbientCapabilities=CAP_NET_BIND_SERVICE
CapabilityBoundingSet=CAP_NET_BIND_SERVICE
# Real gap found in a security/performance audit: no systemd
# sandboxing directives at all on any generated unit -- see
# anetbbs-web.service's own longer comment above. This unit never
# calls sudo, so NoNewPrivileges=yes is safe here (unlike web).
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
ok "anetbbs.service"

# ─── MRC Bridge service ────────────────────────────────────────────────────────
if [[ "$ENABLE_MRC" == "y" ]]; then
cat > /etc/systemd/system/anetbbs-mrc-bridge.service << SVCEOF
[Unit]
Description=ANetBBS MRC Bridge Service
After=network.target

[Service]
Type=simple
User=$SERVICE_USER
Group=$SERVICE_USER
WorkingDirectory=$INSTALL_DIR
Environment=MRC_BRIDGE_CONFIG=$INSTALL_DIR/mrc/bridge/config.json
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
ok "anetbbs-mrc-bridge.service"
fi

# ─── Finger service ───────────────────────────────────────────────────────────
# Privileged port 79. Production mode adds CAP_NET_BIND_SERVICE so the
# unprivileged service user can bind it. Test mode skips this entirely.
if [[ "$ENABLE_FINGER" == "y" ]]; then
cat > /etc/systemd/system/anetbbs-finger.service << SVCEOF
[Unit]
Description=ANetBBS Finger Server (RFC 1288)
After=network.target

[Service]
Type=simple
User=$SERVICE_USER
Group=$SERVICE_USER
WorkingDirectory=$INSTALL_DIR
EnvironmentFile=$INSTALL_DIR/.env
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
ok "anetbbs-finger.service"
fi

# ─── Internet Mail (SMTP receiver) service ─────────────────────────────────────
# Port 25, directly internet-facing and actively scanned -- a much
# hotter target than Finger's port 79. See docs/19-email.md before
# enabling this for real: needs an MX record and a confirmed-unblocked
# port 25 (many cloud VPS providers block it by default), neither of
# which this installer can check for you.
if [[ "$ENABLE_MAIL" == "y" ]]; then
cat > /etc/systemd/system/anetbbs-mail.service << SVCEOF
[Unit]
Description=ANetBBS Internet Mail (SMTP receiver, RFC 5321)
After=network.target

[Service]
Type=simple
User=$SERVICE_USER
Group=$SERVICE_USER
WorkingDirectory=$INSTALL_DIR
EnvironmentFile=$INSTALL_DIR/.env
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
ok "anetbbs-mail.service"
fi

# ─── BinkP inbound listener service ────────────────────────────────────────────
# FidoNet-style inbound mail (port 24554). Was asked about by the wizard,
# shown as "Enabled" in the install summary, and had its firewall port
# opened -- but the unit file itself was never actually written here,
# only by update.sh's self-heal block (which this mirrors verbatim). A
# sysop who answered "y" to BinkP got a summary saying "Enabled" and a
# UFW hole for 24554, but no listener process at all until they
# separately ran update.sh once.
if [[ "$ENABLE_BINKP" == "y" ]]; then
cat > /etc/systemd/system/anetbbs-binkp.service << SVCEOF
[Unit]
Description=ANetBBS BinkP Inbound Listener
After=network.target

[Service]
Type=simple
User=$SERVICE_USER
Group=$SERVICE_USER
WorkingDirectory=$INSTALL_DIR
EnvironmentFile=$INSTALL_DIR/.env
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
ok "anetbbs-binkp.service"
fi

# The units above carry the door write folders themselves. A
# 20-door-write-paths.conf left by an earlier install's update.sh would
# add that install's DOOR_WRITE_PATHS on top, so drop it; update.sh
# writes it again from this install's .env.
rm -f /etc/systemd/system/anetbbs.service.d/20-door-write-paths.conf \
      /etc/systemd/system/anetbbs-web.service.d/20-door-write-paths.conf

# ─── Reload and start ─────────────────────────────────────────────────────────
systemctl daemon-reload

# Clean up stale /tmp log files that may be owned by root from a previous run
info "Cleaning up stale log files in /tmp..."
rm -f /tmp/mrc_*.log 2>/dev/null || true

if [[ "${STATUS[python]:-}" != "ok" ]]; then
    warn "Skipping service starts — Python environment is not installed."
    warn "Fix the pip error shown above, then re-run: sudo bash $INSTALL_DIR/install.sh"
else

SERVICES_TO_START=(anetbbs-web)
# One service for all terminal protocols — telnet, ssh, rlogin live in
# the same process driven by .env flags. Start it if any one is on.
[[ "$ENABLE_TELNET" == "y" || "$ENABLE_SSH" == "y" ]] && SERVICES_TO_START+=(anetbbs)
[[ "$ENABLE_MRC" == "y" ]]    && SERVICES_TO_START+=(anetbbs-mrc-bridge)
[[ "$ENABLE_FINGER" == "y" ]] && SERVICES_TO_START+=(anetbbs-finger)
[[ "$ENABLE_BINKP" == "y" ]]  && SERVICES_TO_START+=(anetbbs-binkp)
[[ "$ENABLE_MAIL" == "y" ]]   && SERVICES_TO_START+=(anetbbs-mail)

for svc in "${SERVICES_TO_START[@]}"; do
    systemctl enable "$svc" 2>/dev/null || true
    systemctl restart "$svc" 2>/dev/null || true
done

# ★ FIX 10: Give services more time to start (especially the web service, which loads
# Flask + SQLAlchemy + creates tables on first boot)
sleep 5

for svc in "${SERVICES_TO_START[@]}"; do
    if systemctl is-active --quiet "$svc"; then
        ok "$svc is running"
        STATUS[$svc]="ok"
    else
        bad "$svc failed to start"
        STATUS[$svc]="fail"
        warn "Last log lines:"
        journalctl -u "$svc" --no-pager -n 10 2>/dev/null | while read -r line; do
            echo -e "    ${DIM}$line${NC}"
        done
    fi
done

fi  # end: STATUS[python] == ok guard

# ─── Optional: UFW firewall rules ─────────────────────────────────────────────
if [[ "$CONFIGURE_UFW" == "y" ]]; then
    if command -v ufw &>/dev/null; then
        info "Opening BBS ports in UFW..."
        if [[ "$ENABLE_NGINX" == "y" ]]; then
            ufw allow 80/tcp  >/dev/null 2>&1 && ok "  80/tcp (HTTP)"
            ufw allow 443/tcp >/dev/null 2>&1 && ok "  443/tcp (HTTPS)"
        else
            ufw allow "$WEB_PORT"/tcp >/dev/null 2>&1 && ok "  $WEB_PORT/tcp (web)"
        fi
        [[ "$ENABLE_TELNET" == "y" ]] && ufw allow "$TELNET_PORT"/tcp >/dev/null 2>&1 && ok "  $TELNET_PORT/tcp (telnet)"
        [[ "$ENABLE_SSH" == "y" ]]    && ufw allow "$SSH_PORT"/tcp    >/dev/null 2>&1 && ok "  $SSH_PORT/tcp (ssh)"
        if [[ "$ENABLE_MSP" == "y" ]]; then
            ufw allow 18/tcp >/dev/null 2>&1 && ok "  18/tcp (MSP)"
            ufw allow 11/udp >/dev/null 2>&1 && ok "  11/udp (SYSTAT)"
        fi
        [[ "$ENABLE_FINGER" == "y" ]] && ufw allow 79/tcp >/dev/null 2>&1 && ok "  79/tcp (Finger)"
        [[ "$ENABLE_BINKP" == "y" ]]  && ufw allow 24554/tcp >/dev/null 2>&1 && ok "  24554/tcp (BinkP / FidoNet)"
        [[ "$ENABLE_MAIL" == "y" ]]   && ufw allow 25/tcp >/dev/null 2>&1 && ok "  25/tcp (Internet Mail / SMTP)"
        if ufw status | grep -q "Status: active"; then
            ufw reload >/dev/null 2>&1 && ok "  UFW reloaded"
        else
            warn "  UFW is inactive — rules added but firewall not enabled."
            warn "  Run 'sudo ufw enable' when ready (after verifying SSH access works)."
        fi
    elif command -v firewall-cmd &>/dev/null; then
        # firewalld is the default on Fedora/RHEL/openSUSE -- this
        # installer only automates UFW today (real cross-distro firewall
        # automation is out of scope for this pass), but printing
        # correct per-port firewall-cmd commands instead of a bare "not
        # UFW, skipping" at least tells the sysop exactly what to run.
        warn "UFW is not installed, but firewalld is — this installer doesn't"
        warn "automate firewalld yet. Open the needed ports yourself:"
        if [[ "$ENABLE_NGINX" == "y" ]]; then
            warn "  sudo firewall-cmd --permanent --add-port=80/tcp --add-port=443/tcp"
        else
            warn "  sudo firewall-cmd --permanent --add-port=$WEB_PORT/tcp"
        fi
        [[ "$ENABLE_TELNET" == "y" ]] && warn "  sudo firewall-cmd --permanent --add-port=$TELNET_PORT/tcp"
        [[ "$ENABLE_SSH" == "y" ]]    && warn "  sudo firewall-cmd --permanent --add-port=$SSH_PORT/tcp"
        [[ "$ENABLE_MSP" == "y" ]]    && warn "  sudo firewall-cmd --permanent --add-port=18/tcp --add-port=11/udp"
        [[ "$ENABLE_FINGER" == "y" ]] && warn "  sudo firewall-cmd --permanent --add-port=79/tcp"
        [[ "$ENABLE_BINKP" == "y" ]]  && warn "  sudo firewall-cmd --permanent --add-port=24554/tcp"
        [[ "$ENABLE_MAIL" == "y" ]]   && warn "  sudo firewall-cmd --permanent --add-port=25/tcp"
        warn "  sudo firewall-cmd --reload"
    else
        warn "UFW is not installed — skipping firewall config."
    fi
fi

# ─── sudoers + install sentinel ────────────────────────────────────────────────
# Grants the service user passwordless sudo for exactly the systemctl/
# journalctl/upgrade-wrapper commands the Service Control Center and the
# web-triggered "Check for Updates" flow need. Previously ONLY update.sh
# wrote this -- meaning on every fresh install, until the sysop
# separately ran update.sh once, the SCC's Start/Stop/Restart buttons and
# the web auto-update both failed with a bare "no sudo rights"-style
# error. Mirrors update.sh's own block verbatim (same substitution +
# visudo -cf validation before install).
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
    info "Installing $SUDOERS_DST from deploy/sudoers.anetbbs (user: $SERVICE_USER)..."
    # The wrapper paths in the template are fixed root-owned locations
    # (/usr/local/libexec/anetbbs), never INSTALL_DIR (audit H-1).
    sed -e "s/^__SERVICE_USER__ /$SERVICE_USER /" \
        "$SUDOERS_SRC" > "$SUDOERS_DST.tmp"
    # Real gap found in a security/performance audit: the plain `sed ...
    # > file` redirection above creates $SUDOERS_DST.tmp at the ambient
    # umask (typically 644, world-readable) -- it then sits under
    # /etc/sudoers.d/ at that mode through the visudo validation AND the
    # mv below, only getting locked to 0440 by the chmod that already
    # runs after the mv. Same race-window class already fixed elsewhere
    # in this script for .env/anetbbs.db (see their own "umask"
    # comments) -- lock it down immediately at creation instead. visudo
    # -cf only needs to read the file, which root can always do.
    chmod 0440 "$SUDOERS_DST.tmp"
    if visudo -cf "$SUDOERS_DST.tmp" >/dev/null 2>&1; then
        mv "$SUDOERS_DST.tmp" "$SUDOERS_DST"
        chmod 0440 "$SUDOERS_DST"
        ok "sudoers installed (SCC restart + Check-for-Updates auto-install will work)"
    else
        # Real report: some sudo builds (minimal/stripped packages on
        # certain distros) are compiled without I/O-logging support at
        # all, so the `!log_input, !log_output` Defaults lines (added
        # to dodge a DIFFERENT problem -- an audit/pty-open plugin
        # failure on some VPS/container hosts, see the comment above
        # those lines in deploy/sudoers.anetbbs) are themselves
        # rejected as "unknown setting" on those hosts. Retry once
        # with just those 3 lines stripped before giving up entirely.
        sed '/^Defaults!ANETBBS_[A-Z]*  *!log_input, !log_output$/d' \
            "$SUDOERS_DST.tmp" > "$SUDOERS_DST.tmp2"
        chmod 0440 "$SUDOERS_DST.tmp2"
        if visudo -cf "$SUDOERS_DST.tmp2" >/dev/null 2>&1; then
            mv "$SUDOERS_DST.tmp2" "$SUDOERS_DST"
            rm -f "$SUDOERS_DST.tmp"
            chmod 0440 "$SUDOERS_DST"
            warn "sudoers installed WITHOUT the I/O-logging-suppression lines" \
                 "-- this sudo build doesn't support log_input/log_output"
            ok "sudoers installed (SCC restart + Check-for-Updates auto-install will work)"
        else
            rm -f "$SUDOERS_DST.tmp" "$SUDOERS_DST.tmp2"
            # Fail closed (audit H-1): never leave an older grant for a
            # helper inside INSTALL_DIR in place.
            if [[ -f "$SUDOERS_DST" ]] && grep -q "$INSTALL_DIR/deploy/run_" "$SUDOERS_DST" 2>/dev/null; then
                rm -f "$SUDOERS_DST"
            fi
            warn "sudoers syntax check failed — Service Control Center buttons and web auto-update will not work until this is fixed manually."
        fi
    fi
else
    warn "deploy/sudoers.anetbbs not found — skipping sudoers install."
fi

# Sentinel so the privileged upgrade wrapper (and any other future root
# helper) can discover the install root without hardcoding a path.
# Root-owned config the privileged helpers trust (audit H-1).
anetbbs_write_install_conf "$INSTALL_DIR" "$SERVICE_USER" \
    || warn "Could not write /etc/anetbbs.install -- web upgrade/restore will refuse to run"
anetbbs_install_release_trust "$SOURCE_DIR" \
    || warn "Could not install the release trust files in /etc/anetbbs -- web upgrades will refuse to run"

# ─── terminal image gallery viewer ─────────────────────────────────────────────
# Placed at the install ROOT (not under version control there — update.sh's
# rsync has no source-tree entry at this exact path, so it's never touched
# by an update) rather than a real Linux home dir: SERVICE_USER is a system
# account (`useradd -r`) with no real home, just $INSTALL_DIR as its $HOME
# field. Callers never get a real shell — this only becomes reachable once
# a sysop wires it up as a menu hotkey (action_type=exec), which the
# "Add sample items" button on Admin -> BBS Menus now also does automatically.
GALLERY_SCRIPT_SRC="$SOURCE_DIR/deploy/anet-gallery.sh"
GALLERY_SCRIPT_DST="$INSTALL_DIR/anet-gallery.sh"
if [[ -f "$GALLERY_SCRIPT_SRC" ]]; then
    # As the service user (the tree is theirs by now): replace any old copy,
    # never following a link at that path.
    as_service rm -f -- "$GALLERY_SCRIPT_DST"
    sed "s|__INSTALL_DIR__|$INSTALL_DIR|g" "$GALLERY_SCRIPT_SRC" \
        | as_service bash -c 'set -o noclobber; cat > "$1" && chmod 0755 -- "$1"' _ "$GALLERY_SCRIPT_DST" \
        && ok "Terminal gallery viewer installed: $GALLERY_SCRIPT_DST"
else
    warn "deploy/anet-gallery.sh not found — skipping terminal gallery viewer."
fi

# ═══════════════════════════════════════════════════════════════════════════════
# STEP 9: NGINX & SSL
# ═══════════════════════════════════════════════════════════════════════════════
step "Step 9/9: Configuring nginx & SSL"

if [[ "$ENABLE_NGINX" == "y" ]] && [[ "${STATUS[nginx_pkg]:-}" == "ok" || -x /usr/sbin/nginx ]]; then
    NGINX_AVAIL="/etc/nginx/sites-available/anetbbs"
    NGINX_ENABLED="/etc/nginx/sites-enabled/anetbbs"

    mkdir -p /etc/nginx/sites-available /etc/nginx/sites-enabled
    if ! grep -q "sites-enabled" /etc/nginx/nginx.conf 2>/dev/null; then
        sed -i '/http {/a \    include /etc/nginx/sites-enabled/*;' /etc/nginx/nginx.conf 2>/dev/null || true
    fi

    # Always start with an HTTP-only config — even if SSL is requested.
    # The deploy/anetbbs-nginx.conf.template references
    # /etc/letsencrypt/live/<domain>/fullchain.pem which doesn't exist
    # yet on a fresh install, so writing the SSL template first makes
    # `nginx -t` fail and certbot can't run because nginx is broken.
    # Write HTTP-only first, then `certbot --nginx` (below) auto-edits
    # this same file to add the HTTPS server block + redirect using the
    # cert it provisions.
    cat > "$NGINX_AVAIL" << NGINXEOF
# ANetBBS — nginx reverse proxy (HTTP)
# Generated by install.sh on $(date)

server {
    listen 80;
    server_name ${DOMAIN};

    # Accept uploads up to the BBS's UPLOAD_MAX_SIZE (100MB) plus headroom.
    client_max_body_size 110m;

    proxy_set_header Host              \$host;
    proxy_set_header X-Real-IP         \$remote_addr;
    proxy_set_header X-Forwarded-For   \$proxy_add_x_forwarded_for;
    proxy_set_header X-Forwarded-Proto \$scheme;

    location / {
        proxy_pass http://127.0.0.1:${WEB_PORT};
        proxy_read_timeout 120s;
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

    # MRC Bridge WebSocket — gated by Flask auth_request so unauthenticated
    # browsers can't open the upstream WS even if they know the URL.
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

    # Static files served directly by nginx for performance.
    # max-age=86400 (1 day) intentionally omits 'immutable': static files
    # change between BBS upgrades, so browsers must re-fetch after an update.
    location /static/ {
        alias ${INSTALL_DIR}/anetbbs/static/;
        add_header Cache-Control "public, max-age=86400";
    }
}
NGINXEOF

    ln -sf "$NGINX_AVAIL" "$NGINX_ENABLED" 2>/dev/null || true
    rm -f /etc/nginx/sites-enabled/default 2>/dev/null || true

    # SELinux (Fedora/RHEL/CentOS default): nginx's proxy_pass to backend
    # ports is blocked by policy unless httpd_can_network_connect is on --
    # confirmed live on a fresh Fedora install: nginx's own error log showed
    # "connect() to 127.0.0.1:5000 failed (13: Permission denied)" for
    # EVERY proxied backend (the main app AND the MRC bridge), even though
    # nginx itself started cleanly and `nginx -t` passed. Debian/Ubuntu
    # don't have SELinux at all, so this only ever fires where it's
    # actually needed -- getenforce simply doesn't exist there.
    if command -v getenforce &>/dev/null && [[ "$(getenforce 2>/dev/null)" == "Enforcing" ]]; then
        if command -v setsebool &>/dev/null; then
            if setsebool -P httpd_can_network_connect 1 2>/dev/null; then
                ok "SELinux: httpd_can_network_connect enabled (nginx can now reach the app/MRC bridge)"
            else
                warn "SELinux is enforcing but 'setsebool -P httpd_can_network_connect 1' failed — nginx will NOT be able to reach the app. Run it manually (as root) and restart nginx."
            fi
        else
            warn "SELinux is enforcing but setsebool isn't installed — nginx will NOT be able to reach the app until you: sudo dnf install policycoreutils-python-utils && sudo setsebool -P httpd_can_network_connect 1"
        fi
    fi

    if nginx -t 2>/dev/null; then
        systemctl enable nginx 2>/dev/null || true
        systemctl restart nginx 2>/dev/null || true
        ok "nginx configured and running"
        STATUS[nginx]="ok"
    else
        bad "nginx config test failed — check $NGINX_AVAIL"
        STATUS[nginx]="fail"
        nginx -t 2>&1 | while read -r line; do
            echo -e "    ${DIM}$line${NC}"
        done
    fi

    if [[ "$ENABLE_SSL" == "y" ]] && command -v certbot &>/dev/null; then
        # Let's Encrypt verifies the domain by fetching
        #   http://$DOMAIN/.well-known/acme-challenge/<token>
        # which means port 80 (and 443 for the redirect) MUST be reachable
        # from the public internet. Behind a home router this almost always
        # means port-forwarding 80/443 → this box's LAN IP. Most first-time
        # certbot failures here are simply "ports not forwarded yet" — pause
        # and let the sysop confirm before we burn a Let's Encrypt rate-limit
        # slot on an attempt that's guaranteed to fail.
        if ! $USE_DEFAULTS; then
            echo ""
            echo -e "${BOLD}  ── Let's Encrypt readiness check ──${NC}"
            echo -e "  About to request an SSL cert for: ${BOLD}$DOMAIN${NC}"
            echo ""
            echo "  Let's Encrypt will connect from the public internet to:"
            echo "    http://$DOMAIN/.well-known/acme-challenge/..."
            echo ""
            echo "  For this to succeed, ALL of the following must be true:"
            echo "    1. DNS for $DOMAIN points at your public IP"
            echo -e "    2. Your router forwards ${BOLD}port 80${NC} → this box"
            echo -e "    3. Your router forwards ${BOLD}port 443${NC} → this box"
            echo "    4. No upstream firewall (ISP, cloud SG) blocks 80/443"
            echo ""
            echo "  Each failed cert request costs a Let's Encrypt rate-limit"
            echo "  slot (5/hour for a given domain). Verify your forwarding"
            echo "  is in place before continuing."
            echo ""
            read -rp "  Ports forwarded and ready? Press Enter to continue, or Ctrl+C to abort. "
        fi

        info "Obtaining SSL certificate for $DOMAIN ..."
        if certbot --nginx -d "$DOMAIN" --non-interactive --agree-tos \
             -m "admin@${DOMAIN}" --redirect 2>/dev/null; then
            ok "SSL certificate obtained"
            STATUS[ssl]="ok"

            # Wire up FTPS cert access + a certbot renewal hook, same as
            # update.sh's own self-heal block -- previously ONLY update.sh
            # did this, so a sysop who set FTP_TLS_CERTFILE right after a
            # fresh install (without ever running update.sh) would have
            # working FTPS today that silently breaks at the FIRST cert
            # renewal (~90 days out): certbot resets
            # /etc/letsencrypt/archive to 0700 root:root on every renewal,
            # which the anetbbs service user then can't read. Pre-staging
            # this now means FTPS works correctly whenever the sysop later
            # sets FTP_TLS_CERTFILE, with no separate update.sh run needed.
            info "Wiring up FTPS cert access (ssl-cert group + renewal hook)..."
            if ! getent group ssl-cert >/dev/null 2>&1; then
                groupadd --system ssl-cert 2>/dev/null && \
                    info "  created ssl-cert system group" || \
                    warn "  could not create ssl-cert group"
            fi
            if ! id -nG "$SERVICE_USER" 2>/dev/null | tr ' ' '\n' | grep -qx ssl-cert; then
                if usermod -aG ssl-cert "$SERVICE_USER" 2>/dev/null; then
                    ok "  added $SERVICE_USER to ssl-cert group"
                else
                    warn "  could not add $SERVICE_USER to ssl-cert"
                fi
            fi
            if [[ -d /etc/letsencrypt/archive ]]; then
                chgrp -R ssl-cert /etc/letsencrypt/archive /etc/letsencrypt/live 2>/dev/null || true
                chmod g+rX /etc/letsencrypt/archive /etc/letsencrypt/live 2>/dev/null || true
                find /etc/letsencrypt/archive -name 'privkey*.pem' -exec chmod 640 {} \; 2>/dev/null || true
                find /etc/letsencrypt/archive -name '*.pem' ! -name 'privkey*' -exec chmod 644 {} \; 2>/dev/null || true
                ok "  /etc/letsencrypt perms set for ssl-cert group access"
            fi
            HOOK_DIR=/etc/letsencrypt/renewal-hooks/deploy
            HOOK=$HOOK_DIR/anetbbs-ssl-cert-perms.sh
            if [[ -d /etc/letsencrypt ]]; then
                mkdir -p "$HOOK_DIR" 2>/dev/null || true
                cat > "$HOOK" << 'HOOKEOF'
#!/bin/bash
# Installed by anetbbs install.sh.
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
            # anetbbs.service was already written earlier in Step 8 --
            # patch it for SupplementaryGroups=ssl-cert the same way
            # update.sh patches an existing unit, rather than duplicating
            # the whole heredoc here. Harmless no-op if telnet/ssh/rlogin
            # (and therefore this unit) weren't enabled.
            ANETBBS_UNIT_FOR_SSL=/etc/systemd/system/anetbbs.service
            if [[ -f "$ANETBBS_UNIT_FOR_SSL" ]] && \
               ! grep -q '^SupplementaryGroups=.*ssl-cert' "$ANETBBS_UNIT_FOR_SSL"; then
                if grep -q '^EnvironmentFile=' "$ANETBBS_UNIT_FOR_SSL"; then
                    sed -i.bak '/^EnvironmentFile=/a SupplementaryGroups=ssl-cert' "$ANETBBS_UNIT_FOR_SSL"
                else
                    sed -i.bak '/^ExecStart=/i SupplementaryGroups=ssl-cert' "$ANETBBS_UNIT_FOR_SSL"
                fi
                systemctl daemon-reload 2>/dev/null || true
                systemctl restart anetbbs 2>/dev/null || true
                ok "  anetbbs.service patched (FTPS cert will be readable)"
            fi
        else
            warn "certbot failed. Common causes:"
            warn "  • Port 80 not forwarded from your router to this box"
            warn "  • DNS for $DOMAIN doesn't resolve to your public IP yet"
            warn "  • An ISP/cloud firewall is blocking inbound 80"
            warn "Once you've fixed the issue, retry with:"
            warn "  sudo certbot --nginx -d $DOMAIN"
            STATUS[ssl]="fail"
        fi
    fi
else
    skip "nginx not enabled or not installed"
fi

# ═══════════════════════════════════════════════════════════════════════════════
# HEALTH CHECK
# ═══════════════════════════════════════════════════════════════════════════════
step "Running health checks"

# The web service can take 20 s or more to answer its first request on a
# Raspberry Pi 3 (a 2 s wait reported a healthy install as failed), so
# keep trying for up to a minute, as update.sh does.
HTTP_CODE="000"
for _web_try in $(seq 1 30); do
    # curl prints 000 itself when nothing answers; "|| true" keeps that
    # (an "|| echo 000" fallback printed "000000").
    HTTP_CODE=$(curl -s -o /dev/null -w "%{http_code}" --max-time 5 "http://127.0.0.1:${WEB_PORT}/" 2>/dev/null || true)
    [[ "$HTTP_CODE" =~ ^[0-9]{3}$ ]] || HTTP_CODE="000"
    if [[ "$HTTP_CODE" -ge 200 ]] && [[ "$HTTP_CODE" -lt 500 ]]; then
        break
    fi
    sleep 2
done
if [[ "$HTTP_CODE" -ge 200 ]] && [[ "$HTTP_CODE" -lt 500 ]]; then
    ok "Web server responding on port $WEB_PORT (HTTP $HTTP_CODE)"
    STATUS[web_health]="ok"
else
    bad "Web server not responding on port $WEB_PORT (HTTP $HTTP_CODE)"
    STATUS[web_health]="fail"
fi

# ─── MRC web-proxy verification ────────────────────────────────────────────
# Same check update.sh runs on every subsequent update (see its own
# comment for the full "new sysops report web MRC broken, terminal MRC
# fine" backstory) — run here too so a fresh install gets this feedback
# immediately instead of only on the next update.sh run. "behind"/"test"
# mode sysops are expected to fail the nginx half right after a fresh
# install (they haven't set up their own proxy yet) — that's fine, this
# is diagnostic, not a hard failure; the printed mode-specific notes
# further below already cover what to do next.
if [[ "$ENABLE_MRC" == "y" ]]; then
    MRC_WS_LOCAL="http://127.0.0.1:${MRC_BRIDGE_PORT_DEFAULT}/ws"
    # Confirmed live (twice, see update.sh's copy of this check for the
    # full story): (1) a probe right after the service starts can race
    # its own startup, so this retries briefly, matching the /healthz
    # probe above. (2) A real WS-upgrade attempt is the wrong probe
    # shape -- once the server answers 101, curl has no reason to close
    # the now-raw connection on its own, so it blocks until --max-time
    # kills it, meaning curl's exit code comes back as a timeout on
    # every SUCCESS too, not just failures. No Upgrade headers needed
    # (any HTTP response at all, even a 400 rejecting a non-upgrade GET,
    # proves the bridge's HTTP layer is alive) and read the captured
    # status code directly instead of trusting curl's exit status.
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
        ok "MRC bridge answering locally on port $MRC_BRIDGE_PORT_DEFAULT (HTTP $MRC_HTTP_CODE)"
    else
        warn "MRC bridge is NOT answering on 127.0.0.1:${MRC_BRIDGE_PORT_DEFAULT}/ws (after 5 retries over ~15s) — check 'systemctl status anetbbs-mrc-bridge' and its journalctl output."
    fi

    if [[ "$ENABLE_NGINX" == "y" ]]; then
        if [[ -f "/etc/nginx/sites-available/anetbbs" ]] && grep -q "location /mrcws" "/etc/nginx/sites-available/anetbbs" 2>/dev/null; then
            ok "nginx /mrcws proxy configured"
        else
            warn "nginx is enabled but no /mrcws location block was found — web MRC chat will not work. This shouldn't happen from a normal install; check /etc/nginx/sites-available/anetbbs."
        fi
    fi
fi

# nginx_pkg_has_fix CVE-ID: true when the installed nginx package's own
# changelog names CVE-ID (a distro backport). Sets NGINX_PKG_FIX_SOURCE.
# NGINX_DOC_ROOT can point elsewhere for tests.
nginx_pkg_has_fix() {
    local cve="$1" f
    NGINX_PKG_FIX_SOURCE=""
    for f in "${NGINX_DOC_ROOT:-/usr/share/doc}"/nginx*/changelog.Debian.gz; do
        [[ -f "$f" ]] || continue
        if zcat -- "$f" 2>/dev/null | grep -F -- "$cve" >/dev/null; then
            NGINX_PKG_FIX_SOURCE="$(basename "$(dirname "$f")") package changelog"
            return 0
        fi
    done
    if command -v rpm >/dev/null 2>&1 && rpm -q nginx >/dev/null 2>&1; then
        if rpm -q --changelog nginx 2>/dev/null | grep -F -- "$cve" >/dev/null; then
            NGINX_PKG_FIX_SOURCE="nginx RPM changelog"
            return 0
        fi
    fi
    return 1
}

# ─── nginx CVE check ──────────────────────────────────────────────────────────
# CVE-2026-42945 ("NGINX Rift") is a confirmed, real, CVSS 9.2 unauthenticated
# heap-overflow RCE affecting nginx 0.6.27 through 1.30.0, patched upstream in
# 1.30.1/1.31.0 (verified against NVD/vendor advisories, not guessed).
#
# The actual trigger is narrow: a `rewrite` directive using an unnamed PCRE
# capture (e.g. $1) with a literal `?` in the replacement string, followed by
# another rewrite/if/set directive. That precise pattern isn't something a
# simple grep can reliably confirm or rule out (multi-line rules, regex
# capture groups, directive adjacency across included files) — an earlier
# version of this check tried a coarse "config contains both 'rewrite' and
# 'set' somewhere" heuristic and used a negative result to tell the sysop
# they were "not currently exploitable". That's both a false-positive risk
# (unrelated rewrite/set elsewhere in the config) and, worse, a false-negative
# risk (a vulnerable rewrite→rewrite or rewrite→if chain needs no 'set'
# directive at all, so it would have been wrongly told it was safe). Given
# this is a 9.2 unauthenticated RCE, a wrong "you're fine" is far worse than
# an unconditional "patch now" — so this no longer tries to assess
# exploitability, only the version range.
if [[ "$ENABLE_NGINX" == "y" ]] && command -v nginx &>/dev/null; then
    NGINX_VER=$(nginx -v 2>&1 | grep -oE '[0-9]+\.[0-9]+\.[0-9]+' | head -1)
    if [[ -n "$NGINX_VER" ]]; then
        # Decompose for numeric comparison
        IFS='.' read -r NG_MAJ NG_MIN NG_PAT <<<"$NGINX_VER"
        # In vulnerable range if (>0.6) OR (==0.6 AND patch>=27), AND (<1.30) OR (==1.30 AND patch==0)
        vulnerable=0
        if (( NG_MAJ == 0 && NG_MIN == 6 && NG_PAT >= 27 )); then vulnerable=1; fi
        if (( NG_MAJ == 0 && NG_MIN > 6 )); then vulnerable=1; fi
        if (( NG_MAJ == 1 && NG_MIN < 30 )); then vulnerable=1; fi
        if (( NG_MAJ == 1 && NG_MIN == 30 && NG_PAT == 0 )); then vulnerable=1; fi

        # Distros backport security fixes without changing the upstream
        # version (Debian's 1.26.3-3+deb13u12 carries this fix), so a
        # version in the range isn't proof. Trust the package's own
        # changelog when it names the CVE.
        NGINX_BACKPORT=""
        if (( vulnerable )); then
            if nginx_pkg_has_fix CVE-2026-42945; then
                vulnerable=0
                NGINX_BACKPORT="$NGINX_PKG_FIX_SOURCE"
            fi
        fi

        if (( vulnerable )); then
            bad "nginx $NGINX_VER is in the CVE-2026-42945 range (0.6.27-1.30.0)"
            bad "— unauthenticated RCE, CVSS 9.2. Upgrade nginx immediately:"
            bad "  sudo apt update && sudo apt upgrade nginx"
            bad "(need 1.30.1+ or 1.31.0+ mainline)."
            STATUS[nginx_cve]="fail"
        elif [[ -n "$NGINX_BACKPORT" ]]; then
            ok "nginx $NGINX_VER carries the distro's fix for CVE-2026-42945 ($NGINX_BACKPORT)"
            STATUS[nginx_cve]="backport"
        else
            ok "nginx $NGINX_VER is outside the CVE-2026-42945 range"
            STATUS[nginx_cve]="ok"
        fi
    fi
fi

# Record the installed release (root-owned) for the web upgrade wrapper's
# anti-rollback check.
_INST_VERSION=$(tr -d '[:space:]' < "$SOURCE_DIR/VERSION" 2>/dev/null || true)
if anetbbs_stable_version "$_INST_VERSION"; then
    anetbbs_release_state_write "$_INST_VERSION" "" \
        || warn "Could not record the installed release -- web upgrades will refuse until update.sh runs as root"
fi

# ═══════════════════════════════════════════════════════════════════════════════
# FINAL SUMMARY
# ═══════════════════════════════════════════════════════════════════════════════
echo ""
echo ""
echo -e "${BOLD}${CYAN}"
echo "╔══════════════════════════════════════════════════════════════╗"
echo "║              Installation Complete!                          ║"
echo "╚══════════════════════════════════════════════════════════════╝"
echo -e "${NC}"

show_status() {
    local key="$1" label="$2"
    if [[ "${STATUS[$key]:-}" == "ok" ]]; then
        echo -e "  ${GREEN}✅${NC} $label"
    elif [[ "${STATUS[$key]:-}" == "fail" ]]; then
        echo -e "  ${RED}❌${NC} $label"
    else
        echo -e "  ${DIM}⏭  $label (skipped)${NC}"
    fi
}

echo -e "${BOLD}  Mode:${NC} ${INSTALL_MODE}"
echo -e "${BOLD}  Components:${NC}"
show_status "required_pkgs"   "System packages"
show_status "files"           "Application files"
show_status "python"          "Python environment"
show_status "config"          "Configuration (.env)"
show_status "anetbbs-web"       "Web server (eventlet)"
if [[ "$ENABLE_TELNET" == "y" || "$ENABLE_SSH" == "y" ]]; then
    proto_label=""
    [[ "$ENABLE_TELNET" == "y" ]] && proto_label+="telnet "
    [[ "$ENABLE_SSH" == "y" ]]    && proto_label+="ssh "
    show_status "anetbbs"        "Terminal protocols (${proto_label% })"
fi
[[ "$ENABLE_FINGER" == "y" ]] && show_status "anetbbs-finger" "Finger server"
[[ "$ENABLE_MAIL" == "y" ]]   && show_status "anetbbs-mail" "Internet Mail (SMTP receiver)"
[[ "$INSTALL_SIXEL" == "y" ]] && show_status "terminal_images" "Terminal image viewer (chafa/img2sixel)"
show_status "anetbbs-mrc-bridge" "MRC bridge service"
[[ "$ENABLE_NGINX" == "y" ]]  && show_status "nginx"          "nginx reverse proxy"
[[ "$ENABLE_SSL" == "y" ]]    && show_status "ssl"            "SSL certificate"
show_status "web_health"      "Web health check"
if [[ "${STATUS[nginx_cve]:-}" == "fail" ]]; then
    echo -e "  ${RED}❌${NC} nginx CVE-2026-42945 — version is vulnerable (0.6.27-1.30.0): patch nginx NOW"
elif [[ "${STATUS[nginx_cve]:-}" == "backport" ]]; then
    echo -e "  ${GREEN}✅${NC} nginx CVE-2026-42945 check (fixed by the distro package)"
elif [[ "${STATUS[nginx_cve]:-}" == "ok" ]]; then
    echo -e "  ${GREEN}✅${NC} nginx CVE-2026-42945 check (version not in vulnerable range)"
fi

if [[ "$INSTALL_MODE" == "test" ]]; then
    echo ""
    echo -e "${BOLD}${YELLOW}  Note: This is a TEST install (localhost-only web).${NC}"
    echo -e "  ${DIM}- Web service binds 127.0.0.1:${WEB_PORT} — not reachable from your LAN${NC}"
    echo -e "  ${DIM}- Access from another machine via SSH tunnel:${NC}"
    echo -e "  ${DIM}    ssh -L ${WEB_PORT}:localhost:${WEB_PORT} ${SERVICE_USER}@<this-box>${NC}"
    echo -e "  ${DIM}    then open http://localhost:${WEB_PORT}/ in your local browser${NC}"
    [[ "$ENABLE_MSP"    != "y" ]] && echo -e "  ${DIM}- Inter-BBS IM (MSP/SYSTAT) disabled — re-enable in .env once you have a public IP${NC}"
    [[ "$ENABLE_FINGER" != "y" ]] && echo -e "  ${DIM}- Finger disabled — re-enable in .env + restart anetbbs-finger when going public${NC}"
    [[ "$ENABLE_BINKP"  != "y" ]] && echo -e "  ${DIM}- BinkP listener disabled — outbound netmail/echomail still works, inbound from FidoNet doesn't${NC}"
    if [[ "$ENABLE_MRC" == "y" ]]; then
        echo -e "  ${DIM}- Web MRC chat will NOT connect in this mode: /mrcws is proxied${NC}"
        echo -e "  ${DIM}  by nginx only, and this mode has no nginx. Terminal MRC (SSH/telnet)${NC}"
        echo -e "  ${DIM}  is unaffected. Fixed by going to production mode, or by manually${NC}"
        echo -e "  ${DIM}  proxying /mrcws to 127.0.0.1:${MRC_BRIDGE_PORT_DEFAULT} yourself.${NC}"
    fi
    echo -e "  ${DIM}- To go production later: re-run install.sh with mode=production${NC}"
elif [[ "$INSTALL_MODE" == "behind" ]]; then
    echo ""
    echo -e "${BOLD}${YELLOW}  Note: Behind-another-server install.${NC}"
    echo -e "  ${DIM}- Web service binds 0.0.0.0:${WEB_PORT} — reachable from this box's IP${NC}"
    echo -e "  ${DIM}- Add a server block to your EXISTING nginx (or apache) pointing${NC}"
    echo -e "  ${DIM}  bbs.<your-domain> at http://127.0.0.1:${WEB_PORT}/ . Example nginx:${NC}"
    echo -e "  ${DIM}    server { server_name bbs.example.com; listen 80;${NC}"
    echo -e "  ${DIM}      location / { proxy_pass http://127.0.0.1:${WEB_PORT};${NC}"
    echo -e "  ${DIM}        proxy_http_version 1.1; proxy_set_header Upgrade \$http_upgrade;${NC}"
    echo -e "  ${DIM}        proxy_set_header Connection \"upgrade\"; proxy_read_timeout 86400; }${NC}"
    echo -e "  ${DIM}    }${NC}"
    echo -e "  ${DIM}- Then run certbot --nginx -d bbs.example.com on YOUR nginx for HTTPS${NC}"
    if [[ "$ENABLE_MRC" == "y" ]]; then
        echo -e "  ${DIM}- Web MRC chat needs two MORE locations (/mrc-auth-check,${NC}"
        echo -e "  ${DIM}  /mrcws) proxying to the bridge on port ${MRC_BRIDGE_PORT_DEFAULT} —${NC}"
        echo -e "  ${DIM}  the example above alone does NOT cover it. Copy those blocks${NC}"
        echo -e "  ${DIM}  from deploy/anetbbs-nginx.conf.template into your server block.${NC}"
    fi
fi

# Real gap found in a full install/update re-verify audit: FTP and
# PETSCII40/80 are off by default and not wizard-prompted (sysop
# enables them later by editing .env, same pattern as rlogin) -- but
# unlike every wizard-prompted transport, this installer never opens
# their ports in UFW and never told the sysop they'd need to. Shown
# unconditionally since these can be turned on at any time regardless
# of install mode.
echo ""
echo -e "  ${DIM}FTP and PETSCII40/80 are off by default (enable in .env, restart${NC}"
echo -e "  ${DIM}anetbbs.service). If you turn them on, also open their firewall${NC}"
echo -e "  ${DIM}ports yourself: FTP needs 21/tcp + 40000-40050/tcp (passive data);${NC}"
echo -e "  ${DIM}PETSCII40/80 need 6400/tcp and 6401/tcp respectively.${NC}"

echo ""
echo -e "${BOLD}  Access URLs:${NC}"
if [[ "$ENABLE_NGINX" == "y" ]] && [[ "${STATUS[nginx]:-}" == "ok" ]]; then
    if [[ "$ENABLE_SSL" == "y" ]] && [[ "${STATUS[ssl]:-}" == "ok" ]]; then
        echo -e "  Web:     ${CYAN}https://${DOMAIN}${NC}"
    else
        echo -e "  Web:     ${CYAN}http://${DOMAIN}${NC}"
    fi
elif [[ "$INSTALL_MODE" == "test" ]]; then
    echo -e "  Web:     ${CYAN}http://localhost:${WEB_PORT}${NC} (from this box only — SSH tunnel for remote)"
else
    echo -e "  Web:     ${CYAN}http://${DOMAIN}:${WEB_PORT}${NC}"
fi
[[ "$ENABLE_TELNET" == "y" ]] && echo -e "  Telnet:  ${CYAN}telnet ${DOMAIN} ${TELNET_PORT}${NC}"
[[ "$ENABLE_SSH" == "y" ]]    && echo -e "  SSH:     ${CYAN}ssh -p ${SSH_PORT} ${DOMAIN}${NC}"

echo ""

echo -e "${BOLD}  Admin Login:${NC}"
echo -e "  Username:  ${CYAN}${ADMIN_USER}${NC}"
if [[ "${STATUS[python]:-}" != "ok" ]]; then
    echo -e "  Password:  ${DIM}(no account yet — it is made when the install finishes)${NC}"
elif $ADMIN_PRESERVED; then
    echo -e "  Password:  ${DIM}(unchanged — an existing account with this username was preserved)${NC}"
elif $ADMIN_PASS_GENERATED; then
    echo -e "  Password:  ${CYAN}${ADMIN_PASS}${NC}  ${YELLOW}(save this — it won't be shown again!)${NC}"
else
    echo -e "  Password:  ${DIM}(the password you entered)${NC}"
fi

echo ""
echo -e "${BOLD}  File Locations:${NC}"
echo -e "  Install dir:    ${DIM}${INSTALL_DIR}${NC}"
echo -e "  Configuration:  ${DIM}${INSTALL_DIR}/.env${NC}"
echo -e "  Database:       ${DIM}${INSTALL_DIR}/data/anetbbs.db${NC}"
echo -e "  Logs:           ${DIM}${INSTALL_DIR}/logs/${NC}"

echo ""
echo -e "${BOLD}  Useful Commands:${NC}"
echo -e "  ${DIM}sudo systemctl status anetbbs-web anetbbs anetbbs-mrc-bridge${NC}"
echo -e "  ${DIM}sudo journalctl -u anetbbs-web -f${NC}"
echo -e "  ${DIM}sudo bash ${INSTALL_DIR}/install.sh --uninstall${NC}"

echo ""
# Without its Python environment nothing runs, and no sysop account was
# made: say so plainly instead of "ready".
if [[ "${STATUS[python]:-}" != "ok" ]]; then
    echo -e "${RED}${BOLD}  The install did not finish: the Python environment failed (see above).${NC}"
    echo -e "${RED}${BOLD}  Fix the cause, then run install.sh again.${NC}"
    echo ""
    exit 1
fi
if [[ "${STATUS[web_health]:-}" == "fail" ]]; then
    echo -e "${YELLOW}  The web server had not answered yet. On a slow machine it can take a${NC}"
    echo -e "${YELLOW}  while: check  sudo systemctl status anetbbs-web  in a minute.${NC}"
    echo ""
fi
echo -e "${GREEN}${BOLD}  Your BBS is ready! Log in to the web admin panel to configure${NC}"
echo -e "${GREEN}${BOLD}  message boards, games, echomail, themes, and more.${NC}"
echo ""
