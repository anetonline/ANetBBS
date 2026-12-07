# Full Install Guide

Tested on Debian 12 / Ubuntu 22.04+. Should work on any Linux with Python ≥3.10.

## 1. System dependencies

```bash
sudo apt update
sudo apt install -y python3 python3-venv python3-pip python3-dev \
                    build-essential libffi-dev git rsync curl \
                    openssh-client lrzsz
```

(`rsync`/`curl`/`openssh-client` are used by the update flow;
`lrzsz` provides X/Y/Zmodem for terminal file transfers.)

Optional, but unlock features:

```bash
# DOS doors via DOSBox (any of these — auto-detected)
sudo apt install -y dosbox-staging       # preferred
# or: sudo apt install -y dosbox-x
# or: sudo apt install -y dosbox

# Synchronet .js doors (full compatibility)
# Install Synchronet itself: see https://wiki.synchro.net/install:nix
# Set SBBSEXEC to the dir containing jsexec, or symlink jsexec into PATH.

# Node.js fallback for Synchronet doors when jsexec is unavailable
sudo apt install -y nodejs

# Clamav for upload virus scanning
sudo apt install -y clamav clamav-daemon
sudo systemctl enable --now clamav-freshclam clamav-daemon

# LHA archive description extraction
sudo apt install -y lhasa

# Sixel images in terminal RSS reader (SyncTERM, IcyTERM, foot, mlterm, etc.)
# Provides img2sixel — without it the terminal RSS reader is text-only.
sudo apt install -y libsixel-bin
```

## 2. Get the code + Python deps

```bash
sudo mkdir -p /opt/anetbbs
sudo chown $USER /opt/anetbbs
cd /opt/anetbbs
git clone <your-repo-url> .            # or extract the release tarball here
python3 -m venv venv
source venv/bin/activate
pip install --upgrade pip
pip install -e .
```

Optional Python extras (for full archive support in the FILE_ID.DIZ extractor):

```bash
pip install py7zr rarfile
```

## 3. Configure

Generate a real secret and set it (the app refuses to boot in production
mode without one):

```bash
export SECRET_KEY="$(python -c 'import secrets; print(secrets.token_urlsafe(48))')"
```

Other useful env vars (defaults shown):

```bash
export BBS_NAME="My Cool BBS"
export WEB_PORT=5000
export TELNET_PORT=2233
export SSH_PORT=2234
export MSP_PORT=18              # privileged
export SYSTAT_PORT=11           # privileged (UDP)
export DATABASE_URL="sqlite:////opt/anetbbs/data/anetbbs.db"
```

## 4. First start

```bash
cd /opt/anetbbs
source venv/bin/activate
anetbbs-web
```

Watch the log for:

```
INITIAL ADMIN ACCOUNT CREATED
  username: admin
  password: written to /opt/anetbbs/data/admin_password.txt (owner-only, not logged)
CHANGE THIS PASSWORD on first login!
```

The password itself is never written to the log; read it from that file
(`sudo cat /opt/anetbbs/data/admin_password.txt`) and delete the file
after you have changed the password.

Browse to `http://<host>:5000/`, log in as `admin`, change the password
under your profile, then configure echomail / file areas / doors.

## 5. Run as a systemd service

The unit templates in `deploy/` hardcode `User=anetbbs`/`/opt/anetbbs` —
create that dedicated system account and hand ownership over to it
before installing them (you built everything as your own login in
steps 2-4, which is fine, but the service itself shouldn't run as
your personal account):

```bash
sudo useradd -r -d /opt/anetbbs -s /usr/sbin/nologin anetbbs
sudo chown -R anetbbs:anetbbs /opt/anetbbs
```

Then install the unit templates — `anetbbs.service` is the unified
process for telnet/SSH/rlogin/FTP (which of those actually start is
driven by the `*_ENABLED` flags in `.env`, not by which unit you
install):

```bash
sudo cp deploy/anetbbs-web.service /etc/systemd/system/
sudo cp deploy/anetbbs.service /etc/systemd/system/

sudo systemctl daemon-reload
sudo systemctl enable --now anetbbs-web anetbbs
journalctl -u anetbbs-web -f
```

(Older versions of this project shipped split `anetbbs-telnet.service`/
`anetbbs-ssh.service` units — those templates still exist in `deploy/`
for reference, but are legacy: they fought each other for ports and
are replaced by the unified `anetbbs.service` above. Don't install
them on a fresh setup.)

If you're enabling Finger and/or BinkP (BinkP/FidoNet setup is covered
in §8 below; Finger is a simple RFC 1288 per-user info query service,
see `docs/PORTS.md`), they run as their own separate systemd units,
not part of `anetbbs.service`. (The MRC bridge — inter-BBS chat — is
also its own separate service, but its setup is enough of its own
thing that it gets its own section, §10 below, rather than living
here.)

```bash
# Finger (RFC 1288) — only if you plan to enable it
sudo cp deploy/anetbbs-finger.service /etc/systemd/system/
sudo systemctl daemon-reload
sudo systemctl enable --now anetbbs-finger

# BinkP (FidoNet inbound mail) — only if you're joining a FidoNet-style network
sudo cp deploy/anetbbs-binkp.service /etc/systemd/system/
sudo systemctl daemon-reload
sudo systemctl enable --now anetbbs-binkp

# Internet Mail (SMTP receiver, port 25) — only with MAIL_ENABLED=true in
# .env, an MX record, and a host that allows port 25 (see docs/19-email.md)
sudo cp deploy/anetbbs-mail.service /etc/systemd/system/
sudo systemctl daemon-reload
sudo systemctl enable --now anetbbs-mail
```

These templates already carry `AmbientCapabilities=CAP_NET_BIND_SERVICE`
where needed (Finger binds the privileged port 79, Internet Mail port
25) so they don't need to run as root.

## 6. Privileged ports (MSP/SYSTAT)

Ports < 1024 require root or a capability. Pick **one**:

### A. setcap on the python binary (simplest)

```bash
sudo setcap 'cap_net_bind_service=+ep' \
    /opt/anetbbs/venv/bin/python3
sudo systemctl restart anetbbs-web
```

### B. systemd AmbientCapabilities (cleanest)

Edit `/etc/systemd/system/anetbbs-web.service`, add inside `[Service]`:

```
AmbientCapabilities=CAP_NET_BIND_SERVICE
CapabilityBoundingSet=CAP_NET_BIND_SERVICE
```

```bash
sudo systemctl daemon-reload
sudo systemctl restart anetbbs-web
```

### C. High port + iptables redirect

```bash
export MSP_PORT=1118
export SYSTAT_PORT=1011
sudo iptables -t nat -A PREROUTING -p tcp --dport 18 -j REDIRECT --to-port 1118
sudo iptables -t nat -A PREROUTING -p udp --dport 11 -j REDIRECT --to-port 1011
# Persist with `iptables-save | sudo tee /etc/iptables/rules.v4` (debian) or netfilter-persistent
```

Verify it's working:

```bash
sudo ss -ltnp | grep ':18 '       # TCP listener
sudo ss -lunp | grep ':11 '       # UDP listener
```

## 7. nginx reverse proxy (recommended for production)

`deploy/anetbbs-nginx.conf.template` is a starting point — copy to
`/etc/nginx/sites-available/anetbbs`, edit `server_name` and the cert
paths, symlink to `sites-enabled`, `nginx -t && systemctl reload nginx`.
This puts TLS in front of the Flask app and isolates the web socket from
the privileged ports.

**If your install directory isn't `/opt/anetbbs`**, also edit the
`location /static/ { alias ... }` line in the copied config — it's
hardcoded to `/opt/anetbbs/anetbbs/static/` in the template (`install.sh`
substitutes this automatically when it writes nginx's config for you;
only a manual template copy needs the edit).

## 8. Inbound BinkP / FTN

If you participate in FidoNet, install + enable `anetbbs-binkp.service`
(see §5 above), forward TCP `24554` (BinkP), and put your linked node
configs in `/admin/echomail/networks`. See `docs/06-echomail.md`.

## 9. FTP file-area access (optional)

FTP isn't a separate systemd unit — it runs as a background thread
inside the same unified `anetbbs.service` process as telnet/SSH/rlogin
(see `anetbbs/main.py` / `anetbbs/ftp/server.py`), gated by
`FTP_ENABLED`. To turn it on:

```bash
export FTP_ENABLED=true
export FTP_PORT=21               # privileged — see §6 for the setcap/
                                  # AmbientCapabilities/iptables options.
                                  # NOTE: unlike MSP/SYSTAT, FTP runs in
                                  # anetbbs.service, not anetbbs-web.service
                                  # — if you use the AmbientCapabilities
                                  # option (§6.B), edit anetbbs.service.
export FTP_PASV_PORTS=40000-40050  # passive-mode data channel range —
                                    # open this range on your firewall too
export FTP_ANON_ENABLED=true     # read-only anonymous access to public areas
export FTP_ROOT_DIR=data/ftp_root  # virtual FTP tree, rebuilt on every start
export FTP_BANNER="ANetBBS FTP — file areas"
```

Optional FTPS (`AUTH TLS`) — set both to enable, reusing the same cert
nginx uses:

```bash
export FTP_TLS_CERTFILE=/etc/letsencrypt/live/yourdomain/fullchain.pem
export FTP_TLS_KEYFILE=/etc/letsencrypt/live/yourdomain/privkey.pem
```

Put these in `.env` (not just your shell) so they survive a service
restart, then `sudo systemctl restart anetbbs`. `pyftpdlib>=2.0.0` is
already a normal dependency (installed by `pip install -e .` in step
2) — if it's missing, FTP logs a warning and stays disabled rather
than crashing the rest of the BBS. See `docs/PORTS.md` for the full
port table and firewall rules.

## 10. MRC bridge (inter-BBS chat, optional)

The MRC bridge connects this BBS to the wider Multi-Relay Chat network
so your users can chat in real time with people on other BBSes. It's
a separate long-running process (`mrc.bridge.main`) the main app talks
to over a local WebSocket — `pip install -e .` doesn't set this up on
its own, and (unlike most of this guide) there's no static
`deploy/anetbbs-mrc-bridge.service` template to copy; `install.sh`
generates both the config and the unit file at install time.

Create the config directory and `mrc/bridge/config.json` by hand:

```bash
mkdir -p /opt/anetbbs/mrc/bridge /opt/anetbbs/data/mrc
cat > /opt/anetbbs/mrc/bridge/config.json << 'EOF'
{
  "mrc_backend": "native",
  "mrc_host": "mrc.bottomlessabyss.net",
  "mrc_port": 5001,
  "use_ssl": true,
  "bridge_bbs": "My Cool BBS",
  "platform_info": "ANETBBS/Linux.x86_64/1.3.9",
  "bbs_website": "https://yourdomain.example",
  "bbs_telnet": "yourdomain.example:2233",
  "bbs_ssh": "yourdomain.example:2234",
  "bbs_sysop": "admin",
  "bbs_description": "A description of your BBS",
  "capabilities": ["MCI", "MSGEXT", "CTCP"],
  "web_listen_host": "127.0.0.1",
  "web_listen_port": 5001,
  "message_rate_seconds": 0.5,
  "iamhere_interval_seconds": 60,
  "log_level": "INFO",
  "data_dir": "/opt/anetbbs/data/mrc"
}
EOF
chown anetbbs:anetbbs /opt/anetbbs/mrc/bridge/config.json
chmod 640 /opt/anetbbs/mrc/bridge/config.json
```

`bbs_website`/`bbs_telnet`/`bbs_ssh`/`bbs_sysop`/`bbs_description` are
what other BBSes on the MRC network see when they look this one up —
worth actually filling in, not leaving blank. `web_listen_port` is
conventionally `WEB_PORT + 1` (5001 for the default `WEB_PORT=5000`)
— not enforced anywhere, just what `install.sh` itself picks; any
free local port works as long as it matches `MRC_BRIDGE_PORT` in
`.env` below. `platform_info`'s version suffix (`1.3.9` above)
identifies MRC client/protocol compatibility to the hub, in the hub's
own numbering scheme — unrelated to ANetBBS's own release version;
check `install.sh`'s own `MRC_CLIENT_COMPAT_VERSION` if a newer floor
is needed by the time you read this.

Add to `.env`:

```bash
MRC_BRIDGE_ENABLED=true
MRC_BRIDGE_HOST=localhost
MRC_BRIDGE_PORT=5001
MRC_BRIDGE_USE_SSL=false
MRC_BRIDGE_WS_PATH=/mrcws
MRC_BRIDGE_CONFIG=/opt/anetbbs/mrc/bridge/config.json
```

Install and start the service:

```bash
sudo tee /etc/systemd/system/anetbbs-mrc-bridge.service << 'EOF'
[Unit]
Description=ANetBBS MRC Bridge Service
After=network.target

[Service]
Type=simple
User=anetbbs
Group=anetbbs
WorkingDirectory=/opt/anetbbs
Environment=MRC_BRIDGE_CONFIG=/opt/anetbbs/mrc/bridge/config.json
NoNewPrivileges=yes
PrivateTmp=yes
ProtectHome=yes
ProtectKernelTunables=yes
ProtectKernelModules=yes
ProtectKernelLogs=yes
ProtectControlGroups=yes
RestrictSUIDSGID=yes
RestrictNamespaces=yes
RestrictRealtime=yes
LockPersonality=yes
SystemCallArchitectures=native
ExecStart=/opt/anetbbs/venv/bin/python -m mrc.bridge.main
Restart=always
RestartSec=10

[Install]
WantedBy=multi-user.target
EOF

sudo systemctl daemon-reload
sudo systemctl enable --now anetbbs-mrc-bridge
sudo systemctl restart anetbbs-web anetbbs   # pick up MRC_BRIDGE_* from .env
```

If you're putting nginx in front (§7), the shipped
`deploy/anetbbs-nginx.conf.template` already proxies `/mrcws` to this
bridge — no extra nginx config needed as long as you used that
template.

**Optional: bridge one of your echomail networks into IRC too**
(`anetbbs-mrc-irc-bridge@.service`, a per-network templated unit — the
`%i` instance name is whatever identifier you choose). This is a
separate add-on on top of the MRC bridge above, not required for MRC
chat itself — see `anetbbs/features/mrc_irc_bridge.py` for its own
config requirements before enabling it.

## 11. PETSCII (Commodore 64/128) terminal support (optional)

Dedicated telnet listener(s) for real C64/128 hardware and PETSCII
terminal emulators (SyncTERM's C64 mode, Novaterm, CCGMS, 64NIC+).
Runs as part of the same unified `anetbbs.service` process as
telnet/SSH/rlogin (see `anetbbs/main.py` / `anetbbs/core/petscii_server.py`),
not a separate systemd unit. Off by default — two independent toggles,
one per screen width, matching Synchronet's own "40 Column PETSCII
Support" / "80 Column PETSCII Support" convention:

```bash
export PETSCII40_ENABLED=true
export PETSCII40_PORT=6400
export PETSCII80_ENABLED=true
export PETSCII80_PORT=6401
```

Each port is fixed at one width, unconditionally — real C64 telnet
clients mostly don't announce themselves usefully via telnet TTYPE
negotiation, so there's no auto-detect; users just connect to
whichever port matches their screen. This is a hand-built plain-text
rendering path (no ANSI/cursor-addressing at all, since PETSCII isn't
ANSI) covering message boards, echomail, private messages, file
browsing + XMODEM download, who's-online, profile, and one built-in
game (Number Guessing). Sysops can also build fully custom PETSCII
menus at `/admin/petscii-menus/` — separate from the ANSI custom-menu
system, since most ANSI actions (art, sixel, most doors) have no
PETSCII equivalent. See `docs/25-petscii.md` for the full rundown.

Put these in `.env` so they survive a restart, then `sudo systemctl
restart anetbbs`.

## Troubleshooting

- **Federation registration returns `HTTP 400: invalid host`** → check
  `BBS_DOMAIN` in `.env`. Older `install.sh` versions collected the hostname
  but did not save it. Set `BBS_DOMAIN=bbs.example.com` to your actual public
  hostname (without a scheme, port or path), restart `anetbbs-web`, and retry
  from **Admin → Network → Register with Hub**. Upgrading preserves an
  existing `.env`, so it cannot recover a hostname that was never saved.
  Test/behind mode can use a public hostname through an existing reverse
  proxy; localhost-only installs should leave `BBS_DOMAIN` blank.
- **MRC (or other static assets) 404/fails to load through nginx, but
  works fine going straight to the Flask port** and the `/static/`
  `alias` path and file permissions all look correct → if your install
  directory is under a user's home directory (e.g.
  `/home/sysopname/anetbbs` instead of `/opt/anetbbs`), Ubuntu/Debian
  gives new home directories `750` permissions by default — that blocks
  nginx's worker user from even traversing into the home directory to
  reach the static files, regardless of what the files themselves are
  set to. Root-caused live against a real sysop's broken MRC web
  client. Fix:
  ```bash
  sudo chmod o+x /home/sysopname
  ```
  (Only adds "can traverse" for others, not "can list/read" — nginx
  doesn't need more than that to serve files under it.)
- **`MSP: cannot bind ... Permission denied`** in bbs.log → see step 6.
- **`SECRET_KEY is the dev default`** warning → set `SECRET_KEY` env var
  (or `RuntimeError` will hit you in production mode).
- **`/admin/echomail/...` returns 500** after upgrading → restart the web
  service so the auto-migration adds new columns.
- **Synchronet door fails silently** → check the log for the door child's
  stderr; if no jsexec is found, the Node.js shim runs but doesn't cover
  every Synchronet API. Install Synchronet for full compat.
- **BotWars / RDQ3 fails with `EACCES: permission denied` reading
  `sbbs_stubs/sbbsdefs.js`** or writing a save file → service user
  needs read/write group access. `install.sh` sets this on every run;
  if you used a manual rsync deploy that reset the perms, run:
  ```bash
  sudo chmod -R g+rX,o+rX /opt/anetbbs/anetbbs/games/sbbs_stubs
  sudo chmod -R g+rwX /opt/anetbbs/doors
  ```
  (Safe to run as shown: `install.sh` already `chown -R`s the whole
  install directory to `$SERVICE_USER:$SERVICE_USER` before this point,
  so the "g" being widened here is that service account's own dedicated
  group, not some broader host-wide one — only add other Linux users to
  it if you deliberately want them to share write access to doors'
  save/state files. `sbbs_stubs` only gets read+traverse for "o", never
  write.)
- **A door writes/saves fine over the web UI but fails with `EROFS`
  (errno 30) or a storage/lock-file error over SSH/telnet/rlogin,
  even after the `chmod -R g+rwX .../doors` fix above** → this isn't a
  file-permission problem. The SSH/telnet/rlogin systemd unit
  (`anetbbs.service`) only whitelists `data/` and `logs/` in its
  `ReadWritePaths` — unlike `anetbbs-web.service`, which on a
  `/home`-rooted install gets the whole install tree writable. A
  native door with no explicit `working_directory` defaults its cwd to
  its own folder under `doors/<name>/`, which is outside that
  whitelist and stays read-only no matter what the Unix file
  permissions say. Fix: point the door's own data/save-file config at
  the `BBS_DOOR_DATA_DIR` env var ANetBBS sets for every door launch
  (resolves to `data/games/doors/<slug>/`, always writable), or set
  the Game's `working_directory` to an absolute path under `data/`.
  Confirmed live with ANetSlots (2026-11-01): `STORAGE
  step=lock_failed ... errno=30` writing its lock file relative to its
  own install dir; fixed by pointing its `data_dir` config at
  `data/anetslots` instead.
- **`bbs.log` PermissionError** → service user needs write access to the
  install dir. `install.sh` `chown`s on every run; if you re-pointed the
  unit file at a different install dir, mirror the perms there.
- **Web service stuck in restart loop with `EADDRINUSE` on :5000** →
  a previous instance (or a subprocess it spawned, e.g. a door game)
  is still holding the port when systemd tries to restart it. Our
  systemd unit ships with `KillMode=mixed` (kills the whole cgroup, not
  just the main process) to prevent this, but if you adopted an older
  unit file, add `KillMode=mixed` and `RestartSec=10` to `[Service]`
  and `daemon-reload`.
- **MRC `<no name>` in Synchronet's IM display** → Synchronet IDENTs
  (RFC 1413) the sender to look up "real name". ANetBBS doesn't ship
  an identd; this is a known cosmetic-only limitation.
- **nginx returns a blank page / 502, its own error log shows
  `connect() to 127.0.0.1:5000 failed (13: Permission denied)`
  repeating for every request** even though `nginx -t` passes clean and
  the service is "active (running)" → SELinux enforcing mode (the
  default on Fedora/RHEL/CentOS) blocks nginx from making outbound
  connections to backend ports unless explicitly allowed. `install.sh`/
  `update.sh` set this automatically, but if you set up nginx manually,
  or `setsebool` wasn't installed at the time, fix it directly:
  ```bash
  sudo setsebool -P httpd_can_network_connect 1
  ```
  (needs `policycoreutils-python-utils` on Fedora/RHEL if `setsebool`
  itself is missing).
- **BBS info fields (telnet/ssh/website/description/sysop) never show
  up when other MRC clients look this BBS up** (`/bbses` + `/info <n>`
  on another client) → first check the field names in
  `mrc/bridge/config.json` itself: the bridge reads
  `bbs_website`/`bbs_telnet`/`bbs_ssh`/`bbs_sysop`/`bbs_description`
  (see `mrc/bridge/config.example.json`, the shipped reference). A
  real bug in `install.sh`/`update.sh` before this was fixed wrote the
  wrong key names (`info_web`/`info_sysop`/`info_desc`, and never wrote
  telnet/ssh at all) — every fresh install's info fields showed blank
  regardless of what was entered in the wizard. Installs from before
  the fix landed will still have the old, wrong keys in their existing
  `config.json` and need it hand-corrected (or regenerated — delete the
  file and re-run `install.sh`/`update.sh`) even after upgrading the
  code itself, since neither script overwrites an existing config.json.
  If the keys already look correct and it's still not showing up,
  check whether the MRC bridge's systemd unit sets a custom
  `MRC_BRIDGE_CONFIG` environment variable pointing at a different path
  than the one you're editing (`systemctl show anetbbs-mrc-bridge -p
  Environment`). If it does, edit that file instead — the running
  service never reads the default path once an override is in place.
  More generally: if a config file looks correct and nothing is
  logging an error, but the feature still doesn't reflect your
  changes, suspect an environment variable silently redirecting where
  that service actually reads its
  config from.
- **On a Raspberry Pi (or other low-RAM board), something reports
  "disk full" even though `df -h /` shows plenty of free space** →
  check `df -h /tmp` separately. On many Pi images `/tmp` is a small
  RAM-backed `tmpfs` (often under 500MB, sized off available memory),
  completely separate from the real disk `/` lives on — filling it up
  has nothing to do with how much storage the SD card/USB drive
  actually has left.
- **FTPS (`AUTH TLS`) worked when you set it up, then stopped working
  weeks later** with no config change on your end → certbot resets
  `/etc/letsencrypt/archive/` to `0700 root:root` on every certificate
  renewal by default, which revokes the service user's read access to
  the cert/key it was using. `install.sh` (when it obtains a cert via
  certbot) and `update.sh` (whenever `FTP_TLS_CERTFILE` in `.env`
  points at `/etc/letsencrypt/...`) both install a renewal hook
  (`/etc/letsencrypt/renewal-hooks/deploy/anetbbs-ssl-cert-perms.sh`)
  that restores the correct permissions after every renewal, so this
  should now be handled automatically whether or not FTPS was already
  turned on at install time. If you're on an install that predates
  this and hit the problem, re-run `sudo bash update.sh` to get the
  hook installed retroactively.

## Password recovery and session revocation (H02/H06)

Set `PUBLIC_BASE_URL` to the externally reachable origin, for example
`https://bbs.example.org` (or `http://127.0.0.1:5000` for a local lab).
Use a scheme, hostname and optional port, without credentials, a path,
query or fragment. Recovery requests must use that hostname and port;
reverse proxies must preserve the configured public authority. Neither
`Host` nor forwarded headers are used to construct recovery links.
Existing `BBS_DOMAIN` configurations remain supported, defaulting to HTTPS.
Without either setting, emailed recovery creates no token and keeps its
generic response; security-question verification/reset pages return 503
until a valid origin is configured. Login and logout are unaffected.

For an existing installation, back up the database and stop all BBS
processes before upgrading. Start the updated web application first: its
normal lightweight migration adds nullable `users.auth_version VARCHAR(64)`.
No backfill or password rehash is required. Startup fails if that security
column could not be added. Then restart every terminal/web worker and
other BBS service using the updated code; do not mix old and new workers.
Terminal-only installations must run the web application's normal
one-shot schema initialization before starting the updated terminal.
From the installation root, with the same `DATABASE_URL` as the services:

```bash
ANETBBS_SCHEMA_MIGRATE_ONLY=1 venv/bin/python -c \
  "from anetbbs.web_app import create_app; create_app('production')"
```

Existing numeric login cookies and legacy terminal snapshots stay valid
until the account's password is replaced. Each replacement rotates a
random authentication generation atomically with the password hash.
Old session and remember cookies are rejected on their next request;
the browser performing a normal password change receives a refreshed
cookie and stays logged in. Recovery requires a new login everywhere.
Terminal sessions (including SSH-key logins) disconnect on the next
watchdog check, every five seconds, with a bounded disconnect notice.
The terminal performing its own password change must also log in again.
Socket.IO checks before events and periodically disconnects idle sockets.
Human-user FTP sessions recheck before commands and periodically, closing
their data channels too. Browser MRC WebSockets bind the existing signed
BBS cookies and recheck before messages and while idle. The MRC bridge
must use the same `SECRET_KEY` and database as the web/terminal services
(the standard shared environment already supplies these); restart it too.
Cookie-less bridge clients, anonymous FTP and QWK shared-secret logins
retain their existing trust/credential model rather than becoming BBS
password sessions. Terminal MRC connections close with their parent session.
Database failures can delay periodic checks, so this is not a hard
five-second availability guarantee. Registered SSH keys and credentials
for external services are not deleted or rotated by a password change.

Rolling back to code that only understands numeric login IDs requires
discarding the newer versioned cookies; otherwise the old loader cannot
parse them. Plan rollback together with the database backup and session
invalidation, rather than running older workers beside the new code.
