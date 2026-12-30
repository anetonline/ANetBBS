# FreeBSD: installing by hand

[INSTALL-FREEBSD.md](INSTALL-FREEBSD.md) installs ANetBBS with a script
that runs as root. This page is for admins who would rather not do that.
It has three parts:

- [What the script does](#what-the-script-does): every change it makes to
  your system, and why.
- [Try it without root](#try-it-without-root): run the BBS from your own
  account, with nothing installed outside one folder except packages.
- [Install it by hand](#install-it-by-hand): the same result as the
  script, one command at a time. Skip any part you don't want.

Tested on FreeBSD 15.1-RELEASE (amd64) and 15.2-RELEASE (arm64, Raspberry Pi 3).

---

## What the script does

`install-freebsd.sh` asks its questions, shows a summary, and changes
nothing until you confirm. Then it does this, in this order:

| Step | What it does | Why |
|---|---|---|
| 1–3 | `pkg install` of what is missing. It never upgrades a package you already have. | See [Step 1](#step-1-packages) for what each one is for. |
| 4 | Creates the user `anetbbs` (no password, `nologin` shell) and `/usr/local/anetbbs` | Every BBS program runs as this user, never as root. |
| 5 | Copies the release to `/usr/local/anetbbs` and gives it to `anetbbs` | The database, uploads, door games and add-ons are written there. |
| 6 | Makes a Python virtual environment there and runs `pip` in it, as `anetbbs` | Python packages stay in that folder, away from the system's. |
| 7 | Writes `.env` (mode 600), SSH host keys, the MRC chat settings, the database and the sysop account | All as `anetbbs`, all in that folder. |
| 8 | Installs the rc.d scripts, the sudo rule, the upgrade helpers, log rotation and the low-port grant, then starts the services | See the next table. |
| 9 | If you chose them: an nginx site, a Let's Encrypt certificate and its renewal | Puts the website on ports 80 and 443. |

Everything it adds or edits **outside** `/usr/local/anetbbs`:

| Path | What | Needed? |
|---|---|---|
| `/usr/local/etc/rc.d/anetbbs*` | the rc.d scripts | yes |
| `/etc/rc.conf` | `anetbbs_*` lines, through `sysrc` | yes |
| `/var/run/anetbbs/`, `/var/log/anetbbs/` | pid files and logs | yes |
| `/usr/local/etc/newsyslog.conf.d/anetbbs.conf` | log rotation | recommended |
| `/boot/loader.conf` | `mac_portacl_load="YES"` | only for ports below 1024 |
| `security.mac.portacl.rules` and `net.inet.ip.portrange.reservedhigh` (sysctls) | set by the `anetbbs_portacl` rc.d script; nothing is written to `sysctl.conf` | only for ports below 1024 |
| `/usr/local/etc/sudoers.d/anetbbs` | lets `anetbbs` run the commands behind the web admin's buttons | only for those buttons |
| `/usr/local/libexec/anetbbs/`, `/usr/local/etc/anetbbs/`, `/var/db/anetbbs/` | root-owned upgrade and restore helpers, the trusted release keys, the installed version | only for upgrading from the web admin |
| `/usr/local/bin/anetbbs*` | links to the sysop tools | convenience |
| `/usr/local/etc/nginx/anetbbs.conf`, and one `include` line in `nginx.conf` | the website | only with nginx |
| `/usr/local/etc/letsencrypt/`, the group `ssl-cert`, `weekly_certbot_enable` in `/etc/periodic.conf` | the certificate and its renewal | only with HTTPS |
| `clamav_*` lines in `/etc/rc.conf` | virus scanning | only with ClamAV |

It does not touch pf, ipfw, `sshd` or your existing users.

**What runs as root afterwards.** Only FreeBSD's own `daemon(8)`, one per
service, which starts the program as `anetbbs` and restarts it if it dies.
No code in `/usr/local/anetbbs` runs as root. The exceptions are the two
helper scripts in `/usr/local/libexec/anetbbs/`, and only when someone
uses Upgrade or Restore in the web admin. They are root-owned copies that
`anetbbs` can't change, they check every argument themselves, and an
upgrade is refused unless it carries the project's release signature.

**What connects out.** The installer uses your `pkg` repository, PyPI
and, for HTTPS, Let's Encrypt. A new BBS then fetches three things by
itself: the Synchronet and ANetBBS instant-message directories daily, and
one RSS news feed every half hour (Admin → RSS Feeds removes it). Opening
the web admin checks `bbs.a-net.fyi` and GitHub for a new version. If you
run the MRC chat bridge it stays connected to the MRC network. Echomail
connects nowhere until you set up a network.

---

## Try it without root

This runs the website, telnet and SSH from your own account, on ports
above 1024. Root is needed once, for packages:

```sh
# as root
pkg install python312 py312-sqlite3 py312-cryptography py312-bcrypt rust libffi jpeg-turbo freetype2 webp
```

PyPI has no ready-made FreeBSD versions of some Python packages.
`cryptography` and `bcrypt` come from `pkg` instead, and the virtual
environment below is made with `--system-site-packages` so `pip` uses
them: compiling `cryptography` needs more memory than a 1 GB board such
as a Raspberry Pi 3 has. `pip` still compiles the rest, so `rust` and the
image libraries (for `Pillow`) are needed too.

Then, as yourself, [download and check a release](#step-2-download-and-check-the-release)
and unpack it:

```sh
tar xzf ANetBBS-vX.Y.Z.tar.gz      # the version you downloaded
cd ANetBBS-vX.Y.Z
python3.12 -m venv --system-site-packages venv
env CPPFLAGS=-I/usr/local/include LDFLAGS=-L/usr/local/lib \
    venv/bin/pip install --prefer-binary -e .
mkdir -p data logs
```

The `pip` step took about five minutes on a 4-core test machine. Write the
settings. The website listens on this machine only:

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

Create your sysop account. It asks for a password:

```sh
venv/bin/anetbbs-admin user create sysop sysop@example.com --admin --prompt
chmod 600 data/anetbbs.db
```

Start the website, and in a second terminal, telnet and SSH:

```sh
venv/bin/python deploy/serve.py
```

```sh
venv/bin/anetbbs
```

Now open `http://localhost:5000/`, or `telnet localhost 2233`. From
another machine, use a tunnel: `ssh -L 5000:localhost:5000 you@thisbox`.
Ctrl-C stops each one. To remove it all, delete the folder.

This is enough to look around. It has no services, log rotation, nginx
or chat bridge; for a BBS you mean to keep, continue below.

---

## Install it by hand

Commands are marked **as root** or **as anetbbs**. The paths and the user
name are the script's defaults. Keep them and a later
`update-freebsd.sh` works on this install like on any other.

### Step 1: packages

As root:

```sh
pkg install python312 py312-sqlite3 py312-cryptography py312-bcrypt rust libffi jpeg-turbo freetype2 webp
```

| Package | For | Can be left out? |
|---|---|---|
| `python312`, `py312-sqlite3` | the BBS itself and its database | no |
| `py312-cryptography`, `py312-bcrypt` | SSH and TLS, and passwords: ready-made, so `pip` doesn't compile them (on a 1 GB board it runs out of memory trying) | no |
| `rust`, `libffi` | building the other Python packages that have Rust or C parts | no; `rust` can be removed afterwards, until an upgrade has to build it again |
| `jpeg-turbo`, `freetype2`, `webp` | `Pillow` (avatars, galleries) | no |
| `lrzsz` | ZMODEM transfers over telnet and SSH | yes |
| `node`, `npm` | JavaScript door games, including LORD | yes |
| `git` | installing from a git checkout | yes |
| `sudo`, `rsync` | the web admin's service and upgrade buttons, and `update-freebsd.sh` | yes, if you upgrade by hand too |
| `nginx`, `py312-certbot`, `py312-certbot-nginx` | the website on ports 80 and 443 | yes |
| `dosbox-staging` | DOS door games | yes |
| `clamav` | virus-scanning uploads | yes |
| `lhasa`, `chafa`, `libsixel` | `.lzh` descriptions; pictures in the terminal | yes |

### Step 2: download and check the release

Releases are signed. The public key is
[`deploy/release-signers`](https://github.com/anetonline/ANetBBS/blob/main/deploy/release-signers)
in the source repository, in the format `ssh-keygen` reads:

```sh
V=vX.Y.Z      # the newest version, from the releases page
URL=https://github.com/anetonline/ANetBBS/releases/download/$V
fetch $URL/ANetBBS-$V.tar.gz $URL/ANetBBS-$V.tar.gz.sig
fetch https://raw.githubusercontent.com/anetonline/ANetBBS/main/deploy/release-signers
ssh-keygen -Y verify -f release-signers -I anetbbs-release -n anetbbs-release \
    -s ANetBBS-$V.tar.gz.sig < ANetBBS-$V.tar.gz
```

It must print `Good "anetbbs-release" signature`. As root, unpack it
where only root can write. The system files in steps 6 to 9 are copied
from here, not from the folder the BBS user owns:

```sh
mkdir -p -m 700 /root/anetbbs-release
tar xzf ANetBBS-$V.tar.gz -C /root/anetbbs-release --no-same-owner
SRC=/root/anetbbs-release/ANetBBS-$V
```

Later root commands use `$SRC`, so stay in the same shell.

### Step 3: the user and the files

As root:

```sh
pw useradd -n anetbbs -c "ANetBBS" -d /usr/local/anetbbs -s /usr/sbin/nologin -w no
install -d -o anetbbs -g anetbbs -m 755 /usr/local/anetbbs
cp -R $SRC/ /usr/local/anetbbs/
chown -R anetbbs:anetbbs /usr/local/anetbbs
```

`-w no` disables password login. The files belong to `anetbbs` because
the BBS writes in many places there: the database, uploads, add-ons, and
door games that keep their data beside their program. Root therefore
never runs anything from this folder.

### Step 4: Python packages

Open a shell as `anetbbs`. `su -m` is needed because the account has no
login shell of its own:

```sh
su -m anetbbs -c /bin/sh      # as root
```

Everything from here to the end of step 5 is typed in that shell:

```sh
export HOME=/usr/local/anetbbs
cd /usr/local/anetbbs
umask 022
python3.12 -m venv --system-site-packages venv
env CPPFLAGS=-I/usr/local/include LDFLAGS=-L/usr/local/lib \
    venv/bin/pip install --prefer-binary -e .
mkdir -p data/uploads data/avatars data/games data/dos-games data/echomail \
    data/mrc data/text/menus data/mods/text/menus data/mods/core logs
```

The two flags tell the compiler where `pkg` puts headers and libraries.
What gets installed is listed, with the reason for each minimum version,
in `requirements.txt`.

### Step 5: settings, database and sysop

Still as `anetbbs`. Change the names; `.env.example` describes every
other setting:

```sh
(umask 077; cat > .env) <<EOF
FLASK_ENV=production
SECRET_KEY=$(openssl rand -hex 32)
DATABASE_URL=sqlite:////usr/local/anetbbs/data/anetbbs.db

BBS_NAME=My BBS
BBS_DESCRIPTION=A BBS on FreeBSD
BBS_LOCATION=
BBS_DOMAIN=
SYSOP_NAME=sysop

# The website. 127.0.0.1 = only this machine (nginx, or an SSH tunnel).
WEB_BIND=127.0.0.1
WEB_PORT=5000
# Both true once nginx serves it over HTTPS (step 9); not before.
TRUST_PROXY_HEADERS=false
SESSION_COOKIE_SECURE=false

TELNET_ENABLED=true
TELNET_HOST=0.0.0.0
TELNET_PORT=2233
SSH_ENABLED=true
SSH_HOST=0.0.0.0
SSH_PORT=2234
SSH_HOST_KEY_FILE=/usr/local/anetbbs/data/ssh_host_key

# Listeners on ports below 1024 (step 7)
MSP_ENABLED=false
SYSTAT_ENABLED=false

NODEJS_PATH=/usr/local/bin/node
DOSBOX_PATH=/usr/local/bin/dosbox-staging
MRC_BRIDGE_HOST=localhost
MRC_BRIDGE_PORT=5001
EOF
```

`SECRET_KEY` signs login cookies. Keep it private, and keep it the same:
changing it logs everyone out. The SSH host keys are made the first time
the BBS starts.

Create the database and your sysop account, then leave the `anetbbs`
shell:

```sh
venv/bin/anetbbs-admin user create sysop sysop@example.com --admin --prompt
chmod 600 data/anetbbs.db
exit
```

Do this before the first start. A BBS that starts with no sysop makes an
account called `admin` and writes its random password to
`data/admin_password.txt`.

### Step 6: the services

As root again. Each rc.d script is short, and they differ only in which
program they run:

```sh
install -o root -g wheel -m 555 $SRC/deploy/freebsd/rc.d/anetbbs \
    $SRC/deploy/freebsd/rc.d/anetbbs_web /usr/local/etc/rc.d/
sysrc anetbbs_enable=YES anetbbs_web_enable=YES
service anetbbs_web start
service anetbbs start
```

`anetbbs` is telnet, SSH and the other terminal protocols;
`anetbbs_web` is the website. The scripts make `/var/run/anetbbs` and
`/var/log/anetbbs`, and start the program with `daemon(8)`:

| `daemon` flag | Why |
|---|---|
| `-u anetbbs` | runs the program as that user |
| `-r -R 5` | restarts it 5 seconds after it dies |
| `-P`, `-p` | pid files, in a folder only root can write |
| `-o`, `-H` | the log file, reopened when newsyslog rotates it |

If you chose another folder or user, record them first with
`sysrc anetbbs_dir=...` and `sysrc anetbbs_service_user=...`.

The optional services work the same way: install the script, then
`sysrc NAME_enable=YES`.

| rc.d script | What | Before you start it |
|---|---|---|
| `anetbbs_binkp` | FidoNet mail, port 24554 | set up a network in the web admin |
| `anetbbs_mrc_bridge` | MRC inter-BBS chat | as `anetbbs`, copy `mrc/bridge/config.example.json` to `config.json` beside it. Set `bridge_bbs`, `bbs_sysop`, `platform_info` (`ANETBBS/FreeBSD.amd64/1.3.9`), and `web_listen_port` to 5001 |
| `anetbbs_finger` | finger, port 79 | step 7 |
| `anetbbs_mail` | Internet Mail receiver, port 25 | step 7 and [19 — Email](19-email.md) |

### Step 7: ports below 1024 (optional)

Only root can open these, and the BBS doesn't run as root. FreeBSD's
[`mac_portacl(4)`](https://man.freebsd.org/cgi/man.cgi?mac_portacl) lets
you name a user and the ports it may open. Skip this step if you don't
need FTP on 21, SMTP, finger, MSP instant messages, SYSTAT, or telnet on 23.

To do it with the shipped rc.d script, list your ports. This is telnet
on 23 and finger:

```sh
install -o root -g wheel -m 555 $SRC/deploy/freebsd/rc.d/anetbbs_portacl /usr/local/etc/rc.d/
sysrc -f /boot/loader.conf mac_portacl_load=YES
sysrc anetbbs_portacl_enable=YES anetbbs_portacl_ports="tcp:23 tcp:79"
service anetbbs_portacl start
```

Then set the ports in `.env` (`TELNET_PORT=23`) and restart both services;
the website shows the port too. What the script does comes down to this, where 1003
stands for the `anetbbs` user's number:

```
kldload mac_portacl
sysctl security.mac.portacl.rules=uid:1003:tcp:23,uid:1003:tcp:79
sysctl net.inet.ip.portrange.reservedhigh=0
```

**The last line matters.** It turns off FreeBSD's own "only root below
1024" check, because `mac_portacl` can't allow what that check already
refused. With `mac_portacl` loaded, a user with no rule still can't open
those ports. Without it, anyone could. So the script changes that sysctl
only after checking that `mac_portacl` is loaded and enforcing, and keeps
rules you already have for other users. If you put these sysctls in
`/etc/sysctl.conf` yourself, make sure the module loads from
`loader.conf`.

In a jail, the host has to do this.

### Step 8: log rotation

As root:

```sh
mkdir -p /usr/local/etc/newsyslog.conf.d
install -o root -g wheel -m 644 $SRC/deploy/freebsd/newsyslog.anetbbs.conf \
    /usr/local/etc/newsyslog.conf.d/anetbbs.conf
newsyslog -nv | grep anetbbs      # shows what it would do
```

Each log is rotated at 10 MB, keeping seven. The file names the owner as
`anetbbs:anetbbs`; change that if you chose another user.

### Step 9: nginx and HTTPS (optional)

Any web server works if it passes WebSockets through. For nginx, as root:

```sh
pkg install nginx
```

Save this as `/usr/local/etc/nginx/anetbbs.conf`, with your own domain:

```nginx
server {
    listen 80;
    server_name bbs.example.com;
    client_max_body_size 100M;

    proxy_set_header Host              $host;
    proxy_set_header X-Real-IP         $remote_addr;
    proxy_set_header X-Forwarded-For   $proxy_add_x_forwarded_for;
    proxy_set_header X-Forwarded-Proto $scheme;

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
```

Add `include anetbbs.conf;` as the first line inside `http {` in
`/usr/local/etc/nginx/nginx.conf`. FreeBSD's stock file has its own
server on port 80, and the first one gets any name it doesn't know.
(`http://localhost/` still shows nginx's own page, because the stock
server is named `localhost`.) Then:

```sh
nginx -t
sysrc nginx_enable=YES
service nginx start
```

For a Let's Encrypt certificate, with your domain already pointing here
and ports 80 and 443 reachable:

```sh
pkg install py312-certbot py312-certbot-nginx
certbot --nginx -d bbs.example.com --redirect
sysrc -f /etc/periodic.conf weekly_certbot_enable=YES      # renewal
```

Then set `TRUST_PROXY_HEADERS=true` and `SESSION_COOKIE_SECURE=true` in
`.env` and run `service anetbbs_web restart`. The first makes the BBS see
your visitors' addresses instead of nginx's. Set it only while
`WEB_BIND` is `127.0.0.1` or the port is firewalled: anyone who can reach
the BBS without going through nginx could otherwise fake their address.
The second limits the login cookie to HTTPS, so logging in over plain
HTTP stops working.

### Step 10: the web admin's buttons (optional)

Without this step, the web admin can't restart services, upgrade or
restore. Everything else in it works, and you do those three from a shell.

To switch on the service buttons, install `sudo` and the rule. Read it
first; it lists each `service` command in full:

```sh
pkg install sudo
visudo -cf $SRC/deploy/freebsd/sudoers.anetbbs
install -o root -g wheel -m 440 $SRC/deploy/freebsd/sudoers.anetbbs /usr/local/etc/sudoers.d/anetbbs
```

Upgrade and Restore also need the root-owned helpers and trusted keys.
`update-freebsd.sh` sets those up, the next time you use it.

### Step 11: check it

```sh
service anetbbs_web status
service anetbbs status
fetch -qo - http://127.0.0.1:5000/healthz
/usr/local/anetbbs/venv/bin/anetbbs-admin preflight
tail /var/log/anetbbs/anetbbs-web.log
```

`preflight` runs the same health checks as the web admin and says how to
fix what it finds. It warns about the parts you left out.

To have the sysop tools on your path, link them:

```sh
for n in anetbbs-cfg anetbbs-admin anetbbs-monitor; do
    ln -s /usr/local/anetbbs/venv/bin/$n /usr/local/bin/$n
done
```

Started as root, they switch to the `anetbbs` user before they do
anything.

---

## Upgrading by hand

`update-freebsd.sh` works on an install made this way. It needs `sudo`
and `rsync`, backs up first, and rolls back if the website won't start.
It also adds the sudo rule and the upgrade helpers from step 10 and log
rotation, adds missing settings to `.env` with their defaults, and sets
the low-port grant to what `.env` and the enabled services use.

Without it: check and unpack the new release as in step 2, then as root:

```sh
pkg install rsync
service anetbbs stop
service anetbbs_web stop
cp -Rp /usr/local/anetbbs /usr/local/anetbbs.old      # your way back
rsync -a --chown=anetbbs:anetbbs --exclude=/.env --exclude=/data/ --exclude=/logs/ \
    --exclude=/venv/ --exclude=/doors/ --exclude=/mrc/bridge/config.json \
    $SRC/ /usr/local/anetbbs/
su -m anetbbs -c /bin/sh
```

As `anetbbs`, update the Python packages and the database:

```sh
export HOME=/usr/local/anetbbs
cd /usr/local/anetbbs
env CPPFLAGS=-I/usr/local/include LDFLAGS=-L/usr/local/lib \
    venv/bin/pip install --prefer-binary -e .
venv/bin/python -m anetbbs.installer.dbschema
exit
```

It must end with `SCHEMA_OK`. As root, install the rc.d scripts you use
again (step 6), in case they changed, and start the services. Stop any
optional services along with the first two. `doors/` is left alone
because doors keep their data there; copy updated ones yourself.

## Removing it

```sh
service anetbbs stop
service anetbbs_web stop
sysrc -x anetbbs_enable anetbbs_web_enable
rm /usr/local/etc/rc.d/anetbbs /usr/local/etc/rc.d/anetbbs_web
rm -r /usr/local/anetbbs /var/log/anetbbs /var/run/anetbbs /root/anetbbs-release
pw userdel -n anetbbs
```

That includes the database and every upload; copy what you want to keep.
Then undo the optional steps you used:

| Step | Undo |
|---|---|
| Other services | `service NAME stop`, `sysrc -x NAME_enable`, remove its rc.d script |
| 7, low ports | `service anetbbs_portacl stop` before removing the user, `sysrc -x anetbbs_portacl_enable anetbbs_portacl_ports`, remove its rc.d script. If nothing else uses `mac_portacl`: `sysrc -f /boot/loader.conf -x mac_portacl_load` |
| 8, logs | remove `/usr/local/etc/newsyslog.conf.d/anetbbs.conf` |
| 9, nginx | remove `anetbbs.conf` and its `include` line, `service nginx reload`; `certbot delete` for the certificate |
| 10, buttons | remove `/usr/local/etc/sudoers.d/anetbbs` |
| 11, links | remove the links in `/usr/local/bin` |
| `update-freebsd.sh`, if you used it | remove `/usr/local/libexec/anetbbs`, `/usr/local/etc/anetbbs`, `/var/db/anetbbs`, and what steps 8, 10 and 11 add |
