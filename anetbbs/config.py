# anetbbs/config.py
"""
Configuration management for ANetBBS
Supports different environments (development, production)
"""
import os
import sys
from datetime import timedelta
from pathlib import Path
from dotenv import load_dotenv

from anetbbs.web_terminal_policy import web_terminal_mode

# Where this system's package manager puts programs such as node and
# dosbox, for the defaults below (the installers write the real paths
# to .env): Homebrew on Apple Silicon, pkg on FreeBSD, the distro on Linux.
if sys.platform == 'darwin':
    _PKG_BIN = '/opt/homebrew/bin'
elif sys.platform.startswith('freebsd'):
    _PKG_BIN = '/usr/local/bin'
else:
    _PKG_BIN = '/usr/bin'

# Base directory
BASE_DIR = Path(__file__).parent.parent

# Systemd services load .env via EnvironmentFile=, so os.environ is already
# correct when running as a real service -- load_dotenv()'s default
# override=False means it never clobbers those. But nothing in this
# codebase ever called load_dotenv() anywhere, so any script run manually
# (a one-shot tools/*.py maintenance script, a bare `python -m ...`, a
# plain interactive shell) never saw .env at all and silently fell back to
# DevelopmentConfig's anetbbs_dev.db instead of the real anetbbs.db --
# live-caught running tools/dedupe_qwk_messages.py by hand, which reported
# "nothing to clean up" against an empty database while the real one had
# hundreds of duplicate rows, no error or warning either way.
load_dotenv(BASE_DIR / '.env')


def _default_echomail_origin():
    """Build a sensible default ECHOMAIL_ORIGIN_LINE: hostname (or BBS
    name, if no public domain is configured) plus a list of how to
    actually reach it -- matches the common FTN sysop convention (e.g.
    "JoesBBS.Com, Telnet:23 SSH:22 HTTP:80") so a peer reading the
    message knows how to connect, not just what the BBS is called.
    Reads raw env vars directly (mirrors every other default in this
    module) since this runs at class-body/import time, before a Flask
    app context exists. The FTN address itself is NOT included here --
    it gets appended separately, per network, at packet-build time (see
    anetbbs/echomail/binkp.py's _build_ftn_packet), since a multi-hub-
    identity install may have a different address per network."""
    host = os.environ.get('BBS_DOMAIN', '').strip() or os.environ.get('BBS_NAME', 'ANetBBS')
    ways = []
    if os.environ.get('TELNET_ENABLED', 'true').lower() == 'true':
        ways.append(f"Telnet:{os.environ.get('TELNET_PORT', '2233')}")
    if os.environ.get('SSH_ENABLED', 'true').lower() == 'true':
        ways.append(f"SSH:{os.environ.get('SSH_PORT', '2234')}")
    ways.append(f"HTTP:{os.environ.get('WEB_PORT', '5000')}")
    return f"{host}, {' '.join(ways)}"



def _env_int(name, default):
    """Integer setting from the environment; a missing or malformed value
    falls back to the default instead of failing at import."""
    try:
        return int(os.environ.get(name, '').strip() or default)
    except ValueError:
        return default

class Config:
    """Base configuration"""

    # Opt-in process shutdown policy, read once with the other startup settings.
    ANETBBS_GRACEFUL_SHUTDOWN = os.environ.get(
        'ANETBBS_GRACEFUL_SHUTDOWN', 'false').lower() in ('1', 'true', 'yes')
    
    # Security
    SECRET_KEY = os.environ.get('SECRET_KEY') or 'dev-secret-key-change-in-production'

    # Real gap found in a security/performance audit: no app-wide
    # request-body size cap existed anywhere, so Werkzeug would buffer
    # an arbitrarily large upload before ANY application code (including
    # this file's own per-route UPLOAD_MAX_SIZE checks below) ever got a
    # chance to reject it -- a disk/memory-exhaustion DoS reachable by
    # any authenticated user via any file-upload endpoint, worse on an
    # install running gunicorn directly (no reverse proxy) rather than
    # behind the reference nginx config, which already caps this at the
    # HTTP layer (deploy/anetbbs-nginx.conf.template's own
    # `client_max_body_size 110m`). Matches that same 110MB figure here
    # so the two layers agree, with a little headroom over
    # UPLOAD_MAX_SIZE below for multipart-form overhead (boundaries,
    # other form fields) around the actual file content.
    MAX_CONTENT_LENGTH = 110 * 1024 * 1024

    # Real gap found in a security/performance audit (follow-up to the
    # MAX_CONTENT_LENGTH fix above): Werkzeug 2.3+ enforces a SEPARATE,
    # smaller cap of its own -- max_form_memory_size, default 500,000
    # bytes -- on how much of a form-encoded request body it buffers
    # as regular (non-file) fields, independent of MAX_CONTENT_LENGTH.
    # Left at its default, an oversized non-file form field (e.g. a
    # wiki page body over ~500KB, see web/wiki.py's own
    # _WIKI_BODY_MAX_CHARS check) got rejected with an opaque, generic
    # Werkzeug 413 page BEFORE any application code -- including that
    # deliberate, user-friendly validation with its own clear error
    # message -- ever ran. Raised well above every real non-file form
    # field this app has (the largest being the wiki body cap) while
    # staying far below MAX_CONTENT_LENGTH, which still governs actual
    # file uploads.
    MAX_FORM_MEMORY_SIZE = 2 * 1024 * 1024

    # Database
    SQLALCHEMY_TRACK_MODIFICATIONS = False
    SQLALCHEMY_ECHO = False
    # Paired with models.py's WAL-mode PRAGMA hook: a 15s busy timeout so
    # concurrent writers (multiple processes/containers sharing one
    # SQLite file) retry instead of immediately raising "database is
    # locked" under brief write contention.
    SQLALCHEMY_ENGINE_OPTIONS = {'connect_args': {'timeout': 15}}
    
    # Telnet Server
    TELNET_ENABLED = os.environ.get('TELNET_ENABLED', 'true').lower() == 'true'
    TELNET_HOST = os.environ.get('TELNET_HOST', '0.0.0.0')
    TELNET_PORT = int(os.environ.get('TELNET_PORT', '2233'))

    # Read at web-process startup. Blank preserves legacy enabled/disabled
    # installs when update.sh adds new keys from .env.example.
    WEB_TERMINAL_MODE = os.environ.get('WEB_TERMINAL_MODE', '').strip().lower()
    WEB_TERMINAL_ENABLED = web_terminal_mode(os.environ) != 'off'
    WEB_TERMINAL_LOCAL_HOST = os.environ.get('WEB_TERMINAL_LOCAL_HOST') or '127.0.0.1'
    WEB_TERMINAL_LOCAL_PORT = _env_int('WEB_TERMINAL_LOCAL_PORT', TELNET_PORT)

    # SSH Server
    SSH_ENABLED = os.environ.get('SSH_ENABLED', 'true').lower() == 'true'
    SSH_HOST = os.environ.get('SSH_HOST', '0.0.0.0')
    SSH_PORT = int(os.environ.get('SSH_PORT', '2234'))
    SSH_HOST_KEY_FILE = os.environ.get('SSH_HOST_KEY_FILE', 'data/ssh_host_key')

    # rlogin Server (inherently insecure — disabled by default)
    RLOGIN_ENABLED = os.environ.get('RLOGIN_ENABLED', 'false').lower() == 'true'
    RLOGIN_HOST = os.environ.get('RLOGIN_HOST', '0.0.0.0')
    RLOGIN_PORT = int(os.environ.get('RLOGIN_PORT', '513'))

    # PETSCII Servers (Commodore 64/128 terminal support, Phase 1 — core
    # BBS only, see docs/petscii or CHANGELOG) — one dedicated port per
    # screen width, same convention Synchronet uses. Disabled by default;
    # 4-digit ports (not Synchronet's 64/128) to dodge the bot/scanner
    # traffic low port numbers attract.
    PETSCII40_ENABLED = os.environ.get('PETSCII40_ENABLED', 'false').lower() == 'true'
    PETSCII40_HOST = os.environ.get('PETSCII40_HOST', '0.0.0.0')
    PETSCII40_PORT = int(os.environ.get('PETSCII40_PORT', '6400'))
    PETSCII80_ENABLED = os.environ.get('PETSCII80_ENABLED', 'false').lower() == 'true'
    PETSCII80_HOST = os.environ.get('PETSCII80_HOST', '0.0.0.0')
    PETSCII80_PORT = int(os.environ.get('PETSCII80_PORT', '6401'))

    # ANetBBS Enhanced Client -- a browser-based, mouse-driven, auto-
    # graphical client just for ANetBBS (Canvas + WebSocket). TEST
    # VERSION ONLY as of this flag's introduction: disabled by default,
    # not yet pushed/deployed -- see anetbbs/core/enhanced_server.py.
    # Purely additive, same opt-in convention as PETSCII above; every
    # existing client (telnet/SSH/rlogin/PETSCII/SyncTerm/NetRunner/
    # MagiTerm) is completely unaffected whether this is on or off.
    ENHANCED_ENABLED = os.environ.get('ENHANCED_ENABLED', 'false').lower() == 'true'
    ENHANCED_HOST = os.environ.get('ENHANCED_HOST', '0.0.0.0')
    ENHANCED_PORT = int(os.environ.get('ENHANCED_PORT', '6402'))

    # FTP Server — serves the file areas. Anonymous access is read-only and
    # limited to FileAreas with is_active=True AND is_sysop_only=False.
    # Authenticated users can upload to areas whose upload_permission lets
    # them. Per-area enforcement happens in the auth layer.
    FTP_ENABLED = os.environ.get('FTP_ENABLED', 'false').lower() == 'true'
    FTP_HOST = os.environ.get('FTP_HOST', '0.0.0.0')
    FTP_PORT = int(os.environ.get('FTP_PORT', '21'))
    FTP_ANON_ENABLED = os.environ.get('FTP_ANON_ENABLED', 'true').lower() == 'true'

    # Finger (RFC 1288) — its own standalone service, no enable flag since
    # it's always its own systemd unit/container. finger_server.py reads
    # these two env vars directly (not via this Config class), but they're
    # also exposed here so anything using app.config (health checks,
    # preflight validation) can see the actual configured port instead of
    # silently assuming the default.
    FINGER_LISTEN_HOST = os.environ.get('FINGER_LISTEN_HOST', '0.0.0.0')
    FINGER_LISTEN_PORT = int(os.environ.get('FINGER_LISTEN_PORT', '79'))

    # Internet Mail (SMTP, RFC 5321) inbound receiver — same "own
    # standalone service, no enable flag" shape as Finger above.
    # ANetBBS binds this port itself (no external MTA in front of it,
    # see docs/19-email.md) so smtp_server.py reads these two env vars
    # directly; also exposed here for health checks/preflight validation.
    # Whether the feature is actually turned ON is MailConfig.enabled
    # (a DB-row sysop toggle, live-editable without a restart) — these
    # two are just bind topology, read once at process start.
    SMTP_LISTEN_HOST = os.environ.get('SMTP_LISTEN_HOST', '0.0.0.0')
    SMTP_LISTEN_PORT = int(os.environ.get('SMTP_LISTEN_PORT', '25'))
    SMTP_MAX_CONNECTIONS = int(os.environ.get('SMTP_MAX_CONNECTIONS', '50'))
    # DNSBL zones queried on inbound connect, comma-separated (Synchronet's
    # mailsrvr.cpp dns_blacklisted() precedent) — fail-open on lookup
    # errors/timeouts, never block legitimate mail over a flaky DNSBL.
    SMTP_DNSBL_ZONES = os.environ.get('SMTP_DNSBL_ZONES', 'zen.spamhaus.org')

    # Optional TLS — reuses the same cert nginx is using. Set both paths to
    # enable FTPS (AUTH TLS) on the same port. Without these, only plain
    # FTP works.
    FTP_TLS_CERTFILE = os.environ.get('FTP_TLS_CERTFILE', '')
    FTP_TLS_KEYFILE = os.environ.get('FTP_TLS_KEYFILE', '')
    # Passive mode port range — needs to be opened on the firewall and
    # forwarded to this host if behind NAT. Tight default range keeps the
    # exposed surface small.
    FTP_PASV_PORTS = os.environ.get('FTP_PASV_PORTS', '40000-40050')
    # Where to assemble the virtual FTP tree (symlinks to each FileArea's
    # storage_path). Rebuilt on every server start.
    FTP_ROOT_DIR = os.environ.get('FTP_ROOT_DIR', 'data/ftp_root')
    # Banner shown on connect — replace at will.
    FTP_BANNER = os.environ.get('FTP_BANNER', 'ANetBBS FTP — file areas')

    # ANetBBS federation registry / ANotherNetwork QWK hub —
    #
    #   REGISTRY_MODE_ENABLED: this install itself IS the hub (bbs.a-net.fyi).
    #     Gates the federation directory (anetbbs.lst), the QWK/BinkP hub
    #     admin UI, and the QWK node "apply for a node" API — all of those
    #     only make sense on the one designated hub. Leave this false on
    #     every OTHER install. Easy to confuse with REGISTRY_SELF_REGISTER
    #     below (opposite meaning: "I am the hub" vs "register WITH the
    #     hub") — do not set both true on the same install.
    #   REGISTRY_URL: the hub's base URL. On a peer install, this is where
    #     your BBS sends its federation registration/heartbeat AND where
    #     the terminal "Apply for ANotherNetwork QWK node" wizard actually
    #     submits to (both point at the same physical hub). Defaults to
    #     the public ANetBBS hub; set blank to disable federation/QWK-
    #     node-apply entirely. Ignored on the install that has
    #     REGISTRY_MODE_ENABLED=true (that install IS what this points at).
    #   REGISTRY_SELF_REGISTER: if true, this (peer) BBS auto-registers
    #     itself against REGISTRY_URL on startup + heartbeats daily.
    REGISTRY_MODE_ENABLED = os.environ.get(
        'REGISTRY_MODE_ENABLED', 'false').lower() == 'true'
    REGISTRY_URL = os.environ.get(
        'REGISTRY_URL', 'https://bbs.a-net.fyi')
    # Where the updaters look for new releases first: this GitHub
    # repository's Releases (anetbbs/release_source.py), with the default
    # hub above as the fallback. Ignored when REGISTRY_URL names your own
    # server (that server is then the only source); blank turns GitHub off.
    UPDATE_GITHUB_REPO = os.environ.get('UPDATE_GITHUB_REPO', 'anetonline/ANetBBS')
    REGISTRY_SELF_REGISTER = os.environ.get(
        'REGISTRY_SELF_REGISTER', 'false').lower() == 'true'
    # How long an entry can go without a heartbeat before SYSTAT probes
    # start counting against it. The probe thread itself runs every
    # REGISTRY_PROBE_INTERVAL_SEC and drops `is_listed` to false after
    # REGISTRY_PROBE_FAILURE_THRESHOLD consecutive failures.
    #
    # Real gap found live (2026-09-01, Jerry): SYSTAT probing is plain
    # UDP with no retry within a single attempt -- one dropped packet
    # (ordinary packet loss, a peer's NAT/firewall quirk) counted as a
    # full failure, and the old defaults (3 failures x 1hr interval =
    # ~3 hours) delisted a genuinely-healthy peer fast enough that
    # transient network hiccups looked like real outages. probe.py's
    # own _probe_once() DOES re-list automatically on the next
    # successful probe -- but if a peer's UDP path is just unreliable
    # (not actually offline), it may never get a clean probe again,
    # needing the sysop to notice and manually re-approve/re-list.
    # Raised to ~3 days at the default 1hr interval (matches Jerry's
    # own "3 days or something" ask) and added a same-attempt retry in
    # probe.py to cut down on false failures from a single lost packet
    # in the first place. Also now editable from Admin -> Federation
    # Registry (web/admin.py's registry_probe_settings()) instead of
    # only via .env + a restart -- these were entirely env-var-only
    # before, which is what "make it configurable" was asking for.
    REGISTRY_HEARTBEAT_STALE_HOURS = int(os.environ.get(
        'REGISTRY_HEARTBEAT_STALE_HOURS', '72'))
    REGISTRY_PROBE_INTERVAL_SEC = int(os.environ.get(
        'REGISTRY_PROBE_INTERVAL_SEC', '3600'))
    REGISTRY_PROBE_FAILURE_THRESHOLD = int(os.environ.get(
        'REGISTRY_PROBE_FAILURE_THRESHOLD', '72'))
    REGISTRY_HEARTBEAT_INTERVAL_SEC = int(os.environ.get(
        'REGISTRY_HEARTBEAT_INTERVAL_SEC', '86400'))   # daily

    # Sysop / BBS metadata used by self-registration against the
    # federation hub. SYSOP_EMAIL is the contact_email that receives
    # the verify token; SYSOP_NAME + BBS_LOCATION show up in the
    # public anetbbs.lst entry.
    SYSOP_NAME = os.environ.get('SYSOP_NAME', '')
    SYSOP_EMAIL = os.environ.get('SYSOP_EMAIL', '')
    BBS_LOCATION = os.environ.get('BBS_LOCATION', '')
    
    # Web Server
    WEB_HOST = os.environ.get('WEB_HOST', '0.0.0.0')
    WEB_PORT = int(os.environ.get('WEB_PORT', '5000'))

    # Static asset caching -- real gap found in a security/performance
    # audit: Flask's own default (no SEND_FILE_MAX_AGE_DEFAULT set) sends
    # NO Cache-Control header at all on /static/* responses. The
    # documented "production" install topology fronts the app with
    # nginx, whose own reference template (deploy/anetbbs-nginx.conf.
    # template) already serves /static/ directly with a 1-day cache --
    # this is purely a fallback for a sysop running the Flask app's own
    # static serving directly (dev, or a non-nginx-fronted "behind"
    # install). Same 1-day lifetime and the same reasoning as the nginx
    # template's own comment: intentionally NOT a long-lived/immutable
    # cache, since asset filenames here carry no version hash -- a
    # sysop's browser must still be able to pick up new JS/CSS after an
    # upgrade with an ordinary hard refresh.
    SEND_FILE_MAX_AGE_DEFAULT = 86400

    # Session
    PERMANENT_SESSION_LIFETIME = 3600 * 24 * 7  # 7 days
    # Set SESSION_COOKIE_SECURE=true in .env only when serving over HTTPS.
    # Leaving it false (the default) lets HTTP-only installs work correctly;
    # the Secure flag makes browsers silently drop the session cookie on plain
    # HTTP connections, which breaks CSRF token delivery.
    SESSION_COOKIE_SECURE = os.environ.get('SESSION_COOKIE_SECURE', 'false').lower() == 'true'
    SESSION_COOKIE_HTTPONLY = True
    SESSION_COOKIE_SAMESITE = 'Lax'
    # Flask-Login's remember cookie gets the same protections (audit PP-1):
    # without an explicit SameSite, browsers that don't default to Lax
    # attach it to cross-site requests -- including requests made by a
    # sandboxed personal page.
    REMEMBER_COOKIE_SECURE = SESSION_COOKIE_SECURE
    REMEMBER_COOKIE_HTTPONLY = True
    REMEMBER_COOKIE_SAMESITE = 'Lax'
    # 30 days instead of Flask-Login's 365 (audit M-6).
    REMEMBER_COOKIE_DURATION = timedelta(days=int(os.environ.get('REMEMBER_COOKIE_DAYS', '30')))
    
    # Application
    BBS_NAME = os.environ.get('BBS_NAME', 'ANetBBS')
    BBS_DESCRIPTION = os.environ.get('BBS_DESCRIPTION', 'A Modern BBS System')
    # Public hostname/domain shown on the About page connect commands.
    # Defaults to whatever Host header the request carries.
    BBS_DOMAIN = os.environ.get('BBS_DOMAIN', '')
    # Trusted external origin for password recovery, never inferred from
    # Host/X-Forwarded-Host. Blank uses the configured BBS_DOMAIN over HTTPS.
    PUBLIC_BASE_URL = os.environ.get('PUBLIC_BASE_URL', '')
    # Personal web-pages toggle. When true, the app serves the contents
    # of {DATA_DIR}/personal_pages/ at the BBS root URL — e.g. dropping
    # a `photography/` folder makes it visible at /photography/ with
    # auto-index.html resolution.
    PERSONAL_PAGES_ENABLED = os.environ.get(
        'PERSONAL_PAGES_ENABLED', 'false').lower() == 'true'
    # Per-user limits (docs/10-personal-pages.md).
    PERSONAL_PAGES_MAX_FILES = _env_int('PERSONAL_PAGES_MAX_FILES', 100)
    PERSONAL_PAGES_MAX_BYTES = _env_int('PERSONAL_PAGES_MAX_BYTES', 10 * 1024 * 1024)
    # Public "Watch It Live" page (anetbbs/web/watch.py) — a no-login
    # activity ticker meant to be shared/embedded off-site. Off by
    # default: it's a real, deliberate broadening of who's-online
    # visibility from "logged-in BBS users only" to "anyone on the
    # internet," so a sysop has to opt in explicitly.
    PUBLIC_WATCH_ENABLED = os.environ.get(
        'PUBLIC_WATCH_ENABLED', 'false').lower() == 'true'
    # Auto-social-posting queue (anetbbs/features/social_queue.py,
    # web/social_admin.py) -- notable events (new high scores, BBS
    # milestones) get queued as a draft Bluesky/Mastodon post for a
    # sysop to review and approve; never posts on its own. Off by
    # default. Credentials are env-vars only, never DB-stored (unlike
    # Webhook.secret) -- this is one sysop-wide credential pair per
    # platform, not a per-row setting, and keeping it out of the
    # database means it never shows up in a DB export/backup. Leaving
    # either platform's credentials blank simply skips that platform at
    # post time -- a sysop can configure just one of the two.
    SOCIAL_POSTING_ENABLED = os.environ.get(
        'SOCIAL_POSTING_ENABLED', 'false').lower() == 'true'
    BLUESKY_HANDLE = os.environ.get('BLUESKY_HANDLE', '')
    BLUESKY_APP_PASSWORD = os.environ.get('BLUESKY_APP_PASSWORD', '')
    MASTODON_INSTANCE_URL = os.environ.get('MASTODON_INSTANCE_URL', '')
    MASTODON_ACCESS_TOKEN = os.environ.get('MASTODON_ACCESS_TOKEN', '')
    # New User Verification — when true, fresh registrations are marked
    # is_verified=False and have to wait for sysop approval before they
    # can log in. Like Mystic's NUV mode.
    NUV_ENABLED = os.environ.get('NUV_ENABLED', 'false').lower() == 'true'
    # File-area upload moderation queue — when true, a non-admin's
    # upload is quarantined pending sysop approval instead of
    # publishing immediately (anetbbs/web/file_areas.py). Real gap
    # found in a docs audit: docs/07-file-areas.md and
    # docs/11-spam-control.md both instructed sysops to set this in
    # .env, but nothing ever read it from Config -- only via
    # current_app.config.get(..., False) with no os.environ fallback,
    # so setting it in .env silently did nothing.
    FILE_MOD_QUEUE_ENABLED = os.environ.get(
        'FILE_MOD_QUEUE_ENABLED', 'false').lower() == 'true'
    # Public-facing /docs/ browser (anetbbs/web/docs.py) -- on by default
    # (unchanged existing behavior). Real gap reported live: the docs/
    # tree (sysop/developer-facing manuals, SECURITY.md, CHANGELOG.md)
    # had zero access control at all -- reachable by anyone, no login.
    # When false, /docs/ requires an admin account.
    DOCS_PUBLIC_ENABLED = os.environ.get(
        'DOCS_PUBLIC_ENABLED', 'true').lower() == 'true'
    # New-account registration gate. REGISTRATION_OPEN off refuses new
    # signups outright (existing accounts are unaffected).
    # REGISTRATION_INVITE_CODE, if set, must be supplied at signup --
    # same shape as Synchronet's own pre-shared-registration-password
    # convention. Blank code = no code required (default, unchanged
    # existing behavior).
    REGISTRATION_OPEN = os.environ.get(
        'REGISTRATION_OPEN', 'true').lower() == 'true'
    REGISTRATION_INVITE_CODE = os.environ.get('REGISTRATION_INVITE_CODE', '')
    REGISTRATION_REQUIRE_VERIFIED_EMAIL = os.environ.get(
        'REGISTRATION_REQUIRE_VERIFIED_EMAIL', 'false').lower() == 'true'
    # Who's Online IP address display (anetbbs/web/who.py) -- previously
    # a bare hardcoded "admins only" conditional with no config flag and
    # no regression test backing it (confirmed via git blame: it used to
    # show IPs to every logged-in user before a security pass added the
    # admin-only gate as a plain conditional, not a flag -- exactly the
    # shape of thing that silently regresses on a future refactor). Off
    # hides IPs from everyone, admins included, for a sysop under EU/
    # German privacy-law constraints who doesn't want IPs surfaced in
    # the UI at all. On (default) preserves current admin-only behavior.
    WHOS_ONLINE_SHOW_IP = os.environ.get(
        'WHOS_ONLINE_SHOW_IP', 'true').lower() == 'true'
    # Number of telnet/SSH/rlogin "nodes" (1-100). Each concurrent
    # terminal session occupies one node. Used by the multinode chat,
    # who's-online slot tracking, and admin capacity displays.
    BBS_NODES = max(1, min(100, int(os.environ.get('BBS_NODES', '8'))))
    # Idle disconnect for terminal menus (seconds). 0 = never idle out.
    # IRC/MRC are web features and unaffected.
    IDLE_TIMEOUT_SECONDS = int(os.environ.get('IDLE_TIMEOUT_SECONDS', '1800'))
    # ClamAV scan timeout (seconds) — how long anetbbs/features/virus_scan.py's
    # scan_path() waits for `clamscan` on one file before giving up. On
    # timeout scanning remains optional; a detected infection blocks upload.
    CLAMSCAN_TIMEOUT = int(os.environ.get('CLAMSCAN_TIMEOUT', '60'))

    # Data directory
    DATA_DIR = os.path.join(BASE_DIR, 'data')

    # Public Downloads — sysop drops release tarballs / utilities into
    # this directory and they auto-appear on /downloads/. Defaults to
    # {DATA_DIR}/releases. Created on first use if missing.
    DOWNLOADS_ENABLED = os.environ.get(
        'DOWNLOADS_ENABLED', 'true').lower() == 'true'
    DOWNLOADS_DIR = os.environ.get(
        'DOWNLOADS_DIR', os.path.join(BASE_DIR, 'data', 'releases'))
    # Filename whitelist — only matching files appear on the page. The
    # default covers every archive format BBS sysops ship + checksum
    # sidecars. Comma-separated extensions; case-insensitive.
    DOWNLOADS_EXTENSIONS = os.environ.get(
        'DOWNLOADS_EXTENSIONS',
        'tar.gz,tgz,zip,7z,bz2,xz,rar,iso,img,asc,sig,sha256,md5,txt,nfo,diz,exe')
    # Optional: also list this GitHub repository's recent releases
    # (owner/name, e.g. anetonline/ANetBBS) on /downloads/, with links to
    # GitHub's own downloads. Blank (the default) shows local files only.
    DOWNLOADS_GITHUB_REPO = os.environ.get('DOWNLOADS_GITHUB_REPO', '').strip()

    # File Bulletins — sysop drops .txt/.asc/.ans files into this directory
    # and they auto-appear (once enabled per-file at Admin -> Bulletins ->
    # Files) in the terminal's "File Bulletins" menu and/or as a logon/
    # logoff module, viewed through the same scrollable ANSI-aware reader
    # (ANView) used for messages. Also the natural drop point for door
    # games that write their own .ans scoreboard/news files. Same
    # auto-detect-a-drop-in-directory convention as DOWNLOADS_DIR above.
    FILE_BULLETINS_DIR = os.environ.get(
        'FILE_BULLETINS_DIR', os.path.join(BASE_DIR, 'data', 'text', 'bulletins'))

    # Web ANSI editor's file-browser (Open from disk / Save to disk),
    # separate from the DB-backed AnsiArt library -- real .ans files a
    # sysop can also reach directly on disk (or hand to another door/
    # tool). Defaults to the two places art commonly already lives in
    # this codebase's own conventions: {DATA_DIR}/text (matches
    # FILE_BULLETINS_DIR's sibling directory and general text-file
    # convention) and {DATA_DIR}/mods/txt (the sysop override tree,
    # docs/35-mods-directory.md). "label:path" pairs, semicolon-
    # separated, so a sysop can point it at an entirely different
    # directory too, or add a third one, without a code change.
    ANSI_EDITOR_BROWSE_DIRS = os.environ.get(
        'ANSI_EDITOR_BROWSE_DIRS',
        f"text:{os.path.join(BASE_DIR, 'data', 'text')};"
        f"mods/txt:{os.path.join(BASE_DIR, 'data', 'mods', 'txt')}")

    # Web ANSI editor's TheDraw (.TDF) font browser. Defaults to an
    # empty directory the editor's own "Download & Install Fonts"
    # button (see TDF_FONTS_PACK_URL below) populates on click -- a
    # sysop never needs to touch this setting for that path. Still
    # overridable to point at a font pack dropped in by hand, or an
    # existing ANetDRAW/Synchronet install's own tdfonts/ directory.
    TDF_FONTS_DIR = os.environ.get(
        'TDF_FONTS_DIR', os.path.join(BASE_DIR, 'data', 'tdf-fonts'))

    # Direct-download URL for a zipped font pack the editor's own
    # "Download & Install Fonts" button fetches into TDF_FONTS_DIR --
    # same reasoning as tools/download_jsdos.sh fetching the ~5MB
    # js-dos runtime from a CDN at use time rather than committing it
    # to git: a multi-MB binary font pack doesn't belong in ANetBBS's
    # own repo or release tarball. Points at a GitHub Release asset (a
    # plain HTTPS GET, no auth needed for a public release) rather
    # than a raw repo file, since Releases are the right place for a
    # large versioned binary blob. Defaults to the real public asset on
    # the upstream repo's own "addons" release so every stock install's
    # download button works out of the box; still overridable to a
    # private mirror or a self-hosted pack via the same env var.
    TDF_FONTS_PACK_URL = os.environ.get(
        'TDF_FONTS_PACK_URL',
        'https://github.com/anetonline/ANetBBS/releases/download/addons/tdf-fonts.zip')

    # Optional renderer; enabled separately via Admin -> Add-ons.
    LIGHTBAR_DOORS_ADDON_URL = os.environ.get(
        'LIGHTBAR_DOORS_ADDON_URL',
        'https://github.com/anetonline/ANetBBS/releases/download/addons/'
        'ANetBBS-LightbarDoors-addon-v1.0.0.tar.gz')

    # ANetBBS Console (tools/build_console_addon.sh). Version-less asset
    # name so this default never goes stale when the add-on is rebuilt.
    CONSOLE_ADDON_URL = os.environ.get(
        'CONSOLE_ADDON_URL',
        'https://github.com/anetonline/ANetBBS/releases/download/addons/'
        'ANetBBS-Console-addon.tar.gz')

    # Direct-download URL for the Enhanced Client add-on (see
    # tools/build_enhanced_client_addon.sh) -- Admin -> Add-ons installs
    # it under DATA_DIR/addons/enhanced_client. Installing doesn't
    # enable anything by itself: the listener needs its Add-ons switch
    # (or ENHANCED_ENABLED=true) and a restart.
    ENHANCED_CLIENT_ADDON_URL = os.environ.get(
        'ENHANCED_CLIENT_ADDON_URL',
        'https://github.com/anetonline/ANetBBS/releases/download/addons/'
        'ANetBBS-EnhancedClient-addon.tar.gz')

    # Security — country blocking via ip-api.com (free, no registration).
    # Comma-separated ISO 3166-1 alpha-2 codes to block (e.g. CN,RU,KP).
    # Leave blank to disable. Lookup results are cached in-memory for 1 hour.
    BLOCKED_COUNTRIES = os.environ.get('BLOCKED_COUNTRIES', '')

    # Real gap found in a full auth-security audit: web/auth.py's IP-ban,
    # country-block, and login-rate-limit auto-ban ALL trusted the
    # client-supplied X-Forwarded-For header unconditionally, with no
    # concept of whether the request actually came through a trusted
    # reverse proxy. Anyone connecting directly could spoof it to bypass
    # their own ban/country-block, or to make the auto-ban land on an
    # arbitrary victim IP instead of themselves. Off by default (fail
    # closed) -- a sysop running behind install.sh's own generated nginx
    # config (the documented, recommended deployment) sets this true so
    # the real visitor IP is used instead of nginx's own loopback
    # address; an install with Flask directly exposed to the internet
    # must leave this false, or an attacker's own spoofed header would
    # be trusted as gospel.
    TRUST_PROXY_HEADERS = os.environ.get(
        'TRUST_PROXY_HEADERS', 'false').lower() == 'true'

    # Wiki edit gate — minimum requirements to edit any wiki page.
    # Set both to 0 to disable the gate entirely.
    WIKI_MIN_POSTS = int(os.environ.get('WIKI_MIN_POSTS', '5'))
    WIKI_MIN_DAYS = int(os.environ.get('WIKI_MIN_DAYS', '3'))

    # Inter-BBS Instant Messaging (MSP / RFC 1312)
    # Real gap found in a full install/update re-verify audit: unlike
    # every sibling *_ENABLED flag in this file, these two were
    # hardcoded True -- install.sh's wizard writes MSP_ENABLED=false/
    # SYSTAT_ENABLED=false to .env whenever a sysop declines the
    # "privileged ports 18/11" prompt, and Admin -> Settings' own MSP
    # toggle writes the same, but neither ever took effect: both
    # listeners started on every boot regardless, and the live-override
    # in current_app.config only "worked" until the next restart, when
    # this hardcoded default silently won again.
    MSP_ENABLED = os.environ.get('MSP_ENABLED', 'true').lower() == 'true'
    MSP_BIND_HOST = '0.0.0.0'
    MSP_PORT = int(os.environ.get('MSP_PORT', '18'))
    # SYSTAT / ActiveUser UDP service (Synchronet IMSG companion)
    SYSTAT_ENABLED = os.environ.get('SYSTAT_ENABLED', 'true').lower() == 'true'
    SYSTAT_BIND_HOST = '0.0.0.0'
    SYSTAT_PORT = int(os.environ.get('SYSTAT_PORT', '11'))
    # Inter-BBS directory (sbbsimsg.lst from Vertrauen)
    SBBSIMSG_LIST_URL = 'ftp://vert.synchro.net/sbbsimsg.lst'
    SBBSIMSG_AUTO_REFRESH = True
    SBBSIMSG_REFRESH_SECONDS = 86400   # daily

    # Pre-login "Matrix" splash -- a connection-options banner shown
    # before the normal login prompt (terminal) / home page (web),
    # modeled on the classic dial-up BBS "press <DEL> to enter the
    # Matrix" chooser. Independent per surface, both off by default
    # like every other opt-in feature here. The terminal one supports a
    # sysop-droppable data/mods/text/matrix.ans (same convention as
    # welcome.ans/goodbye.ans, see core/session.py's _show_ansi_screen)
    # for fully custom art; a data/mods/core/login_menu.py or
    # web_landing.py override (see core/mods_override.py) still takes
    # priority over either toggle for a sysop who wants full custom
    # control flow, not just custom art.
    TERMINAL_MATRIX_ENABLED = os.environ.get('TERMINAL_MATRIX_ENABLED', 'false').lower() == 'true'
    WEB_MATRIX_ENABLED = os.environ.get('WEB_MATRIX_ENABLED', 'false').lower() == 'true'

    # File uploads
    FILE_UPLOADS_ENABLED = os.environ.get('FILE_UPLOADS_ENABLED', 'true').lower() == 'true'
    FILE_UPLOAD_MIN_ACCESS_LEVEL = int(os.environ.get('FILE_UPLOAD_MIN_ACCESS_LEVEL', '0'))
    UPLOAD_MAX_SIZE = 100 * 1024 * 1024  # 100MB
    AVATAR_MAX_SIZE = 2 * 1024 * 1024  # 2MB
    ALLOWED_EXTENSIONS = {
        # Images / docs
        'png', 'jpg', 'jpeg', 'gif', 'webp', 'pdf', 'txt', 'md',
        # Archives (BBS bread-and-butter)
        'zip', 'rar', '7z', 'tar', 'gz', 'tgz', 'bz2', 'tbz2', 'xz',
        'lzh', 'lha', 'arj', 'arc', 'cab',
        # Software / executables
        'exe', 'com', 'bat', 'cmd',
        # Source / data
        'iso', 'img', 'nfo', 'diz', 'csv', 'json', 'xml', 'log',
        # Audio / video
        'mp3', 'wav', 'ogg', 'flac', 'mp4', 'avi', 'mkv', 'mov',
        # Code
        'py', 'js', 'html', 'css', 'c', 'h', 'cpp', 'hpp', 'java',
    }
    AVATAR_EXTENSIONS = {'png', 'jpg', 'jpeg', 'gif', 'webp'}
    UPLOADS_DIR = os.path.join(DATA_DIR, 'uploads')
    AVATARS_DIR = os.path.join(DATA_DIR, 'avatars')
    NETWORK_JOIN_DIR = os.path.join(DATA_DIR, 'network_join')
    
    # Logging
    LOG_LEVEL = os.environ.get('LOG_LEVEL', 'INFO')
    LOG_FILE = os.path.join(BASE_DIR, 'bbs.log')
    
    # MRC Bridge Configuration
    # Written to .env by install.sh from the ENABLE_MRC prompt, but never
    # actually read anywhere in the Flask app until now -- the web Chat
    # dropdown and terminal Chat Systems menu showed "MRC Chat" unconditionally
    # regardless of this flag. Defaults to true so existing installs (whose
    # .env predates this being consumed) keep showing MRC exactly as before.
    MRC_BRIDGE_ENABLED = os.environ.get('MRC_BRIDGE_ENABLED', 'true').lower() == 'true'
    MRC_BRIDGE_HOST = os.environ.get('MRC_BRIDGE_HOST', 'localhost')
    MRC_BRIDGE_PORT = int(os.environ.get('MRC_BRIDGE_PORT', '8080'))
    MRC_BRIDGE_USE_SSL = os.environ.get('MRC_BRIDGE_USE_SSL', 'false').lower() == 'true'
    MRC_BRIDGE_WS_PATH = os.environ.get('MRC_BRIDGE_WS_PATH', '/mrcws')

    # Network-wide MRC stats widget (dashboard "MRC Stats" card) -- pulls
    # bbses/rooms/users/activity for the whole multi-relay-chat network
    # (not just this BBS's own sessions) from the public hub status
    # endpoint, the same figures umrc-client's own stats file shows
    # (see mrc/bridge/main.py's _parse_umrc_stats_reply docstring for
    # the same 4-field shape relayed from a hub STATS: reply). This is
    # independent of MRC_BRIDGE_ENABLED -- a sysop can show the network
    # widget even with the local chat bridge off, or vice versa.
    MRC_NETWORK_STATS_ENABLED = os.environ.get(
        'MRC_NETWORK_STATS_ENABLED', 'true').lower() == 'true'
    MRC_NETWORK_STATS_URL = os.environ.get(
        'MRC_NETWORK_STATS_URL', 'https://status-na-multi.relaychat.net/stats.json')
    MRC_NETWORK_STATS_CACHE_SECONDS = int(
        os.environ.get('MRC_NETWORK_STATS_CACHE_SECONDS', '30'))

    # Games Configuration
    GAMES_ENABLED = os.environ.get('GAMES_ENABLED', 'true').lower() == 'true'
    GAMES_DATA_DIR = os.path.join(DATA_DIR, 'games')
    GAMES_MAX_NODES = int(os.environ.get('GAMES_MAX_NODES', '10'))
    GAMES_SESSION_TIMEOUT = int(os.environ.get('GAMES_SESSION_TIMEOUT', '3600'))
    DOSBOX_PATH = os.environ.get('DOSBOX_PATH', _PKG_BIN + '/dosbox')
    DOSEMU_PATH = os.environ.get('DOSEMU_PATH', '/usr/bin/dosemu')
    NODEJS_PATH = os.environ.get('NODEJS_PATH', _PKG_BIN + '/node')
    MYSTIC_PYTHON_PATH = os.environ.get('MYSTIC_PYTHON_PATH', '')
    MYSTIC_BBS_PATH = os.environ.get('MYSTIC_BBS_PATH', '/usr/local/bin/mystic')

    # Echomail Configuration
    ECHOMAIL_ENABLED = os.environ.get('ECHOMAIL_ENABLED', 'true').lower() == 'true'
    ECHOMAIL_POLL_ENABLED = os.environ.get('ECHOMAIL_POLL_ENABLED', 'true').lower() == 'true'
    # Opt-in durable receipt for inbound listener raw .pkt files only.
    BINKP_DURABLE_ECHOMAIL = os.environ.get('BINKP_DURABLE_ECHOMAIL', 'false').lower() == 'true'
    ECHOMAIL_DATA_DIR = os.path.join(DATA_DIR, 'echomail')
    # Defaults to "<hostname>, Telnet:N SSH:N HTTP:N" (see
    # _default_echomail_origin above) rather than a generic ANetBBS-
    # branding string -- a fresh install's outbound echomail origin
    # lines should identify the sysop's own BBS and how to reach it,
    # not the software running it. (The FTN address gets appended
    # automatically per-network at packet-build time -- see
    # anetbbs/echomail/binkp.py's _build_ftn_packet -- so this value
    # should NOT include one itself.)
    ECHOMAIL_ORIGIN_LINE = os.environ.get('ECHOMAIL_ORIGIN_LINE', _default_echomail_origin())
    ECHOMAIL_TEAR_LINE = os.environ.get('ECHOMAIL_TEAR_LINE', '--- ANetBBS')

    # InterBBS Wall / Last Callers -- opt-in sharing of local Graffiti
    # Wall posts / recent-caller entries with other ANetBBS installs over
    # a dedicated echomail area (see anetbbs/echomail/interbbs_sync.py).
    # Scoped to ONE specific EchomailNetwork (picked in the admin UI, not
    # every active network this install happens to carry) -- relaying to
    # every configured network indiscriminately would silently create an
    # ANET_WALL area on an unrelated third-party FTN network too.
    WALL_INTERBBS_ENABLED = os.environ.get(
        'WALL_INTERBBS_ENABLED', 'false').lower() == 'true'
    WALL_INTERBBS_NETWORK_ID = os.environ.get('WALL_INTERBBS_NETWORK_ID') or None
    LASTCALLERS_INTERBBS_ENABLED = os.environ.get(
        'LASTCALLERS_INTERBBS_ENABLED', 'false').lower() == 'true'
    LASTCALLERS_INTERBBS_NETWORK_ID = os.environ.get('LASTCALLERS_INTERBBS_NETWORK_ID') or None
    # Hide sysop logins from the user-facing Last Callers displays (web
    # oneliners page, terminal Last Callers screen, terminal inline
    # "Last 10 Callers" block) -- a sysop who logs in several times a
    # day can otherwise flood the list with themselves instead of real
    # users. Off by default (unchanged behavior); does NOT affect the
    # admin audit view, which always shows everything.
    LASTCALLERS_HIDE_SYSOP = os.environ.get(
        'LASTCALLERS_HIDE_SYSOP', 'false').lower() == 'true'
    # How many rows the terminal Last Callers screen shows, sysop-configurable
    # (5/10/15/20/... in the admin UI) -- was a hardcoded 200, which made for
    # an unusably long list on a busy install.
    LASTCALLERS_DISPLAY_COUNT = int(os.environ.get('LASTCALLERS_DISPLAY_COUNT', 20))

    # InterBBS door-game score sharing -- opt-in relay of new personal-best
    # GameScore rows with other ANetBBS installs, same pattern as Wall/Last
    # Callers above (dedicated echomail area, one specific network only).
    GAMES_INTERBBS_ENABLED = os.environ.get(
        'GAMES_INTERBBS_ENABLED', 'false').lower() == 'true'
    GAMES_INTERBBS_NETWORK_ID = os.environ.get('GAMES_INTERBBS_NETWORK_ID') or None

    # fsxNet IBOL/IBLC -- real wire-format InterBBS Oneliners + Last
    # Callers (anetbbs/echomail/fsxnet_sync.py), speaking the actual
    # Synchronet mod protocol over fsxNet's shared FSX_DAT echo area --
    # NOT the same thing as WALL_INTERBBS_*/LASTCALLERS_INTERBBS_*
    # above, which is ANetBBS's own private node-to-node format. Two
    # independent enable flags since a sysop may want only one.
    FSXNET_IBOL_ENABLED = os.environ.get(
        'FSXNET_IBOL_ENABLED', 'false').lower() == 'true'
    FSXNET_IBLC_ENABLED = os.environ.get(
        'FSXNET_IBLC_ENABLED', 'false').lower() == 'true'
    FSXNET_NETWORK_ID = os.environ.get('FSXNET_NETWORK_ID') or None
    # Sysop-editable in case their own EchoArea.tag differs from the
    # usual convention -- mirrors iblc.ini's messageBase being user-set
    # rather than hardcoded.
    FSXNET_AREA_TAG = os.environ.get('FSXNET_AREA_TAG', 'FSX_DAT')
    # Blank falls back to BBS_NAME -- mirrors ibol.ini's systemName.
    FSXNET_SYSTEM_NAME = os.environ.get('FSXNET_SYSTEM_NAME', '')
    # Blank = standard telnet port 23 -- mirrors iblc.ini's telnetPort.
    FSXNET_TELNET_PORT = os.environ.get('FSXNET_TELNET_PORT', '')
    # Same reasoning as LASTCALLERS_HIDE_SYSOP above, scoped to this
    # feature -- matches iblc.js's own documented behavior of obeying
    # the same "Include Sysop in Statistics" rule.
    FSXNET_HIDE_SYSOP = os.environ.get(
        'FSXNET_HIDE_SYSOP', 'false').lower() == 'true'

    # DoorParty (dp.throwbackbbs.com) -- a shared multi-BBS door
    # network. Real setup confirmed directly from DoorParty's own
    # Mystic/Linux setup HOWTO (2026-10-20): a sysop runs a SEPARATE
    # local daemon, DoorParty Connector
    # (github.com/echicken/doorparty-connector), which holds the real
    # DoorParty SSH/RLogin credentials and does the actual upstream
    # connection -- ANetBBS itself never needs to know those. ANetBBS's
    # own job is an ORDINARY LOCAL rlogin connection (via the existing,
    # unmodified door_rlogin Game-row machinery) to
    # 127.0.0.1:DOORPARTY_LOCAL_PORT, with the client-user field shaped
    # "<DOORPARTY_BBS_TAG>@USER@" (tag as a literal PREFIX with no
    # separator, substituted via the existing @USER@ template token --
    # NOT ANetBBS's own separate rlogin_bbs_tag field, which joins with
    # a hyphen SUFFIX for a different target; DoorParty's connector
    # specifically expects the prefix-no-separator shape its own setup
    # docs show) and a password that's just a local shared secret the
    # sysop makes up (matching the connector's own Mystic example:
    # "/USER=[NEW]@USER@ /PASS=RANDOM_CHARS"). See
    # anetbbs/features/doorparty_import.py.
    DOORPARTY_LOCAL_PORT = os.environ.get('DOORPARTY_LOCAL_PORT', '')
    DOORPARTY_BBS_TAG = os.environ.get('DOORPARTY_BBS_TAG', '')
    DOORPARTY_SHARED_SECRET = os.environ.get('DOORPARTY_SHARED_SECRET', '')


class _EnvDatabaseURI:
    """Class-attribute descriptor: re-reads DATABASE_URL from the
    environment on every access instead of freezing it at class-
    definition (module-import) time.

    A plain `SQLALCHEMY_DATABASE_URI = os.environ.get('DATABASE_URL') or
    ...` class-body assignment is evaluated exactly once -- the first
    time this module is imported in a process. Any code that builds more
    than one app in the same process with a different DATABASE_URL per
    call (e.g. tests/msp_loopback_check.py, which simulates two separate
    BBS instances for a loopback test) silently gets the first call's
    database for every app built after the first -- confirmed live via a
    real reproduction: the second app's own SQLALCHEMY_DATABASE_URI
    stayed pointed at the first app's temp dir, and the second app's
    data dir never got a database file at all.

    A descriptor's __get__ runs on every class-level attribute access
    (both `ProductionConfig.SQLALCHEMY_DATABASE_URI` and the
    `getattr(cfg, ...)` pattern used by get_config() callers and Flask's
    own `config.from_object()`), so this re-reads the live environment
    every time rather than caching a stale value. A plain @property
    would NOT work here -- get_config() returns the class itself, never
    an instance, and property.__get__ only triggers through instance
    attribute access, not class attribute access.
    """
    def __init__(self, default_filename):
        self._default_filename = default_filename

    def __get__(self, obj, objtype=None):
        return os.environ.get('DATABASE_URL') or \
            f'sqlite:///{os.path.join(Config.DATA_DIR, self._default_filename)}'


class DevelopmentConfig(Config):
    """Development configuration"""
    DEBUG = True
    TESTING = False
    SQLALCHEMY_DATABASE_URI = _EnvDatabaseURI('anetbbs_dev.db')
    SQLALCHEMY_ECHO = False


class ProductionConfig(Config):
    """Production configuration"""
    DEBUG = False
    TESTING = False

    # Use PostgreSQL in production or fallback to SQLite
    SQLALCHEMY_DATABASE_URI = _EnvDatabaseURI('anetbbs.db')

    # SECRET_KEY validation happens at runtime, not import
    #@property
    #def SECRET_KEY(self):
        #key = os.environ.get('SECRET_KEY')
        #if not key:
            #raise ValueError("SECRET_KEY environment variable must be set in production")
        #return key


def _testing_runtime_dir():
    """Per-process scratch root for TestingConfig's runtime paths.

    The base Config points DATA_DIR/LOG_FILE (and everything derived from
    them) at the source tree, which is right for a real install but means
    a test run would write into a developer's checkout -- e.g. the
    first-admin bootstrap overwriting data/admin_password.txt. Tests get
    a throwaway directory instead (ANETBBS_TEST_RUNTIME_DIR overrides)."""
    import atexit
    import shutil
    import tempfile
    explicit = os.environ.get('ANETBBS_TEST_RUNTIME_DIR')
    if explicit:
        os.makedirs(explicit, exist_ok=True)
        return explicit
    path = tempfile.mkdtemp(prefix='anetbbs-test-runtime-')
    atexit.register(shutil.rmtree, path, True)
    return path


class TestingConfig(Config):
    """Testing configuration"""
    DEBUG = True
    TESTING = True
    SQLALCHEMY_DATABASE_URI = 'sqlite:///:memory:'
    WTF_CSRF_ENABLED = False
    # Join-form anti-spam (honeypot + minimum fill time) off by default
    # in tests, like CSRF; tests/test_network_join_spam.py turns it on.
    JOIN_FORM_SPAM_CHECKS = False
    PUBLIC_BASE_URL = 'http://localhost'
    # No GitHub release lookups from tests.
    UPDATE_GITHUB_REPO = ''

    # Runtime paths never point into the source tree under test (L-18).
    _RUNTIME_DIR = _testing_runtime_dir()
    # Code that derives "install root" (logs/, etc.) honours INSTALL_DIR
    # when set; tests point it at the scratch root too.
    INSTALL_DIR = _RUNTIME_DIR
    DATA_DIR = os.path.join(_RUNTIME_DIR, 'data')
    LOG_FILE = os.path.join(_RUNTIME_DIR, 'bbs.log')
    DOWNLOADS_DIR = os.path.join(DATA_DIR, 'releases')
    FILE_BULLETINS_DIR = os.path.join(DATA_DIR, 'text', 'bulletins')
    ANSI_EDITOR_BROWSE_DIRS = (
        f"text:{os.path.join(DATA_DIR, 'text')};"
        f"mods/txt:{os.path.join(DATA_DIR, 'mods', 'txt')}")
    TDF_FONTS_DIR = os.path.join(DATA_DIR, 'tdf-fonts')
    UPLOADS_DIR = os.path.join(DATA_DIR, 'uploads')
    AVATARS_DIR = os.path.join(DATA_DIR, 'avatars')
    NETWORK_JOIN_DIR = os.path.join(DATA_DIR, 'network_join')
    GAMES_DATA_DIR = os.path.join(DATA_DIR, 'games')
    ECHOMAIL_DATA_DIR = os.path.join(DATA_DIR, 'echomail')


# Configuration dictionary
config = {
    'development': DevelopmentConfig,
    'production': ProductionConfig,
    'testing': TestingConfig,
    'default': DevelopmentConfig
}


def get_config(env=None):
    """Get configuration for specified environment"""
    if env is None:
        env = os.environ.get('FLASK_ENV', 'development')
    return config.get(env, config['default'])
