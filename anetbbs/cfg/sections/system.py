"""System / Network Settings section (anetbbs-cfg).

Unlike the other sections, this isn't DB-backed -- it's a grouped editor
over the .env file at anetbbs.config.BASE_DIR / '.env' (the same path
anetbbs/config.py already loads via load_dotenv). Groups mirror
.env.example's own `#` comment headers.

The parse/round-trip functions (load_env_lines/env_dict/apply_updates/
render_lines/write_env) are plain, curses-free, and unit-tested directly
in tests/test_cfg_env_editor.py -- a no-op load+render must reproduce the
original file byte-for-byte, since editing one group must never disturb
comments or unrelated keys elsewhere in the file.

This tool only edits config -- it does not restart any service. Most of
these settings are read once at process start, same as SCFG/mystic -cfg:
edit here, then restart the relevant systemd unit(s) yourself.
"""
import re

from anetbbs.cfg import ui
from anetbbs.config import BASE_DIR

ENV_PATH = BASE_DIR / ".env"

_KV_RE = re.compile(r"^([A-Za-z_][A-Za-z0-9_]*)=(.*)$")

# A field's "default" is what its reader uses when the key is not in .env
# (shown in the form only; the 0.0.0.0 ones are the services' existing
# listen defaults, not a new bind).
GROUPS = [
    {"key": "ports", "label": "Server Ports", "fields": [
        {"key": "TELNET_ENABLED", "label": "Telnet Enabled", "kind": "bool"},
        {"key": "TELNET_HOST", "label": "Telnet Host", "kind": "text"},
        {"key": "TELNET_PORT", "label": "Telnet Port", "kind": "int"},
        {"key": "SSH_ENABLED", "label": "SSH Enabled", "kind": "bool"},
        {"key": "SSH_HOST", "label": "SSH Host", "kind": "text"},
        {"key": "SSH_PORT", "label": "SSH Port", "kind": "int"},
        {"key": "RLOGIN_ENABLED", "label": "rlogin Enabled (insecure)", "kind": "bool"},
        {"key": "RLOGIN_HOST", "label": "rlogin Host", "kind": "text"},
        {"key": "RLOGIN_PORT", "label": "rlogin Port", "kind": "int"},
        {"key": "PETSCII40_ENABLED", "label": "PETSCII 40-col Enabled", "kind": "bool"},
        {"key": "PETSCII40_PORT", "label": "PETSCII 40-col Port", "kind": "int"},
        {"key": "PETSCII80_ENABLED", "label": "PETSCII 80-col Enabled", "kind": "bool"},
        {"key": "PETSCII80_PORT", "label": "PETSCII 80-col Port", "kind": "int"},
        {"key": "WEB_BIND", "label": "Web Bind Address", "kind": "text", "default": "0.0.0.0"},  # nosec B104
        {"key": "WEB_PORT", "label": "Web Port", "kind": "int"},
        {"key": "FINGER_LISTEN_HOST", "label": "Finger Host", "kind": "text"},
        {"key": "FINGER_LISTEN_PORT", "label": "Finger Port", "kind": "int"},
    ]},
    {"key": "app", "label": "Application Settings", "fields": [
        {"key": "BBS_NAME", "label": "BBS Name", "kind": "text"},
        {"key": "BBS_DESCRIPTION", "label": "BBS Description", "kind": "text"},
        {"key": "BBS_DOMAIN", "label": "Public Domain", "kind": "text"},
        {"key": "BBS_PUBLIC_HOST", "label": "Public Hostname Override", "kind": "text"},
        {"key": "SYSOP_NAME", "label": "Sysop Name", "kind": "text"},
        # Real gap found live (2026-09-01): this field was labeled
        # "Sysop Email" but actually writes BBS_EMAIL, a completely
        # different, unrelated variable -- door_runner.py overwrites it
        # per-session with whichever PLAYER's own email is running a
        # door (games/synchronet_compat.py, games/mystic_compat.py
        # read it back as "the current user's email" for legacy door
        # compat), so a static value set here only matters as a
        # fallback before any door session ever runs. SYSOP_EMAIL (the
        # actual sysop notification address -- federation join-request
        # alerts, registry self-registration contact info) was only
        # ever exposed in the web setup wizard's Federation section,
        # framed entirely around registering WITH someone else's hub --
        # invisible to a sysop who already IS the hub and has no reason
        # to go near that section, even though the same field also
        # controls where their own incoming join-request notifications
        # land. Relabeled BBS_EMAIL accurately and added a real,
        # clearly-labeled SYSOP_EMAIL field here so a hub admin can set
        # it without hand-editing .env or stumbling into the wizard.
        {"key": "BBS_EMAIL", "label": "Door Contact Email (per-play fallback)", "kind": "text"},
        {"key": "SYSOP_EMAIL", "label": "Sysop Notification Email", "kind": "text"},
        {"key": "BBS_LOCATION", "label": "Location", "kind": "text"},
        {"key": "BBS_NODES", "label": "Concurrent Nodes (1-100)", "kind": "int"},
        {"key": "TERMINAL_WORKERS", "label": "Terminal Worker Processes (1, 2-16 or auto)", "kind": "choice",
         "choices": ["1", "2", "3", "4", "6", "8", "auto"], "default": "1"},
        {"key": "IDLE_TIMEOUT_SECONDS", "label": "Idle Kick (seconds, 0=never)", "kind": "int"},
        {"key": "AFK_WARNING_SECONDS", "label": "AFK Warning (seconds, 0=off)", "kind": "int"},
        {"key": "BOT_GATE_TIMEOUT", "label": "Bot-Gate Timeout (seconds, pre-login challenge)", "kind": "int", "default": 30},
        {"key": "PERSONAL_PAGES_ENABLED", "label": "Personal Web Pages Enabled", "kind": "bool"},
        {"key": "PUBLIC_WATCH_ENABLED", "label": "Public \"Watch It Live\" Page Enabled", "kind": "bool"},
        {"key": "SOCIAL_POSTING_ENABLED", "label": "Auto-Social-Posting Queue Enabled", "kind": "bool"},
        {"key": "BLOCKED_COUNTRIES", "label": "Blocked Countries (comma-separated ISO codes, blank=off)", "kind": "text"},
    ]},
    {"key": "logging", "label": "Logging", "fields": [
        {"key": "LOG_LEVEL", "label": "Log Level", "kind": "choice",
         "choices": ["DEBUG", "INFO", "WARNING", "ERROR"]},
    ]},
    {"key": "binkp", "label": "BinkP (FidoNet Mailer)", "fields": [
        {"key": "BINKP_LISTEN_HOST", "label": "Listen Host", "kind": "text", "default": "0.0.0.0"},  # nosec B104
        {"key": "BINKP_LISTEN_PORT", "label": "Listen Port", "kind": "int", "default": 24554},
        {"key": "BINKP_OUR_ADDRESS", "label": "Our Primary AKA", "kind": "text"},
        {"key": "BINKP_SYSTEM_NAME", "label": "System Name", "kind": "text", "default": "ANetBBS"},
    ]},
    {"key": "msp", "label": "MSP / Finger (Inter-BBS Presence)", "fields": [
        {"key": "MSP_ENABLED", "label": "MSP Enabled (needs CAP_NET_BIND_SERVICE for port 18)", "kind": "bool"},
        {"key": "MSP_PORT", "label": "MSP Port", "kind": "int"},
    ]},
    {"key": "registry", "label": "Federation Registry (BBS directory)", "fields": [
        {"key": "REGISTRY_SELF_REGISTER", "label": "List this BBS with the directory hub", "kind": "bool"},
        {"key": "REGISTRY_URL", "label": "Directory hub URL", "kind": "text"},
        {"key": "REGISTRY_MODE_ENABLED", "label": "This BBS IS the directory hub", "kind": "bool"},
        {"key": "REGISTRY_HEARTBEAT_STALE_HOURS", "label": "Hub: heartbeat stale after (hours)", "kind": "int"},
        {"key": "REGISTRY_PROBE_INTERVAL_SEC", "label": "Hub: probe every (seconds)", "kind": "int"},
        {"key": "REGISTRY_PROBE_FAILURE_THRESHOLD", "label": "Hub: delist after N failed probes", "kind": "int"},
    ]},
    {"key": "social", "label": "Social Posting (Bluesky / Mastodon)", "fields": [
        {"key": "BLUESKY_HANDLE", "label": "Bluesky handle", "kind": "text"},
        {"key": "BLUESKY_APP_PASSWORD", "label": "Bluesky app password", "kind": "text"},
        {"key": "MASTODON_INSTANCE_URL", "label": "Mastodon instance URL", "kind": "text"},
        {"key": "MASTODON_ACCESS_TOKEN", "label": "Mastodon access token", "kind": "text"},
    ]},
    {"key": "mail", "label": "Internet Mail (SMTP receiver)", "fields": [
        {"key": "SMTP_LISTEN_HOST", "label": "Listen Host", "kind": "text"},
        {"key": "SMTP_LISTEN_PORT", "label": "Listen Port (needs CAP_NET_BIND_SERVICE for port 25)", "kind": "int"},
        {"key": "SMTP_MAX_CONNECTIONS", "label": "Max Concurrent Connections", "kind": "int"},
        {"key": "SMTP_DNSBL_ZONES", "label": "DNSBL Zones (comma-separated, blank=off)", "kind": "text"},
    ]},
    {"key": "mrc", "label": "MRC Bridge (Inter-BBS Chat)", "fields": [
        {"key": "MRC_BRIDGE_HOST", "label": "MRC Bridge Host", "kind": "text"},
        {"key": "MRC_BRIDGE_PORT", "label": "MRC Bridge Port", "kind": "int"},
        {"key": "MRC_BRIDGE_WS_PATH", "label": "MRC Bridge WS Path", "kind": "text"},
    ]},
    {"key": "files", "label": "Files / FTP", "fields": [
        {"key": "FTP_ENABLED", "label": "FTP Enabled", "kind": "bool"},
        {"key": "FTP_HOST", "label": "FTP Host", "kind": "text"},
        {"key": "FTP_PORT", "label": "FTP Port", "kind": "int"},
        {"key": "FTP_ANON_ENABLED", "label": "Anonymous FTP", "kind": "bool"},
        {"key": "FTP_PASV_PORTS", "label": "Passive Port Range", "kind": "text"},
        {"key": "FTP_TLS_CERTFILE", "label": "FTP TLS Cert Path (blank=plain FTP)", "kind": "text"},
        {"key": "FTP_TLS_KEYFILE", "label": "FTP TLS Key Path (blank=plain FTP)", "kind": "text"},
        {"key": "FTP_ROOT_DIR", "label": "FTP Root Dir", "kind": "text"},
        {"key": "FTP_BANNER", "label": "FTP Banner", "kind": "text"},
        {"key": "RATIO_MIN", "label": "Min upload:download ratio (0.05 = 5%, 0 = off)", "kind": "text"},
        {"key": "FILE_MOD_QUEUE_ENABLED", "label": "Upload Moderation Queue (quarantine pending approval)", "kind": "bool"},
        {"key": "CLAMSCAN_PATH", "label": "ClamAV clamscan Path", "kind": "text"},
        {"key": "CLAMSCAN_TIMEOUT", "label": "ClamAV Scan Timeout (seconds per file)", "kind": "int"},
    ]},
    {"key": "games", "label": "Games", "fields": [
        {"key": "GAMES_ENABLED", "label": "Games Enabled", "kind": "bool"},
        {"key": "GAMES_MAX_NODES", "label": "Max Concurrent Game Nodes", "kind": "int"},
        {"key": "GAMES_SESSION_TIMEOUT", "label": "Session Timeout (seconds)", "kind": "int"},
        {"key": "DOSBOX_PATH", "label": "DOSBox Path", "kind": "text"},
        {"key": "DOSEMU_PATH", "label": "DOSEMU Path", "kind": "text"},
        {"key": "NODEJS_PATH", "label": "Node.js Path", "kind": "text"},
        {"key": "MYSTIC_PYTHON_PATH", "label": "Mystic Python Interpreter", "kind": "text"},
        {"key": "MYSTIC_BBS_PATH", "label": "Mystic BBS Runtime Path", "kind": "text"},
        {"key": "CASINO_BLACKJACK_START", "label": "Casino Blackjack Weekly Start Balance", "kind": "int", "default": 500},
        {"key": "CASINO_SLOTS_START", "label": "Casino Slots Weekly Start Balance", "kind": "int", "default": 200},
        {"key": "CASINO_VIDEOPOKER_START", "label": "Casino Video Poker Weekly Start Balance", "kind": "int", "default": 200},
        {"key": "CASINO_HOLDEM_START", "label": "Casino Hold'em Weekly Start Balance", "kind": "int", "default": 1000},
    ]},
    {"key": "echomail", "label": "Echomail", "fields": [
        {"key": "ECHOMAIL_ENABLED", "label": "Echomail Enabled", "kind": "bool"},
        {"key": "ECHOMAIL_POLL_ENABLED", "label": "Auto-Poll Enabled", "kind": "bool"},
        {"key": "ECHOMAIL_ORIGIN_LINE", "label": "Origin Line", "kind": "text"},
        {"key": "ECHOMAIL_TEAR_LINE", "label": "Tear Line", "kind": "text"},
        {"key": "QWK_HUB_ID", "label": "QWK Hub ID (short, e.g. ANET, max 8 chars)", "kind": "text"},
        {"key": "QWK_HUB_NAME", "label": "QWK Hub Network Name", "kind": "text"},
    ]},
    {"key": "nuv", "label": "New User Verification", "fields": [
        {"key": "NUV_ENABLED", "label": "NUV Enabled", "kind": "bool"},
    ]},
    {"key": "wiki", "label": "Wiki Edit Gate", "fields": [
        {"key": "WIKI_MIN_POSTS", "label": "Minimum Post Count to Edit (0=no gate)", "kind": "int"},
        {"key": "WIKI_MIN_DAYS", "label": "Minimum Account Age to Edit, days (0=no gate)", "kind": "int"},
    ]},
]

_DEFAULTS = {"bool": False, "int": 0, "text": "", "choice": ""}


def load_env_lines(path=None):
    """Returns an ordered list of tuples describing every line in the
    file: ('kv', KEY, value) for a KEY=value line, or ('raw', text) for
    anything else (comments, blanks). Missing file -> empty list."""
    path = path or ENV_PATH
    if not path.exists():
        return []
    lines = []
    with open(path, "r", encoding="utf-8") as fh:
        for raw in fh.read().split("\n"):
            m = _KV_RE.match(raw)
            if m:
                lines.append(("kv", m.group(1), m.group(2)))
            else:
                lines.append(("raw", raw))
    # split("\n") on a trailing-newline file produces one extra '' entry
    if lines and lines[-1] == ("raw", ""):
        lines.pop()
    return lines


def env_dict(lines):
    return {key: val for item in lines if item[0] == "kv" for _, key, val in [item]}


def apply_updates(lines, updates):
    """Returns a NEW lines list with `updates` (dict key->str) applied in
    place where the key already exists; unknown keys are appended at the
    end. Does not mutate the input list."""
    lines = list(lines)
    seen = set()
    out = []
    for item in lines:
        if item[0] == "kv" and item[1] in updates:
            out.append(("kv", item[1], updates[item[1]]))
            seen.add(item[1])
        else:
            out.append(item)
    for k, v in updates.items():
        if k not in seen:
            out.append(("kv", k, v))
    return out


def render_lines(lines):
    out = [(f"{item[1]}={item[2]}" if item[0] == "kv" else item[1]) for item in lines]
    return ("\n".join(out) + "\n") if out else ""


def write_env(lines, path=None):
    """Atomic, owner-only .env write (audit N-11): a crash mid-write can't
    truncate the file, and a newly created one is never umask-readable."""
    import os
    path = path or ENV_PATH
    for item in lines:
        if item[0] == "kv" and any(c in str(item[2]) for c in ("\r", "\n", "\x00")):
            raise ValueError(f"invalid characters in value for {item[1]}")
    tmp = str(path) + ".tmp"
    try:
        os.unlink(tmp)
    except FileNotFoundError:
        pass
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    with open(fd, "w", encoding="utf-8") as f:
        f.write(render_lines(lines))
    os.replace(tmp, path)


def _to_form_value(kind, raw):
    if raw is None:
        return _DEFAULTS.get(kind, "")
    if kind == "bool":
        return raw.strip().lower() == "true"
    if kind == "int":
        try:
            return int(raw)
        except ValueError:
            return _DEFAULTS["int"]
    return raw


def _to_env_value(kind, value):
    if kind == "bool":
        return "true" if value else "false"
    return str(value)


def _config_default(key):
    """config.py's effective value for a key, as .env text; None if unknown."""
    try:
        from flask import current_app
        v = current_app.config.get(key)
    except RuntimeError:
        return None
    if v is None:
        return None
    if isinstance(v, bool):
        return "true" if v else "false"
    return str(v)


def _edit_group(stdscr, group):
    lines = load_env_lines()
    current = env_dict(lines)
    fields = []
    values = {}
    for f in group["fields"]:
        form_field = {"key": f["key"], "label": f["label"], "kind": f["kind"]}
        if f["kind"] == "choice":
            form_field["choices"] = f["choices"]
        fields.append(form_field)
        raw = current.get(f["key"])
        if raw is None:
            # Not in .env: show the value the BBS actually uses (config.py's
            # default, or the reader's own default listed in the field).
            raw = _config_default(f["key"])
            if raw is None and "default" in f:
                raw = str(f["default"])
        values[f["key"]] = _to_form_value(f["kind"], raw)

    data = ui.run_form(stdscr, group["label"], fields, values)
    if data is None:
        return

    kind_by_key = {f["key"]: f["kind"] for f in group["fields"]}
    # Only keys already in .env, or ones the sysop changed. A key left out
    # of .env keeps its reader's own default; writing back the shown value
    # used to replace it with 0, false or blank (BINKP_LISTEN_PORT=0, or a
    # blank that os.environ.get(key, default) returns instead of default).
    updates = {k: _to_env_value(kind_by_key[k], v) for k, v in data.items()
               if k in current or v != values[k]}
    note = ""
    if _casino_change_breaks_sharing(current, updates):
        # Same rule as the web settings page: scores are only comparable
        # across BBSes while everyone uses the standard casino balances.
        updates["GAMES_INTERBBS_ENABLED"] = "false"
        note = ("\nInterBBS score sharing was turned off: it needs the standard "
                "casino starting balances.")
    write_env(apply_updates(lines, updates))
    ui.show_message(
        stdscr,
        "Saved to .env.\nRestart the affected service(s) to apply "
        "(e.g. systemctl restart anetbbs-web anetbbs-telnet ...)." + note,
    )


def _casino_change_breaks_sharing(current_env, updates):
    from anetbbs.core.games_ops import casino_change_breaks_sharing
    try:
        from flask import current_app
        config = dict(current_app.config)
    except RuntimeError:
        config = {}
    if "GAMES_INTERBBS_ENABLED" in current_env:
        config["GAMES_INTERBBS_ENABLED"] = current_env["GAMES_INTERBBS_ENABLED"].strip().lower() == "true"
    return casino_change_breaks_sharing(config, current_env, updates)


def run(stdscr):
    items = [(g["key"], g["label"]) for g in GROUPS]
    while True:
        choice = ui.run_menu(stdscr, "System / Network Settings", items)
        if choice is None:
            return
        group = next(g for g in GROUPS if g["key"] == choice)
        _edit_group(stdscr, group)
