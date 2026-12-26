# macOS: installing by hand

[INSTALL-MACOS.md](INSTALL-MACOS.md) installs ANetBBS with a script run
through `sudo`. This page is for admins who would rather not do that.
It has three parts:

- [What the script does](#what-the-script-does): every change it makes to
  your Mac, and why.
- [Try it without root](#try-it-without-root): run the BBS from your own
  account, with nothing installed outside one folder except Homebrew
  packages.
- [Install it by hand](#install-it-by-hand): the same result as the
  script, one command at a time. Skip any part you don't want.

Apple Silicon only, like the script. The commands in the `sh` blocks
on this page are run, exactly as written, on GitHub's macOS 15 and 26
Macs whenever ANetBBS changes: the try-out, every step of the install
except HTTPS (which needs a real domain), an update and the removal.

Every command is typed in your own Terminal, as the administrator
account you use every day. The ones that need root start with `sudo`;
the ones that run as the BBS's account start with `sudo -u _anetbbs`.

---

## What the script does

`install-macos.sh` asks its questions, shows a summary, and changes
nothing until you confirm. Then it does this, in this order:

| Step | What it does | Why |
|---|---|---|
| 1–3 | `brew install` of what is missing, run as the account that owns Homebrew (never as root). It never upgrades a package you already have. | See [Step 1](#step-1-homebrew-packages) for what each one is for. |
| 4 | Creates the hidden account `_anetbbs` (no password, no login, not on the login screen) and `/usr/local/anetbbs` | Every BBS program runs as this account, never as root. |
| 5 | Copies the release to `/usr/local/anetbbs` and gives it to `_anetbbs` | The database, uploads, door games and add-ons are written there. |
| 6 | Makes a Python virtual environment there and runs `pip` in it, as `_anetbbs` | Python packages stay in that folder, away from Homebrew's. |
| 7 | Writes `.env` (mode 600), SSH host keys, the MRC chat settings, the database and the sysop account | All as `_anetbbs`, all in that folder. |
| 8 | Installs the LaunchDaemons, the sudo rule, the upgrade helpers and log trimming, then starts the services | See the next table. |
| 9 | If you chose them: an nginx site and LaunchDaemon, a Let's Encrypt certificate and its renewal | Puts the website on ports 80 and 443. |

Everything it adds or edits **outside** `/usr/local/anetbbs`:

| Path | What | Needed? |
|---|---|---|
| the account and group `_anetbbs` (id 300–499) | runs the BBS | yes |
| `/Library/LaunchDaemons/anetbbs*.plist` | one LaunchDaemon per service | yes |
| `/Library/Logs/anetbbs/` | the services' logs; `_anetbbs`'s, readable by admins | yes |
| `/usr/local/etc/anetbbs/install.conf` | where the install is, and its account | for `update-macos.sh` and `--service` |
| `/Library/LaunchDaemons/anetbbs-logrotate.plist` | trims the logs hourly, as `_anetbbs` | recommended |
| `/etc/sudoers.d/anetbbs` | lets `_anetbbs` run the commands behind the web admin's buttons | only for those buttons |
| `/usr/local/libexec/anetbbs/`, `/usr/local/etc/anetbbs/`, `/var/db/anetbbs/`, `/var/log/anetbbs/` | root-owned upgrade and restore helpers, the trusted release keys, the installed version, their logs | only for upgrading and restoring from the web admin |
| `/usr/local/bin/anetbbs*` | links to the sysop tools | convenience |
| `/opt/homebrew/etc/nginx/servers/anetbbs.conf`, `/Library/LaunchDaemons/anetbbs-nginx.plist` | the website | only with nginx |
| `/etc/letsencrypt/`, the group `ssl-cert`, `/Library/LaunchDaemons/anetbbs-certbot-renew.plist` | the certificate and its renewal | only with HTTPS |

It does not touch the macOS firewall, Remote Login (SSH), your existing
accounts or Homebrew's own settings.

**What runs as root afterwards.** Only launchd itself, which starts each
program as `_anetbbs` and restarts it if it stops, and nginx (which needs
ports 80 and 443; its workers run as `nobody`). No code in
`/usr/local/anetbbs` runs as root. The exceptions are the two helper
scripts in `/usr/local/libexec/anetbbs/`, and only when someone uses
Upgrade or Restore in the web admin. They are root-owned copies that
`_anetbbs` can't change, they check every argument themselves, and an
upgrade is refused unless it carries the project's release signature.

**What connects out.** The installer uses Homebrew, PyPI and, for HTTPS,
Let's Encrypt. A new BBS then fetches three things by itself: the
Synchronet and ANetBBS instant-message directories daily, and one RSS
news feed every half hour (Admin → RSS Feeds removes it). Opening the
web admin checks `bbs.a-net.fyi` and GitHub for a new version. If you
run the MRC chat bridge it stays connected to the MRC network. Echomail
connects nowhere until you set up a network.

---

## Try it without root

This runs the website, telnet and SSH from your own account, on ports
above 1024, with nothing outside one folder but Homebrew packages:

```sh
brew install python@3.12
```

Then [download and check a release](#step-2-download-and-check-the-release)
(set `V` as shown there) and unpack it:

```sh
tar xzf ANetBBS-$V.tar.gz
cd ANetBBS-$V
/opt/homebrew/opt/python@3.12/bin/python3.12 -m venv venv
venv/bin/pip install --prefer-binary -e .
mkdir -p data logs
```

Write the settings. The website listens on this Mac only:

```sh
(umask 077; cat > .env) <<EOF
FLASK_ENV=production
SECRET_KEY=$(openssl rand -hex 32)
DATABASE_URL=sqlite:///$PWD/data/anetbbs.db
SESSION_COOKIE_SECURE=false
BBS_NAME=My Test BBS
SYSOP_NAME=sysop
WEB_BIND=127.0.0.1
WEB_PORT=5000
TELNET_HOST=127.0.0.1
TELNET_PORT=2233
SSH_HOST=127.0.0.1
SSH_PORT=2234
SSH_HOST_KEY_FILE=$PWD/data/ssh_host_key
MSP_ENABLED=false
SYSTAT_ENABLED=false
EOF
```

Create your sysop account. It prints a random password; change it in
the web admin after you log in:

```sh
venv/bin/anetbbs-admin user create sysop sysop@example.com --admin
chmod 600 data/anetbbs.db
```

Start the website, and in a second Terminal window (in the same folder),
telnet and SSH:

```sh
venv/bin/python deploy/serve.py         # runs until you press Ctrl-C
```

```sh
venv/bin/anetbbs                        # runs until you press Ctrl-C
```

Now open `http://localhost:5000/`, or `telnet localhost 2233` (macOS has
no `telnet` of its own: `brew install telnet`, or use `nc localhost
2233`). Ctrl-C stops each one. To remove it all, delete the folder.

This is enough to look around. It has no services, log trimming, nginx
or chat bridge; for a BBS you mean to keep, continue below.

---

## Install it by hand

The paths and the account name are the script's defaults. Keep them and
a later `update-macos.sh` works on this install like on any other.

### Step 1: Homebrew packages

As yourself (Homebrew refuses to run as root):

```sh
brew install python@3.12 rsync lrzsz node
```

| Package | For | Can be left out? |
|---|---|---|
| `python@3.12` | the BBS itself and its database | no |
| `rsync` | `update-macos.sh` (macOS's own `rsync` lacks options it uses) | yes, if you upgrade by hand too |
| `lrzsz` | ZMODEM transfers over telnet and SSH | yes |
| `node` | JavaScript door games, including LORD | yes |
| `nginx`, `certbot` | the website on ports 80 and 443 | yes |
| `dosbox-staging` | DOS door games | yes |
| `clamav` | virus-scanning uploads | yes |
| `lhasa`, `chafa`, `libsixel` | `.lzh` descriptions; pictures in the terminal | yes |

Python's own packages come ready-made for Apple Silicon, so nothing is
compiled.

### Step 2: download and check the release

Releases are signed. The public key is
[`deploy/release-signers`](https://github.com/anetonline/ANetBBS/blob/main/deploy/release-signers)
in the source repository, in the format `ssh-keygen` reads:

```console
V=vX.Y.Z      # the newest version, from the releases page
URL=https://github.com/anetonline/ANetBBS/releases/download/$V
curl -LO $URL/ANetBBS-$V.tar.gz -LO $URL/ANetBBS-$V.tar.gz.sig
curl -LO https://raw.githubusercontent.com/anetonline/ANetBBS/main/deploy/release-signers
ssh-keygen -Y verify -f release-signers -I anetbbs-release -n anetbbs-release \
    -s ANetBBS-$V.tar.gz.sig < ANetBBS-$V.tar.gz
```

It must print `Good "anetbbs-release" signature`. Unpack it where only
root can write. The system files in steps 6 to 9 are copied from here,
not from the folder the BBS's account owns:

```sh
sudo mkdir -p -m 700 /var/root/anetbbs-release
sudo tar xzf ANetBBS-$V.tar.gz -C /var/root/anetbbs-release --no-same-owner
SRC=/var/root/anetbbs-release/ANetBBS-$V
```

Later commands use `$SRC` and `$V`, so stay in the same Terminal window.

### Step 3: the account and the files

Find a free id between 300 and 499 (the range macOS keeps for hidden
service accounts) and create the account and its group:

```sh
for i in $(seq 300 499); do
    dscl . -list /Users UniqueID | awk '{print $2}' | grep -qx $i && continue
    dscl . -list /Groups PrimaryGroupID | awk '{print $2}' | grep -qx $i && continue
    ID=$i; break
done
echo "id: $ID"
sudo dscl . -create /Groups/_anetbbs PrimaryGroupID $ID
sudo dscl . -create /Groups/_anetbbs RealName ANetBBS
sudo dscl . -create /Users/_anetbbs UniqueID $ID
sudo dscl . -create /Users/_anetbbs PrimaryGroupID $ID
sudo dscl . -create /Users/_anetbbs UserShell /usr/bin/false
sudo dscl . -create /Users/_anetbbs NFSHomeDirectory /usr/local/anetbbs
sudo dscl . -create /Users/_anetbbs RealName ANetBBS
sudo dscl . -create /Users/_anetbbs IsHidden 1
sudo dscl . -create /Users/_anetbbs Password '*'
```

`Password '*'` means no password works, `/usr/bin/false` means no login,
and `IsHidden` keeps it off the login screen. Then the files:

```sh
sudo install -d -o _anetbbs -g _anetbbs -m 755 /usr/local/anetbbs
sudo cp -R "$SRC/" /usr/local/anetbbs/
sudo chown -R _anetbbs:_anetbbs /usr/local/anetbbs
```

The files belong to `_anetbbs` because the BBS writes in many places
there: the database, uploads, add-ons, and door games that keep their
data beside their program. Root therefore never runs anything from this
folder.

### Step 4: Python packages

`sudo -u` keeps your current folder, and `_anetbbs` may not enter your
home folder, so move into the BBS's folder first:

```sh
cd /usr/local/anetbbs
sudo -u _anetbbs -H /opt/homebrew/opt/python@3.12/bin/python3.12 -m venv venv
sudo -u _anetbbs -H venv/bin/pip install --prefer-binary -e .
sudo -u _anetbbs mkdir -p data/uploads data/avatars data/games data/dos-games data/echomail \
    data/mrc data/text/menus data/mods/text/menus data/mods/core logs
```

What gets installed is listed, with the reason for each minimum version,
in `requirements.txt`.

### Step 5: settings, database and sysop

Change the names; `.env.example` describes every other setting. The
file is written as `_anetbbs`, readable only by it:

```sh
sudo -u _anetbbs sh -c 'umask 077; cat > /usr/local/anetbbs/.env' <<EOF
FLASK_ENV=production
SECRET_KEY=$(openssl rand -hex 32)
DATABASE_URL=sqlite:////usr/local/anetbbs/data/anetbbs.db

BBS_NAME=My BBS
BBS_DESCRIPTION=A BBS on a Mac
BBS_LOCATION=
BBS_DOMAIN=
SYSOP_NAME=sysop

# The website. 127.0.0.1 = only this Mac (nginx, or an SSH tunnel).
WEB_BIND=127.0.0.1
WEB_PORT=5000
# Both true once nginx serves it over HTTPS (step 8); not before.
TRUST_PROXY_HEADERS=false
SESSION_COOKIE_SECURE=false

TELNET_ENABLED=true
TELNET_HOST=0.0.0.0
TELNET_PORT=2233
SSH_ENABLED=true
SSH_HOST=0.0.0.0
SSH_PORT=2234
SSH_HOST_KEY_FILE=/usr/local/anetbbs/data/ssh_host_key

MSP_ENABLED=false
SYSTAT_ENABLED=false

NODEJS_PATH=/opt/homebrew/bin/node
DOSBOX_PATH=/opt/homebrew/bin/dosbox
MRC_BRIDGE_HOST=localhost
MRC_BRIDGE_PORT=5001
EOF
```

`SECRET_KEY` signs login cookies. Keep it private, and keep it the same:
changing it logs everyone out. The SSH host keys are made the first time
the BBS starts.

Create the database and your sysop account. It prints a random
password; change it in the web admin after you log in:

```sh
sudo -u _anetbbs -H venv/bin/anetbbs-admin user create sysop sysop@example.com --admin
sudo -u _anetbbs chmod 600 data/anetbbs.db
```

Do this before the first start. A BBS that starts with no sysop makes an
account called `admin` and writes its random password to
`data/admin_password.txt`.

### Step 6: the services

The log folder belongs to `_anetbbs`, because launchd opens each log as
the service's own account (a root-owned folder stops the service from
starting at all). Admins may read it:

```sh
sudo install -d -o _anetbbs -g admin -m 750 /Library/Logs/anetbbs
```

Save the website's LaunchDaemon:

```sh
sudo tee /Library/LaunchDaemons/anetbbs-web.plist >/dev/null <<'EOF'
<?xml version="1.0" encoding="UTF-8"?>
<!DOCTYPE plist PUBLIC "-//Apple//DTD PLIST 1.0//EN" "http://www.apple.com/DTDs/PropertyList-1.0.dtd">
<plist version="1.0">
<dict>
  <key>Label</key><string>anetbbs-web</string>
  <key>ProgramArguments</key>
  <array>
    <string>/usr/local/anetbbs/venv/bin/python</string>
    <string>/usr/local/anetbbs/deploy/macos/envexec.py</string>
    <string>/usr/local/anetbbs/.env</string>
    <string>--</string>
    <string>/usr/local/anetbbs/venv/bin/python</string>
    <string>/usr/local/anetbbs/deploy/serve.py</string>
  </array>
  <key>UserName</key><string>_anetbbs</string>
  <key>GroupName</key><string>_anetbbs</string>
  <key>WorkingDirectory</key><string>/usr/local/anetbbs</string>
  <key>EnvironmentVariables</key>
  <dict>
    <key>PATH</key><string>/opt/homebrew/bin:/opt/homebrew/sbin:/usr/bin:/bin:/usr/sbin:/sbin</string>
    <key>HOME</key><string>/usr/local/anetbbs</string>
    <key>LANG</key><string>en_US.UTF-8</string>
  </dict>
  <key>RunAtLoad</key><true/>
  <key>KeepAlive</key><true/>
  <key>ThrottleInterval</key><integer>5</integer>
  <key>ExitTimeOut</key><integer>45</integer>
  <key>SoftResourceLimits</key><dict><key>NumberOfFiles</key><integer>8192</integer></dict>
  <key>HardResourceLimits</key><dict><key>NumberOfFiles</key><integer>8192</integer></dict>
  <key>StandardOutPath</key><string>/Library/Logs/anetbbs/anetbbs-web.log</string>
  <key>StandardErrorPath</key><string>/Library/Logs/anetbbs/anetbbs-web.log</string>
</dict>
</plist>
EOF
```

| Key | Why |
|---|---|
| `ProgramArguments` | `envexec.py` loads `.env` into the environment, then runs the program after `--` |
| `UserName`, `GroupName` | runs the program as `_anetbbs` |
| `RunAtLoad`, `KeepAlive` | starts it at boot, and again whenever it stops |
| `ThrottleInterval` | waits 5 seconds between restarts |
| `ExitTimeOut` | gives it 45 seconds to finish on stop (callers in door games get saved) |
| `EnvironmentVariables` | launchd's own `PATH` has no Homebrew; door games need `node` and `dosbox` from it |
| `NumberOfFiles` | macOS's default of 256 open files is too few for a busy BBS |

The terminal services' LaunchDaemon (`anetbbs`: telnet, SSH and the
other terminal protocols) is the same, with its own label, program and
log. Copy it and change those with `PlistBuddy`:

```sh
sudo cp /Library/LaunchDaemons/anetbbs-web.plist /Library/LaunchDaemons/anetbbs.plist
sudo /usr/libexec/PlistBuddy \
    -c 'Set :Label anetbbs' \
    -c 'Delete :ProgramArguments:5' \
    -c 'Set :ProgramArguments:4 /usr/local/anetbbs/venv/bin/anetbbs' \
    -c 'Set :StandardOutPath /Library/Logs/anetbbs/anetbbs.log' \
    -c 'Set :StandardErrorPath /Library/Logs/anetbbs/anetbbs.log' \
    /Library/LaunchDaemons/anetbbs.plist
```

Check both and start them:

```sh
plutil -lint /Library/LaunchDaemons/anetbbs-web.plist /Library/LaunchDaemons/anetbbs.plist
sudo launchctl bootstrap system /Library/LaunchDaemons/anetbbs-web.plist
sudo launchctl bootstrap system /Library/LaunchDaemons/anetbbs.plist
```

Record where the install is, so `update-macos.sh` and
`install-macos.sh --service` find it (it must be root's):

```sh
sudo install -d -o root -g wheel -m 755 /usr/local/etc/anetbbs
printf 'INSTALL_DIR=/usr/local/anetbbs\nSERVICE_USER=_anetbbs\n' \
    | sudo tee /usr/local/etc/anetbbs/install.conf >/dev/null
sudo chmod 644 /usr/local/etc/anetbbs/install.conf
```

The optional services are easiest with the release's installer, which
writes their LaunchDaemon and records the choice in `.env`:

```sh
sudo bash "$SRC/install-macos.sh" --service binkp on
```

| Name | What | Before you start it |
|---|---|---|
| `binkp` | FidoNet mail, port 24554 | set up a network in the web admin |
| `mrc-bridge` | MRC inter-BBS chat | as `_anetbbs`, copy `mrc/bridge/config.example.json` to `config.json` beside it. Set `bridge_bbs`, `bbs_sysop`, `platform_info` (`ANETBBS/macOS.arm64/1.3.9`), and `web_listen_port` to 5001 |
| `finger` | finger, port 79 | nothing: macOS allows ports below 1024 on all addresses |
| `mail` | Internet Mail receiver, port 25 | [19 — Email](19-email.md) |

### Step 7: log trimming

launchd never reopens a log, so logs are trimmed in place: copied to
`NAME.log.1.gz` and emptied. An hourly LaunchDaemon does it, as
`_anetbbs`, for logs over 10 MB, keeping seven copies:

```sh
sudo tee /Library/LaunchDaemons/anetbbs-logrotate.plist >/dev/null <<'EOF'
<?xml version="1.0" encoding="UTF-8"?>
<!DOCTYPE plist PUBLIC "-//Apple//DTD PLIST 1.0//EN" "http://www.apple.com/DTDs/PropertyList-1.0.dtd">
<plist version="1.0">
<dict>
  <key>Label</key><string>anetbbs-logrotate</string>
  <key>ProgramArguments</key>
  <array>
    <string>/bin/sh</string>
    <string>/usr/local/anetbbs/deploy/macos/rotate_logs.sh</string>
    <string>/Library/Logs/anetbbs</string>
  </array>
  <key>UserName</key><string>_anetbbs</string>
  <key>GroupName</key><string>_anetbbs</string>
  <key>StartInterval</key><integer>3600</integer>
  <key>RunAtLoad</key><true/>
  <key>LowPriorityIO</key><true/>
</dict>
</plist>
EOF
sudo launchctl bootstrap system /Library/LaunchDaemons/anetbbs-logrotate.plist
```

### Step 8: nginx and HTTPS (optional)

Any web server works if it passes WebSockets through. For nginx:

```sh
brew install nginx
```

Homebrew's `nginx.conf` already loads every file in
`/opt/homebrew/etc/nginx/servers/`, so the site goes there. Change the
domain to your own:

```sh
mkdir -p /opt/homebrew/etc/nginx/servers
tee /opt/homebrew/etc/nginx/servers/anetbbs.conf >/dev/null <<'EOF'
server {
    listen 80;
    server_name bbs.example.com;
    client_max_body_size 100M;

    proxy_set_header Host              $host;
    proxy_set_header X-Real-IP         $remote_addr;
    proxy_set_header X-Forwarded-For   $proxy_add_x_forwarded_for;
    proxy_set_header X-Forwarded-Proto $scheme;

    location /.well-known/acme-challenge/ { root /var/db/anetbbs/acme; }

    location / {
        proxy_pass http://127.0.0.1:5000;
        proxy_read_timeout 300s;
    }

    location /socket.io/ {
        proxy_pass         http://127.0.0.1:5000/socket.io/;
        proxy_http_version 1.1;
        proxy_set_header   Host              $host;
        proxy_set_header   X-Real-IP         $remote_addr;
        proxy_set_header   X-Forwarded-For   $proxy_add_x_forwarded_for;
        proxy_set_header   X-Forwarded-Proto $scheme;
        proxy_set_header   Upgrade    $http_upgrade;
        proxy_set_header   Connection "upgrade";
        proxy_read_timeout 86400s;
    }

    # MRC Bridge WebSocket -- gated by the web app's login check
    location = /mrc-auth-check {
        internal;
        proxy_pass http://127.0.0.1:5000/mrc/auth-check;
        proxy_pass_request_body off;
        proxy_set_header Content-Length "";
        proxy_set_header X-Original-URI $request_uri;
        proxy_set_header Cookie $http_cookie;
    }

    location /mrcws {
        auth_request /mrc-auth-check;
        proxy_pass         http://127.0.0.1:5001/ws;
        proxy_http_version 1.1;
        proxy_set_header   Host              $host;
        proxy_set_header   X-Real-IP         $remote_addr;
        proxy_set_header   X-Forwarded-For   $proxy_add_x_forwarded_for;
        proxy_set_header   X-Forwarded-Proto $scheme;
        proxy_set_header   Upgrade    $http_upgrade;
        proxy_set_header   Connection "upgrade";
        proxy_read_timeout 86400s;
    }

    location /static/ {
        alias /usr/local/anetbbs/anetbbs/static/;
        add_header Cache-Control "public, max-age=86400";
    }
}
EOF
/opt/homebrew/bin/nginx -t
```

nginx needs ports 80 and 443, so it runs from a root LaunchDaemon (its
workers run as `nobody`):

```sh
sudo install -d -o root -g wheel -m 755 /var/db/anetbbs /var/db/anetbbs/acme /var/log/anetbbs
sudo tee /Library/LaunchDaemons/anetbbs-nginx.plist >/dev/null <<'EOF'
<?xml version="1.0" encoding="UTF-8"?>
<!DOCTYPE plist PUBLIC "-//Apple//DTD PLIST 1.0//EN" "http://www.apple.com/DTDs/PropertyList-1.0.dtd">
<plist version="1.0">
<dict>
  <key>Label</key><string>anetbbs-nginx</string>
  <key>ProgramArguments</key>
  <array>
    <string>/opt/homebrew/bin/nginx</string>
    <string>-g</string>
    <string>daemon off;</string>
  </array>
  <key>RunAtLoad</key><true/>
  <key>KeepAlive</key><true/>
  <key>ThrottleInterval</key><integer>10</integer>
  <key>StandardErrorPath</key><string>/var/log/anetbbs/nginx.log</string>
</dict>
</plist>
EOF
sudo launchctl bootstrap system /Library/LaunchDaemons/anetbbs-nginx.plist
```

For a Let's Encrypt certificate, with your domain already pointing here
and ports 80 and 443 forwarded to the Mac:

```console
brew install certbot
sudo /opt/homebrew/bin/certbot certonly --webroot -w /var/db/anetbbs/acme -d bbs.example.com
```

Then, in `anetbbs.conf`, change the `server` block to send visitors to
HTTPS, and add an HTTPS one with the same `location` blocks:

```console
server {
    listen 80;
    server_name bbs.example.com;
    location /.well-known/acme-challenge/ { root /var/db/anetbbs/acme; }
    location / { return 301 https://$host$request_uri; }
}

server {
    listen 443 ssl;
    http2 on;
    server_name bbs.example.com;
    ssl_certificate     /etc/letsencrypt/live/bbs.example.com/fullchain.pem;
    ssl_certificate_key /etc/letsencrypt/live/bbs.example.com/privkey.pem;
    ssl_protocols TLSv1.2 TLSv1.3;
    # ... the client_max_body_size, proxy_set_header and location
    #     blocks from above ...
}
```

Run `/opt/homebrew/bin/nginx -t`, then
`sudo launchctl kickstart -k system/anetbbs-nginx`. Certificates last
90 days: renew them daily with a LaunchDaemon like the nginx one,
labelled `anetbbs-certbot-renew`, running
`/opt/homebrew/bin/certbot renew --quiet` with a
`StartCalendarInterval` (an hour and minute) instead of `KeepAlive`.

Then set `TRUST_PROXY_HEADERS=true` and `SESSION_COOKIE_SECURE=true` in
`.env` and run `sudo launchctl kickstart -k system/anetbbs-web`. The
first makes the BBS see your visitors' addresses instead of nginx's. Set
it only while `WEB_BIND` is `127.0.0.1`: anyone who can reach the BBS
without going through nginx could otherwise fake their address. The
second limits the login cookie to HTTPS, so logging in over plain HTTP
stops working.

### Step 9: the web admin's buttons (optional)

Without this step, the web admin can't restart services, upgrade or
restore. Everything else in it works, and you do those three from a
shell.

To switch on the service buttons, install the sudo rule. Read it first;
it lists each `launchctl` command in full:

```sh
sudo visudo -cf "$SRC/deploy/macos/sudoers.anetbbs"
sudo install -o root -g wheel -m 440 "$SRC/deploy/macos/sudoers.anetbbs" /etc/sudoers.d/anetbbs
```

Upgrade and Restore also need the root-owned helpers and trusted keys.
`update-macos.sh` sets those up, the next time you use it.

### Step 10: check it

The web service sets up its database the first time it starts, so give
it up to a minute before it answers:

```sh
launchctl print system/anetbbs-web | grep -E 'state|pid'
launchctl print system/anetbbs | grep -E 'state|pid'
for i in $(seq 30); do curl -fsS http://127.0.0.1:5000/healthz && break; sleep 2; done
curl -fsS http://127.0.0.1:5000/healthz
sudo -u _anetbbs -H /usr/local/anetbbs/venv/bin/anetbbs-admin preflight || true
sudo tail /Library/Logs/anetbbs/anetbbs-web.log
```

`preflight` runs the same health checks as the web admin and says how to
fix what it finds. It warns about the parts you left out (and exits
with status 1 when one fails, hence the `|| true`).

To have the sysop tools on your path, link them:

```sh
sudo install -d -o root -g wheel -m 755 /usr/local/bin
for n in anetbbs-cfg anetbbs-admin anetbbs-monitor; do
    sudo ln -sf /usr/local/anetbbs/venv/bin/$n /usr/local/bin/$n
done
```

Started with `sudo`, they switch to the `_anetbbs` account before they
do anything.

---

## Upgrading by hand

`update-macos.sh` works on an install made this way: from the new
release's folder, `sudo bash update-macos.sh`. It backs up first, and
rolls back if the website won't start. It also rewrites the
LaunchDaemons, adds the sudo rule, the upgrade helpers and log trimming,
and adds missing settings to `.env` with their defaults.

Without it: check and unpack the new release as in step 2, then:

```console
sudo launchctl bootout system/anetbbs
sudo launchctl bootout system/anetbbs-web
sudo cp -Rp /usr/local/anetbbs /usr/local/anetbbs.old      # your way back
cd /usr/local/anetbbs
sudo /opt/homebrew/bin/rsync -a --chown=_anetbbs:_anetbbs --exclude=/.env --exclude=/data/ \
    --exclude=/logs/ --exclude=/venv/ --exclude=/doors/ --exclude=/mrc/bridge/config.json \
    "$SRC/" /usr/local/anetbbs/
sudo -u _anetbbs -H venv/bin/pip install --prefer-binary -e .
sudo -u _anetbbs -H venv/bin/python -m anetbbs.installer.dbschema
sudo launchctl bootstrap system /Library/LaunchDaemons/anetbbs-web.plist
sudo launchctl bootstrap system /Library/LaunchDaemons/anetbbs.plist
```

The `dbschema` step must end with `SCHEMA_OK`. Stop and start any
optional services along with the first two. `doors/` is left alone
because doors keep their data there; copy updated ones yourself.

## Removing it

```sh
for s in anetbbs anetbbs-web anetbbs-logrotate anetbbs-nginx anetbbs-binkp \
         anetbbs-finger anetbbs-mrc-bridge anetbbs-mail anetbbs-certbot-renew; do
    sudo launchctl bootout system/$s 2>/dev/null || true
    sudo rm -f /Library/LaunchDaemons/$s.plist
done
sudo rm -rf /usr/local/anetbbs /Library/Logs/anetbbs /var/root/anetbbs-release
sudo dscl . -delete /Users/_anetbbs
sudo dscl . -delete /Groups/_anetbbs
```

That includes the database and every upload; copy what you want to keep.
Then undo the optional steps you used:

| Step | Undo |
|---|---|
| 6, install record | `sudo rm -r /usr/local/etc/anetbbs` |
| 8, nginx | `rm /opt/homebrew/etc/nginx/servers/anetbbs.conf`; `sudo /opt/homebrew/bin/certbot delete` for the certificate; `sudo rm -r /var/db/anetbbs /var/log/anetbbs` |
| 9, buttons | `sudo rm /etc/sudoers.d/anetbbs` |
| 10, links | remove the links in `/usr/local/bin` |
| `update-macos.sh`, if you used it | `sudo rm -r /usr/local/libexec/anetbbs /usr/local/etc/anetbbs /var/db/anetbbs /var/log/anetbbs` |
