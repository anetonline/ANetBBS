# ANetBBS v1.2.4 — FreeBSD, and every sysop task from the command line

### FreeBSD

- ANetBBS now runs natively on FreeBSD (tested on FreeBSD 15.1 amd64),
  from the same release archive. `install-freebsd.sh` installs packages
  with `pkg`, runs each part of the BBS as an rc.d service under
  `daemon(8)` as the unprivileged `anetbbs` account, rotates logs with
  newsyslog, and uses `mac_portacl(4)` for ports below 1024 instead of
  running as root. Optional nginx, Let's Encrypt (tested with a real
  certificate and renewal), DOSBox-staging, ClamAV, lhasa and terminal
  image tools.
- `update-freebsd.sh` updates an install with a backup first and an
  automatic rollback if the web service doesn't come back. The web
  admin's Upgrades button, the Backups restore buttons and the Service
  Control Center (start, stop, restart, logs, memory and CPU) work on
  FreeBSD.
- ANetDRAW ships as a native FreeBSD build. ANetSIMS, a Linux-only
  program, is not offered on FreeBSD.
- New guide: [INSTALL-FREEBSD.md](docs/INSTALL-FREEBSD.md).

### Every sysop task from the command line (all platforms)

- `anetbbs-cfg` gains screens for everything the web admin changes:
  messaging (taglines, MOTD, broadcasts, newsletters, chat bans, IRC
  presets), every user task (flags, time budgets, notes, approval,
  inactive users, profile fields, questionnaires, password recovery,
  IP allowlist), file administration (upload review, quotas, file
  echoes, TIC and hatch logs, virus scan, board moderators), echomail
  operations (poll, test, AreaFix, bulk area changes, echolist import,
  bad areas, unclaimed netmail, AKAs, FREQ), hub management (downlinks,
  hold queue, join requests, nodelist), the website and BBS directory
  (themes, webhooks, RSS, social posting, dial-out, connection test),
  games (InterBBS sharing, DoorParty, the MUD world, the door error log,
  the Trade Wars reset), loading a menu's ANSI screen from a `.ans`
  file, and restoring a backup. The web admin and `anetbbs-cfg` now use
  the same code for these rules.
- New `anetbbs-admin` command, one command per job for scripts and
  scheduled tasks: preflight, database and `.env` backups (checked, never
  overwriting), restore, broadcasts, account lookup and changes, echomail
  polls, the door error log, connection tests and add-ons. `--json` gives
  machine-readable output. Passwords are never taken on the command line.
- Started as root, `anetbbs-cfg` and `anetbbs-admin` switch to the
  account that owns the BBS database first, so no file is left owned by
  root.
- The FreeBSD guide lists every admin task with its command-line way.

### Fixes (all platforms)

- Web admin: a long echomail poll error is shown in full on its own line
  instead of running out of its column, and a wide file description in
  the Full view scrolls inside its box instead of stretching the page.
- File descriptions no longer show Synchronet Ctrl-A colour codes as
  stray characters ("◁N", "◁H" on the web, smileys on a terminal). The
  codes are removed when a description is read from an archive, and when
  one is listed, so descriptions cached before this update are clean too.
- SSH: resizing the terminal window no longer logs the caller off.
- Hanging up at the login "scan for new messages?" question now ends the
  session cleanly.
- MRC: chat pacing to the hub stays at the configured spacing on a busy
  host; latency under 10 ms no longer shows as "1msms".
- Web IRC: server notices go to the server tab instead of opening stray
  tabs, and the joined channel opens after connecting.
- Bundled door programs are shipped executable; before, ANetDRAW and
  ANetSIMS could refuse to start with "Native door not executable".
- JavaScript doors find Node.js on the PATH when `NODEJS_PATH` is unset.
- DOS doors run under DOSBox-staging without a display.
- Updates no longer set `CLAMSCAN_PATH=/usr/bin/clamscan` in `.env`,
  which turned upload scanning off where clamscan lives elsewhere.
- Update backups leave out the pip, Rust and npm caches kept in the
  install folder, which made backups large and slow.
- A fresh install's database files are all created owner-only.
- `anetbbs-cfg`: long values are no longer cut off when edited; log
  lines no longer appear on top of the screen; settings missing from
  `.env` show and keep their real defaults instead of being saved as
  0, false or blank; changing a casino setting turns InterBBS score
  sharing off as the web admin does.
- The door error log page reads only the end of a large log.
- Windows: the Upgrades page points to the Control Center's Check for
  updates instead of showing an install button that could not work;
  preflight checks the ANetBBS service instead of Linux sudo settings.
  Web admin hints name each platform's own commands.
- Linux installs and updates also put `anetbbs-console` (the ANetBBS
  Console add-on's launcher) on the PATH, as `anetbbs-symlinks` already
  did.
- Bundles ANetDRAW v0.3.1.
