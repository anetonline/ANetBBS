# ANetBBS on FreeBSD

ANetBBS runs natively on FreeBSD: the same program as on Linux, set up
with FreeBSD's own tools. Packages come from `pkg`, the services are
rc.d scripts run by `daemon(8)`, settings go through `sysrc`, logs are
rotated by `newsyslog`, and `mac_portacl(4)` lets the BBS use ports below
1024 without running as root. The BBS program never runs as root.

**Tested on:** FreeBSD 15.1-RELEASE (amd64) and 15.2-RELEASE (arm64, on a
Raspberry Pi 3 with 1 GB of memory). Other FreeBSD versions have not been
tested yet; the installer says so and carries on.

**Prefer not to run a script as root?**
[FreeBSD: installing by hand](INSTALL-FREEBSD-MANUAL.md) lists every
change this one makes and why, gives the same install as separate
commands, and shows how to try the BBS without root.

The last section, [Do it from the command line](#do-it-from-the-command-line),
lists every sysop task with its command-line way, for sysops who would
rather never open the web admin.

---

## Requirements

- FreeBSD 15.1 amd64, with root (or `sudo`) for the install.
- An internet connection while installing: the installer runs
  `pkg install` and `pip`. Pillow is built from source on FreeBSD, so
  the first install takes a while on a slow disk.
- A domain pointed at the box if you want HTTPS from Let's Encrypt.
  Telnet, SSH, rlogin, BinkP, MRC and MSP work without one.

Packages the installer adds:

| Always | `python312 py312-sqlite3 git rsync lrzsz sudo rust libffi jpeg-turbo freetype2 webp node npm` |
|---|---|
| If you choose nginx | `nginx` |
| If you choose HTTPS | `py312-certbot py312-certbot-nginx` |
| If you choose DOS doors | `dosbox-staging` (falls back to `dosbox`) |
| If you choose virus scanning | `clamav` |
| If you choose .lzh support | `lhasa` |
| If you choose terminal images | `chafa libsixel` |

## Download

Get the newest release from `https://bbs.a-net.fyi/downloads/` or
`https://github.com/anetonline/ANetBBS/releases/latest`. The FreeBSD
installer is in the same release archive as the Linux one.

```sh
fetch <the release link you copied>
tar xzf ANetBBS-vX.Y.Z.tar.gz      # replace X.Y.Z with what you downloaded
cd ANetBBS-vX.Y.Z
```

## Install

As root:

```sh
sh install-freebsd.sh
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
| `--ports` | re-apply the low-port grant after you change a port below 1024 in `.env` |
| `--uninstall` | remove the install (see [Uninstalling](#uninstalling)) |

What it sets up:

| Where | What |
|---|---|
| `/usr/local/anetbbs` | the program, `.env` and `data/` (database, files, backups) |
| user `anetbbs` | the account every BBS service runs as (no login shell) |
| `/usr/local/etc/rc.d/anetbbs*` | the rc.d services, switched on with `sysrc` |
| `/var/log/anetbbs/` | one log per service, rotated by newsyslog |
| `/usr/local/etc/sudoers.d/anetbbs` | lets the web admin restart services, upgrade and restore |
| `/usr/local/bin/anetbbs-*` | the sysop tools (`anetbbs-cfg`, `anetbbs-admin`, `anetbbs-monitor`, ...) |

The install folder and service account can be changed at the prompts;
`sysrc anetbbs_dir` and `sysrc anetbbs_service_user` record them.

### Firewall

The installer does not change pf or ipfw. At the end it lists the ports
to open for the services you chose.

### Ports below 1024

FTP (21), SMTP (25), finger (79), rlogin (513) and MSP (18) are below
1024. Rather than run as root, the installer loads `mac_portacl` and
grants exactly those ports to the `anetbbs` account; the
`anetbbs_portacl` rc.d script restores the grant at boot. After changing
one of those ports in `.env`, run `sh install-freebsd.sh --ports`.

### HTTPS

In production mode with a real domain, the installer gets a Let's
Encrypt certificate for nginx and switches on the weekly renewal in
`/etc/periodic.conf`. FTPS uses the same certificate through the
`ssl-cert` group. This was tested with a real certificate, including a
renewal dry run.

## The services

| rc.d service | What runs in it | Log |
|---|---|---|
| `anetbbs` | telnet, SSH, rlogin, FTP, PETSCII | `anetbbs.log` |
| `anetbbs_web` | the website and web admin, MSP/SYSTAT | `anetbbs-web.log` |
| `anetbbs_binkp` | BinkP (FidoNet mail) | `anetbbs-binkp.log` |
| `anetbbs_mrc_bridge` | MRC inter-BBS chat | `anetbbs-mrc-bridge.log` |
| `anetbbs_finger` | finger | `anetbbs-finger.log` |
| `anetbbs_mail` | Internet Mail (SMTP receiver) | `anetbbs-mail.log` |

```sh
service anetbbs_web restart          # as root; also start, stop, status
sysrc anetbbs_finger_enable=YES      # start finger at boot
tail -f /var/log/anetbbs/anetbbs.log
```

`daemon(8)` restarts a service that dies. Run `service ... status` as
root: the pid files are root-only, so as another user it reports "not
running" even when the service is up.

The web admin's **Service Control Center** shows the same services, with start,
stop and restart buttons, logs, and memory and CPU use.

## Door games

- **JavaScript doors** (LORD and the other bundled ones) run with Node
  from `pkg`.
- **ANetDRAW** ships as a native FreeBSD build.
- **DOS doors** run in DOSBox-staging, if you chose it at install time.
- **ANetSIMS** is a Linux-only program and is not offered on FreeBSD.

## Upgrading

Two ways, both with a backup first and an automatic rollback if the new
version won't start:

- **Web admin → Upgrades.** Downloads, checks the release signature and
  checksum, and upgrades.
- **From a shell.** Unpack the new release and, as root, from its folder:

  ```sh
  sh update-freebsd.sh              # --install-dir PATH if not /usr/local/anetbbs
  ```

The update backs up `.env`, the database and the code to
`data/backups/anetbbs-backup-<time>/` (keeping the newest three), copies
the new files, updates Python packages, adds new `.env` settings,
updates the database, refreshes the rc.d scripts, sudo rule, log
rotation and low-port grant, and restarts. If the website doesn't come
back, everything is put back as it was. Your `.env`, `data/` and the
MRC bridge settings are never replaced.

## Uninstalling

```sh
sh install-freebsd.sh --uninstall
```

This removes the program, its data, the services, the `anetbbs` account
and the system files it added. Let's Encrypt certificates, the
`ssl-cert` group and the weekly certbot renewal are left in place, since
other sites may use them; the uninstaller says how to remove a
certificate.

## Differences from Linux

- rc.d services and `service`/`sysrc` instead of systemd and
  `systemctl`. Messages in the web admin show the FreeBSD command.
- Ports below 1024 through `mac_portacl` instead of Linux capabilities.
- Its own install and update scripts (`install-freebsd.sh`,
  `update-freebsd.sh`) in the same release archive.
- ANetSIMS is not available.

---

## Do it from the command line

Everything a sysop does in the web admin can be done from a shell, with
two tools that change the same database and `.env` the web admin does:

- **`anetbbs-cfg`**: full-screen menus, like Synchronet's SCFG. See
  [28 — anetbbs-cfg](28-anetbbs-cfg.md) for its keys and screens.
- **`anetbbs-admin`**: one command per task, for scripts and cron. Add
  `--json` for machine-readable output, or `--help` after any command.

Both work on Linux and Windows too. Run them as the `anetbbs` account
or as root: started as root, they switch to the account that owns the
BBS database before touching anything, so no file ends up root-owned
and unreadable to the services.

Settings in `.env` take effect when the affected service restarts
(`service anetbbs restart`, or the service named in the setting's
group); database settings take effect at once.

### Everyday operations

| Task | Command line |
|---|---|
| Health check | `anetbbs-admin preflight` (exit status 1 if a check fails) |
| Who's online, node spy, kick | `anetbbs-monitor`, or `anetbbs-cfg` → Users & Security → Online Now |
| Service status, start, stop, restart | `service anetbbs_web status` and so on, as root |
| Logs | `/var/log/anetbbs/*.log`; door crashes: `anetbbs-admin door-errors` |
| Sysop broadcast | `anetbbs-admin broadcast "Down at noon" --minutes 30` |
| MOTD, taglines, newsletter, chat bans, IRC presets | `anetbbs-cfg` → Messaging & Announcements |
| Scheduled events (and run one now) | `anetbbs-cfg` → Scheduled Events |
| Check a host's ports | `anetbbs-admin connection-test bbs.example.com` |

### Users

| Task | Command line |
|---|---|
| List or search accounts | `anetbbs-admin user list --search bob`; `--pending`; `--inactive-days 90` |
| One account | `anetbbs-admin user show bob` |
| New account | `anetbbs-admin user create bob bob@example.com` (prints a random password) |
| Set a password | `anetbbs-admin user passwd bob --prompt`, or `--password-stdin`, or neither for a random one |
| Level, admin, lock, verify | `anetbbs-admin user set bob level=50 locked=no admin=no` |
| Rename, change email | `anetbbs-admin user rename bob robert`; `user email bob new@example.com` |
| Approve a new user | `anetbbs-admin user approve bob` |
| Delete | `anetbbs-admin user delete bob`; with everything they wrote: `--purge --confirm bob` |
| Access flags, time budget, sysop notes | `anetbbs-cfg` → Users & Security → Users |
| IP bans, allowlist, word filters, auto-ban | `anetbbs-cfg` → Users & Security |
| Profile fields, new-user questions, security questions, password recovery | `anetbbs-cfg` → Users & Security |

Passwords are never taken on the command line, where other users of
the box could see them in the process list.

### Messages, echomail and the hub

| Task | Command line |
|---|---|
| Boards, moderators | `anetbbs-cfg` → Boards & Message Areas |
| Networks, areas, AreaFix, bulk area changes, echolist import | `anetbbs-cfg` → Echomail Networks & Areas |
| Poll a network now | `anetbbs-admin poll fsxNet` (exit status 1 if the poll failed) |
| Bad areas, unclaimed netmail, AKAs, file requests | `anetbbs-cfg` → Echomail Networks & Areas |
| Hub: downlinks, hold queue, join requests, nodelist | `anetbbs-cfg` → Echomail Hub |
| Internet Mail settings | `anetbbs-cfg` → Internet Mail |

### Files

| Task | Command line |
|---|---|
| File areas, categories | `anetbbs-cfg` → File Areas |
| Upload review queue, quotas | `anetbbs-cfg` → File Areas |
| File echoes, TIC and hatch logs | `anetbbs-cfg` → File Areas |
| Scan every file for viruses | `anetbbs-cfg` → File Areas → Virus Scan All Files |

### Games

| Task | Command line |
|---|---|
| Doors, categories, active sessions | `anetbbs-cfg` → Games |
| InterBBS sharing (Wall, Last Callers, scores, fsxNet) | `anetbbs-cfg` → Games → InterBBS Sharing |
| DoorParty, the MUD world, the TW2 reset | `anetbbs-cfg` → Games |
| Door error log | `anetbbs-admin door-errors` (`--clear` to empty it) |

### Website, menus and screens

| Task | Command line |
|---|---|
| Themes, webhooks, RSS feeds, social posting, BBS directory, dial-out | `anetbbs-cfg` → Website & Directory |
| BBS menus and items | `anetbbs-cfg` → BBS Menus (`I` loads a menu screen from a `.ans` file) |
| PETSCII menus, login modules, translations, galleries | `anetbbs-cfg` |
| ANSI and text screens | edit the files in `data/mods/` (see [35 — mods directory](35-mods-directory.md)) |
| Add-ons | `anetbbs-admin addon list`, `addon install console`, `addon enable lightbar_doors` |

Drawing ANSI art and building a theme's colours are visual jobs: use
the web ANSI editor and theme builder, or any ANSI editor and then load
or copy the file as above. For a live view from a shell, `anetbbs-monitor`
shows callers, activity and logs.

### Settings

| Task | Command line |
|---|---|
| Ports, services, BinkP, MRC, FTP, mail and every other `.env` setting | `anetbbs-cfg` → System / Network Settings, or edit `/usr/local/anetbbs/.env` |
| A port below 1024 changed | `sh install-freebsd.sh --ports`, as root |

### Backups, restore and upgrades

| Task | Command line |
|---|---|
| Copy the database | `anetbbs-admin backup db` (checked copy in `data/backups/`; `--out FILE` to choose) |
| Copy `.env` | `anetbbs-admin backup env` |
| List update snapshots | `anetbbs-admin backups` |
| Restore from a snapshot | `anetbbs-admin restore db anetbbs-backup-<time> --yes` (or `env`) |
| Delete old snapshots | `anetbbs-cfg` → Backups |
| Upgrade | `sh update-freebsd.sh` from the new release's folder, as root |

`anetbbs-admin backup db` uses SQLite's online backup, so the BBS can
stay up, and checks the copy's integrity before keeping it. A database
restore stops the services, puts the old database back and starts them
again; if anything fails on the way, the current database is put back.

A nightly database copy from root's crontab (each copy gets its own
dated name in `data/backups/`; `backup` never overwrites a file):

```
15 3 * * * /usr/local/bin/anetbbs-admin backup db
```
