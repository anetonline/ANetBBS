# ANetBBS on macOS

ANetBBS runs natively on macOS: the same program as on Linux, set up
with macOS's own tools. Packages come from Homebrew, each service is a
launchd LaunchDaemon that starts at boot, logs go to
`/Library/Logs/anetbbs/` and are trimmed hourly, and the BBS runs as a
hidden service account. The BBS program never runs as root; root only
installs the system files.

**Apple Silicon only** (M1 and later). Intel Macs are not supported:
see [Why not Intel Macs](#why-not-intel-macs).

**Tested on:** macOS 15 and macOS 26 on Apple Silicon, on GitHub's
Macs. Each change is checked there with real installs in all three
modes, the web admin's service buttons, switching a service off and on,
an update, a database restore, log trimming and an uninstall. Not yet
tested: HTTPS with a real certificate (it needs a domain pointing at the
Mac), the web admin's Upgrade button from one release to the next, and
a sysop running it on their own Mac. Reports are welcome.

---

## Requirements

- A Mac with Apple Silicon, macOS 15 or 26, and an administrator
  account (for `sudo`).
- **Homebrew**, installed by you from [brew.sh](https://brew.sh) before
  you start. The installer checks for it and stops with instructions if
  it is missing; it never installs Homebrew itself. Packages are
  installed with `brew` as the account that owns Homebrew (yours),
  never as root.
- An internet connection while installing: the installer runs
  `brew install` and `pip`.
- A domain pointed at the Mac if you want HTTPS from Let's Encrypt.
  Telnet, SSH, BinkP, MRC and MSP work without one.

Homebrew packages the installer adds:

| Always | `python@3.12 rsync lrzsz node` |
|---|---|
| If you choose nginx | `nginx` |
| If you choose HTTPS | `certbot` |
| If you choose DOS doors | `dosbox-staging` |
| If you choose virus scanning | `clamav` |
| If you choose .lzh support | `lhasa` |
| If you choose terminal images | `chafa libsixel` |

### Keep the Mac awake

A BBS has to be reachable when nobody is at the Mac. In **System
Settings → Energy** (on a laptop, **Battery → Options**), turn on
*Prevent automatic sleeping when the display is off* and *Start up
automatically after a power failure*. From a shell:

```sh
sudo pmset -a sleep 0 disksleep 0
```

With **FileVault** on, a Mac that restarts waits at the login screen
for a password before it unlocks its disk, and the BBS starts only
after that. To restart once without that stop (after a macOS update,
say), use `sudo fdesetup authrestart`.

## Download

Get the newest release from `https://bbs.a-net.fyi/downloads/` or
`https://github.com/anetonline/ANetBBS/releases/latest`. The macOS
installer is in the same release archive as the Linux one.

```sh
curl -LO <the release link you copied>
tar xzf ANetBBS-vX.Y.Z.tar.gz      # replace X.Y.Z with what you downloaded
cd ANetBBS-vX.Y.Z
```

## Install

```sh
sudo bash install-macos.sh
```

It asks the same questions as the Linux installer: install mode
(**production** with nginx and HTTPS, **behind** another web server you
already run, or **test** on 127.0.0.1), BBS name, the sysop account,
ports, and which services and extras to install. `--defaults` accepts
every default; the sysop password is then generated and shown once at
the end.

| Option | What it does |
|---|---|
| `--defaults` | accept every default |
| `--force` | also rewrite `.env` and the database of an existing install |
| `--service NAME on\|off` | start or stop running one service later (see [The services](#the-services)) |
| `--uninstall` | remove the install (see [Uninstalling](#uninstalling)) |

What it sets up:

| Where | What |
|---|---|
| `/usr/local/anetbbs` | the program, `.env` and `data/` (database, files, backups) |
| account `_anetbbs` | the hidden account every BBS service runs as (no login, not on the login screen) |
| `/Library/LaunchDaemons/anetbbs*.plist` | one LaunchDaemon per service, started at boot |
| `/Library/Logs/anetbbs/` | one log per service, trimmed hourly |
| `/var/log/anetbbs/` | logs of upgrades, restores, nginx and certificate renewal |
| `/etc/sudoers.d/anetbbs` | lets the web admin restart services, upgrade and restore |
| `/usr/local/libexec/anetbbs/` | the two root-run helpers behind the web admin's Upgrade and Backups pages |
| `/usr/local/etc/anetbbs/install.conf` | where the install is, and its account |
| `/usr/local/bin/anetbbs-*` | the sysop tools (`anetbbs-cfg`, `anetbbs-admin`, `anetbbs-monitor`, ...) |

The install folder and service account can be changed at the prompts.

### Firewall

The installer does not change the macOS firewall. If it is on
(**System Settings → Network → Firewall**), allow incoming connections
for the programs the installer names at the end (the BBS's Python and,
with nginx, nginx). On your router, forward the ports it lists to the
Mac.

### Ports below 1024

macOS lets any account listen on ports below 1024 on all of the Mac's
addresses, so finger (79), MSP (18), SYSTAT (11), FTP (21), SMTP (25)
and rlogin (513) need no special grant, unlike Linux and FreeBSD. It
does refuse such a port on **one** address, such as 127.0.0.1: leave
those services listening on all addresses (`0.0.0.0`, the default).

### HTTPS

In production mode with a real domain, the installer runs nginx in
front of the website and gets a Let's Encrypt certificate (certbot's
webroot method), then writes the HTTPS site. A daily
`anetbbs-certbot-renew` LaunchDaemon renews the certificate when it is
due. FTPS uses the same certificate through the `ssl-cert` group.

nginx runs as the `anetbbs-nginx` LaunchDaemon. If the Mac already runs
Homebrew's nginx as a system service (`sudo brew services start
nginx`), the installer uses that one instead. Either way the site is
`/opt/homebrew/etc/nginx/servers/anetbbs.conf`; Homebrew's `nginx.conf`
already loads that folder and is not changed.

## The services

| LaunchDaemon | What runs in it | Log |
|---|---|---|
| `anetbbs` | telnet, SSH, rlogin, FTP, PETSCII | `anetbbs.log` |
| `anetbbs-web` | the website and web admin, MSP/SYSTAT | `anetbbs-web.log` |
| `anetbbs-binkp` | BinkP (FidoNet mail) | `anetbbs-binkp.log` |
| `anetbbs-mrc-bridge` | MRC inter-BBS chat | `anetbbs-mrc-bridge.log` |
| `anetbbs-finger` | finger | `anetbbs-finger.log` |
| `anetbbs-mail` | Internet Mail (SMTP receiver) | `anetbbs-mail.log` |

```sh
launchctl print system/anetbbs-web | grep -E 'state|pid'   # status; no sudo needed
sudo launchctl kickstart -k system/anetbbs-web             # restart
sudo bash install-macos.sh --service finger on             # start finger, and at every boot
sudo bash install-macos.sh --service finger off            # stop it, and not at boot
sudo tail -f /Library/Logs/anetbbs/anetbbs.log
```

`--service` takes `finger`, `binkp`, `mail`, `mrc-bridge` or `anetbbs`,
and is run from the release folder like the installer. For finger,
BinkP and mail it also sets `FINGER_ENABLED`, `BINKP_ENABLED` or
`MAIL_ENABLED` in `.env`. The website (`anetbbs-web`) always runs.

launchd restarts a service that stops. The web admin's **Service
Control Center** shows the same services, with start, stop and restart
buttons, logs, and memory and CPU use.

Logs are trimmed by the hourly `anetbbs-logrotate` LaunchDaemon, which
runs as `_anetbbs`: a log over 10 MB is copied to `NAME.log.1.gz` and
emptied, and the newest seven copies are kept.

## Door games

- **JavaScript doors** (LORD and the other bundled ones) run with Node
  from Homebrew.
- **DOS doors** run in DOSBox-staging, if you chose it at install time.
- **ANetDRAW** needs a native macOS build, which comes with a later
  ANetDRAW release; until then it is not listed.
- **ANetSIMS** and other bundled Linux programs don't run on macOS and
  are not offered.
- **MRC** uses the native bridge; the 'mystic' MRC backend runs a
  Linux-only program.

## Upgrading

Two ways, both with a backup first and an automatic rollback if the new
version won't start:

- **Web admin → Upgrades.** Downloads, checks the release signature and
  checksum, and upgrades.
- **From a shell.** Unpack the new release and, from its folder:

  ```sh
  sudo bash update-macos.sh         # --install-dir PATH if not /usr/local/anetbbs
  ```

The update backs up `.env`, the database and the code to
`data/backups/anetbbs-backup-<time>/` (keeping the newest three), copies
the new files, updates Python packages, adds new `.env` settings,
updates the database, refreshes the LaunchDaemons, sudo rule, web
helpers and log trimming, and restarts. If the website doesn't come
back, everything is put back as it was. Your `.env`, `data/` and the
MRC bridge settings are never replaced.

## Uninstalling

```sh
sudo bash install-macos.sh --uninstall
```

It asks for the service account and install folder (Enter keeps the
recorded ones) and for the full path once more to confirm. It removes
the program, its data, the LaunchDaemons, the `_anetbbs` account, the
nginx site and the system files it added. The Homebrew packages stay
(`brew uninstall` them if nothing else uses them), and so do Let's
Encrypt certificates and the `ssl-cert` group, since other sites may
use them; the uninstaller says how to remove a certificate.

## Why not Intel Macs

Homebrew 7.0.0 (September 2026) moved Intel Macs to its lowest support
tier: it no longer builds ready-made packages for them, so every package
compiles from source (a test install sat for over an hour in
`brew install`), and Homebrew ends Intel support entirely in September
2027. Apple's macOS 27 and GitHub's test Macs drop Intel too, so there
would be nothing left to test an Intel install on. ANetBBS on an Intel
Mac would need a Linux install instead (in a virtual machine, say).

## Differences from Linux

- launchd LaunchDaemons and `launchctl` instead of systemd and
  `systemctl`; `install-macos.sh --service` instead of
  `systemctl enable`/`disable`. Messages in the web admin show the macOS
  command.
- Homebrew instead of the system package manager, always run as its
  owner.
- No grant is needed for ports below 1024 (see above).
- Its own install and update scripts (`install-macos.sh`,
  `update-macos.sh`) in the same release archive.
- ANetSIMS and the 'mystic' MRC backend are not available.

## Do it from the command line

The sysop tools are the same as on Linux and FreeBSD: `anetbbs-cfg`
(full-screen menus) and `anetbbs-admin` (one command per task). The
[FreeBSD guide's command-line section](INSTALL-FREEBSD.md#do-it-from-the-command-line)
lists every task; on macOS, use `sudo` for the commands it runs as
root, and these in place of its FreeBSD ones:

| Task | macOS |
|---|---|
| Service status, restart | `launchctl print system/anetbbs-web`; `sudo launchctl kickstart -k system/anetbbs-web` |
| Start or stop running a service | `sudo bash install-macos.sh --service NAME on\|off` |
| Logs | `/Library/Logs/anetbbs/*.log` |
| A port below 1024 changed | nothing to do; restart the service |
| Upgrade | `sudo bash update-macos.sh` from the new release's folder |
| Nightly database copy | `sudo crontab -e`, then `15 3 * * * /usr/local/bin/anetbbs-admin backup db` |
