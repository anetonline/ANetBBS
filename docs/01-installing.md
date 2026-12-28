# Quick Start

This page covers the full-featured `install.sh` path on Linux with
`sudo`. Other setups:

> - **No root/sudo on this box, or would rather not run a 2,000+ line
>   script as root?** See
>   **[01b — No-Root Quick Start](01b-no-root-install.md)** — a
>   complete, verified path to a fully working BBS (web UI, telnet,
>   SSH) using nothing but your own account.
> - **Prefer Docker?** See [`22-containers.md`](22-containers.md) —
>   pre-built images published on every release, no build needed.
> - **On Windows?** See
>   **[INSTALL-WINDOWS.md](INSTALL-WINDOWS.md)** — the native Windows
>   installer (requirements below), or WSL2 / Docker Desktop.
> - **On FreeBSD?** See **[INSTALL-FREEBSD.md](INSTALL-FREEBSD.md)** —
>   `install-freebsd.sh`, in the same release archive.
> - **On a Mac?** See **[INSTALL-MACOS.md](INSTALL-MACOS.md)** —
>   `install-macos.sh`, in the same release archive (Apple Silicon only).
>
> The rest of this page assumes Linux with `sudo`.

## Requirements

### Linux (`install.sh`)

- Linux (Ubuntu 22.04+ or Debian 12+ recommended)
- Python 3.10+ (3.12 preferred — the installer looks for `python3.12`
  first, falling back to 3.11, 3.10, then plain `python3`)
- ~500 MB disk for app + venv, plus space for `data/`
- Open TCP ports for any protocols you want exposed
  (default: 5000 web, 2233 telnet, 2234 SSH, 513 rlogin,
  21 + 40000-40050 FTP if enabled)

### Windows (native installer)

- 64-bit Windows 10 version 1809 or newer, Windows 11, or Windows
  Server 2019 or newer (Windows 10 22H2 / Windows 11 recommended)
- Any 64-bit (x64) processor; 2+ cores recommended
- 2 GB memory minimum, 4 GB recommended (about 650 MB in use with
  every service running, about 360 MB with only web + terminal)
- ~500 MB disk free (a full install is about 380 MB), plus space for
  `data\`
- An administrator account and an internet connection while
  installing; Setup downloads Python 3.14 and, if ticked, Node.js,
  DOSBox-X, SEXYZ and ClamAV (ClamAV needs about 180 MB more disk and
  up to 1 GB of memory while it scans an upload; without it Microsoft
  Defender scans uploads)
- Windows' OpenSSH Client for **Check for updates** (Windows 10/11
  normally have it; on Windows Server add it with
  `Add-WindowsCapability -Online -Name OpenSSH.Client~~~~0.0.1.0`)
- The same open TCP ports as on Linux for the protocols you enable

Full details: [INSTALL-WINDOWS.md](INSTALL-WINDOWS.md#requirements).

## Fresh install

```bash
# extract the release tarball (replace X.Y.Z with whatever version
# you actually downloaded from the BBS's /downloads/ page or GitHub
# Releases -- the exact filename below is illustrative, not literal)
tar xzf ANetBBS-vX.Y.Z.tar.gz
cd ANetBBS-vX.Y.Z

# run the installer
sudo bash install.sh
```

The wizard asks every question it needs, roughly in this order:

- **Install mode** (`production` / `behind` / `test`) — this is the
  *first* question and changes several other defaults (web port,
  whether nginx+SSL get offered, etc.). `production` = full public BBS
  with HTTPS via Let's Encrypt; `behind` = you already have your own
  reverse proxy/TLS in front; `test` = local/LAN, no domain needed.
- **BBS name + description**
- **System service user** + **install directory**
- **Sysop username** (your own login handle) + **sysop password**
  (leave blank to auto-generate one — it's written to
  `data/admin_password.txt` either way)
- **Domain / hostname** + **web / telnet / SSH ports**
- **Enable Telnet? Enable SSH? Enable nginx reverse proxy?**
- **Install the MRC bridge (inter-BBS chat)?** *(if yes)* **MRC
  connection backend: `native`** (ANetBBS's own bridge, the default)
  **or `mystic`** (runs the real vendored Mystic BBS multiplexer
  client as a subprocess instead) — see
  [27 — MRC chat](27-mrc-chat.md) for the difference.
- **Enable inter-BBS Instant Messaging (MSP/SYSTAT — privileged ports
  18/11)? Enable Finger (privileged port 79)? Enable BinkP (FidoNet
  inbound mail, port 24554)? Enable Internet Mail (SMTP receiver,
  privileged port 25)?** Internet Mail needs an MX record and a host
  that doesn't block port 25; see [19 — Internet Mail](19-email.md).
- *(if nginx enabled)* **Enable SSL via Let's Encrypt?**
- **Optional extras**: DOSBox-staging (DOS door games), dosemu2
  (`door_dosemu` game type — TW2002-style doors needing a real
  FOSSIL/COM1), ClamAV (upload virus scanning), lhasa (.lzh archive
  descriptions), chafa + libsixel-bin (terminal image viewing — RSS
  reader and Image Gallery), Mystic BBS runtime (.mps door support) —
  each its own yes/no, all default **no**.
- **Configure UFW firewall** to open the ports you just enabled?
  (default **no**) — this prompt only appears in `production` mode;
  `test` and `behind` installs skip it (test mode is local-only, and
  `behind` mode assumes your own reverse proxy/firewall already
  handles this).

Number of concurrent terminal nodes (telnet/SSH/rlogin) and echomail
enable/disable are **not** wizard prompts — they default on
(`BBS_NODES=8`, `ECHOMAIL_ENABLED=true`) and are changed later via
`.env` or Admin → Settings, not during install. (Door games have
their own, separate concurrency cap, `GAMES_MAX_NODES=10`, also not a
wizard prompt.)

It then, without any further prompts:

1. Generates a strong random `SECRET_KEY` and writes `.env` (skips
   this if `.env` already exists — re-run with `--force` to
   regenerate it).
2. Creates `data/`, `logs/`, etc.
3. Builds a Python venv and runs `pip install -e .`.
4. Initializes the SQLite database and seeds your admin user.
5. Installs systemd unit files (paths and service user substituted for
   *this* install — no `/opt/anetbbs` hardcoding unless that's where
   you actually installed it) and **enables + starts every service you
   said yes to** — there's no separate manual `systemctl enable --now`
   step needed.
6. Runs a set of post-install health checks and prints a summary.

Visit `http://<your_host>:<web_port>/` (port 5000 by default in
`production` mode, 8080 in `test`/`behind` mode) and log in with the
sysop credentials from the wizard.

## Re-running the wizard

Safe to re-run. It won't touch an existing `.env` — it just skips
regenerating it and prints "already exists — skipping (use `--force`
to overwrite)". Pass `--force` if you actually want it to overwrite
your current config.

## Alternative: the Python installer toolchain

Separate from `install.sh`/`update.sh` above, four console-script
entry points ship with the package itself and become reachable the
moment you `pip install -e .` (e.g. via the manual-install path in
`docs/INSTALL.md`):

- **`anetbbs-install`** (`anetbbs/installer/wizard.py`) — a shorter,
  self-contained interactive Python installer, and the basis of the
  no-root path in **[01b](01b-no-root-install.md)**. Asks install
  directory, BBS branding, ports, `BBS_NODES`, echomail on/off, and
  sysop credentials; writes `.env`, creates the venv, runs
  `pip install -e .`, initializes the database + seeds the sysop
  account, offers a choice of how to keep it running (system-wide
  systemd — needs root; a systemd **user** service — no root, survives
  logout via `loginctl enable-linger`; or none at all), and attempts
  `/usr/local/bin` command symlinks (best-effort — silently skipped,
  not fatal, if that directory isn't writable without root).
- **`anetbbs-upgrade`** (`anetbbs/installer/upgrade.py`) — point it at a
  release tarball or extracted directory. Backs up `data/`, `.env`, and
  `logs/` to a timestamped directory, rsyncs the new code in, reinstalls
  Python deps, runs schema migrations, restarts services, probes
  `/healthz`, and offers automatic rollback to the backup if the health
  check fails. These tools run from the BBS's own venv, which the service
  account can modify: on a systemd install, run them as that account, not
  as root, and use `update.sh` from a root-owned copy of the release for
  root-level upgrades.
- **`anetbbs-symlinks`** / **`anetbbs-cleanup`** (`symlinks.py`,
  `cleanup.py`) — smaller helpers the two wizards above call
  internally; also runnable standalone.

`install.sh` and `update.sh` never call any of these — it's a
completely separate, lighter-weight toolchain. Reach for it for a
minimal or scripted install where the long interactive `install.sh`
prompt sequence (install-mode selection, nginx, optional-dependency
prompts, etc.) is more than you need.

**Known gaps vs. `install.sh`** — worth knowing before you pick this
path:

- No install-mode concept at all (no `production` / `behind` / `test`
  choice) — it always writes `FLASK_ENV=production`.
- No nginx or Let's Encrypt/SSL prompts — TLS termination is entirely
  on you afterward.
- No Finger or BinkP prompts — neither gets set up; do that by hand
  afterward (`docs/INSTALL.md` §5 for Finger, §8 for BinkP). MSP/SYSTAT are explicitly
  written as *disabled* (`MSP_ENABLED=false`/`SYSTAT_ENABLED=false`) —
  both bind privileged ports (18/11) this wizard has no way to grant
  capability for, so leaving them at `config.py`'s own default of
  `true` would log a permission-denied bind failure on every boot for
  every install this wizard creates, root or not. Turn them back on
  in `.env` if you have root and want them (`docs/INSTALL.md` §6
  covers the capability grant).
- No UFW/firewall step.
- `wizard.py` writes `IDLE_TIMEOUT_SECONDS=0` into `.env` — that's
  different from the `Config` class default of `1800` (30 minutes)
  that an `install.sh`/manual install without an explicit override
  gets. `0` means idle terminal sessions are never force-disconnected;
  if you use this installer, that's worth changing on purpose rather
  than by surprise.

If you want everything `install.sh` sets up — nginx, SSL, UFW,
MSP/SYSTAT/Finger/BinkP — use `install.sh`. The Python installer
toolchain is a lighter, scriptable alternative, not a superset of it.

## Putting nginx in front

Copy `deploy/anetbbs-nginx.conf.template` to
`/etc/nginx/sites-available/anetbbs.conf`, edit the `server_name`,
symlink it to `sites-enabled/`, and reload nginx. The template handles:

- HTTPS via certbot
- WebSocket upgrade for SocketIO + the MRC bridge
- `auth_request` gating of the MRC WebSocket so only logged-in users
  can chat

(If you picked `production` mode in the wizard, this is already done
for you.)

## What the install lays down

| Path                         | Purpose                       |
| ---------------------------- | ----------------------------- |
| `/opt/anetbbs/`              | code (default)                |
| `data/`                      | uploads, avatars, SQLite DB   |
| `data/personal_pages/`       | sysop + per-user web pages    |
| `data/admin_password.txt`    | auto-generated sysop password (if you left it blank) |
| `logs/`                      | app logs                      |
| `venv/`                      | Python virtual env            |
| `.env`                       | runtime config (mode 0600)    |

## Migrating users from another BBS

Coming from Synchronet or Mystic and want to bring your existing user
accounts over instead of starting from scratch? `anetbbs-import-users`
(installed as a console script; also runnable as `python
tools/import_users.py`) reads a Synchronet `user.dat` or Mystic
`users.dat` file directly and creates matching ANetBBS accounts.

```sh
# Dry-run first — shows what would be imported, touches nothing
anetbbs-import-users --dry-run synchronet /sbbs/data/user/user.dat

# Live import, with placeholder emails generated from your domain
anetbbs-import-users synchronet /sbbs/data/user/user.dat \
    --email-domain mybbs.net
```

Passwords are never migrated (the two systems use incompatible
hashing) — each imported account gets a random 16-character temporary
password, written to a CSV report (`--report`, default
`import_report.csv`) alongside each user's handle, so you can notify
them individually. `--on-conflict skip|update|rename` controls what
happens when an imported username already exists locally.

## After install — see the [launch checklist](02-sysop-daily-ops.md)
