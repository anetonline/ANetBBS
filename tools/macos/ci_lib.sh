# Helpers for the macOS install job in .github/workflows/macos.yml.
# Sourced by each step (bash -e). Every check fails loudly: bash -e
# ignores a failing "! command" and every command but the last of an
# && list, so none of those forms are used for checks.

: "${WEB_PORT:=5000}"

die() { echo "FAIL: $*"; exit 1; }

# wait_web [URL] -- the web service answers /healthz within a minute.
wait_web() {
    _url=${1:-http://127.0.0.1:$WEB_PORT/healthz}
    for _i in $(seq 1 30); do
        curl -fsS "$_url" >/dev/null 2>&1 && { echo "web ok: $_url"; return 0; }
        sleep 2
    done
    die "no answer from $_url"
}

# pid_of LABEL -- the running pid of a LaunchDaemon, empty if none.
pid_of() { launchctl print "system/$1" 2>/dev/null | awk '$1=="pid"{print $3}'; }

# running LABEL -- launchd reports the service running.
running() {
    launchctl print "system/$1" 2>/dev/null | grep -qE '^[[:space:]]*state = running' \
        || die "$1 is not running"
}

# not_running LABEL -- launchd has no such service (or it isn't running).
not_running() {
    if launchctl print "system/$1" 2>/dev/null | grep -qE '^[[:space:]]*state = running'; then
        die "$1 is running"
    fi
}

# refused CMD... -- sudo would not let the service account run CMD
# (-l only asks; it runs nothing).
refused() {
    if sudo -u _anetbbs sudo -n -l "$@" >/dev/null 2>&1; then
        die "sudo would let the service account run: $*"
    fi
}

# absent PATH... -- none of the paths exist.
absent() {
    for _p in "$@"; do
        if [ -e "$_p" ] || [ -L "$_p" ]; then die "still there: $_p"; fi
    done
}

# my_ip -- this Mac's own network address, for checks from "outside".
my_ip() {
    for _if in en0 en1 en2 en3 en4 en5 en6; do
        _a=$(ipconfig getifaddr "$_if" 2>/dev/null) && [ -n "$_a" ] && { echo "$_a"; return 0; }
    done
    ifconfig | awk '$1=="inet" && $2!="127.0.0.1"{print $2; exit}'
}
