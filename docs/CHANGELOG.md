# ANetBBS Changelog

Current private test candidate: **`v1.2.15`** (December 2026). This file covers `v1.0.0`
onward, which follows standard semantic versioning — patch releases are
`v1.0.1`, `v1.0.2`, and so on. The full internal beta build-number
history (`v1.0a1.1` through `v1.0b2.239`) that got the project to this
release is preserved in
[`CHANGELOG-beta.md`](CHANGELOG-beta.md).

## v1.2.15 — Clean stops, with callers online

- Stopping, restarting or updating the BBS while someone was connected
  could take 90 seconds on Python 3.12 or later, after which the BBS was
  killed. Terminal workers took about 12 seconds. The BBS now hangs up on
  its callers and stops within seconds.
- Doors: at a stop, systemd also ended running doors at once, so a game
  could be lost instead of saved. Doors now get the same time to save as
  after a hang-up (up to 10 seconds). `anetbbs.service` has two new
  settings for this, `KillMode=mixed` and `TimeoutStopSec=45`. Updating
  adds them to an existing install, unless the sysop has set them.
- MRC bridge: a connected chat client could hold up a stop for 45
  seconds, or for good. The bridge now signs off from the hub and stops
  at once, and web and terminal chat reconnect by themselves.
- Downloads: asking for a file's checksum no longer writes a file on the
  server, and a large file is read only once until it changes. A
  published `.sha256` file next to a download is still used if it holds a
  real SHA-256 checksum.

## v1.2.14 — Instant chat between workers, ANetSIMS on ARM, quieter logs

- Terminal workers: with `TERMINAL_WORKERS` set to 2 or more, node chat,
  whispers and join/leave notices between callers on different workers
  now arrive at once. Before, they could take up to a second. On a
  Raspberry Pi 3 with two workers, half the test messages arrived within
  21 milliseconds, and the slowest took 35.
- ANetSIMS now runs on 64-bit ARM Linux, such as a Raspberry Pi with a
  64-bit system. Only an x86-64 program was included before, so the door
  was listed on a Pi but could not start. Updating switches an existing
  entry to the right program. On 32-bit ARM, which has no ANetSIMS
  program, the door is no longer added, and an existing entry is turned
  off. An entry pointing to a sysop's own copy is left alone.
- Logs: when a caller hung up while the BBS was still sending, the log
  could fill with `socket.send() raised exception` lines. Output to a
  closed connection is now dropped. A door that is saving a game after a
  hang-up still gets its time to finish.
- FreeBSD: `update-freebsd.sh` now uses FreeBSD's ready-made
  `cryptography` and `bcrypt` packages, as `install-freebsd.sh` has since
  v1.2.13. Installs made before then would have had to compile them from
  source when a newer version was needed, which a board with 1 GB of
  memory can't do.

## v1.2.13 — FreeBSD on a Raspberry Pi, door and installer fixes

- FreeBSD: `install-freebsd.sh` now works on a Raspberry Pi 3 (1 GB of
  memory). Before, pip compiled the `cryptography` library from source,
  which needs more memory than the board has: after about two hours the
  compiler was stopped and the install failed. `cryptography` and
  `bcrypt` now come ready-made from FreeBSD's packages
  (`py312-cryptography`, `py312-bcrypt`), and the install takes about
  nine minutes on that board. Other machines install faster too. FreeBSD
  arm64 is now tested, so the installer no longer warns about it, and
  both FreeBSD install guides are updated to match.
- Installers: when the Python environment failed to install,
  `install.sh` and `install-freebsd.sh` still ended with "Your BBS is
  ready!" and showed a sysop password for an account that had not been
  created. They now say the install did not finish, show no password,
  and exit with an error. If only the web health check fails (a slow
  first start), they say to check the web service instead.
- Doors: a door that ended at once (one that could not start, for
  example) was not always cleaned up: its terminal connection and temp
  files could be left behind. On FreeBSD this happened every time. Such
  a door is now always cleaned up fully.
- Doors: on FreeBSD and macOS, the reason a door could not start was not
  written to the door's error log when the door was started from the
  website. It now is.

## v1.2.12 — Use every CPU core (opt-in), door launch and sysop page fixes

- New `TERMINAL_WORKERS` setting (off by default): lets the telnet, SSH,
  rlogin and PETSCII server use more than one CPU core by spreading
  callers over several worker processes. The default, `1`, keeps the
  single process of earlier versions. On a Raspberry Pi 3 with 40
  callers pressing keys nonstop, the median time for a keypress to
  answer went from 0.88 seconds to 0.35 seconds with `2`, and to
  0.13 seconds with `4`.
  - On Linux and FreeBSD the workers are forked from a helper process
    that loads ANetBBS's code once, so they share that memory and a
    replacement worker is ready almost at once. The helper takes about
    75 MB and each busy worker about 50 MB more; on macOS each worker
    is a separate process of about 120 MB. `2` is the suggested value
    on a 1 GB Raspberry Pi 3, and `auto` (one per CPU core, up to 8) on
    machines with 4 GB or more. In a container, `auto` counts only the
    CPUs the container may use.
  - Set it in Admin → Settings, in `anetbbs-cfg` (System), or in
    `.env`, then restart the terminal service. Linux, FreeBSD and macOS
    only; Windows ignores it.
  - If a worker stops, only its own callers are disconnected, and it
    restarts by itself. If the helper process stops, no caller is
    disconnected.
  - Node numbers, node chat, Who's Online, NodeSpy, kick, sysop pages
    and login limits work the same across all workers.
  - Workers and the helper show in `top` and `ps` as `anetbbs-wrk0`,
    `anetbbs-wrk1`, … and `anetbbs-fork`.
  - See [`docs/46-terminal-workers.md`](46-terminal-workers.md) for what
    it does, which value to pick, how to turn it on and off, and
    troubleshooting.
- Doors: when a door couldn't start (missing, not executable, or built
  for a different processor), the process started for it carried on as
  a second copy of the BBS instead of stopping. With terminal workers
  on, that copy could stop a worker from answering new callers. Such a
  door now simply fails to start, and the reason is written to the
  door's error log.
- Memory: the message editor and message reflow now share one spelling
  dictionary instead of loading one each (about 11 MB), and the
  slow-response warning no longer keeps the source files it quotes in
  memory (about 10 MB).
- Sysop pages: replies sent from the web admin now reach the caller.
  Before, the page showed the reply as queued, but the caller never
  received it.
- install.sh: a fresh install on a Raspberry Pi no longer reports the
  web health check as failed while the web service is still starting.

## v1.2.11 — Faster with many callers, update.sh and install.sh fixes

- Performance: the telnet, SSH, rlogin and PETSCII server stays
  responsive with many callers on small hardware. On a Raspberry Pi 3
  with 40 callers pressing keys nonstop, the median time for a keypress
  to answer went from 5.6 seconds to 0.8 seconds, and login from 28
  seconds to 8 seconds. With 20 callers it is now under 0.2 seconds.
  - Node Spy only records a caller's screen while a sysop is watching
    that node, instead of every caller's screen all the time.
  - Password checks run in the background, a few at a time, so one
    caller logging in no longer pauses everyone else.
  - The board list, thread list and Who's Online each load in one
    database query.
  - A caller's node status and Who's Online entry are saved at most
    once every 2 seconds, not on every keypress. Who's Online can lag
    by up to 2 seconds.
  - The file list checks the caller's account once, not once per file
    area. File area access rules are unchanged.
- SSH: logins no longer stall when the BBS is busy, and SSH callers no
  longer receive telnet setup bytes when they connect.
- Login limits: a successful login no longer counts toward its
  address's failed-login limit, on the terminal or the web, so callers
  who share an address are less likely to be locked out.
- New `LOOP_STALL_WARN_MS` setting (default 500, 0 turns it off): when
  the terminal server stops answering callers for longer than this, the
  log says for how long and which part of ANetBBS was running.
- update.sh: `--install-dir` given without a folder now stops with an
  error. Before, it ran forever at full CPU.
- install.sh: no longer warns about the nginx security fix on Debian
  and Ubuntu systems whose nginx package already includes it.
- ANetBBS Console add-on 1.0.1: uses much less CPU while idle, and its
  Node Spy view works with the change above. Sysops using the Console
  add-on should update it from Admin → Add-ons after upgrading; the
  older add-on's Node Spy view stays blank.

## v1.2.10 — macOS support (new), Spanish Settings and Tools pages, ANetDRAW v0.3.2

- macOS (new): ANetBBS now installs natively on Apple Silicon Macs
  (M1 and later) running macOS 15 or 26. `install-macos.sh` uses
  Homebrew for its packages and runs each service under launchd as a
  hidden service account, so the BBS starts at boot like it does on
  Linux and FreeBSD. It offers the same production, behind-a-proxy and
  test setups, including nginx and HTTPS. `update-macos.sh` updates an
  install, and the web admin's Upgrade, Restore and restart buttons
  work too. `docs/INSTALL-MACOS.md` covers the installer, and
  `docs/INSTALL-MACOS-MANUAL.md` covers installing by hand.
  Intel Macs are not supported: Homebrew no longer builds packages for
  them, and the install guide explains why.
  This is the first macOS release. Every install mode, update, upgrade
  and uninstall has been tested on Apple Silicon macOS 15 and 26
  machines in GitHub's automated tests, but not yet on a sysop's own
  Mac. Reports from Mac sysops are welcome.
- ANetDRAW: the bundled ANSI editor is now v0.3.2, which fixes ZMODEM
  uploads and downloads that could fail on slow or busy connections,
  and mouse clicks that were sometimes typed as text. Macs get
  ANetDRAW's own macOS build. Bundled Linux door programs are no
  longer offered on a Mac.
- Spanish: the System Settings page and the five Tools pages are now
  translated, including the restart notices.
- File transfers: lrzsz installs that keep the `l` program names
  (`lsz`, `lrz`, ...) now offer every protocol, not just ZMODEM. The
  hint shown when lrzsz is missing names the right package tool for
  the system.
- Synchronet doors: `file_getcase()` now returns a file's real spelling
  on case-insensitive disks, as Synchronet does.
- Control page: the SYSTAT (UDP) check works on systems without `/proc`
  (FreeBSD and Windows), where it always showed the port as down.
- Settings: without `NODEJS_PATH` or `DOSBOX_PATH` in `.env`, the
  defaults now match where FreeBSD and macOS install those programs.
- SYSTAT: shutting the service down no longer logs an error when a
  connection is closed at the same moment.
- FreeBSD: `update-freebsd.sh` no longer prints a harmless `chmod` error
  while updating doors.

## v1.2.9 — Doors save over telnet/SSH, ebook reader no longer freezes callers

- Ebook reader: choosing Classics could stop at "Loading classics", and
  while the book site was slow every telnet, SSH and PETSCII caller's
  screen froze with it, along with web MRC chat. The Classics list now
  comes from the built-in list without going online. Searches and book
  downloads run in the background with shorter time limits, so one
  slow reader no longer holds up anyone else. When the search site
  can't be reached, a book is fetched straight from Project Gutenberg.
  Two callers opening the same book download it once.
- Terminal: three more network waits that could hold up every caller
  now run in the background too: RSS images, QWK hub calls, and the
  address lookup when dialling out.
- Doors: a door that saves in its own folder (BBS Golf, for example)
  worked from the web terminal but failed over telnet/SSH with
  "Read-only file system". The telnet/SSH service may now write
  `doors/`, the bundled doors' save folders and any folders listed in
  `DOOR_WRITE_PATHS` in `.env`. The program files and `.env` stay
  read-only. Before, `update.sh` changed this only on new installs, so
  existing installs never got the fix. It now updates the setting on
  every run.
  **Upgrading:** if a door that saves files lives outside `doors/`, add
  its folder to `DOOR_WRITE_PATHS` in `.env` before running `update.sh`.
- Doors: launches are tidier and safer.
  - Every launch gets its own private scratch folder. Drop files can be
    read only by the BBS and are removed after the door exits.
  - On Linux, a door is hung up and given time to save before it is
    ended.
  - The daily cleanup no longer frees the node of a door that is still
    running.
  - A door over telnet/SSH now gets the caller's real screen size, and
    the terminal, the environment and the drop file always agree.
    DOS, Synchronet JavaScript and web-terminal doors stay at 80x25, and
    `DOOR_FORCE_80X25` in `.env` pins any door to 80x25.
  - A native door's error output is also kept in
    `logs/door_<slug>_node<N>.log`, so a door that fails to start leaves
    a record.
  - Menu commands that run programs now use the same drop file,
    environment and hang-up handling as doors.
- Drop files: checked against how OpenDoors and Synchronet read them.
  - New `door32.sys.local` type for current OpenDoors doors.
  - CHAIN.TXT's time left no longer wraps to a wrong value.
  - DOOR.SYS (GAP) no longer shows the caller as already expired.
  - DORINFO1.DEF carries the network type and the configured sysop
    name, and SFDOORS.DAT the COM port and sysop-next flag.
  - BBSDEV.DRP text fields follow its spec.
  - The classic drop files are written in CP437.
  - New user names can no longer start or end with a space. Existing
    ones are left alone.
- AFK screensaver: on a slow connection or a busy server, a key press
  sometimes didn't dismiss the screensaver. It now always does.
- Uninstall: `install.sh --uninstall` now also removes the service
  settings that `update.sh` adds next to each service. Before, they were
  left behind, and an old install's door write folders still applied
  after a fresh install. Settings a sysop added with `systemctl edit`
  are kept.

## v1.2.8 — BinkP transcript privacy, backup restore on linked installs

- BinkP: poll transcripts no longer record login data. The session
  password, or the CRAM-MD5 challenge and response, is shown as
  [REDACTED] in new transcripts, both for polls this system makes and
  for sessions other systems open with it. Logins themselves work as
  before. Transcripts saved by earlier versions are cleaned the same
  way when the BBS starts. (PR #68, contributed by komete4)
- Backups: on an install whose folder is reached through a link (for
  example an install folder moved to a bigger disk and linked back), the
  web admin's backup Restore buttons were always refused, and so was
  Delete for older backups that need the restore helper. On such an
  install, the safety check that stops a database restore while a
  running service is using a different database also missed the open
  database, so it did not stop the restore. Both now work on linked
  installs, on Linux and FreeBSD. Installs not reached through a link
  were not affected.

## v1.2.7 — BinkP connection-loss notes, steadier tests

- BinkP: when the connection to a hub or node drops before the session
  ends, the poll history now says "Connection lost before end of
  session". Messages the other side acknowledged before the drop stay
  marked as sent, and those it did not acknowledge are sent again on
  the next poll. Before, a poll could look complete when mail waiting
  for this system had not been picked up. (PR #66, contributed by
  komete4)
- Tests: a set of tests that relied on exact timing could fail on a
  busy or briefly paused machine, most often in the Docker build
  check. They now wait for what they are checking, or check the order
  of events, instead of elapsed time. Each one still catches the
  problem it was written for. No BBS behaviour changes.

## v1.2.6 — FreeBSD by hand, safer web port, clearer MRC errors

- FreeBSD: a new page, "Installing on FreeBSD by hand", explains what
  `install-freebsd.sh` does and why, which parts run as root, and what
  connects out. It then walks through the same install one step at a
  time, for sysops who would rather not run an installer script as root.
  It also covers trying ANetBBS without root, upgrading by hand, and
  removing it.
- Web server: when nginx is set up in front of the website, new installs
  now have the website listen only on this machine, so it can be reached
  only through nginx. Existing installs are not changed. The updater and
  the Preflight Checklist now warn when the website's port is open to
  other machines while nginx is in front, including on older setups
  whose service file sets its own address.
- MRC: when the MRC bridge can't check a website login, for example
  because it can't read the BBS settings, it now logs the actual reason,
  and the browser gets "MRC bridge can't check BBS logins right now".
  Before, every web MRC visitor was told their login had expired.
- Updater: it now warns when a BBS service runs as a different account
  from the one that owns the BBS files. Such a service may not be able
  to read the BBS settings.

## v1.2.5 — Windows doors save on hang-up, safer signups and logouts

- Windows: a door game now gets to save when the caller hangs up. Before,
  the door was ended the moment the connection dropped, so progress since
  its last save was lost. The door's connection is now closed first, and
  the door, with anything it started (such as a score upload), has up to
  10 seconds to save and exit before it is ended. The node stays in use
  until the door has exited.
- ANetTerm: logging out of the website, or being kicked by the sysop,
  now closes that browser's terminal connection right away, even when it
  is idle or still connecting. The same account's other browsers stay
  connected.
- New accounts: the website's signup limit of 3 attempts per hour from
  one address now also covers terminal signups, and the two are counted
  together. On the terminal, each corrected entry (a name already taken,
  a password that doesn't match) counts as an attempt. Terminal signups
  now also follow the IP ban and country rules that the website already
  applied.
- Two people signing up at the same moment can no longer claim the same
  name or email address in different letter case.

## v1.2.4 — FreeBSD, and every sysop task from the command line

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
- New guide: [INSTALL-FREEBSD.md](INSTALL-FREEBSD.md).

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

## v1.2.3 — Fix for upgrades and installs hanging

- Fixed: upgrading to v1.2.2 (Admin → Upgrades or `update.sh`) stopped at
  "Verifying anetbbs package imports..." and never finished, with the
  BBS's services already stopped; a fresh `install.sh` stopped at the same
  check. The check loads both the BBS and the web application in one
  Python process. The web application's eventlet library then took over
  the background thread that v1.2.2 added for writing log lines, and
  Python waited for that thread forever when the check exited. Python
  now waits at most 5 seconds for that thread at exit, and not at all once
  eventlet has taken over, so the check finishes. The running BBS and MRC
  bridge were not affected.
- If an upgrade to v1.2.2 is stuck at that step, stop the check's Python
  process (`pgrep -af "from anetbbs.main import main"`, then `sudo kill`
  the `python` one, not the `runuser` one); the upgrade then continues
  and restarts the services. It may report the import check as failed:
  that warning is expected after the stop.

## v1.2.2 — Updates from GitHub, steadier MRC chat, ANetTerm modes

### Updates

- Changed: Admin → Upgrades and the Windows Control Center's **Check for
  updates** look for new releases on the project's GitHub Releases page
  first, and on the public hub (`bbs.a-net.fyi`) only if GitHub can't be
  reached, so updates keep working while either one is down. Both say
  which source answered.
- New: `UPDATE_GITHUB_REPO` (default `anetonline/ANetBBS`) names the
  GitHub repository; blank turns GitHub off. When `REGISTRY_URL` names
  the sysop's own server, that server stays the only source.
- The checks are unchanged: every download must match its published
  SHA-256 and carry a valid release signature where a trusted key is
  installed. An unsigned release is accepted only from the registry
  host, never from GitHub.
- Changed: the Windows updater follows a download redirect only to
  https.

### Downloads page

- New: `DOWNLOADS_GITHUB_REPO` (blank by default) adds a GitHub
  repository's five most recent stable releases to `/downloads/`, linking
  to GitHub's own downloads. GitHub is asked at most once an hour; if it
  can't be reached, the page shows the local files as before.

### MRC chat

- Fixed: the terminal MRC client read the bridge's messages and drew
  them on the caller's screen in the same loop, so the bridge's
  heartbeat pings were answered only between screen updates. A slow
  terminal could delay the answer past the bridge's deadline, and the
  bridge closed the connection ("*** Bridge closed the connection.").
  The client now reads from the bridge in a separate task.
- New: when the bridge connection drops unexpectedly, the terminal
  client reconnects and rejoins the room within the bridge's 12-second
  grace period. A rejoin to the same room within that period is not
  announced to the room again. A connection the bridge refuses (for
  example a revoked BBS login) is not retried.
- New: the client and the bridge log the WebSocket close code, and the
  error if any (such as an unanswered heartbeat), when a connection ends.
  The caller sees the close code too.
- Fixed: a stats file path the bridge can't write (for example one
  outside the bridge service's writable folders) logged a warning every
  20 seconds. The bridge now logs it once, and once more when writing
  works again. `docs/27-mrc-chat.md` now recommends a path under `data/`
  with a link from uMRC's folder.

### Logging

- Fixed: the BBS and the MRC bridge wrote each log line to the journal
  and `bbs.log` directly. When the disk stalled (for example during a VM
  snapshot backup), journald stopped reading, and the next log line
  stopped every caller's session until the disk came back; the bridge
  dropped its WebSocket clients at the same time. Log lines are now
  written by a background thread. If a stall lasts long enough to fill
  its queue, further lines are dropped and the number dropped is logged
  afterwards.

### Connections

- Fixed: a caller who hung up during a screen shown at a simulated baud
  rate (`@BPS:n@`) or an inline animation kept being sent the rest of it,
  and asyncio logged "socket.send() raised exception." for every piece:
  thousands of lines an hour from monitoring probes. The screen now stops
  when the connection closes.
- New: the "press ESC twice" bot check logs one line per connection:
  passed or failed, after how long, and why.

### ANetTerm web terminal (PR #61, contributed by komete4)

- New: Admin → Settings sets the web terminal's mode: off, this BBS
  only (`local`), or this BBS and external servers (`external`). In
  local mode the server picks the Telnet destination and ignores the
  browser's host, port and SSL fields. An existing install keeps its
  previous behavior until a mode is chosen. See `docs/43-web-terminal.md`.
- Fixed: when the remote end closed a web terminal connection in a way
  the web server reports as end-of-file, the session's reader stopped
  with an error instead of ending the session normally.
- Fixed: an older web terminal session that had been replaced could
  tell the browser's newer session that it was disconnected.

### Sign-in (PR #62, contributed by komete4)

- Fixed: opening the sign-in page counted as a login attempt, so
  reloading it could use up the login rate limit. Only submitted sign-ins
  count now.
- Fixed: a banned or country-blocked address got a redirect loop from the
  sign-in page; it now gets a 403 page with the reason.

## v1.2.1 — Faster Windows updates, Control Center fixes

### Windows updates

- Changed: a Windows update keeps the installed Python and its libraries
  when the new release needs the same ones: the same Python version, with
  libraries that meet `requirements.txt` and pass `pip check`, as
  `update.sh`'s `pip install -r` does on Linux. Every update used to
  download Python and reinstall all its libraries, which took about four
  minutes with the BBS stopped.
- Changed: when a new Python is needed, Setup builds it beside the
  running one, and unpacks Node.js, DOSBox-X, SEXYZ and ClamAV the same
  way, while the BBS stays on the air. The BBS is stopped only to swap
  folders and copy the program files, and is started again before
  Setup resets the folder permissions, the sysop command launchers and
  the firewall rules. On a test machine the BBS was off the air for
  under 30 seconds, down from about six and a half minutes.
- Changed: Node.js, DOSBox-X, SEXYZ and ClamAV are downloaded only when
  their pinned version changes. An installed one is kept up to date even
  if its box was unticked on a later run, and on an upgrade its box now
  shows ticked and greyed out. The first update from v1.2.0 downloads
  them once more, before the BBS is stopped.
- Fixed: an update could switch the ClamAV program back on after the
  sysop had turned it off; it is now switched on only when Setup first
  installs ClamAV.
- New: Setup writes each step of its setup stage, and how long it took,
  to `logs\setup.log`.

### Control Center

- Fixed: the Control Center window open during an update kept showing
  "Installing" after the update was done, because it belonged to the
  tray app Setup had closed. The window now says the update is running;
  when Setup finishes, the new tray closes the old window and opens a
  new one. A window whose tray app has gone for any other reason says so
  and offers to close.
- Fixed: the tray app started a new PowerShell firewall check every
  5 seconds while earlier ones, which can take 8 seconds or more, were
  still running. The processes piled up and kept Microsoft Defender
  busy. Only one check runs at a time now, and a failed check is not
  retried on every refresh.
- Fixed: if Setup stopped part-way through an update started from the
  Control Center, the tray app stayed closed; Setup now brings it back.

### Setup

- New: Setup's services page asks about inter-BBS instant messages
  (MSP, port 18, and SYSTAT, port 11), unticked by default, as
  `install.sh` does on Linux. Unattended installs take `"msp": true` in
  the answers file.

### Other changes

- Windows CI runs each test file in its own Python, so a test that hangs
  on Windows' event loop no longer stops the whole run.
- Linux installs have no changes in this release apart from the version
  number.

## v1.2.0 — Native Windows version, MRC matches uMRC, DOS door fixes

### Native Windows version

- New: ANetBBS runs natively on 64-bit Windows 10 (version 1809 or
  newer), Windows 11 and Windows Server 2019 or newer, with no WSL or
  Docker. A small installer (about 8 MB) sets up the BBS in `C:\ANetBBS`
  and runs it as a Windows service. Requirements, measured on a running
  install, are in [INSTALL-WINDOWS.md](INSTALL-WINDOWS.md#requirements).
- Setup asks the same first-run questions as `install.sh` (board name,
  location, sysop account, ports, network services, local network or
  internet). It opens the Windows Firewall for each enabled service
  and locks down the install folder. Unattended installs read their
  answers from a file (`/ANSWERS=`).
- The installer contains only ANetBBS's own files. Setup downloads
  Python 3.14 and the libraries, and, if ticked, Node.js (Synchronet
  JavaScript games), DOSBox-X (DOS doors), Synchronet's SEXYZ (terminal
  ZMODEM/YMODEM/XMODEM) and ClamAV (upload virus scanning). Each
  installer release downloads exact versions chosen and checked against
  their publishers when it was built, and refuses any file whose SHA-256
  differs. Setup runs no PowerShell scripts. On an upgrade, tools that
  are already installed start unticked.
- Upgrades back up `.env` and the database first (listed in Admin →
  Backups) and stop with nothing changed if the backup or a download
  fails. Settings, data and the database are never overwritten.
- The service runs the website, the terminal server, the MRC bridge,
  BinkP, Finger and Internet Mail as supervised programs, each with its
  own log, restarted if it fails.
- The ANetBBS Control Center (tray icon) shows live calls, nodes,
  services, CPU and memory, and logs. It starts and stops the BBS and
  each service, checks the firewall rules and installs updates. An
  update is installed only after its SHA-256 and release signature
  check out. The Control Center opens in the default browser: an app
  window in Chrome, Edge, Brave, Vivaldi or Chromium, otherwise an
  ordinary browser window.
- Doors on Windows: native Win32/Win64 DOOR32 doors get the caller's
  connection as a real socket handle, as on Synchronet and Mystic for
  Windows. DOS doors run in DOSBox-X with no window on the desktop.
  Synchronet JavaScript doors (LORD, TW2, BotWars) run on Node.js, and
  ANetDRAW has a Win64 build. dosemu2 doors and ANetSIMS are Linux only;
  the game form says so.
- Uploads are scanned with ClamAV when it was ticked in Setup (its
  signatures update every two hours), otherwise with Microsoft
  Defender. When Defender blocks ClamAV from opening an infected file,
  Defender's verdict is used.
- Admin → Backups, Restore, the Console page, FTP areas, the web MRC
  client, Add-ons and the ANetBBS Console add-on all work on Windows.

### MRC

- Changed: the MRC bridge now follows uMRC on the wire. It waits for
  the hub's HELLO before announcing the board, answers PING the way
  uMRC does, and sends IMALIVE and the capability list in uMRC's order.
  It also sends each chatter's terminal size and security level,
  handles NICKCHANGED locally and leaves the room field empty where
  uMRC does.
- Changed: leaving chat with `/quit` sends LOGOFF in uMRC's format, so
  rejoining no longer asks for IDENTIFY. Dropping the connection still
  sends only the disconnect notice, as uMRC does.
- Fixed: on Windows the bridge joined MRC as "My BBS MRC Bridge" with a
  Linux platform string; Setup now writes the bridge's settings with the
  board's real name and platform.
- Removed: the MRC↔IRC bridge. `update.sh` stops and removes any
  instance a sysop enabled by hand. Its database table is left unused.

### Doors

- Fixed: the GAP-style DOOR.SYS (`door.sys.gap`) left line 1 blank,
  where OpenDoors expects the COM port (`COM1:`). Doors
  that read it treated the call as a local session and showed the
  caller a black screen. Line 18 (time left in seconds) was also blank,
  so some doors reported the caller's time as expired. Lines 1–27 now
  follow Synchronet's own writer.
- Fixed: `%f` in a DOS door's command line gave the door the host's
  path to the drop file, which DOS can't see. Under DOSBox it now becomes
  `E:\DOOR.SYS`, the node's own drive.
- Fixed: DOS doors that write a screen faster than the emulated serial
  line drains it lost bytes, garbling ANSI art. The FOSSIL driver now
  has an 8 KB transmit buffer.
- Fixed: Synchronet JavaScript games printed screen codes such as
  `@CLS@` as text; they now clear the screen, pause and ring as on
  Synchronet.
- Fixed: TW2 crashed on login for a player deleted for inactivity, and
  checked the wrong variable for unread messages.
- The door-games guide notes that door kits differ on `-D %f` versus
  `-D%f`.

### Other changes

- New: `install.sh` and the Windows installer ask for the BBS location,
  which is also editable in Admin → Settings. `.env.example` no longer
  fills it with "Earth", and `update.sh` reminds sysops who haven't set
  it.
- Fixed: locally written echomail with accented or other non-ASCII
  text is now sent as UTF-8 and labelled so, following sbbsecho. ASCII
  posts keep CP437. Message counts on the area pages now count stored
  messages.
- Fixed: Unicode accents in local terminal posts and private messages
  are kept when read back.
- Fixed: BinkP logged a downstream node's session under the wrong
  network name, and announced the 1:1/1 fallback address next to real
  addresses.
- Fixed: ten admin and download pages lost their styles to a template
  block the layout doesn't define.
- Fixed: the nine seeded ANotherNetwork file areas had no folders until
  a file arrived, so they logged errors and showed nothing.
- Fixed: the web terminal's default host now follows `BBS_PUBLIC_HOST`.
- Fixed: XMODEM uploads ask for the file name to save as, and terminal
  file lists name the uploader or file echo instead of "FidoNet".
- `NOTICE` credits SEXYZ, which the Windows Setup downloads for
  terminal file transfers.
- `install.sh` and `update.sh` audit: steps renumbered, missing MRC
  defaults added to the config fallback, dead variables removed, and
  `cd` failures now stop the script.

## v1.1.99 — Spam protection for the network join form

- Added: spam protection on the public network join form (`/join/`).
  Automated submissions were reaching the hub's review queue despite
  the per-IP rate limit. The form now has a hidden field that people
  never see but form bots fill in, and a signed timestamp that rejects
  submissions sent within a few seconds of the page loading. Bot
  submissions get a normal confirmation page but are not saved, and no
  admin notification is sent. A real applicant who submits very quickly,
  or after leaving the page open for over a day, is asked to submit
  again. No third-party CAPTCHA service or JavaScript is involved.

## v1.1.98 — File uploads stay off after a simultaneous restart

- Fixed: when the services restarted together after updating from an
  older version, one of them finished the file queue upgrade and the
  web service, whose own attempt ran at the same moment, left file
  uploads disabled until it was restarted again. A service that finds
  the upgrade already finished by another one now carries on normally,
  and a service that did switch uploads off notices on the next request
  once the upgrade is complete.

## v1.1.97 — Faster terminal file areas, file upload upgrade fix, documentation cleanup

- Faster: terminal (SSH/telnet/PETSCII) file areas now use the same
  saved listings as the web pages (v1.1.82). Opening an area, the area
  list, and every redraw of the file browser previously rescanned the
  area's folder, which was very slow for large areas or areas on a NAS.
  A first visit to an area waits briefly for the background scan.

- Fixed: on some installs the file queue upgrade from v1.1.95 refused to
  run at startup ("Unexpected file_queue foreign keys"), leaving file
  uploads disabled. Databases that had briefly run interim builds of the
  moderated-upload work have the new queue column without its database
  constraints; the upgrade now recognises that layout and finishes it,
  provided the column was never used. A column that already holds
  values still stops for manual review. Downloads were never affected.
- Fixed: an internal maintainer notes page could appear in the web
  Documentation section on upgraded installs, because updates never
  delete files removed from a release. The page is no longer listed or
  served, and the file is no longer part of the release.

## v1.1.96 — Hide accounts from Last Callers, netmail routing fixes, audit pass

- New: a sysop can hide an account from Last Callers everywhere — the
  web and terminal lists, the admin dashboard, Pulse, InterBBS Last
  Callers and fsxNet IBLC. Tick **Hide from Last Callers** on the user's
  Admin edit page; useful for bots that log in often. The account's
  logins are still recorded in the caller log and activity logs. Hidden
  accounts are listed on Admin → Last Callers.
- Netmail: the network settings **Default: Crash** and **Default:
  Direct** are back to their meaning before v1.1.77. They set the crash
  attribute on netmail that still travels via the hub, instead of
  forcing all of the network's netmail onto direct delivery (which
  stranded mail to points, POTS-only nodes and anything without a
  nodelist entry). Ticking Crash on a single message still delivers it
  directly to the recipient.
- Netmail: a Crash message that can't be delivered is now retried with a
  growing delay (15 minutes, doubling up to 12 hours) and marked failed
  after 10 attempts, instead of being dialled on every poll forever. A
  direct send no longer delays the network's scheduled hub poll.
- Netmail: an address's `@domain` now matches a network whose name is
  longer than its FTN domain (for example `@fsxnet` on "fsxNet
  Network") when the FTN domain field is blank.
- Echomail: new MSGIDs use FTS-0009's eight-digit serial (they were 16
  digits since v1.1.81), still unique for messages created in the same
  second. A web reply to a received message that has no MSGID no longer
  gets an invented REPLY kludge.
- BinkP: new per-network option **Require CRAM-MD5**. When on, the
  password is never sent in plain text to a hub that doesn't offer
  CRAM-MD5. It replaces the old CRAM-MD5 checkbox, which was never used
  (CRAM-MD5 is still always used when the hub offers it).
- BinkP: a normal session end where the peer acknowledges our file
  between its two end-of-batch frames is now shown as completed in the
  poll log.
- Registration: with sign-up approval (NUV) and email verification both
  on, clicking the verification link confirms the address but leaves
  the account waiting for sysop approval; it used to approve it.
- File uploads (the v1.1.95 intake rework): interrupted publications
  are finished or rolled back at startup; unreferenced private files
  are cleaned up; uploads work where hard links aren't available;
  PostgreSQL installs get the file queue upgrade automatically; every
  service notices when the upgrade finishes; a name clash on approval
  publishes under a new name instead of failing; terminal and PETSCII
  downloads keep the real file name; slow checks no longer block other
  callers.
- NodeSpy mirrors PETSCII callers' screens again (they went blank in
  v1.1.95).
- Docs: anetbbs-mail added to the upgrade, install, ports and overview
  guides; door idle-timeout and Synchronet `jsexec` settings corrected;
  the file-moderation guide rewritten for sysops; netmail routing and
  poll-log columns documented; CHANGELOG entries since v1.1.81 now page
  correctly in the web docs; about 40 settings added to `.env.example`;
  Docker gets a 20-second stop allowance for graceful shutdown.
- Security and reliability hardening across BinkP, Internet Mail,
  account recovery, mail display, the add-ons page and door sessions,
  from a full audit of the changes since v1.1.76. Updating is
  recommended.

## v1.1.95 — Door input is now byte-transparent, no pause after a door

- Telnet callers no longer leak protocol traffic into doors. Option
  replies, window-size reports and the doubled 0xFF (`IAC IAC`) used to
  be handed to the door as if typed, and Enter arrived as CR followed by
  a NUL. Doors now receive exactly what the caller typed. Resizing a
  telnet window during a local door now resizes the door's terminal.
  SSH, WebSocket and rlogin callers are unchanged (raw pass through), and
  PETSCII callers stay raw because 0xFF is a printable PETSCII character.
  Remote telnet doors get a literal 0xFF escaped as `IAC IAC`.
- Telnet keepalives no longer count as activity for the door idle
  timeout, so a client sending keepalives can no longer hold an idle
  door open indefinitely.
- The abort key (Ctrl+] then `q`) is now one shared implementation for
  local, rlogin and telnet doors. Default behaviour is unchanged: any
  other key after Ctrl+] forwards both bytes and a doubled Ctrl+] is
  never collapsed. A lone Ctrl+] is released to the door after about
  1.5 seconds instead of waiting for the next key.
- New `DOOR_ABORT_KEY` environment setting: choose another control key,
  or `none` for a fully transparent stream. Invalid or unsafe values
  (Tab, Enter, Esc, Backspace, XON/XOFF, printable keys) fall back to
  Ctrl+]. The launch banner and the "aborted by user" message name the
  configured key.
- Leaving a door goes straight back to the menu it was launched from.
  The "Game ended. Press Enter to continue..." and "Remote disconnected.
  Press Enter to continue..." pauses are gone, and type-ahead from the
  closing door is discarded so it cannot trigger a menu action.

## v1.1.94 — Restore DB restores the live database, plus graceful shutdown

- Restore DB now restores the database the BBS actually uses. It used to
  always write `data/anetbbs.db`, so on an install whose `DATABASE_URL`
  points at another file in `data/` it overwrote an unused file, reported
  success and left the live database as it was. The helper now finds the
  database the same way the BBS does: `DATABASE_URL` from `.env`, otherwise
  `anetbbs.db` under `FLASK_ENV=production`. The recorded outcome names the
  file that was restored.
- Restore DB refuses, before stopping any service, whenever the services
  could disagree about which database is live: a non-SQLite or unusual
  `DATABASE_URL`, a file outside `data/`, `ANETBBS_DB_URL` or
  `DATABASE_URL`/`FLASK_ENV` set in a service unit or in an environment
  file other than the install's `.env`, duplicate `DATABASE_URL` lines,
  a non-production setup without `DATABASE_URL`, running services holding
  a different database file open, or a backup without a copy of that
  database.
- Restored files no longer get a fixed `0600` mode. The database and
  `.env` keep their owner read/write and the group access and group of the
  file they replace, never world access, so services that run as a second
  account in the service group can still open them.
- New opt-in setting, `ANETBBS_GRACEFUL_SHUTDOWN` (off by default). When
  it is on, stopping the web service refuses new requests with 503, lets
  requests already in progress finish, and closes Socket.IO connections
  so browsers reconnect on their own once it is back. The whole shutdown
  is limited to 15 seconds, well inside the service stop timeout. Stopping
  the SMTP listener lets a message whose `MAIL FROM` was already accepted
  finish, and answers idle sessions with 421. See
  `docs/44-graceful-shutdown.md`.
- The sysop's NodeSpy screen mirror skips the contents of sixel and other
  DCS, APC, PM, SOS and OSC strings. Those draw no text, and running them
  through the mirror slowed sixel doors to about 20 KB/s; they now run at
  normal speed. What the caller sees is unchanged.

---

## v1.1.93 — Durable echomail receipts and clearer poll results

- New opt-in setting, `BINKP_DURABLE_ECHOMAIL` (off by default). When it is
  on, the inbound BinkP listener saves the mail in a raw `.pkt` file to the
  database before it sends `M_GOT`. On SQLite that write uses WAL with
  `synchronous=FULL`, so a crash or power cut right after `M_GOT` no
  longer loses mail the hub has already deleted. How far this protects
  against a power cut also depends on the disk and filesystem.
- With the setting on, packet content is still handled as before: netmail
  is imported, unknown or unsubscribed areas go to Bad Areas, and existing
  MSGIDs are skipped as duplicates. Only a failed database write holds back
  `M_GOT`. That file gets `M_SKIP`, so the sender keeps it and tries again,
  and the rest of the session continues. A busy SQLite checkpoint is tried
  three times before the file is skipped.
- The setting covers raw `.pkt` files received by the listener only.
  Bundles, TIC files and mail fetched by polling work as before. See
  `docs/06-echomail.md`.
- Echomail Poll Logs now show the BinkP session, the messages the hub
  acknowledged, and the messages still pending for that peer in separate
  columns. A poll is shown as partial only when messages it offered were
  not acknowledged, or when the peer sent `M_ERR`. A session that ends
  after one round of EOBs, as binkp/1.0 peers do, is shown under Session
  only and doesn't change the status. Mail queued while a poll is running
  counts toward the next poll.
- Older poll logs and QWK polls show these new fields as unknown.
- The web language menu is now sorted by the language's name, so English
  is listed before Español.

---

## v1.1.92 — Logon/logoff modules can run a real door

- Add a `door_game` logon/logoff module type that runs a door from the
  Games list, set with `{"slug": "<game slug>"}`. It launches the same
  way as from a menu, so the Game's drop file type, working directory,
  node and time limit all apply. The Game must be active, and the
  caller must meet its minimum access level. Synchronet works the same
  way: an external program set to run on the Logon or Logoff event runs
  with its full configuration, drop file included.
- The `door_native` module type was never able to run an interactive
  door. It runs the program as a shell command and shows its output
  when the program exits, with no drop file, no caller input and a
  30-second limit. It still works the same way for existing setups,
  but it is now labelled "Native Program (output only)", and its help
  text points to `door_game`.
- The `door_native` help example used `$NODE`, which is never set. It
  now uses `$BBS_NODE`.
- A logoff door isn't started if the caller has already disconnected.
- `door_game` is available in the web admin, `anetbbs-cfg`/Console and
  the terminal Sysop Tools module editor.

---

## v1.1.91 — Enhanced Client installs like the other add-ons

- Admin → Add-ons now installs the Enhanced Client the same way as the
  other add-ons. Its files go in `DATA_DIR/addons/enhanced_client/`
  instead of the program tree, so the web service doesn't need write
  access to the program files, and core upgrades no longer remove it.
  Reinstalling swaps in a fresh copy.
- Add a "Run the Enhanced Client listener" switch to its Add-ons card.
  `ENHANCED_ENABLED=true` still works. The listener starts with
  `anetbbs.service`, so a change takes effect on the next restart.
- The default download is now the version-less
  `ANetBBS-EnhancedClient-addon.tar.gz` on the `addons` release, so it
  doesn't go stale when the add-on is rebuilt.
  `tools/build_enhanced_client_addon.sh` writes that file and its
  `.sha256` alongside the versioned archive.
- The older manual install into the program tree still works. When both
  copies exist, the one installed from Add-ons is used.
- The on/off switch is now shared by Lightbar Door Menus and the
  Enhanced Client. The Lightbar switch behaves as before.

---

## v1.1.90 — Web Terminal wraps at column 80 like a BBS terminal

- Fix door and BBS screens coming apart in the Web Terminal, such as
  title art drawn in the wrong columns or a menu screen starting several
  lines too low. ANSI-BBS terminals (ANSI.SYS, and SyncTERM by default)
  move to the next line as soon as a character lands in column 80, and
  BBS art is drawn for that. xterm.js waits for the next character, so
  a line break or cursor move sent right after a full-width line landed
  a line or a column off. The terminal now wraps immediately, following
  SyncTERM's `cterm_advance_char()`.
- The terminal's own script and style files now carry the release
  version in their URLs. Static files are cached for a day, and after an
  upgrade browsers could keep running the previous release's terminal.
- Admin → Add-ons now downloads the Enhanced Client package built from
  this release (`ANetBBS-EnhancedClient-addon-v1.1.90.tar.gz`). v1.1.88
  and v1.1.89 were never published.

---

## v1.1.89 — Web Terminal scrollback keeps cleared screens

- Fix Web Terminal scrollback staying empty in normal BBS use. Clearing
  the screen (`ESC[2J`) discarded it, and a form feed only moved down a
  line, so menus and screens that a BBS clears between never reached
  scrollback. Both now work like SyncTERM's `cterm_clearscreen()`: the
  screen's lines go into scrollback, then the screen is cleared and the
  cursor homed. Trailing empty rows are left out, so repeated clears
  don't fill scrollback with blank lines. A clear inside a scroll region
  doesn't add to scrollback.
- Admin → Add-ons now downloads the Enhanced Client package built from
  this release (`ANetBBS-EnhancedClient-addon-v1.1.89.tar.gz`); v1.1.88
  was never published.

---

## v1.1.88 — Web Terminal: sixel, SyncTERM graphics, JPEG XL and scrollback

- Rebuild the browser terminal used for web door games and the dial-out
  Web Terminal as one shared client (ANetTerm): a fixed 80×25 screen in
  the CGA palette and IBM VGA font, with CP437 block and box characters
  drawn as solid shapes, zoom, full screen, and Save .ans capture.
- Add SyncTERM pixel graphics: the `SyncTERM:C`/`SyncTERM:P` APC
  commands for cached and inline PPM and JPEG XL images, PBM masks,
  pixel buffers, Copy/Paste, flip and zoom. The behaviour follows
  SyncTERM's own source (`term.c`, `bitmap_con.c`), including cache
  listings that give base filenames, as doors such as Minesweeper expect.
- Add JPEG XL: decoded by the browser where supported, and otherwise by
  the jxl-oxide WebAssembly decoder, which loads only when needed and is
  checked against an SRI hash.
- Answer CTerm queries the way SyncTERM does (device attributes, CTerm
  attributes, state reports, JPEG XL query, pixel geometry), so
  Synchronet and other BBSes send their sixel, PPM and JPEG XL graphics.
  Only pixel operations are claimed. A toolbar switch turns this off.
- Scale sixel images from SyncTERM's 8×16 cell geometry to the drawn
  size, so images cover the cells the BBS expects at any zoom.
- Add scrollback (2,000 lines by default, adjustable or off). Browse it
  with the mouse wheel or Shift+PgUp/PgDn; a SCROLLBACK tag shows while
  viewing, and End, Esc or any key returns to the live screen.
- Dial-out now negotiates telnet options (binary, suppress-go-ahead,
  echo, terminal type `ansi-bbs`/`ansi`/`cp437`, window size 80×25)
  instead of passing them through as stray characters. Local echo
  follows the server, a Raw TCP mode is available, and keystrokes are
  sent as CP437 with 0xFF escaped.
- Pin xterm.js, its add-ons and the Socket.IO client to exact versions
  with SRI hashes. The two terminal pages get a scoped CSP that allows
  WebAssembly compilation and the jsDelivr connection for the JPEG XL
  decoder.
- Enhanced Client: remove the internal build tag from the connected
  status line, and the leftover "TEST VERSION" label from the
  server-start log message. Admin → Add-ons now downloads the add-on
  package built from this release
  (`ANetBBS-EnhancedClient-addon-v1.1.88.tar.gz`).
- New guide: docs/43-web-terminal.md.

---

## v1.1.87 — CI fix and local CI-tree check

- Fix the Docker CI test run: a new ANetBBS Console test read the GitHub
  workflow file, which the container image deliberately leaves out. The
  test now skips inside the image, like the existing CI-input checks, and
  still runs from a normal checkout.
- Add `tools/ci_image_tree_check.sh`, a Docker-free local approximation of
  the CI test step. It runs CI's 15 batches against a `git archive` of the
  commit with `.dockerignore` applied, with the workflow's bind-mounted
  files restored, in a venv holding only the image's dependencies.
  Default mode lists every failure; `--exact` stops at the first, as CI
  does. It cannot reproduce the image's root user or system packages.
- No functional changes to the BBS since v1.1.86.

---

## v1.1.86 — optional ANetBBS Console

- Add ANetBBS Console to Admin → Add-ons: a full-screen sysop console for
  SSH or the local terminal, started with the new `anetbbs-console`
  command. Installing it needs no restart.
- Dashboard with today's stats, a 24-hour calls graph, every node slot
  and recent log lines; spy on a caller's screen (the NodeSpy snapshot)
  and kick a node, both reusing the existing NodeSpy/monitor logic.
- Last Callers, a live `bbs.log` viewer with text and level filters and
  bounded memory use, and read-only systemd service status with journal
  viewing.
- Native editors for Boards, File Areas, File Area Categories, Scheduled
  Events and Login Modules, built on the existing `anetbbs-cfg` data
  layer and validation rules; every other section opens in its classic
  `anetbbs-cfg` screen.
- Modern and Classic themes (saved per install), the command palette,
  mouse support and a compact layout for 80×24 terminals.
- The add-on bundles hash-pinned, pure-Python copies of Textual and its
  dependencies, so it works on x86-64, Raspberry Pi, Alpine and Docker
  with nothing extra to install. Reinstalling replaces the add-on
  directory as a whole rather than merging into it.
- `anetbbs-cfg` and `anetbbs-monitor` are unchanged. Without the add-on,
  `anetbbs-console` explains how to install it.
- The add-on source stays out of the stock release and Docker image and
  has its own CI step. New guide: ANetBBS Console.

The add-on is published separately as ANetBBS-Console-addon.tar.gz on the
addons release (built by tools/build_console_addon.sh). No database
migration is needed.

---

## v1.1.85 — Spanish taglines and navigation language menu

- Localize all 215 stock taglines for Spanish accounts in web composers
  and the shared terminal picker. Preserve custom wording, fixed profile
  taglines, disabled entries and previously published messages.
- Move the web language selector into the shared navigation, preserving
  CSRF protection, account/cookie preferences and the current page.
  Include keyboard navigation, mobile layouts and native form fallbacks.
- Keep the language dropdown compatible with Command Deck positioning,
  theme colors and active-choice contrast.
- Load Lightbar Door Menus through Python's import loader, preserving
  rapid add-on updates without stale bytecode and passing the code scan.
- Add the stock-tagline localization guide to Messaging & Networks docs.

Upgrade notes: no database migration. Spanish tagline translations use
insert-only catalogue seeding and preserve SysOp overrides. The optional
Lightbar Door Menus package remains v1.0.0; no add-on re-upload is needed.

Validation: 228 focused release/regression tests and 758 subtests passed
on the merged code. Bandit (medium+ severity) and Pyflakes passed. The
merged main commit also passed GitHub's full Docker build/test workflow.

---

## v1.1.84 — optional Lightbar Door Menus

- Add Lightbar Door Menus to Admin → Add-ons, with an off-by-default
  switch that takes effect on the next Games visit without a restart.
- Route the Game Center and door/category lists to the installed add-on
  when enabled, bypassing text-menu artwork while preserving stock menus
  when disabled or unavailable.
- Add native PETSCII cursor/function-key handling for the shared picker
  input API; retain PETSCII's existing Number Guessing-only availability.
- Keep optional renderer files outside the stock release and Docker image.
  Installed packages and settings live under shared DATA_DIR and survive
  core upgrades.
- Document installation, controls, terminal sizes, menu precedence and
  packaging in the new Lightbar Door Menus guide, Add-ons and Games guides.

The optional renderer is published separately as
ANetBBS-LightbarDoors-addon-v1.0.0.tar.gz on the addons release. It supports
ANSI, wide ANSI, ASCII, the Enhanced Client and native PETSCII menus.
Rows use columns minus one (79/80, 131/132, 39/40) with height-aware lists,
category submenus and remembered selection. Existing launchers and
catalog permissions/order are reused. No database migration is needed.

Validation: 188 targeted regression tests and 32 subtests passed; the final
renderer/integration check passed all 68 tests. The extracted stock release
passed 27 checks with the optional renderer correctly skipped, and installed
add-on smoke checks passed in all five terminal modes. Full-suite CI and
live-terminal checks remain separate.

---

## v1.1.83 — background scan logging and CI reliability

- Report background file-listing failures on the owning Eventlet thread,
  avoiding logging-lock deadlocks between native storage workers and the
  web/test thread.
- Defer archive-description error reporting to the same owner thread.
- Use native synchronization events for native test workers, with cooperative
  waits on Eventlet's thread.
- Include the shared listing-status partial in the isolated description-view
  template test fixture.
- Print individual CI test names, dump stacks after two minutes without a
  test completing, and bound each batch to 15 minutes.

Upgrade notes: no database migration. This fixes the v1.1.82 background-scan
error path; the local listing cache and NAS storage layout remain compatible.
Previously signed v1.1.82 archives are unchanged.

Validation: the complete previously stalled CI batch passed locally: 333
passed, 8 skipped in 123 seconds. Includes native-thread logging and archive
error regressions. Full-suite CI remains separate.

---

## v1.1.82 — responsive NAS file listings

- Serve web file-area counts, file lists and Manage Files from persistent
  local snapshots, keeping NAS scans off the page-load path.
- Refresh listings in bounded background workers, publish filenames and
  sizes before archive descriptions finish, and preserve saved listings
  during storage outages.
- Keep sorting, pagination, access checks and download handling intact.
- Refresh descriptions in the background and invalidate listings after
  web uploads, file deletions and description edits.
- Skip automatic archive-description probing for files over 64 MiB.

Upgrade notes: no database migration is required. Keep DATA_DIR on local
VM storage; ROM/download files may remain on the NAS. The first visit
prepares a listing in the background. Other filesystem changes appear
on the next visit after the 60-second refresh interval. Terminal and FTP
listing behavior is unchanged.

Validation: 70 targeted cache, web, file-area, upload, download/security,
category, concurrency and thumbnail checks passed, including an Eventlet
blocking-I/O regression test. JavaScript syntax and patch whitespace checks
passed. Full-suite CI and a test on the actual NAS remain separate checks.

---

## v1.1.81 — localization and echomail reliability

- Localize wiki pages, forms and feedback in Spanish, with safe translation
  handling, English fallback and SysOp overrides.
- Localize native login notices and scan prompts while preserving shortcuts
  and ANSI, CP437, ASCII and PETSCII behavior.
- Prevent same-second echomail MSGID collisions, persist IDs when web messages
  are composed, and link replies to their parent MSGIDs.
- Use the selected area's network when composing across echomail networks.

Validation: 191 combined wiki and terminal-localization tests passed; the
focused issue #47 fix tests also passed (7 tests). Test totals overlap.
Full-suite validation remains a separate CI run.

## v1.1.80 — documentation organization and navigation fixes

- Organize all 52 shipped documentation guides into subject categories shared
  by the documentation index and page sidebar.
- Move Synchronet Door Games into Doors & Games and JAM message-base export
  into Messaging & Networks; add Files & Transfers and Terminals & Clients.
- Place installation guides, customization tools, web features and development
  references alongside their related guides while preserving existing URLs.
- Keep site-navigation dropdowns above sticky documentation panels on both
  the documentation index and individual guide pages.
- Add category-coverage checks so new shipped guides receive a named category;
  preserve the Other fallback for local or custom documentation.

Validation: 9 targeted documentation-category and public-access tests passed.
Full-suite and browser validation remain separate checks.

## v1.1.79 — terminal presentation and localized account emails

- Replace the login notification box with a borderless ANSI layout using
  a compact red/blue block accent, a white heading and aligned cyan counts.
- Add thousands separators to unread counts. ASCII and PETSCII sessions
  receive a plain heading without the block accent.
- Preserve message scanning, unread counts, notification safety filtering,
  Enter-to-continue behavior and the existing reader shortcuts.
- Localize verification and password-reset emails using the recipient's
  saved language, including background sends (PR #44, contributed by komete4).
- Add Spanish account-email translations, preserve English fallback and
  SysOp overrides, and escape translated text and links in HTML emails.

Validation: 38 targeted account-email, notification and message-scan tests
passed on the combined changes. Full-suite validation remains a separate CI run.

## v1.1.78 — federation setup and file-description views

- Fix installer persistence of the public hostname as BBS_DOMAIN (#43),
  including test/behind installations using an existing reverse proxy.
- Leave localhost-only installer defaults without a public hostname.
- Report missing, local-only or malformed federation hostnames before
  contacting the hub, and show useful registration recovery guidance.
- Add persistent Compact / Full file-description views, contributed by
  Jürgen (neo67) in PR #42. Preserve individual toggles, ANSI rendering,
  original line breaks and independent file-sharing dialogs.
- Add English, Spanish and German labels for the description controls.
- Document recovery for existing installations whose hostname was not saved.

Validation: 19 targeted tests and 35 subtests passed on the combined changes;
shell syntax and diff whitespace checks passed.

## v1.1.77 — direct netmail delivery fixes

- Resolve direct-netmail recipients through configured BinkP connections
  or the selected network's nodelist, including custom ports.
- Keep failed direct messages queued for direct retry.
- Preserve recipient-specific credentials and require the expected peer AKA.
- Prevent duplicate concurrent sends and retain acknowledged delivery status.
- Fix Spitfire-X handshake compatibility while retaining CRAM-MD5 authentication.
- Show direct-delivery errors and routing details.
- Add regression coverage and the automatic delivery-lease schema migration.

Validation: 72 targeted tests passed; live direct packet transfer to
Spitfire-X was acknowledged successfully.

## v1.1.76 — Security and reliability maintenance release (November 2026)

Security maintenance release from a full audit after v1.1.73: hardening
across installation and upgrades, the web interface, accounts and
sessions, file transfers, echomail and netmail, Internet Mail, MRC chat,
the Docker deployment, and outbound connections. All sysops are encouraged
to update promptly. (v1.1.74 and v1.1.75 were internal builds that were
never published; v1.1.76 replaces them.)

Fixes and improvements:

- **Hardened updates.** Further hardening of the install, update and
  web-upgrade paths, from a security audit.
- **Signed, forward-only web upgrades.** Releases are signed with the
  project's release key, which updating installs as a trusted key, and
  the web upgrade button now requires that signature and only installs
  newer releases. Reinstalls and downgrades are done as root with
  `sudo bash update.sh`. Web upgrades keep working when a feed
  advertises `http://` links for its `https://` address, and for a hub
  whose `REGISTRY_URL` points at itself on `localhost`. See
  docs/02-sysop-daily-ops.md.
- **Git-clone installs** now follow an upstream history rewrite safely,
  instead of silently stopping updates. Local changes are never
  overwritten.
- **MUD:** `say`, `yell`, `tell` and `emote` now reach other players.
  Before, they were recorded but never delivered.
- **Log out everywhere** is in the user menu.
- **Internet Mail:** mail for an account deleted mid-delivery now fails
  permanently, so the sender doesn't retry for days.
- **Deleted private messages** stay hidden from the side that deleted
  them, including in conversation view and quoting.
- **Feeds** skip inactive boards and expired bulletins.
- **Admin → Backups → Restore DB** now completes and brings the BBS back:
  every service stops for the swap, the backup and the result are
  integrity-checked, the previous database is kept beside it (and put back
  if anything fails), and the Backups page shows the outcome.
- **Add-on downloads** accept an optional SHA-256 pin.

Upgrade notes:

- **Run `update.sh` from a root-owned copy of the release** (for example
  extracted under `/root`). It now refuses to run from a directory the BBS
  service account can modify, such as the install directory.
- **Private release feeds with unsigned releases** stop installing from
  the web until the operator allows them once:
  `sudo ANETBBS_REQUIRE_SIGNED_UPGRADES=no ANETBBS_REGISTRY_HOST=<host> bash update.sh`.
  Feeds that redistribute official releases with their `.sig` need nothing.
- **The web page no longer offers Roll back.** Downgrade as root by running
  the older release's `update.sh`.
- **Re-running `install.sh` over an existing installation** is refused;
  use `update.sh`.
- **Release archives no longer include door-game trees (`doors/`) or the
  DOOM / Duke Nukem 3D ZIPs.** Existing installs keep theirs; updating
  never removes them. New installs can build the ZIPs with
  `tools/prepare_dos_games.py` (see docs/14-door-games.md).
- **Docker (compose):** use the `docker-compose.yml` from this release,
  which adds a small `control` service, then run `docker compose up -d`.
  See docs/22-containers.md.
- **Every process must share one `SECRET_KEY`** (web, terminal server and
  MRC bridge). That is already the case when they read the same `.env`.
- Changing your email address or security questions now asks for your
  current password.
- Existing web sessions end once when an account's password changes or
  the account is locked.

## v1.1.73 — Security maintenance release (November 2026)

Security maintenance release: strengthened message access controls, account
authorization, and privacy protections. All sysops are encouraged to update
promptly.

## v1.1.72 — Terminal message scan and user-delete guidance (private test candidate, November 2026)

Fixed the terminal **Scan for new messages?** path for telnet, SSH, and
rlogin. Terminal sessions run outside a Flask request, so their database scan
now creates the required Flask application context. The scan also counts unread
message-board posts and accessible subscribed echomail, in addition to private
messages, instant messages, notifications, and Internet Mail, and provides
shortcuts to the corresponding readers. Previously the missing application
context was hidden by broad error handling and appeared as an empty scan.

The Admin → Users confirmation now previews related row counts and offers a
separate permanent-purge action only after the operator types the exact
username. The purge runs in one transaction and rolls back on any database
reference it cannot safely remove. Bulk, Pending Users, and Inactive Users
deletion paths show the schema-aware dry-run command when account history
blocks an ordinary delete. No account history is removed by the ordinary
delete action.

## v1.1.71 — Spanish admin-hub label for Internet Mail (private test candidate, November 2026)

The Internet Mail card added to **Admin → Settings** in v1.1.69 had no
Spanish catalogue entry, so Spanish-language sysops saw an untranslated
card and the localization test failed the Docker CI workflow. Added the
missing `admin.hub.tool.admin.mail_settings` label and description
("Correo de Internet", matching the existing main-menu wording).

## v1.1.70 — Code-scan fix for Internet Mail body rendering (private test candidate, November 2026)

The Internet Mail body renderer now builds its HTML entirely through
markupsafe's own escaping (`Markup.format()` / `Markup.join()`) instead of
escaping each line by hand and wrapping the joined result in `Markup()`.
Rendered output is unchanged; the change clears a bandit B704 finding that
failed the `code-scan` CI workflow on v1.1.69.

A duplicated, identical copy of `send_email()` in `anetbbs/mailer.py` was
removed, clearing the pyflakes redefinition error that failed the same
workflow. No behavior changes.

## v1.1.69 — Internet Mail delivery and notification completion (private test candidate, November 2026)

Internet Mail is now discoverable in the WebUI and configurable from both
sysop tools. Eligible signed-in users get a **Messaging → Set up Internet
Mail** link until they opt in, then **Messaging → Internet Mail** opens the
mailbox and shows an unread count. Sysops can open Internet Mail directly
from **Admin (gear) → Settings → Internet Mail**. `anetbbs-cfg` now edits
the same database-backed feature policy, limits, and domain; its system
settings section continues to manage the separate `.env` listener
configuration. See [`19-email.md`](19-email.md) for detailed setup, user
flows, DNS/relay requirements, limits, security boundaries, and
troubleshooting.

Outbound messages now carry an RFC 5322 Message-ID required by major
receiving providers. The success status now says the outbound relay
accepted the message, since a remote server may still defer or bounce
it later. Newly received Internet Mail creates a per-user notification
in the WebUI notification bell, with a direct terminal login-scan
count and an M-key shortcut to the Internet Mail inbox. Reading or
deleting a message clears its matching notification.

The WebUI and ANSI terminal mail readers now normalize excessive blank
lines and visually distinguish quoted reply text. This affects display
only; stored bodies and reply quoting remain unchanged. Both views strip
untrusted terminal control sequences from displayed mail.

Users can now send and receive real internet email through the BBS itself, at an address of `<username>@<the BBS's mail domain>`. ANetBBS binds its own SMTP listener and handles inbound mail directly — no external mail server (Postfix, Exim, etc.) needs to be installed or configured in front of it, the same approach real BBS software like Synchronet uses. Outbound mail reuses the existing SMTP relay configuration (the same one that already sends account-verification and password-reset emails) rather than needing a second, separate relay setup.

The feature is off by default at two levels: a sysop must turn it on and set a mail domain at **Admin → Settings → Internet Mail**, and each user then opts in individually from their own profile page (web, or the equivalent screen in the ANSI/PETSCII terminal UI), picking an optional custom mailbox name. A minimum account access level, configurable by the sysop, controls who's allowed to opt in — defaulting to sysop-only until explicitly opened up.

Once enabled, mail is readable and composable from the web (`/mail`), the ANSI terminal menu, and the PETSCII terminal menu, each with its own inbox/compose screens. Inbound mail's sender address and body are treated as untrusted external content on the terminal side, rendered through the same plain-text-and-sanitize path already used for inter-BBS instant messages, rather than the richer ANSI-art-capable renderer used for mail composed by other BBS users.

Enabling this on a live install additionally requires sysop-side DNS/network setup (an MX record, confirming the hosting provider allows inbound port 25, and an SPF record for the outbound relay) — see `docs/19-email.md` for the full setup checklist.

## v1.1.68 — Password-change session revocation, consistent backups, Spanish localization (November 2026)

Password changes now revoke every other active session for that account across every front-end at once — web (including Socket.IO), terminal (telnet/SSH/rlogin), FTP, and the MRC bridge's shared cookie-based auth — instead of leaving a session that logged in under the old password still connected. Session cleanup on revocation now also reaps an orphaned door-game subprocess still attached to a revoked session, on every transport, not just the common ones. Password-recovery links now preserve the canonical request origin, including IDN and IPv6 hosts, instead of a value that could drift from the actual recovery host; a login renewal can no longer race a concurrent password reset.

Web database backups now take a consistent SQLite snapshot through SQLite's own online backup API and verify it before streaming, instead of reading pages that could be mid-write; backup retries under contention are now bounded instead of retrying indefinitely.

Added Spanish localization for the core web and terminal flows — navigation, login/registration/recovery, boards, private messages, profile, the built-in terminal menus, and the Admin translations editor — selectable from the navigation language selector or a signed-in account's profile. The web IRC client's layout was improved for mobile screens and gained its own Spanish translations.

A CI-only timing race in the MRC bridge's test suite (a test could sample sent packets before the real join sequence's final packet went out) was fixed by waiting for that packet deterministically; this is test/CI hardening only, with no runtime behavior change.

## v1.1.67 — Orphaned door session cleanup fix (November 2026)

A door game session whose underlying process had already exited (for
example, after a service restart following an unrelated crash) could be
left permanently stuck in the "active" state, shown as still connected
with no way for a sysop to disconnect it from the admin UI — the only
automatic recovery was a background sweep that only considers sessions
over an hour old. The sysop-initiated disconnect/kick path now finishes
cleaning up a door session itself whenever it finds the recorded process
already gone, instead of assuming another process will eventually do it.

## v1.1.66 — CI security-scan fix (November 2026)

A security scan (bandit) caught a real finding in v1.1.65's own fix, after that release had already shipped: the new helper that gives door games a reliable writable storage location built its fallback path from a hardcoded `/tmp` literal inline, rather than through the same pattern already used (and already annotated) for the equivalent fallback a few lines above in the same file. Not a functional bug — the fallback path is only ever used when application config isn't loaded yet (effectively test-only), and the resulting path was always correct. This release simply consolidates the fallback through the existing, already-reviewed pattern so the scanner's static analysis (and anyone reading the code) can see that clearly, with no behavior change for live installs.

## v1.1.65 — Door-game SSH/telnet write-path fix, plus a follow-up audit (November 2026)

Door games launched over SSH, telnet, or rlogin could fail to save
player progress, scores, or other persistent data — or in some cases
fail to launch at all — even though the same game worked fine through
the web interface. The cause was a mismatch between what the two
access methods are allowed to write to on disk: the SSH/telnet/rlogin
service only grants write access to the application's own data and
log directories, not to a door's own install directory. Native door
games now get a dedicated, always-writable storage location
automatically, with no sysop configuration needed. DOS- and
DOSEMU-emulated door games that aren't installed inside the writable
data directory now report a clear, actionable error at launch instead
of failing silently or unpredictably; see `docs/14-door-games.md` for
the recommended install location if you see this error.

Also: a routine follow-up security/performance audit hardened a
handful of other areas, including network message-size limits and the
sandboxing applied to an optional add-on service. No sysop action is
required; applying this release picks these up automatically.

## v1.1.64 — CI security-scan fix (October 2026)

A security scan (bandit) caught a real finding in v1.1.63's own fix, after that release had already shipped: the code that lets both the web process and the detached root upgrade unit write to the same progress-log file loosened that file's permissions to world-writable (`0o666`) to guarantee both sides could always write to it. That's unnecessary — root already bypasses standard file permission checks regardless of mode, so the only direction that genuinely needed defending (the web process needing to reclaim a file a past root-owned write left behind) was already covered by a separate remove-and-recreate fallback. A world-writable progress log is needless exposure on a box with other local accounts, so the loosening step was simply removed rather than suppressed. No sysop-visible behavior changes; applying this release corrects the file's permissions going forward. The exposure window was a transient progress log (install-step text only, no credentials or secrets ever written to it), not a credential or data leak.

## v1.1.63 — Third auto-update outage, plus a preflight false warning (October 2026)

A third real outage, found live while verifying v1.1.62's fix: with the sudoers problem genuinely resolved, clicking the auto-update button failed with a new error — systemd exit 209/STDOUT, "Failed to set up standard output: Permission denied."

Root cause: `anetbbs-web.service` runs with `PrivateTmp=yes`, which gives it its own private, isolated view of `/tmp`. The upgrade progress log used to live at a fixed `/tmp/anetbbs_upgrade.log` — a path the web process could create/truncate fine in its own private `/tmp`, but which the separately-launched, detached systemd unit that does the real upgrade work (see v1.1.62's fix) resolves against the REAL, system-wide `/tmp` instead. Same literal path, two different, inconsistent views of it depending on which process looked at it. Fixed by moving the log to `<install dir>/data/anetbbs_upgrade.log` — a real, non-virtualized directory every process already agrees on identically, regardless of any unit's `PrivateTmp` setting.

Also found live immediately after applying v1.1.62, and fixed in this same release: the Preflight page's "sudoers grant present" check flagged `/etc/sudoers.d/anetbbs`'s own freshly-refreshed, correct `0440` permissions as "too open," then suggested fixing it by setting it to the exact same `0440` it had just rejected. The check's permission mask covered the group-read bit that `0440` itself sets (and that `install.sh`/`update.sh` always apply), so a correctly-permissioned file could never pass it. Fixed by narrowing the mask to only flag group write/execute or any access at all for "other" — the actual security-relevant cases — leaving group-read, which is expected and correct, alone.

## v1.1.62 — Second auto-update outage, structural fix (October 2026)

**If your auto-update button fails with `sudo: a password is required`, apply this release manually over SSH once (`sudo bash update.sh` from inside the extracted tarball) — the button cannot fix this on its own, but this is also the last time it should ever need manual help for this specific reason.**

A second real outage, separate from the one v1.1.59 fixed: on a box where a past upgrade's sudoers refresh had silently failed while the rest of that upgrade still succeeded, the auto-update button was left permanently stuck — the running code built a command the stale sudoers grant no longer matched, and the button is the one feature that can't repair a sudoers problem by itself.

Root cause: v1.1.59's fix moved the mechanism for surviving `anetbbs-web`'s own restart (needed because the upgrade stops and restarts the web service partway through itself) into the sudo-gated command's exact flags. Every time that mechanism needed to change, every existing install's sudoers grant had to change with it, via a successful `update.sh` run — and when that one refresh step failed quietly on one box, the mismatch had no way to self-correct.

Fixed by moving that mechanism out of the sudo-gated command entirely. `sudoers` now only ever grants one permanently simple thing — the upgrade wrapper script and its plain arguments — and the wrapper itself, once it already has root, detaches into its own systemd unit internally with no further sudo call involved. This can't drift out of sync again regardless of how the detachment mechanism itself needs to evolve in the future, because changing it never again requires every existing install's sudoers file to be rewritten in lockstep.

## v1.1.61 — Follow-up audit pass (October 2026)

Following the string of sudo-escalation and auto-update fixes shipped
over the past several releases (v1.1.54 through v1.1.60), ran a
focused audit over everything that changed in that window to catch
anything those fixes missed or introduced. Six issues found and
fixed, each with new regression test coverage added:

- The pre-launch system check (Admin → Preflight) could report the
  auto-update sudo grant as healthy while the real upgrade path
  stayed broken — it was testing the wrong one of two sudoers grants.
  Fixed by having both the real upgrade code and the preflight check
  build the exact same command from one shared source, so they can't
  drift apart again.
- The pre-login anti-bot challenge could, in a narrow case, be
  satisfied by ordinary terminal-negotiation traffic alone, with no
  real keystroke involved. Fixed by routing it through the same
  telnet-negotiation-aware read path already used elsewhere in the
  terminal stack.
- A scheduled stale-session cleanup task could, if one specific row
  hit an unexpected error, skip cleaning up every other unrelated
  stale row for that run too. Fixed by isolating each row's handling.
- The admin BinkP-node creation form's duplicate-address check could
  miss that two differently-formatted address strings name the same
  real FTN address, allowing an accidental duplicate node entry.
  Fixed to use the same address normalization already applied
  elsewhere.
- A reference systemd unit file (a hand-maintained example, not used
  directly by the installer/updater) still showed an older setting
  without the newer explanatory guidance added elsewhere — corrected
  to match.
- A new automated test added alongside last release's auto-update fix
  only checked that the right pieces existed, not that they were in
  the right order. Tightened so it actually catches the class of
  mistake it was meant to catch.

Also corrected two documentation pages that still described the old,
now-removed `--scope`-based upgrade mechanism from before v1.1.59.

No sysop action is required beyond the normal update — this release
doesn't change the recommended deploy path established in v1.1.58/
v1.1.59.

## v1.1.60 — CI-only test fix (October 2026)

v1.1.59's new test coverage for the auto-update button fix included a
check that cross-references `deploy/sudoers.anetbbs` against the
upgrade command the web button builds. That file is deliberately
excluded from the Docker image (`.dockerignore` — it's a bare-metal-only
concern), so the Docker-build CI workflow's in-container test run failed
with a missing-file error. Fixed by skipping that specific check when
the file isn't present, matching the same exclusion already documented
in `.dockerignore`. No functional/runtime code changed; this release
exists purely to keep the Docker-build CI check accurate.

## v1.1.59 — Fix the web auto-update button itself (October 2026)

v1.1.58 fixed the underlying sudo privilege-escalation outage, but the
web-triggered "Check for Updates → Install" button had a second, separate
bug: it could pass every preflight check and still silently die partway
through an upgrade, leaving the box on the old version with no error
shown. Manually running `sudo bash update.sh` over SSH was never
affected by this — only the browser button was.

Root cause: the button launched the privileged upgrade wrapper via
`systemd-run --scope`, intended to let the wrapper escape the web
service's own process group so that update.sh's own restart of the web
service couldn't kill the upgrade along with it. Per systemd-run's own
documentation, `--scope` actually makes `systemd-run` itself the parent
process of the wrapper — so the wrapper remained a descendant of the
same process tree it was supposed to escape, and could still be killed
as collateral damage when the web service stopped.

Fixed by launching the wrapper as a fully independent transient
service instead (the default `systemd-run` mode, not `--scope`), which
is never a descendant of the calling process at all, with `--wait`
restoring completion tracking without re-introducing that coupling.
Applying this release through the web button itself should work now
that v1.1.58 fixed the underlying sudo issue, but carries a small
chance of hitting the exact bug this release fixes on the way in — a
manual `sudo bash update.sh` over SSH sidesteps that risk entirely and
is the safer way to pick up this specific release.

## v1.1.58 — Correct fix for the sudo escalation outage (October 2026)

**This supersedes v1.1.56 and v1.1.57's fix for the sudo "no new
privileges" error — both of those releases shipped a fix that did not
actually work.** If your Install/Restart/Backup buttons are currently
failing with that error, this release still cannot be applied through
the web upgrade button itself, for the same reason as before. Apply it
manually: download the tarball and run `sudo bash update.sh` from an
SSH session.

Background: v1.1.56 added an explicit `NoNewPrivileges=no` to the web
service's systemd unit, believing that would override the implicit
force several other hardening directives trigger. It didn't — confirmed
on live production by restarting the service and reading
`/proc/<pid>/status`, which still showed the kernel's privilege-block
flag set despite the override. v1.1.57 then removed the directives that
looked like the obvious seccomp-backed culprits, which also didn't
fully fix it. A real bisection against the live production unit — each
directive tested alone, through a real restart and a real `/proc` read,
not reasoned about — found that `ProtectKernelTunables=`,
`ProtectKernelModules=`, `ProtectKernelLogs=`, `ProtectClock=`, and
`ProtectHostname=` each independently force the flag too, since each
blocks a specific kernel syscall via its own seccomp filter layered on
top of its mount/capability restriction — not something the systemd
documentation makes obvious up front. Only `PrivateTmp=`, `ProtectHome=`,
`ProtectSystem=`, `ReadWritePaths=`, and `ProtectControlGroups=` are
actually safe to keep on this one unit, which needs to retain the
ability to escalate privileges via sudo. This release removes the five
directives that were still silently breaking it.

- Fixed the web service's systemd unit to only include sandboxing
  directives confirmed safe for a unit that also needs sudo escalation.
  The updater self-heals any existing install automatically on the next
  manual update.
- Corrected the admin Preflight Checklist page's guidance text, which
  previously suggested a fix (`sudo systemctl edit anetbbs-web`) that
  does not work on its own if a seccomp-backed directive is present
  elsewhere on the unit.

## v1.1.57 — File Areas column alignment fix (October 2026)

- Fixed the web File Areas listing rendering each category's table
  with independently auto-sized columns, so the Tag/Name/Files/Total
  Size/Description columns landed at different horizontal positions
  from one category group to the next. Columns now use fixed,
  consistent widths across every group, on every theme.

## v1.1.56 — Fix a real sudo escalation outage for the Service Control Center (October 2026)

**If the Service Control Center's Install/Restart/Backup buttons are
currently failing with a sudo "no new privileges" error, this release
cannot be applied through the web upgrade button itself** — that
button relies on the exact privilege escalation this release fixes, so
it's blocked the same way the other buttons are. Apply this one
update manually instead: download the release tarball and run
`sudo bash update.sh` from an SSH session. After that one manual
update, the web-based Install/Restart/Backup buttons work normally
again, including for every future update.

- Fixed a real production outage where the Service Control Center's
  web-triggered restart, upgrade, and backup actions could silently
  stop working on an install with systemd sandboxing hardening
  applied to the web service, failing with a "no new privileges"
  sudo error. Several of the hardening directives involved implicitly
  force a systemd setting that blocks privilege escalation unless
  explicitly overridden, which earlier releases never accounted for.
- The updater now automatically applies this fix to any existing
  install the next time it runs, with no manual steps required beyond
  the one-time manual update described above for an install already
  affected.
- Fixed the admin Preflight Checklist page's own sudo-escalation
  check, which could previously report a false "ok" in exactly this
  situation; it now asks systemd directly for the effective
  configuration instead of inspecting the unit file's raw text.

## v1.1.55 — Call log and activity log audit (October 2026)

- Fixed web caller sessions permanently recording a zero-second
  duration unless the caller used the explicit Logout link. Most web
  sessions simply close the browser tab, which never recorded a real
  duration before; duration is now backfilled from the existing daily
  stale-session cleanup job once an abandoned session is reaped, via a
  new correlation between the presence-tracking table and the caller
  log. Terminal (telnet/SSH/rlogin) sessions already recorded duration
  correctly and are unaffected.
- Closed a wide gap in the admin caller log drill-down (introduced in
  a previous release to show what a caller did during their session),
  which was sparsely populated because most areas of the BBS never
  logged an activity entry at all. Added activity logging across web
  echomail (viewing, posting, replying, deleting, netmail), web
  message boards (viewing, posting, replying), private message
  sending, QWK hub pack transfers, and fifteen hub administration
  actions (node/identity management, polls, approvals).
- Added the same activity logging to the terminal client (both ANSI
  and PETSCII) for echomail composing, inline replying, and private
  message sending, including a fourth, previously unlogged local
  compose path reachable only from inside the message reader.
- Fixed existing file-download activity logging, on both the terminal
  client and the web file areas, so it correctly correlates to its
  caller log session and actually appears in the drill-down. The main
  web file-area download route had never logged a download at all
  before this fix.
- Added a shared activity-logging helper for web routes, so future web
  features log activity consistently rather than each one reinventing
  (and potentially breaking) the pattern.
- Fixed the online updater refusing to update at all on a system
  without the `sqlite3` command-line package installed. The updater's
  pre-update database backup step now falls back to Python's built-in
  SQLite support — which uses the same safe, consistent backup method
  as the command-line tool, not a plain file copy — when that package
  isn't present, instead of aborting the update entirely.

## v1.1.54 — Telnet negotiation hardening and installer fix (October 2026)

- Hardened the telnet protocol negotiation handler against malformed
  or oversized input: a subnegotiation sequence is now bounded to a
  fixed maximum size before being abandoned, rather than being allowed
  to grow without limit while waiting for its terminator. Normal
  terminal-resize, terminal-type, and MUD-protocol negotiation are
  unaffected.
- Fixed single-keystroke menu prompts (the main "Choice:" menus and
  lightbar-style navigation screens) so that telnet protocol
  negotiation — most commonly a terminal-resize notification — can no
  longer be misread as a real keystroke. Previously, a resize arriving
  while one of these menus was on screen could occasionally be
  misinterpreted as a menu selection; it is now handled the same way
  normal text-entry prompts already handled it, with no effect on
  real keystrokes, arrow-key navigation, or terminal resizing itself.
- Fixed the installer/updater's systemd unit generation so that an
  install located under a user's home directory no longer risks
  failing to start after an update or a fresh install — a sandboxing
  directive meant to restrict filesystem access didn't account for
  that install location, and a first revision of this fix did not yet
  work correctly in every case. This now also applies automatically to
  an already-existing install that has only ever been upgraded, not
  just a fresh install. Installs using the default system location are
  unaffected either way.
- Improved the updater's database backup step so that it always
  verifies a backup's integrity before reporting success, with no
  fallback to a less safe copy method if the normal one is ever
  unavailable.
- Fixed the web file areas listing so that categories are displayed in
  their configured order, rather than an order influenced by which
  area happened to be listed first.

## v1.1.53 — BinkP hub-recognition fix for FTN point notation (October 2026)

- Fixed a bug in the inbound BinkP listener's peer-recognition logic:
  an incoming caller's announced address was matched against a
  network's configured hub address using a plain string comparison,
  with no awareness that FTN point notation allows the same address to
  be written either with an explicit point (e.g. `.0`) or with the
  point omitted. A hub announcing one form against a hub address
  configured in the other form was treated as a completely
  unrecognized caller — its echomail silently dropped on every
  connection attempt, even though the password would have verified
  correctly. Both forms are now recognized as equivalent in both
  directions. A related, non-blocking false-positive warning in the
  outbound client's own address cross-check is fixed the same way.

## v1.1.52 — fsxNet Last Caller timestamp fix (October 2026)

- The new pipe-delimited Last Caller wire format introduced in v1.1.51
  carries a real timestamp from the originating BBS. Inbound posts in
  this format now use that timestamp for the row's own arrival time
  instead of the moment it was locally imported, so a backlog of
  historical posts imported together no longer all display as having
  arrived at the same instant. The original fixed-field format is
  unaffected, since its own date/time fields are untrusted free text
  by design.

## v1.1.51 — fsxNet IBLC wire-format and sync fixes (October 2026)

- Fixed inbound fsxNet Last Caller (IBLC) parsing to recognize a second
  real wire variant seen in production — a pipe-delimited header/data
  format framed with bare `BEGIN`/`END` markers — alongside the
  original fixed-field format. Posts in this variant were previously
  classified as unrecognized and never imported.
- Fixed the inbound sync job to permanently record a message as
  unrecognized once classified that way, instead of re-scanning the
  same backlog of genuinely unrelated traffic on every run. A message
  matching a known IBOL/IBLC shape whose feature toggle is simply
  turned off is deliberately excluded from this — re-enabling the
  feature later still picks it up normally.

## v1.1.50 — Submenu renumbering fix for Door Games and File Areas (October 2026)

- Fixed a bug in the admin "Renumber" button and drag-and-drop
  reordering for both Door Games and File Areas: games/areas inside a
  submenu category were being assigned a gapped `10/20/30/...` number
  sequence instead of a clean `1/2/3/...` one, contradicting the
  automatic every-boot numbering behavior those submenus already have.
  A sysop editing a submenu entry's number to `1` and clicking Renumber
  would see it immediately revert to `10`. Both admin tools now match
  the clean-numbering behavior submenu categories are supposed to have;
  top-level (non-submenu) numbering is unaffected.

## v1.1.49 — Registration controls, docs access toggle, poll cleanup, and RSS/Who's Online settings (October 2026)

- New account registration can now be closed entirely, or gated behind
  a shared invite code — both configurable at Admin → Settings,
  defaulting to the existing open-registration behavior. Enforced
  consistently across the web registration form and the terminal
  (telnet/SSH/rlogin/PETSCII) registration flow.
- The built-in docs browser — and the new-sysop tutorial walkthrough,
  which shares the same toggle — can now be restricted to admin
  accounts only, instead of being unconditionally public to anyone
  with no login.
- Admins can now delete a poll outright, not just close it.
- Who's Online's IP display to admins now has a real configuration
  toggle, rather than being permanently on with no way to turn it off.
- RSS feed URLs are now validated immediately when a feed is saved,
  with a clear error message for a missing or unsupported URL scheme,
  instead of only surfacing as a silent failure at the next poll.

See [`11-spam-control.md`](11-spam-control.md),
[`SECURITY.md`](SECURITY.md), and [`16-rss-reader.md`](16-rss-reader.md)
for details.

## v1.1.48 — Native MUD engine, door-games admin fixes, game-server mode, MUD telnet protocols, and DoorParty federation (October 2026)

**The Shattered Realm — a native, built-in MUD** (Game Center → Door
Games): a full multiplayer text MUD with no external door or dropfile,
one persistent character per account. Four zones (Village, Forest,
Dungeon, and the high-level Ruined Citadel), movement/combat/inventory/
shops/a healer, live chat with everyone else exploring, and real
leveling. Shipping with its first release:

- **Four character classes** (Warrior, Mage, Rogue, Cleric), chosen
  once at character creation, each with its own stat growth and combat
  ability (Power Attack, Fireball, Backstab, Heal).
- **Quests**: an admin-editable catalog (giver room, target monster,
  kill count, reward); accepting tracks kills anywhere in the world,
  turning in at the giver hands over the reward. A working example
  quest, "Cleanse the Citadel," ships with the base world.
- Class-restricted signature weapons, mana that regenerates on
  movement and fully refills at the healer, and a full admin UI for
  building rooms, items, monsters, and quests.
- Negotiates real MUD telnet protocol extensions (MSSP, MCCP2, GMCP)
  when reached through Game Center, for real MUD clients and
  server-listing crawlers.
- Fixed a chain of bugs that together blocked playing it at all: the
  web UI always reported "you need to be logged in" even for a
  genuinely logged-in user; once that was fixed, actually loading or
  creating a character crashed outright on the web (missing database
  access) and, separately, the same crash over telnet/SSH; and typing
  a character name or class choice showed nothing at all on screen
  (no local echo) in both cases. Class, room, and shop descriptions
  also no longer break words apart at the right edge of the screen,
  and the shop's item list is now paginated instead of running off
  the top of the screen.

**Door Games admin fixes**: the number a player types to pick a door
in the Door Games menu no longer shifts when an unrelated door is
added, removed, or reordered elsewhere in the list — previously every
door's number was recomputed from scratch on each redraw, so changing
one door silently renumbered every door listed after it. Reordering is
now drag-and-drop in the web admin — for both individual games and
their categories, with a category's on-screen position now actually
following where it's dragged to, not just its displayed number — (with
a one-click "renumber this list cleanly" option, scoped to just one
category if needed) and up/down keys in the `anetbbs-cfg` terminal
tool, both grouped by category with collapsible sections. Every
category's own submenu page now always numbers its doors starting at
1 with no gaps, automatically on every restart, no admin action
needed — top-level (not-in-a-submenu) door numbers still only change
when a genuine duplicate is found, since those can be hardcoded into
the main Door Games screen's own art. Categories themselves always number cleanly
starting at 1, same automatic restart-time fix.

**Standalone game-server deployment mode**: a new install-wide option
(`GAMESERVER_MODE_ENABLED`, plus an optional
`GAMESERVER_DEFAULT_DOOR_SLUG`) drops every connection straight into
the door menu — or straight into one specific door — instead of the
normal BBS main menu, for running a dedicated, game-only install.
Works over telnet, SSH, and rlogin.

**DoorParty door-network federation**: a new admin page (Admin → Door
Networks) to bulk-import DoorParty's catalog of shared multiplayer
doors (LORD, TradeWars 2002, Usurper, and more) as ordinary local
games, using the existing rlogin door-game bridge. Requires running
the separate, independent `doorparty-connector` tool alongside
ANetBBS; see the updated docs for setup.

**File area categories and submenu sections**: file areas can now be
grouped the same way door games already are — a new Admin → File Areas
→ Categories page, drag-and-drop reordering (for both individual areas
and their categories) in the web admin, and the same automatic
numbering self-heal. A category flipped to "submenu section" collapses
to one line in the area list (terminal and web); picking it opens a
second screen listing just that category's own areas. File areas had
no grouping concept at all before this.

`docs/14-door-games.md`, `docs/07-file-areas.md`, `docs/28-anetbbs-cfg.md`,
and new `docs/40-mud.md` cover all of the above.

## v1.1.47 — Five new web themes (October 2026)

Five new full web-UI themes, each built as a distinct visual world
rather than another palette swap on the existing layout, using the
same `--theme-stylesheet` override mechanism Command Deck/Hackers/
Graphite Teal/Ivory Editorial/Retro Web already established (a
dedicated CSS file per theme restyling the navbar, cards, buttons,
forms, tables, badges, alerts, footer, and code blocks):

- **Ceefax Teletext** — 1980s broadcast videotext: flat primary-colour
  blocks, chunky VT323 pixel type, hard right angles everywhere, no
  gradients.
- **Brass & Oscilloscope** — a ham-radio control room: brushed walnut
  panels, brass rivets on the navbar and cards, oscilloscope-green LCD
  readouts, Oswald + JetBrains Mono.
- **Mahogany Study** — a gentleman's reading room: deep mahogany,
  brass nameplates, leather-bound cards, Playfair Display + Lora, with
  a small illuminated drop-cap on each card's opening line.
- **Cyanotype Blueprint** — an engineering schematic: Prussian-blue
  grid paper, white/cyan line-art only, dashed part boxes with corner
  crosshairs, Big Shoulders Display + Space Mono.
- **Riso Pop-Art Arcade** — a pinball backglass poster: flat saturated
  red/blue/yellow on black ink, thick comic outlines with hard offset
  shadows, Anton + Archivo.

All five pass WCAG AA contrast on body text (checked programmatically,
matching this project's own stated bar for every built-in theme) and
seed automatically on next boot — no migration needed. Selectable
immediately from Profile → Themes. `docs/08-themes.md` and
`docs/00-overview.md` updated (13 → 18 built-in themes).

## v1.1.46 — Fix: username lookups were case-sensitive outside of login (October 2026)

Logging in (both web and terminal) has always matched a username
case-insensitively, via `web/auth.py`'s `login()` and
`core/user_manager.py`'s `authenticate()`, both using the
`func.lower(User.username) == value.lower()` idiom. Several other
places that look up a user by a typed-in username never adopted that
same convention and did a plain exact-match query instead — reported
live: sending a private message to a recipient whose account used mixed
case (e.g. "StingRay") failed with "user not found" when the sender
typed it in lowercase ("stingray").

Found and fixed at every site with the same shape, all now using the
identical case-insensitive pattern login already established:

- `features/bbs_ui.py`'s `_send_pm()` — terminal "Send Private Message"
- `web/pm.py`'s `compose()` — web PM compose
- `web/profile.py`'s `view_user()` — `/profile/<username>`
- `web/gemini.py`'s `view()`/`raw_gemtext()` — `/gemini/<username>[.gmi]`
- `core/finger_server.py`'s `_user_info()` — finger protocol (port 79)
- `web/auth.py`'s `forgot_password()` — username-or-email identifier
- `web/admin.py`'s add/edit-user forms — duplicate-username check

Password matching is untouched and intentionally still exact-case —
only the username lookup itself was ever the bug. Covered by a new
regression test file exercising all seven sites.

## v1.1.45 — Fix: Min Read Level 0 (public access) silently reset to 10 (October 2026)

Setting a board's Min Read Level to 0 (public/everyone) in the Web Admin
UI silently saved as 10 (registered) instead, both when creating and
editing a board — reported by ElectroDrome (bbs.electrodrome.net,
[#30](https://github.com/anetonline/ANetBBS/issues/30)). Root cause:
`admin.py`'s `add_board()`/`edit_board()` used `form.min_access_level.data
or 10` as a "default if the field is blank" shortcut; WTForms'
`IntegerField` coerces the submitted value to a real Python int before
that line runs, and Python's `or` treats the integer `0` as falsy, so a
deliberately-entered `0` was indistinguishable from an empty field. Fixed
by checking for `None` explicitly, matching the (already-correct) pattern
used two lines away to populate the edit form in the first place.

A sweep of the rest of the admin/access-level code for the same shape
found one more reachable instance of the save-path bug (the per-user
access level field in the sysop's user-management page) and two read-side
instances of a related but more consequential variant: `echomail.py`'s
area-visibility check and `games.py`'s game-visibility check both computed
a user's effective access level with the same `or 10` shortcut, meaning a
user account genuinely set to access level 0 was treated as level 10 — a
real level, not a blank field — for every area/game visibility decision,
rather than their actual, lower level. All four fixed and covered by a new
regression test file; none were reachable by an ordinary user doing
ordinary things.

## v1.1.44 — CI-only test flake fix (October 2026)

Three echomail/BinkP test fixtures (`test_poller_poll_node_flushes_netmail.py`,
`test_hatch_delivery_to_downstream_nodes.py`, `test_join_request_resend_email.py`)
generated fake FTN node addresses from a single-letter suffix using Python's
built-in `hash()`. That hash is randomized per interpreter process, so under
some random seeds two different fixtures' suffixes hashed to the same address
mod N and collided against a real database uniqueness constraint — a failure
that depended entirely on which seed a given CI run happened to start with,
and never reproduced locally under a different seed. Replaced with a
deterministic character-sum calculation in all three files, verified stable
across every tested seed including the two confirmed to collide under the
old code. Test-only change; no application code affected.

## v1.1.43 — Second full audit pass: access-control, input-handling, and infrastructure hardening, plus a docs/wiki follow-up (October 2026)

A second self-directed audit pass covering security, dependency/
infrastructure currency, and documentation accuracy end to end. Generic
summary below, deliberately not itemized by specific issue, per this
project's standing policy for anything security-adjacent.

**Hardening:** a terminal menu action and a database-driven menu's
art-loading path each had a missing check closed — one around who is
allowed to reach a given built-in program via a custom menu, the other
around how a sysop-set menu name resolves to a file on disk. A couple
of places where one user's own text could reach another user's
terminal screen unfiltered were tightened to match protections already
applied elsewhere in the same code. Two authentication-adjacent
endpoints picked up a timing-consistency fix already applied to their
sibling endpoints. The InterBBS mail system's file-request handling and
the chat bridge's WebSocket listener each picked up a cap an equivalent,
already-protected code path already had. None of these were reachable
by an ordinary user doing ordinary things — fixed anyway, each with its
own regression test.

**Infrastructure:** every generated systemd service unit picked up
additional sandboxing directives, scoped individually per unit's actual
needs rather than applied as a blanket change; CI workflow actions were
brought current ahead of a since-passed platform deprecation deadline,
with automated monitoring added so this doesn't recur silently; the
containerized build's base image moved off an end-of-life support
track; and the automated dependency-update bot gained a second coverage
lane it was missing.

**Documentation and wiki:** a built-in wiki page overstated how many
admin-review notification types exist and named one that doesn't
actually have a settings toggle; another understated the current
built-in game count by one; and a stale code comment describing a
security header as not-yet-implemented was corrected to describe what
has actually shipped since.

## v1.1.42 — MRC multi-part message spacing fix (October 2026)

Widened the delay between pieces of a split multi-part MRC chat message
from 0.6 to 0.75 seconds, across the bridge and every client (terminal
and web). The shorter spacing could trip the hub's flood control on
longer messages, causing pieces to be dropped; the wider spacing matches
what the external umrc-client already uses and clears the issue.
Contributed by winzlocom.

## v1.1.41 — Full audit pass: hardening, dependency updates, and a documentation/wiki accuracy sweep (October 2026)

A broad self-directed audit covering security, dependency currency,
and documentation accuracy end to end — every numbered doc, the
built-in wiki, and the top-level project files. Generic summary below,
deliberately not itemized by specific issue, per this project's
standing policy for anything security-adjacent.

**Hardening:** a sweep of every connection-handling code path across
the terminal dial-out gateway, external door-game bridges, file
transfer, and the MRC bridge closed several gaps in timeout handling
and input bounds that could leave a session or service hung or, in
one case, a data file corrupted under concurrent writes. A couple of
sysop-only code paths that build file paths from configurable text
fields were also tightened as defense in depth. None of these were
reachable by an ordinary user doing ordinary things — fixed anyway,
each with its own regression test.

**Dependencies:** several package floors in `requirements.txt` were
bumped to current patched versions, the base image used for one
optional build stage was updated off an end-of-life release, a pair
of long-dead, unused dependencies left over from a removed feature
were deleted outright, and packaging metadata now states the real
minimum Python version this project has always required.

**Documentation and wiki:** every file under `docs/`, the BBS's own
built-in wiki content, and `README.md` were checked claim-by-claim
against the current codebase — feature counts, config defaults, file
paths, and cross-references that had quietly drifted out of date as
the project grew (achievement badges, scheduled-event handlers, theme
counts, menu action types, and a handful of others) are now accurate
again, along with a changelog entry from a few releases back that had
gotten merged into the wrong section.

**Also fixed:** a web settings-save button (IRC client configuration)
that silently failed for every user — unrelated to the audit's
security scope, just found along the way.

## v1.1.40 — NodeSpy live screen mirror: same-day fixes from real live testing (October 2026)

Three real bugs found by actually using the brand-new NodeSpy live
screen mirror (v1.1.39) on a live BBS, fixed the same day:

- **The mirror could get stuck on an old screen indefinitely.** A
  screen is normally drawn as a burst of several write() calls in a
  row (clear, banner, content, prompt) with essentially no delay
  between them — all well inside the mirror's own DB-write throttle.
  Only the first call in a burst that happened to clear the throttle
  actually persisted; the rest of that same burst, often the most
  complete version of the screen, got throttled away. If the NEXT
  screen's burst also started soon enough afterward, its calls could
  ALSO all land inside the throttle window — leaving the mirror frozen
  on a screen the user had already moved past, with nothing left to
  trigger a re-check once the session settled down waiting for the
  next keypress. Fixed by forcing an immediate, unthrottled flush of
  the current screen right before the session blocks waiting for
  input — the moment a screen has actually settled and the throttle
  no longer needs to protect anything.
- **A sysop-authored custom ANSI menu screen never reached the mirror
  at all** — a real, separate bypass in the main menu renderer (and
  the shared helper several other built-in screens use) wrote
  directly to the raw connection to preserve exact CP437 byte
  fidelity, skipping the normal code path the mirror hooks into
  entirely. Since most real BBS main menus have custom ANSI art, this
  made the previous bug worse in practice — the mirror could stay
  stuck through an entire menu screen with no trace of it ever having
  been shown. Both bypasses now feed the mirror too.
- **Box-drawing and block characters rendered wrong (misaligned,
  wrong glyphs) in the web mirror**, traced to a decode mismatch:
  sysop-authored ANSI art is stored as raw CP437 bytes, which need
  CP437 decoding to show their real box-drawing glyphs in a browser;
  two of the mirror's capture points were using the wrong decode,
  producing unrelated accented-letter mojibake instead of lines and
  corners.

Also made the mirror itself easier to read — larger text, and the
terminal view now sizes to its actual content instead of floating in
empty space to one side.

## v1.1.39 — SSH hardening, and a live NodeSpy screen mirror (October 2026)

The SSH server now generates and offers an Ed25519 host key alongside
its existing RSA-2048 one, rather than RSA alone. Both are offered
together — nothing about the existing RSA key changes, so already-saved
`known_hosts` entries keep working — but a modern SSH client that
prefers Ed25519 (smaller, faster, no SHA-1-era baggage) now gets it
automatically. An already-running install picks up the new key the
next time its SSH service restarts, the same self-healing pattern new
database columns already use here — no sysop action needed beyond a
normal update/restart. Also bumps the SSH library (`asyncssh`)
dependency floor to pick up several upstream fixes released since the
previous floor, none of which were actually reachable through how
this app uses the library, but cost nothing to clear anyway.

The admin NodeSpy panel's per-node detail view now shows a genuinely
live screen mirror — the actual rendered content of a user's terminal,
with real ANSI color, refreshing about once a second — rather than
just a "what page/action are they in" label. This closes a long-
standing gap: the underlying database column for this existed and the
per-node page already had a spot for it, but nothing ever populated
it. Admin-only, same permission gate as the rest of the Control
Center; the public "Watch It Live" page does not and will not show
this, for the privacy reasons already documented there.

## v1.1.38 — Web dashboard MRC Stats widget, plus a small internal MRC-theme follow-up (October 2026)

The home page's sidebar can now show a live "MRC Stats" card (BBSes,
Rooms, Users, Activity) reflecting the whole multi-relay-chat network,
not just this BBS's own sessions — reads directly from the public hub
status endpoint, so it works independently of whether the local MRC
bridge is enabled. Cached server-side and refreshed in the browser
once a minute; falls back to the last known reading rather than
erroring out if the remote is briefly unreachable. Off by default
behavior is unaffected — set `MRC_NETWORK_STATS_ENABLED=false` to hide
the card entirely.

Also rolls in a same-day outside-contributed follow-up
(github.com/anetonline/ANetBBS/pull/24) to the prior release's MRC
budget-parity work: a small internal cleanup (an unused import removed
from a test file) and a correctness fix in the Mystic theme-layout
art-reading helper, which now checks every art segment covering a
screen row instead of stopping at the first match. No bundled theme
currently overlaps segments, so this had no visible effect on any
shipped theme — it closes the gap for a future theme that might.

## v1.1.37 — MRC: uMRC prefix budget, per-sender chat pacing, /b broadcast fix, and the same budget parity for ANetBBS's own clients (October 2026)

Two outside contributions (github.com/anetonline/ANetBBS/pull/22 and pull/23) refine the MRC bridge's and clients' handling of message-length limits. The bridge now recognizes uMRC's own client-embedded styled display-name prefix and treats it as overhead on top of the 140-character wire cap rather than counting it against the typed-text budget, matching the real `umrc-bridge` daemon's behavior. It also adds per-sender pacing between outgoing chat packets to avoid flooding the upstream hub, and fixes a bug where a uMRC `/b` network-wide broadcast was incorrectly narrowed to the sender's current room.

A follow-up extends the same rule to ANetBBS's own terminal and web MRC clients, so every MRC surface counts a line the same way: the styled display name, DM wrapper, or `/me` action wrapper (and the client's own typing color) now ride on top of the 140-character typed-text budget instead of being subtracted from it. The style suffix now holds up to 32 characters and an input line up to 280 characters on every client, matching umrc-client. The terminal counter now shows remaining/limit, switching from a plain /140 to a red /280 once a line will be split across multiple packets — a fix for a real display bug where the old countdown could run negative and get clipped by the Mystic themes' fixed-width Buffer field.

## v1.1.36 — DOOM/Duke3D follow-up #3: connect-src needed blob: too, plus getting ahead of the pattern (October 2026)

A third same-day follow-up: with the glue script now loading, a sysop browser console showed the actual `.wasm` binary fetch itself (Emscripten's `instantiateAsync`/`readAsync`) also goes through a `blob:` URL, and `connect-src` didn't allow it — `fetch()` to a `blob:` URL needs explicit `connect-src` permission, same as any other scheme, independently of the `blob:` already added to `script-src` for the glue script. Without it the WASM fetch aborted outright even though every earlier blocker was already fixed.

With four straight rounds of "another EmulatorJS resource type needs `blob:` too" in the same policy, got ahead of the pattern instead of waiting for a fifth: added a `media-src` directive (there wasn't one at all before — it silently fell back to `default-src 'self'`, which would reject the same way every other resource type above needed explicit `blob:` for) and `blob:` to `font-src`, since this is a full emulator with audio and embedded fonts are plausible too. These two are proactive, not individually confirmed by a browser error the way everything above was — flagged as such so it's clear which is which if something's still broken.

## v1.1.35 — DOOM/Duke3D follow-up #2: the WASM core also loads itself from a blob: URL (October 2026)

A second same-day follow-up: with eval now allowed, a sysop browser console turned up a third CSP gap in the same dos-frame policy — EmulatorJS's game-core loader fetches the WASM core, wraps it in a Blob, and runs it via a dynamically-created `<script src="blob:...">` tag (a standard Emscripten pattern). `worker-src` and `img-src` already allowed `blob:` for this same underlying reason; `script-src` was the one directive still missing it. Added, with the regression test extended to cover it.

## v1.1.34 — DOOM/Duke3D follow-up: the WASM core needs real eval too (October 2026)

A same-day follow-up to v1.1.33: with the stylesheet now loading, a
sysop browser console turned up a second CSP gap — EmulatorJS's
Emscripten-generated WASM glue code calls real `eval()`/`new
Function()` for some of its dynamic symbol binding (confirmed via the
traceback: `Object.cwrap`, Emscripten's own runtime wrapper utility),
which `'wasm-unsafe-eval'` doesn't cover — that keyword only permits
WebAssembly *compilation*, not general JS string evaluation. Added
`'unsafe-eval'` to the dos-frame route's `script-src`, scoped only to
that one already-isolated route (its own COOP/COEP headers, separate
CSP from the rest of the site) rather than loosened anywhere else —
confirmed by a new test that the site-wide default policy never gets
it.

## v1.1.33 — Fix in-browser DOOM/Duke3D: a CSP directive was missing the emulator's own CDN (October 2026)

A real sysop report ("DOOM and Duke Nukem 3D no longer work") traced,
via the browser's own console output, to a single missing origin in
the dos-frame page's Content-Security-Policy: every directive
(`script-src`, `worker-src`, `connect-src`, `img-src`) allowed the
EmulatorJS CDN except `style-src`, so the emulator's own stylesheet
load was silently blocked. That cascaded into EmulatorJS's "minified
files missing" fallback path, which then crashed outright — breaking
both games completely, with nothing visible in server-side logs at
all (a pure client-side CSP block never reaches Flask's access log,
which is exactly why this went unnoticed for a while). Fixed by
adding the CDN to `style-src` too, with a new regression test checking
every directive generically rather than just the one that broke this
time.

## v1.1.32 — Login alert vs. doors; Command Deck top/bottom account menu (October 2026)

A real sysop screenshot found the classic "*** X just logged in/out
***" cross-protocol alert (v1.1.1 fixed it sticking on screen inside
ANetBBS's own terminal MRC client) colliding with uMRC's own status
bar when a user ran uMRC as a door — the watchdog that prints this
alert keeps running no matter where a caller currently is in the BBS,
and its raw-write fallback has no way to know a door subprocess
currently owns the screen. Since a door's own screen layout is
unknown to us (unlike MRC chat's own, which the existing fix routes
through safely), the notice is now skipped outright for the exact
window any door or remote-bridged session (door games, rlogin/telnet
game-server bridges) owns the screen, rather than risking a corrupted
write into content we don't control.

Also fixed a real bug in the Command Deck web theme: with the nav
rail docked to the top or bottom of the screen (Profile → Edit → Nav
Position), opening the account menu (click your name) showed only
"Logout" — every other option rendered off-screen. A CSS rule meant
only for the rail's default vertical layout (anchoring that one
dropdown to grow upward from the bottom of its trigger, needed there
since the account group sits at the bottom of a vertical list) was
more specific than the rule meant to redirect it for a horizontal
bar, so it kept winning the cascade and pushed the menu off the top
of the screen. Given its own equally-specific override for both
positions, confirmed with a real before/after browser render.

## v1.1.31 — MRC bridge: stop silently dropping long chat messages (October 2026)

A real bug report against a native umrc-client connection
(github.com/codefenix-dev/uMRC issue #27) found that a message
exceeding the MRC bridge's 140-character wire limit had its tail
silently dropped instead of carrying over — whole sentences vanished
with no indication anything was lost. Rather than relying on every
connecting client to pre-chunk its own messages with perfectly
matching overhead math (a different project's own bug, not something
this BBS can fix), the bridge itself now splits any outgoing message
that would exceed the wire cap into multiple properly-sized packets
that together carry the full original text, both for the native
umrc-client TCP listener and the web MRC client's WebSocket path
(room chat, direct messages, and `/me` actions all covered).

## v1.1.30 — fsxNet IBOL: fix pipe-color codes in Author/Source fields (October 2026)

A real sysop screenshot from live fsxNet traffic found that a source
BBS name posted with per-letter rainbow pipe-color codes came through
on the Oneliner wall as literal unconverted `|NN` text instead of
actual colors — `_format_entry()` only ever ran the oneliner's body
through the pipe-to-ANSI converter, never the Author/Source fields
themselves, even though those are the same kind of free-text field a
sysop can color exactly like the body. Both fields are now converted,
with right-justification padding corrected to use the post-conversion
visible width rather than raw character count.

Also investigated a report of missing Location data on some ANetBBS
entries in the Last Callers feed — confirmed not a bug: `location` is
an optional profile field, and other ANetBBS users' entries already
carry it through correctly when set, so a blank Location just means
that particular account hasn't filled one in.

## v1.1.29 — fsxNet IBOL + IBLC: real InterBBS Oneliners + Last Callers (October 2026)

Two new optional features that speak the real, externally-defined
Synchronet mod protocols used on fsxNet to exchange data over its
shared `FSX_DAT` echo area — not ANetBBS's own private InterBBS Wall/
Last Callers format, but the actual wire format other BBS software
(Synchronet, Mystic) already reads and writes, so posts and logins
round-trip with the wider network. **IBOL** (InterBBS Oneliners) lets
users post a short message to a shared cross-BBS wall; **IBLC**
(InterBBS Last Callers) broadcasts each login and shows a feed of
every other participating BBS's logins plus a directory of known
systems (calls, last call, OS, telnet address) you can connect
straight to. Both are independent toggles, off by default, with their
own admin settings page (Admin → fsxNet IBOL/IBLC) and their own data
tables — entirely separate from the existing InterBBS Wall/Last
Callers sync. See `docs/39-fsxnet-interbbs.md` for setup and full
credits — this port implements the real wire format by reading the
actual reference scripts (`iblc.js`/`ibol.js`, by Craig Hendricks/
codefenix of ConstructiveChaos BBS, continuing Andrew Pamment/apam's
original IBOL), not a reinvented approximation.

Both are also available as real Logon/Logoff Modules (Admin →
Logon/Logoff Modules, or the `anetbbs-cfg` terminal tool), the same
way the existing Graffiti Wall and Last Callers already are — pick
`fsxnet_ibol`/`fsxnet_iblc` as the module type to show either screen
automatically on login. Recording a login to fsxNet IBLC is never
skipped by Fast Logon, matching the existing Last Callers precedent:
only the *display* screen is a skippable login module, the actual
FSX_DAT post happens via the same always-runs hook that already writes
the local Caller Log row. The admin settings page also moved from the
main Admin dashboard to Admin → Messages, next to Echomail, since this
is fundamentally an echomail-area feature.

Both terminal screens were redesigned for a cleaner look matching the
real Synchronet reference client: a bordered CP437 header for the
Oneliner wall with pipe-color support and a true scrollable "View All"
mode; a real arrow-key scrollable/selectable BBS directory (`[B]` from
the Last Callers screen) with live column widths pulled directly from
the real `iblc.js` source; and explicit word-wrap on the About screens
instead of relying on terminal auto-wrap. Fixed a handful of glyphs
that don't actually exist in the CP437 code page (a malformed escape
sequence and a couple of Unicode-only characters) that would have
rendered as garbage or a bare `?` on a real BBS terminal.

Also fixed a real data-loss bug found against live fsxNet traffic:
inbound IBLC message matching was case-sensitive, silently dropping a
meaningful share of real last-caller posts that arrive with different
header capitalization than the reference script uses. Matching is now
case-insensitive for both IBOL and IBLC.

## v1.1.28 — update.sh: fix a self-upgrade crash introduced in v1.1.27 (October 2026)

A real live incident: v1.1.27's `update.sh` hardening of the nginx
self-healing config patches introduced a bash construct (a heredoc
immediately followed by a backslash-continued success/failure chain)
that parsed fine in testing but failed with a bash syntax error on a
production server mid-upgrade — after services had already been
stopped, leaving the site down until manually restarted. Rewritten to
use the same `if cmd <<'EOF'; then ... else ... fi` heredoc form
already proven elsewhere in this script. A second, unrelated, pre-
existing bug in the same area was also found and fixed while tracking
this down: a port-mismatch check could silently abort the whole script
under `set -e`/`pipefail` whenever an older nginx config had no
existing MRC proxy line to match against yet — exactly the situation
where this script's own "add the missing location block" logic is
supposed to run. Both are now covered by a regression test that runs
the real, complete nginx-patching section end to end, under the same
shell options the live script runs under, rather than testing narrower
slices in isolation.

## v1.1.27 — Audit pass: dead-connection fix, hardening, doc corrections (October 2026)

A follow-up audit pass covering everything changed since the last full
review (v1.0.76). One dead-connection hang fix: a raw write-then-drain
call in the stock menu-art renderer (used by Game Center, Door Games,
the Chat menu, and a few sysop menus) wasn't going through the same
backpressure-timeout protection every other session-output call site
already has — a client that stopped reading could hang that session
forever instead of being disconnected cleanly. Brought in line with
the existing protection; the same fix also went into the Graffiti Wall
and the terminal IRC client's own write path.

Several smaller hardening fixes: tightened input handling on a couple
of admin-only upload/install code paths (Add-ons installer, TheDraw
font-pack installer), a stricter allowlist check on the Add-ons
installer so it does exactly what its own documentation says, and a
fix to the optional pre-login web page so it can no longer reflect
request data back into the page unescaped. A few install/update script
code-generation steps now pass values through as real environment
variables instead of splicing them into generated source directly.

Also: three stale documentation claims corrected (a "not yet released"
status note on native uMRC support that's actually been live since
v1.1.0; two Add-ons config settings described as empty that now ship
with real working defaults; and a built-in theme count that hadn't
been updated since a thirteenth theme was added). The Enhanced Client
overlay's leftover internal "(TEST)" labeling was also removed now
that it's a real shipped add-on.

## v1.1.26 — New web theme: Command Deck (October 2026)

A thirteenth web UI theme, and the first one that changes the page's
actual shape instead of just its colors: a fixed icon rail replaces
the top navbar, with flyout submenus and a hover-to-expand label view,
built around a mission-control palette (cool structural blue, warm
amber status-light badges) and Sora + IBM Plex Mono type. Every other
theme is unaffected — the existing navbar markup is reused as-is,
restyled entirely through CSS, with no page-structure changes outside
this one theme. Real, dedicated mobile support rather than a
squeezed-down desktop layout: a slide-in drawer from the existing
hamburger toggle, plus a new bottom tab bar for quick thumb access to
the most-used sections on phones.

Two real-hardware follow-ups from Pi3 testing, same day: the
account-menu flyout (at the bottom of the rail) was opening downward
and running off the bottom of the screen, cutting off everything past
"Edit Profile" — it now opens upward instead, so all items are always
reachable. The content area also got a real second pass after direct
feedback that it still read as a recolored stock layout: cards now
have HUD-style corner brackets, a diagonal gradient fill, a hover-lift
interaction, and an alternating blue/amber accent rhythm instead of
flat single-tone panels; the page's shared hero banner became an
actual glowing gradient readout with a slow scan-line sweep instead of
a centered logo over a thin line; stat numbers render as bold
monospace readouts; and the layout runs full-bleed next to the rail
instead of floating in a centered column. Selectable from Profile →
Themes. See `docs/08-themes.md`.

A third Pi3 round found two more real gaps and added a requested
customization feature. First, the two bugs: the secondary search bar
(and anything else using Bootstrap's own `.bg-dark` utility class)
showed Bootstrap's raw hardcoded gray instead of the active theme's
own background on every theme except the handful with a dedicated
override stylesheet — fixed once in `base.html` for all thirteen
themes, not just Command Deck. Action-button rows (echomail's Prev/
Next/Reply/Thread/Next Unread/Bookmark, and the same `d-flex`-of-
buttons shape used across 87 other templates) had no flex-wrap, so on
a phone they crowded together instead of flowing onto new lines — also
fixed once, site-wide, in `base.html`'s shared mobile styles.

Second, the feature: Command Deck's rail can now dock to any of the
four screen edges — left (unchanged default), right (a mirror), or
top/bottom (a horizontal bar in the same visual language, closer to a
traditional navbar shape but still Command Deck's own). Each position
opens its dropdown flyouts in whichever direction actually has room.
Picked per-user from Profile → Edit, right next to the existing Theme
picker; has no effect on any other theme. Mobile is deliberately
unaffected by this setting — phones keep the same drawer + bottom tab
bar regardless of what's picked for desktop.

A fourth Pi3 round fixed two more real gaps. The Nav Position picker
was shown unconditionally with only a small caption explaining it's
Command-Deck-only — looked exactly like a working setting for whatever
theme happened to be selected (e.g. Graphite Teal), since it never
actually disappeared. It's now hidden entirely unless Command Deck is
the currently-selected theme, updating live with no page reload as the
Theme dropdown changes. Separately, mobile action-button rows were
still crowding together even after the earlier flex-wrap fix — that
fix only added spacing *between wrapped lines*, not between buttons
sharing the same line, which depended entirely on whatever margin
utility class a given template's row happened to add. A real `gap` (both
axes) now guarantees breathing room between every adjacent button
app-wide regardless of what margin classes a specific row does or
doesn't have.

## v1.1.25 — BinkP: a hub slow to start its backlog could get cut off with nothing queued outbound (October 2026)

A real sysop report (full session transcripts, hub-side confirmation
of a stuck backlog) found that when a leaf has nothing of its own
queued outbound, ANetBBS's BinkP poller moved straight to its
post-transfer idle-wait phase — a short 5-second timeout tuned for
detecting a connection that's already finished exchanging files and
gone quiet. Against a hub that's simply slow to begin transmitting its
own backlog (confirmed live: 30-40+ seconds is normal for at least one
real FTN hub), that same 5-second wait fired before the hub ever
offered anything, and the session was logged as a clean success with
the backlog never received — repeating indefinitely on every
subsequent poll. The timeout now only shrinks once a file has actually
been exchanged this session; the very first wait, when nothing has
been sent or received yet, uses the same longer timeout the poller's
own outbound ack-wait already relies on successfully. Every session
that already has outbound mail, hatch items, FREQ requests, or
outbound-dir files queued is unaffected — confirmed via the full
existing BinkP regression suite (267 tests across every file touching
this subsystem), none of which changed behavior.

## v1.1.24 — Image Import / Reference Image: fix a silent CSP block (October 2026)

v1.1.23's new Image → ANSI import and reference-image trace mode both
preview a user-selected local file via
`URL.createObjectURL()`/`<img src="blob:...">`. The site-wide
Content-Security-Policy's `img-src` directive didn't include `blob:`,
so the browser silently blocked the image load — nothing visible
happened, no error shown to the sysop. Fixed by adding `blob:` to
`img-src`; confirmed safe since a `blob:` URL can only ever reference
image data the page's own script created locally, never anything
attacker- or remote-controlled.

## v1.1.23 — Web ANSI editor: image tools, full TheDraw pack; new Admin → Add-ons page (October 2026)

The web ANSI editor gained two new tools: an Image → ANSI converter
(stretch-fits an uploaded photo to the grid, converting it to CP437
half-block/full-block art against the editor's own 16-color palette)
and a reference-image trace mode (loads a photo as a dimmable underlay
to draw over by hand, never touching the saved art). The TheDraw font
picker's font pack is no longer something a sysop has to track down
and point a setting at by hand — a "Download & Install Fonts" button
fetches a complete pack (1,241 files, over 5,000 font entries
including TheDraw's `SETS/` mega-packs) from a GitHub Release asset in
one click. See `docs/36-ansi-editor.md`.

That same download-and-install mechanism is now generalized into a
new **Admin → Add-ons** page, covering both the font pack above and
the Enhanced Client overlay from v1.1.21 — each sourced from its own
configurable Release URL, with real working defaults so both buttons
function on a stock install with no configuration. Deliberately
lighter-weight than the full self-upgrade mechanism (no privilege
escalation, no service restart triggered automatically): an add-on
install only ever adds a small set of new files and never replaces
anything, with a plain restart reminder shown for the one case (the
Enhanced Client) where a restart is actually needed. See
`docs/38-addons.md`.

## v1.1.22 — CI test fix, no functional change (October 2026)

A test added alongside v1.1.21's MRC sticky-DM feature
(`tests/test_mrc_terminal_mentions.py`) asserted a mention-count digit
sequence was absent from an entire rendered status-bar buffer that also
renders a live clock — a CI run during the 15:00-15:59 hour made the
clock's own "15:xx" trip the check, unrelated to mentions at all. The
assertion now scopes to the one screen element actually under test,
the same way every other test asserting against a captured multi-field
render already should.

## v1.1.21 — MRC sticky DM; new optional Enhanced Client add-on (October 2026)

Terminal MRC chat gained `/set pin <user>` ("sticky DM"), matching a feature already on the web MRC client: once pinned, plain typed messages go to that user as a direct message instead of broadcasting to the room, with a status-line indicator showing it's active, until `/set pin off`. A one-off `/t`/`/msg` to someone else still overrides it for that one message. Deliberately not saved across reconnects, matching the web client's own behavior exactly. See `docs/27-mrc-chat.md`.

Introduces the ANetBBS Enhanced Client: a new, optional browser-based terminal (Canvas + WebSocket) with real clickable menus and color ANSI art, running alongside every existing client (telnet/SSH/rlogin/PETSCII) rather than replacing any of them. Unlike every other feature, this does **not** ship inside the standard release tarball — it's a separate add-on download (built via `tools/build_enhanced_client_addon.sh`), since a sysop who doesn't want a browser client shouldn't need to carry its files. See `docs/37-enhanced-client.md` for the full writeup, including how to fetch and install it.

## v1.1.20 — CI test fix, no functional change (September 2026)

v1.1.19's new ANetDRAW bundled-door tests checked for the real vendored binaries directly, which don't exist inside the Docker CI build (`.dockerignore` excludes the whole `vendor/` tree from the image, same as `doors/` — a pre-existing, deliberate limitation, see `docs/22-containers.md`). Those tests now skip gracefully in that environment instead of failing, the same way every other test in this repo that depends on an environment-specific asset already does.

## v1.1.19 — ANetDRAW: sysop menu + web terminal fixes (September 2026)

Fixed two real gaps found testing v1.1.18's bundled ANetDRAW live:

- The terminal Sysop Tools `[D] ANetDRAW` shortcut never actually appeared on a real install. It had only been added to a hardcoded fallback menu that's never reached once an install has migrated to the admin-editable Sysop Tools menu (which is every real install) — it's now part of that actual seeded menu data instead, backfilled automatically onto existing installs the same way every other addition to this menu already self-heals on upgrade.
- ANetDRAW showed a black screen when launched from ANetBBS's web terminal specifically (terminal/SSH access worked correctly). Root cause: the `door32.sys` drop file format has no screen-size fields, so OpenDoors queries the terminal for its size and waits for a reply — which a real terminal answers, but the web terminal (xterm.js via a websocket relay) does not. Switched the bundled default to `bbsdev.drp`, which declares the screen size explicitly and needs no such query.

## v1.1.18 — ANetDRAW is now bundled (September 2026)

ANetDRAW now ships inside ANetBBS's own release tarball — static Linux binaries for both x86-64 and Raspberry Pi (aarch64), with the correct one auto-selected for whatever the install is actually running on. A `door_native` Game row is seeded automatically on first boot, active and ready to play from `/games/`, the same way the bundled `anetsims` door already works — no manual setup needed, and the terminal Sysop Tools `[D] ANetDRAW` shortcut (added in v1.1.16) now appears immediately as a result. A sysop who wants a different build can still register their own copy under the same slug, same as before.

## v1.1.17 — Web ANSI editor: blocks, file formats, TheDraw fonts (September 2026)

Continues the web ANSI editor's build-out toward ANetDRAW feature parity, on top of v1.1.16's new tools and file browser:

- **Block operations**: swap foreground/background colors, replace one color with another, center a selection's content horizontally on the canvas, and insert/delete rows and columns — added alongside the existing flip/copy/paste.
- **More file formats**: `.bin` and `.xb` (XBin) now both import and export, with real support for reading RLE-compressed XBin files; PCBoard `@X`, Renegade/Mystic pipe codes, and Synchronet Ctrl-A color codes are available as new export formats; a PNG download option was also added, reusing the existing renderer postcards already use.
- **TheDraw (.TDF) font support**: a searchable font picker with a live banner-text preview, supporting all three real TDF font types (outline, with the full 19 outline styles; block; and color). No font pack ships with ANetBBS — point the new `TDF_FONTS_DIR` setting at one, the same way ANetDRAW's own font pack works.

See `docs/36-ansi-editor.md` for setup details (`ANSI_EDITOR_BROWSE_DIRS`, `TDF_FONTS_DIR`) and `docs/14-door-games.md` for the ANetDRAW terminal shortcut from v1.1.16.

## v1.1.16 — ANetDRAW terminal shortcut; web ANSI editor tool/file upgrades (September 2026)

Added a direct terminal Sysop Tools shortcut for ANetDRAW, a separate ANSI/ASCII art editor project — once a sysop has installed it and registered it as a `door_native` Game (slug `anetdraw`), a one-key launch appears in the Sysop Tools menu, over any protocol. See `docs/14-door-games.md`'s new worked example for setup.

Grew the built-in web ANSI editor's toolset toward feature parity with ANetDRAW: an ellipse tool, a shading brush (density builds up with repeated strokes), a colorize tool (recolors without touching the character underneath), half-block pixel mode (doubles vertical resolution using a cell's existing character/color pair), and a mirror-drawing mode. Also added a file browser (Open from disk / Save to disk) for real `.ans` files under configurable directories, alongside the existing art library — defaults to `data/text` and `data/mods/txt`, changeable via a new setting.

Also fixed a completeness gap in the editor's SAUCE metadata: the font-name field was always left blank even though the editor always knows the answer (everything it renders is CP437) — now correctly declares "IBM VGA", matching what other SAUCE-reading art tools expect.

## v1.1.15 — anetbbs-monitor: fixed missing /usr/local/bin/ shortcut (September 2026)

Fixed a real gap that left `anetbbs-monitor` reporting "command not found" for every sysop, on both fresh installs and existing ones running `update.sh`: the internal list of console scripts that get a `/usr/local/bin/` shortcut (so a sysop doesn't need the venv's own path on their shell's `PATH`) was missing `anetbbs-monitor` entirely — it was added after that list was last updated for `anetbbs-cfg`'s equivalent gap. `install.sh` also never called this mechanism on a fresh install at all (only `update.sh` and the separate installer wizard did) and now does.

## v1.1.14 — anetbbs-monitor: cfg-launch crash fix, visual redesign (September 2026)

Fixed a crash in `anetbbs-monitor`'s one-key `anetbbs-cfg` launch (added in v1.1.12): it shelled out to a `python -m anetbbs.cfg.app` subprocess, which re-resolves Python's module search path from scratch in the child process and inserts the caller's current directory first — if that directory happens to look like an `anetbbs` path, the wrong thing can get imported instead of the real installed package, crashing with a confusing `ImportError`. It now calls the same code directly in the already-running process instead, which needs no new path resolution at all.

Gave `anetbbs-monitor`'s dashboard a real visual pass: the activity stats panel is now a proper bordered box with today's figures picked out in color against the totals, a live/idle status indicator on the title bar, and colored hotkey letters in the footer.

## v1.1.13 — sysop core-override loader disconnect-handling fix (September 2026)

Fixed a logging/reliability gap in the sysop core-override loader (`data/mods/core/<name>.py`, used for things like a customized login menu): a caller disconnecting mid-render was being mislabeled as a broken override and logged as an error with a full traceback, then a fallback attempt was made against the same already-dead connection. A normal disconnect during an override now propagates and unwinds the session cleanly, the same way it already does everywhere else in the codebase — a genuinely broken override file (missing function, syntax error, runtime exception unrelated to the connection) still degrades to the stock screen as before.

## v1.1.12 — anetbbs-monitor dashboard rework (September 2026)

`anetbbs-monitor` is now a real dashboard, not just a live node list: a Today/Total activity stats panel (logons, connect time, new users, posts, e-mail, uploads, downloads), a scrollable log viewer for `bbs.log` that never loads the whole file into memory, one-key access to `anetbbs-cfg` without leaving the tool, a light/dark theme toggle (shared with `anetbbs-cfg`, so a choice made in one carries over to the other), and mouse support for selecting nodes and pressing hotkeys on terminals that support it. The live node list and kick functionality are unchanged.

Found and fixed a real gap while building the new stats panel: `file_download` has been a documented `UserActivity` event type for a while, but nothing anywhere actually logged one — the only download tracking that existed was a lifetime cumulative counter with no per-day breakdown. All three real download paths (web file downloads, shared file links, and terminal ZMODEM/YMODEM/XMODEM) now log it correctly.

## v1.1.11 — DOOR32.SYS fix for more native door types; command-line dropfile-path guidance (September 2026)

Fixed DOOR32.SYS not working for some native door games: the fallback that tells a door to use stdin/stdout instead of a real socket handle (there is no real socket under this BBS's process-launch model) was only being applied to one of four door types that all share the exact same launch mechanism. It now applies to all four.

Documented a real gap found while investigating a different reported hang: passing a drop file's path on a door's command line requires the flag and the path to be two separate arguments (`-D %f`, with a space) — writing them as one combined argument (`-D%f`) causes the door's own command-line parser to silently ignore the flag entirely and fall back to guessing at a drop file instead, with no error of any kind. Added guidance directly in the affected admin form field, and in the code, so this doesn't cost the next person a multi-hour debugging session the way it did this time.

## v1.1.10 — CI test fix, no functional change (September 2026)

Fixed a test left asserting the old behavior of the previous release's Send InterBBS Message picker fix, which broke the automated test suite (and with it, the Docker image build) without affecting the live BBS itself. No functional changes in this release.

## v1.1.9 — Send InterBBS Message: Q/ESC now actually cancel (September 2026)

Fixed the "Send InterBBS Message" BBS/recipient pickers: pressing Q or ESC to back out silently landed in the manual user@host entry prompt instead of actually cancelling, because both outcomes were treated as the same thing internally. Manual entry now has its own dedicated M key at every step of the picker; Q and ESC genuinely cancel the whole send instead.

## v1.1.8 — Terminal lightbar readability, echomail/file search, MSP who's-online fix (September 2026)

Found and fixed the real cause of the highlighted row becoming unreadable on several of the terminal lightbar screens added in the previous release: the reverse-video highlight used to mark the selected row doesn't render visibly on some real terminal clients, regardless of what color the row's own text uses. Every affected screen (message boards, echomail networks, the file-area browser, the private-message inbox, the BBS directory browser, and the Inter-BBS instant-message pickers) now cancels the reverse-video highlight on the selected row and draws its own clearly visible marker and color instead, matching a fix already proven correct on the tagline picker.

Fixed the message-board list overrunning 80 columns and getting cut off mid-word at that width — the column-width math never accounted for the thread-count field's own width. Converted the echomail networks list from typing a number to the same arrow-key lightbar as the other list screens, added a message-search hotkey there, and clarified the network-apply hotkey to say what it applies for (a QWK node). Fixed the file browser's status line overflowing 80 columns and wrapping a word in half.

Added search to file areas (by filename or by text in a file's description) and to the terminal BBS directory browser and Inter-BBS IM recipient picker (by name, hostname, sysop, or location), matching the equivalent search already available on the web UI.

Found and fixed the real reason the terminal "who's online" probe kept reporting nobody online at a real, reachable peer BBS: that peer's reply used the opposite column order from what this BBS's own who's-online service produces (a genuine, differently-ordered real-world reply, confirmed by probing it directly), and the parser only recognized its own column order. It now recognizes either.

Private-message reading now goes through the same scrollable ANetView reader already used for message-board threads and echomail, replacing the older page-by-page pager, and now supports replying directly from the reader.

## v1.1.7 — Federation directory IP publishing; login-message-scan feedback (September 2026)

Fixed the terminal Inter-BBS IM directory picker still failing to probe federation-network (A-Net) directory entries even after the previous release's hostname-to-IP fallback. Root cause traced further back: the federation hub already captured each peer's real connecting IP address at registration, but never published it in the directory feed it distributes to other BBSes, so nothing ever had an IP on file to fall back to. The hub now publishes that address (kept fresh on every heartbeat, not just initial registration), and the directory picker can actually use it.

Fixed the terminal login-time "scan for new messages?" feature answering with no feedback at all when there was nothing new — it looked exactly like the feature wasn't working. It now always says something, even when the answer is "No new messages," matching classic BBS convention.

Converted six more terminal list screens from typing a number to a real arrow-key lightbar, matching the file-area picker and BBS directory browser: the file listing inside a file area (which previously used N=Next/P=Prev paging — the batch-download and extended-description-view features already existed, this only changes how files get selected for them, via Space to mark and B to download everything marked), the message-board list and its thread list, the private-message inbox, and the Inter-BBS instant-message inbox (reply and delete are now R/D hotkeys against the highlighted message instead of typed R#/D# prefixes).

Added message search to the terminal client — a real gap, not just a UI conversion: there was previously no way to search messages from the terminal at all. Reachable via the new S hotkey on the message-board list, it searches subject and body text across both local message boards and echomail (FidoNet-style network messages), across every board/area the caller can actually access, and opens a matching result into its full thread/area context rather than showing it in isolation.

## v1.1.6 — Pre-login "Matrix" connection banner (terminal + web); login redirect fix (September 2026)

Added an optional pre-login "Matrix" connection-options banner, on the classic dial-up BBS idea of a chooser shown before the normal login prompt. Two independent settings in Admin → Settings, both off by default: `TERMINAL_MATRIX_ENABLED` shows a banner plus a live list of ways to reach the BBS (whichever of Telnet/SSH/Rlogin/PETSCII/FTP/the web terminal are actually enabled) before the Login/New User/Exit menu; `WEB_MATRIX_ENABLED` shows an equivalent landing page to logged-out web visitors before the home page, shown once per browser session. The terminal banner's art can be fully customized by dropping `data/mods/text/matrix.ans` or editing the `matrix` slot from Admin → BBS Menus → ANSI screens, same as the existing welcome/goodbye screens; the connection list itself always reflects live configuration. A sysop who wants a fully custom pre-login page or menu, not just different art, can still use a `data/mods/core/login_menu.py` or `web_landing.py` override, which continues to take priority over either toggle.

Fixed a real bug affecting every login-required page on the site, not just the new Matrix banner's own terminal link: after being redirected to log in from a page that requires an account, the login form discarded where the visitor was originally headed and always sent them to the home page afterward instead of back to the page they wanted.

## v1.1.5 — Inter-BBS instant messages corrected against real Synchronet behavior (September 2026)

Fixed the terminal Inter-BBS IM directory picker reporting "No reply, or nobody online there" for every BBS in the directory, even ones confirmed online. The web UI's own who's-online probe already falls back to a directory entry's IP address when the hostname alone doesn't resolve or reply; the terminal picker never had that fallback and always gave up after the hostname alone.

Corrected how outbound Inter-BBS instant messages identify their sender, verified directly against Synchronet's own real source. A message with no distinct display name set was showing up on the receiving end with the sender's name doubled (e.g. "Instant Message from StingRay StingRay"), and the BBS name wasn't appearing at all — instead showing the raw sending IP address and a "(no name)" placeholder. Both are now fixed: the field that was duplicating the username is left empty unless there's a genuinely different display name, and the BBS name is now sent in the correct protocol field, which also removes the "(no name)" placeholder entirely.

## v1.1.4 — Terminal admin tool scrolling fix; file area descriptions restored; drop file guidance clarified (September 2026)

Fixed the `anetbbs-cfg` terminal admin tool's editing forms (for example, editing or managing a door game) having no scrolling at all once a form had more fields than fit on a short terminal — content past the visible rows, including the Save/Cancel row itself, simply never rendered, with no way to reach it on a fixed-size SSH session. Its list screens already scrolled correctly; the same scroll-into-view behavior has now been added to every form and menu screen too.

Restored the ability to set a description for each file area from Admin → File Areas. The field was still present in the database and already shown to callers browsing the web file area listing, but had dropped out of the admin page's own create and edit forms, so a sysop had no way left to actually enter or change one.

Reviewed the guidance shown next to the Drop File Type field on the door game admin page, against the real DOOR32.SYS specification and this project's own OpenDoors-based door games. The original note was accurate as far as it went, but has been clarified: RDQ3, ANetCHESS, and ANetCRAFT are unaffected by the caveat described there, since each already carries its own fix for the exact sentinel involved, and only CHAIN.TXT and BBSDEV.DRP currently report a caller's real terminal size — the other drop file types, DOOR32.SYS included, have no such field in their own spec at all.

## v1.1.3 — Sysop-controlled password recovery; MSP directory in the terminal; MRC mentions fixed in every theme (September 2026)

Password recovery is no longer a fixed, mandatory 3-security-question step. A sysop can now edit or retire individual questions, add new ones, and turn the whole security-question step on or off from Admin → Users → Password Recovery in the web UI — and that same control has also been added to the `anetbbs-cfg` terminal admin tool (Users & Security → Security Questions / Password Recovery Settings), so it's no longer a web-only capability. Email-based recovery already existed underneath (a reset link is sent automatically whenever SMTP is configured), but is now shown explicitly as its own recovery method on that same settings page, alongside the security-question toggle. Turning the security-question step off skips it entirely at registration and during a password-reset request, landing straight on a neutral "check your email" confirmation — the exact same page and wording whether or not the entered account actually exists, preserving the anti-enumeration protection that recovery flow already relied on.

Native SSH/telnet users can now browse the InterBBS (MSP) directory of known BBSes — a new **V) BBS Directory** entry on the main menu, using the same scrollable lightbar list already used throughout the rest of the terminal UI. Selecting an entry shows a full detail screen (sysop, location, software and version, MSP/SYSTAT ports, last seen, and any notes) rather than jumping straight into composing a message; sending a message still has its own directory picker built in. Previously this was only browsable from the web UI.

Fixed the terminal MRC chat mentions counter staying stuck at 00 in every theme except the default one (original/minimal/bitchx/2leet4u/least — the five "Mystic BBS"-style layouts). Those themes render through a separate status-bar drawing path that never actually wrote the live count into the screen position their own bundled art reserves for it, so it displayed whatever the static border art happened to bake in there and never changed no matter how many real mentions came in.

## v1.1.2 — Security/audit pass on the new umrc-client support; install docs reorganized (September 2026)

A full review of the native `umrc-client` support added over the last couple of releases found and fixed two real gaps in its raw-TCP listener: the newline-delimited packet read loop had no cap on buffered bytes while waiting for a line terminator (the same unbounded-buffer bug class already closed elsewhere in this project — BinkP, the MRC↔IRC bridge, both IRC clients, QWK — just missed here since this listener is brand new), and the notice-expiry task added in the previous release wasn't tracked or cancelled on disconnect the way every other background task in that code already is. Both fixed and covered by dedicated regression tests. Neither was reachable by anything beyond the local box under this feature's loopback-only default.

Documentation pass alongside the review: `docs/PORTS.md`, `docs/SECURITY.md`, and the Docker Compose walkthrough now cover the umrc-client listener's port and security posture, which had been missed when that feature first landed; a stale "untested" note on TradeWars support was corrected (it's been launch-confirmed for a while); and a few lingering "nothing's published to a registry yet" lines were cleaned up in the Docker docs — pre-built images have actually been published on every release for a long time.

Also reorganized how the README and Quick Start guide present install options — a short table up top now points straight at whichever path fits (Linux with sudo, Linux without root, Docker, or Windows) instead of only surfacing the Linux path by default.

## v1.1.1 — MRC login/logout alert no longer sticks on screen inside chat (September 2026)

Fixed a bug where the classic "*** X just logged in/out ***" alert (shown wherever a caller currently is in the BBS when someone else logs in or out) could stay on screen indefinitely once shown inside terminal MRC chat, instead of clearing on its own. Root cause: that alert writes directly into whatever the caller's screen is currently showing, but MRC chat manages its own fixed status-bar/scroll-region layout — the raw write landed somewhere MRC's own screen-drawing logic didn't know about, so it only ever got papered over by the next unrelated bit of chat activity, which during a quiet room could take a while. Now integrated into MRC chat's own display properly and auto-clears itself 30 seconds after it appears, regardless of how quiet the room is.

Also confirmed both Windows install paths in `docs/INSTALL-WINDOWS.md` (WSL2 and Docker Desktop) end-to-end on a real Windows machine — that page no longer carries its earlier "unconfirmed" caveat.

## v1.1.0 — Web MRC multi-line sending; uMRC live-testing fixes (September 2026)

The web MRC chat client can now send messages longer than the old ~140-character single-line limit. Instead of silently blocking the Enter key or refusing to send ("Message too long"), a long message is now automatically split into multiple word-boundary "(1/3) ..." chunks and sent in sequence, matching how the terminal MRC client and uMRC itself have always handled this. Covers both web MRC clients that ship with ANetBBS. Join-rejection and similar chat errors also now show a brief on-screen notice instead of failing silently.

Fixed a bug where joining chat through the web client could show a duplicate "has arrived" line for the same caller and appear to join a room, immediately demand /identify, then silently rejoin — all from one connection. Root cause was a packet-ordering mismatch against real uMRC client behavior: the bridge was requesting room data before telling the network the caller's IP, instead of after. Also fixed a related case where the room's message-of-the-day and current-user list could be shown twice (or three times) for a single join, and made a manual `/join` naming the room you're already in a true no-op instead of silently leaving and rejoining it. Installs running their own separately-managed nginx reverse proxy (uncommon, but the original ANetBBS install itself is set up this way) could also show a falsely-optimistic "joined" state before the network actually confirmed it; fixed.

Confirmed room names on the real MRC network are case-sensitive — a sysop's custom rooms that differ only by capitalization ("Lobby" vs. "lobby") are genuinely separate rooms, same as they've always been. The one real related bug: the web client's own default room selection didn't match the network's own lowercase name for that specific well-known default room, so joining with nothing typed could land in the wrong room; fixed at that one narrow spot.

## v1.0.99 — Native uMRC (umrc-client) support on the MRC bridge (September 2026)

Added the option for ANetBBS's own MRC chat bridge to also accept direct connections from uMRC's `umrc-client` door, so a sysop running both no longer needs a separate `umrc-bridge` process alongside it — one shared bridge now serves ANetBBS's own terminal/web MRC clients and uMRC callers together, with correct private messaging between all of them, and no changes required to uMRC itself. Also adds optional support for the small local stats file `umrc-client`'s own menu reads, populated from the real MRC network's own live BBS/room/user counts. Off by default; see `docs/27-mrc-chat.md` for full setup, including a couple of easy-to-hit misconfigurations (now with a startup warning for one of them) worked out during testing.

Also fixed, found along the way: `mrc/bridge/config.json`'s `log_level` setting never actually had any effect, on any install — editing it and restarting silently did nothing. In-chat latency now reaches `umrc-client` sessions too, not just the web/terminal clients (it was silently never sent to them at all). A join-time server banner could get sent to every other locally connected chat session instead of just the person joining, most noticeable with two or more people in chat at once — not specific to uMRC, an existing gap this testing happened to surface. The terminal MRC client's bell also used to keep ringing every time a mentioned/DM line got redrawn (a resize, a scroll, another new message) instead of only once when it arrived; fixed, and a new `/sound on|off` preference lets a caller turn the bell off entirely, mirroring uMRC's own "Use sound" setting.

Bigger fix from the same round of testing: callers could need to re-`/identify` far more often than expected, even though MRC Trust is meant to last weeks. Root cause was a reconnect-ordering bug — the bridge announced itself ready to the rest of the app (which re-announces every previously-active caller to the room) before it had actually told the upstream MRC network which BBS it even was, so those re-announcements arrived before the network had anything to recognize the caller's trust against. Fixed by finishing the bridge's own handshake first.

## v1.0.98 — Codebase-wide audit for the dead-connection freeze/hang bug class (September 2026)

Following the previous two releases' fixes for a dead-connection freeze/spin bug, did a full audit pass across the rest of the codebase (door games, echomail/BinkP, MRC chat, IRC, finger, rlogin/SSH/telnet) for the same underlying shape. Found and fixed a handful of places where output could still hang indefinitely on a connection that stopped responding without actually closing: several screen/animation-drawing paths and the telnet protocol-negotiation reply in the terminal session layer, the finger service's reply, and the MRC bridge's connection to its upstream chat server (the last of these is a single connection shared by every locally connected chat user, so a hang there could have silently affected more than one person at a time). Everything else checked came back clean. Each fix has dedicated regression coverage proving the affected code now recovers with a bounded timeout instead of hanging.

## v1.0.97 — 3 more dead-connection freeze/spin gaps closed (September 2026)

Continuing v1.0.96's fix: a dead connection (network drop, a client left open and unreachable) could still cause a freeze or a silent, indefinite CPU/resource drain in three other places that share the same underlying cause. A menu-navigation keystroke read could raise an uncaught low-level error instead of ending the session cleanly. The idle-warning/screensaver sequence could loop forever once a session reached it on a connection that had already died, since neither its write attempts nor its own keystroke-poll recognized the connection was gone. And the built-in IRC client's connection to the remote IRC server could get stuck retrying a keepalive against a server connection that had already failed, instead of ending that connection. All three are fixed, each with regression coverage proving the affected code now ends cleanly instead of looping or raising an unexpected error.

## v1.0.96 — Critical: a dead connection inside ANEView could freeze the whole BBS (September 2026)

Fixed a critical bug where a client connection that died without a clean close (a network drop, a client left open and unreachable overnight) while inside ANEView, the read-only echomail message viewer, could spin the server's main thread at effectively 100% CPU indefinitely — starving every other session, growing memory usage without bound, and flooding the system log, until the service was manually restarted. Traced to two issues: a broad exception handler that treated a dead connection the same as "no key pressed yet" and kept retrying instead of ending the session, and a related gap that made it hard to tell a genuinely expired wait apart from a connection that had already failed with a real error, causing the retry to also repeatedly attempt (and fail) a write on every pass. Both are fixed, with regression coverage proving the affected code path now ends the session immediately and cleanly instead of looping.

## v1.0.95 — New-account password-confirmation fix over telnet/PuTTY; Docker admin-account docs (September 2026)

Fixed a bug where creating a new account (or changing a password) over
telnet with a client that sends `\r\n` for Enter — PuTTY, plain
`telnet`, most terminal emulators — always failed at the "Confirm
password" step with "Passwords don't match," even when typed
identically both times. SyncTERM and similar clients that send a bare
`\r` were unaffected, which is why this depended on which client was
used to connect.

Also documented how to find/log in with the auto-created initial admin
account on the Docker install paths (`docs/22-containers.md`) — it was
never obvious from a container that one gets created at all, or where
to find its password.

## v1.0.94 — Native uMRC (umrc-client) support on the MRC bridge (September 2026)

Added the option for ANetBBS's own MRC chat bridge to also accept
direct connections from uMRC's `umrc-client` door, so a sysop running
both no longer needs a separate `umrc-bridge` process alongside it —
one shared bridge now serves ANetBBS's own terminal/web MRC clients and
uMRC callers together, with correct private messaging between all of
them, and no changes required to uMRC itself. Off by default; opt in
via `mrc_tcp_enabled`/`mrc_tcp_listen_host`/`mrc_tcp_listen_port` in
`mrc/bridge/config.json`. See `docs/27-mrc-chat.md` for setup.

**Not yet tested against a real `umrc-client`/fresh install — held back
from the normal release train until that verification happens.**

## v1.0.93 — Who's Online showed a raw game id/slug instead of the door's name (September 2026)

Fixed a bug where launching a door directly from a numbered/slug menu
item (rather than through the Game Center's category browser) showed
its raw id or slug in Who's Online instead of the door's actual name,
for the entire session.

## v1.0.92 — Single-container Docker quick start was missing the MRC bridge config mount (September 2026)

Fixed the single-container Docker "quick start" instructions, which
never mounted the MRC chat bridge's own config file — it silently fell
back to placeholder BBS/sysop name values regardless of what was set
in .env. Also added a startup warning in that container if the file
still isn't mounted.

## v1.0.91 — Door dropfiles now report the real terminal size (September 2026)

Fixed a bug where CHAIN.TXT and BBSDEV.DRP dropfiles always reported an
80x24 screen size regardless of the actual session's terminal
dimensions, so doors reading those formats never saw a wider/taller
terminal even when the rest of the session correctly used it.

## v1.0.90 — IRC disconnect CPU/memory fix, SSH keepalive tuning (September 2026)

Fixed a bug where a dropped connection to the built-in IRC client could
spike CPU usage and grow memory indefinitely instead of ending the
session cleanly. Also loosened SSH keepalive timing to tolerate a
client that's intermittently unresponsive rather than fully gone, and
added clearer logging for why an SSH connection actually ended.

## v1.0.89 — Reduced background monitoring overhead / quieter disconnect logging (September 2026)

Reduced how often the sysop dashboard's per-service monitoring spawns
external processes to check service status, cutting continuous system
overhead that could compound under load. Also quieted some redundant
error logging when a client disconnects at specific points during
session teardown.

## v1.0.88 — SSH idle-session detection fix (September 2026)

Fixed a bug where a session idle for an extended period over SSH could
go permanently unresponsive if the underlying network connection
silently dropped, with no way to recover except a server restart.

## v1.0.87 — Session-hang fix / Game Center prompt fix (September 2026)

Fixed a bug where a stalled client connection could leave a session
frozen indefinitely with no recovery. Also fixed the Game Center's
page-picker prompt showing page-navigation options on game lists that
only have one page.

## v1.0.86 — MRC chat disconnect / door-cleanup fixes (September 2026)

Fixed a bug where a dropped MRC chat connection could spike CPU usage,
plus a related door-cleanup error when running multiple multiplexors
/ bridges.

## v1.0.85 — Fixed the new "Auto-abort on Inactivity" checkbox being invisible for most door types (September 2026)

A real live bug, found right after v1.0.84 shipped: the new checkbox
was placed in the Admin → Games edit form right next to the (genuinely
dosemu2-only) FOSSIL driver setting — inside a per-game-type section
that the page's own JavaScript hides *and disables* for every game
type except dosemu2. A `door_native` game (confirmed live: a real
uMRC door) never showed the checkbox at all, and even checked, a
disabled input never submits with the form. Moved it into the form's
common section every game type shares, and added a regression test
that specifically checks the field's position in the rendered page
relative to the per-game-type sections — the value-round-trip tests
added in v1.0.84 POST form data directly and never would have caught
this, since the hide/disable behavior only matters to a real browser.

## v1.0.84 — Per-door opt-out for the idle-timeout auto-abort (September 2026)

A real live report: a sysop sitting idle in a chat-type door (an MRC
client) got auto-kicked for inactivity — exactly the behavior every
OTHER door legitimately wants (an abandoned session shouldn't tie up a
node forever), but wrong for a door whose entire point is sitting
there reading/waiting without typing anything.

- **New "Auto-abort on Inactivity" toggle per door** (Admin → Games,
  and `anetbbs-cfg`'s Games section), on by default so every existing
  door keeps today's exact behavior. Turn it off for chat-type doors
  (MRC clients, IRC bridges, and similar) where idle time is normal.
- Closed a pre-existing drift while touching this: `anetbbs-cfg`'s
  drop-file-type choices were missing `chain.txt`, `sfdoors.dat`, and
  the new GAP-style DOOR.SYS option the web admin already offered.

## v1.0.83 — Door dropfiles report real time budgets, plus a GAP-style DOOR.SYS option (September 2026)

A full, field-by-field audit of every dropfile format ANetBBS
generates, verified directly against the real OpenDoors source
(github.com/RealDeuce/OpenDoors), prompted by a live report of a door
saying "no time left" immediately on launch.

- **Every door dropfile now reports a real, per-user remaining-time
  value** instead of a flat, hardcoded 60 minutes. Admins and accounts
  with no configured time budget get an effectively-unlimited value;
  accounts with a real `UserTimeBudget` get their actual remaining
  session/daily time, mirroring the same calculation the terminal
  session's own time-limit enforcement already uses. Previously every
  door launch reported exactly one hour left, regardless of the
  account's real access — confirmed live by a sysop testing as an
  admin account (which has no time limit at all) and still seeing
  every door report exactly 60 minutes, every time.
- **New GAP-style DOOR.SYS option** (`Admin → Games`, Drop File Type).
  DOOR.SYS was never a single standardized format — the existing
  DOOR.SYS generator was built and verified against real TW2002
  validation warnings (confirmed live: LORD and TradeWars both launch
  correctly against it), but a different door reading DOOR.SYS via the
  other real convention read the existing generator's line 19 — the
  literal string `"GR"` in that convention — as its time-remaining
  field, and refused to launch with "no time left". Rather than rewrite
  the existing, working generator and risk breaking LORD/TradeWars, a
  second, independently-selectable DOOR.SYS generator now implements
  that other real convention, verified line-by-line against the actual
  OpenDoors source.
- **BBSDEV.DRP now reports a real logoff deadline.** Its time-remaining
  field is a timestamp, not a relative minute count — this format
  accepted a `minutes_remaining` value but never actually used it,
  always leaving that field blank (a valid "no time limit" per spec,
  but not connected to the user's real access). It's now converted to
  a real deadline.
- CHAIN.TXT, DORINFO1.DEF, DOOR32.SYS, and SFDOORS.DAT were all
  re-verified field-by-field against the real OpenDoors source during
  this audit and confirmed already correct — no changes needed.

## v1.0.82 — `door` menu items now accept a Game slug, not just its id (September 2026)

A sysop building a custom Chat Systems menu item flagged that a
`door` action's `action_args` needed a numeric `Game.id`, which isn't
shown anywhere in either admin UI — only buried in the edit-page URL.
The slug, by contrast, is a labeled field right on that same page.
`door` items now accept either an id (existing menu items keep working
unchanged) or a slug — see [`docs/03-menus.md`](03-menus.md).

## v1.0.81 — Fixed data/mods/text/menus/ art overrides for database-driven menus (September 2026)

A second real live bug, found right after v1.0.80: a sysop's existing
`data/mods/text/menus/chat.ans` custom art (and its 132-column
widescreen variant) stopped rendering once `chat_systems` became a
real, admin-editable menu. Root cause: the menu-engine's file-based art
lookup for database-driven menus only ever checked the older
`data/text/menus/` location — `data/mods/text/menus/`, the documented,
update-safe location every other override in the project uses, was
never checked there at all. Fixed so it's checked first, same
precedence as everywhere else. Note the filename now matches the
menu's own name (`chat_systems.ans`/`chat_systems132.ans`), not the
old `chat.ans` — see
[`docs/35-mods-directory.md`](35-mods-directory.md).

## v1.0.80 — Fixed the new picker menus not backfilling on an upgraded install (September 2026)

A real live bug, confirmed on an upgraded Pi install right after
v1.0.79: the new `chat_systems`/`game_center`/`sysop_tools` menus (see
v1.0.79 below) never appeared in Admin → BBS Menus or `anetbbs-cfg`.
Root cause: the default-menu seeding function's upgrade path was only
ever designed to add new *items* to an already-existing menu (e.g. a
new hotkey added to `main` in a later release) — it had never needed
to handle a whole *new* top-level menu appearing in a release before,
so it silently skipped creating one on any install that already had
`main` seeded. A fresh install was unaffected (a different code path
always creates every default menu from scratch). Fixed so an upgrading
install creates any default menu that's missing entirely, not just new
items on ones that already exist.

## v1.0.79 — Admin/anetbbs-cfg-editable Chat/Game Center/Sysop Tools menus, JAM message base export (September 2026)

- **Chat Systems, Game Center, and Sysop Tools are now admin-editable
  menus**, the same way the main menu already was — add, remove,
  reorder, and relabel options from Admin → BBS Menus or
  `anetbbs-cfg`'s BBS Menus section, with no code required, including
  adding a genuinely new option (any existing action type — `exec`,
  `ansi`, `door`, and so on) rather than just the bundled defaults.
  The list of available action types is now defined once and shared by
  both the web admin and `anetbbs-cfg`, closing a gap where the cfg
  tool's own list had already drifted and was missing several action
  types the web UI offered. `data/mods/core/` remains available
  underneath for genuinely custom control flow a menu item can't
  express — see [`docs/35-mods-directory.md`](35-mods-directory.md)
  and [`docs/03-menus.md`](03-menus.md).
- **JAM message base export.** A per-echo-area opt-in toggle
  regenerates a real `.jhr`/`.jdt`/`.jdx` JAM message base on a
  schedule, so classic JAM-API door games can read ANetBBS's echomail
  directly. Read-only and one-way — the SQL database stays the sole
  source of truth; nothing a door writes into the exported files feeds
  back in. See [`docs/34-jam-export.md`](34-jam-export.md).

## v1.0.78 — SSH key login, translations, achievements, door-dev tooling, TUI accessibility (September 2026)

A feature round following up the ninth audit's competitive gap
analysis, plus two live accessibility bugs reported and fixed during
the same window.

- **SSH public-key login.** Register a public key at Profile →
  Security → SSH Keys and log in over SSH with no password prompt at
  all. Purely additive — password login is completely unchanged for
  every account that doesn't register a key.
- **Web UI translations.** The terminal menu system's existing
  translation mechanism now also covers the web UI (a new `t()`
  template helper), with an admin page (and a matching `anetbbs-cfg`
  section) to manage overrides. Spanish, German, and Portuguese are
  seeded by default for the navigation bar and a few other high-
  traffic labels; more template coverage can be added incrementally.
- **Achievements documented and expanded.** The existing badge system
  (previously undocumented) now has a README section, and grew from
  10 to 18 rules — new ones tied to Game Center high scores, wiki
  edits, file uploads, and door-game variety.
- **`anetbbs-export-users`** — the export-direction counterpart to
  `anetbbs-import-users`, for getting user account data (never
  passwords) out to a portable CSV/JSON file.
- **Windows install guide** (`docs/INSTALL-WINDOWS.md`) covering the
  WSL2 and Docker Desktop paths.
- **`builtin_python` door-writing tutorial** and a new scaffolding
  script (`anetbbs-scaffold-door`) that generates a starter door
  module plus a draft (inactive-until-reviewed) catalog entry.
- **`anetbbs-cfg` accessibility fixes**, both from a live report by a
  screen-reader user: long help text in edit forms was being silently
  cut off at the terminal width instead of wrapping (affected several
  sections, not just the one reported); and every edit form now has
  explicit on-screen `[ Save ]`/`[ Cancel ]` rows navigable with the
  same arrow keys as everything else, alongside the existing F2/Esc
  shortcuts, since a function-key sequence not matching what a given
  terminal actually sends could silently discard unsaved edits with no
  warning.
- Fixed a stale "(beta)" label and an outdated log-path reference in
  the GitHub bug-report issue template.
- Closed a real correctness gap in the terminal/SSH login layer's
  database-connection handling, in the same class as a similar fix
  earlier this release cycle — dormant in normal production use (a
  deployed process only ever opens one database connection at
  startup), surfaced while testing the SSH key-login feature above.

## v1.0.77 — Ninth audit pass: every script, full docs sweep, cfg/monitor hardening review (September 2026)

A ninth audit pass, widening scope to ground not systematically covered
by the eight prior rounds: every standalone maintenance script in
`tools/`, the shell/Docker deployment layer, a complete accuracy sweep
of every file in `docs/`, and a closing vulnerability-class review of
the two standalone in-package tools (the terminal config editor and
node monitor) that had seen comparatively less direct attention than
the web blueprints. Same severity-tiered approach as the eight prior
rounds; this entry again omits vulnerability specifics in the interest
of responsible disclosure. Every code fix has a dedicated regression
test.

- Added integrity verification (checksum compare against known-good
  values, with automatic deletion on mismatch) to the DOS-game-support
  asset downloader, which previously wrote whatever a remote host
  served with no verification at all.
- Extended the automated code-scan gate (bandit + pyflakes) to cover
  `tools/`, which had been silently out of scope since the scanning
  step was first added — closing a real, previously unnoticed coverage
  gap rather than just fixing what the wider scan happened to find.
- Hardened a credential-rotation maintenance script to prompt for its
  password interactively instead of accepting it as a command-line
  argument, and removed a real credential that had been sitting in the
  script's own usage example.
- Corrected numerous stale references across `docs/` and `deploy/` to
  the project's pre-v1.0a2.67 process-management approach, which was
  deliberately replaced for Python 3.12 compatibility; a standalone
  entry-point file left over from that era is now clearly marked
  deprecated rather than silently unreferenced.
- Closed a real correctness bug in a database-configuration class
  affecting any process that constructs more than one app instance
  with a different database in sequence — the second and later
  instances silently reused the first instance's database. Dormant in
  normal production use (a deployed process only ever constructs one
  app instance), but real, and the direct cause of a diagnostic script
  failing outright.
- Reviewed the terminal config-editor and node-monitor tools against
  the established recurring-vulnerability checklist (privilege
  escalation via a shared launch chokepoint, credential handling, path
  safety, injection) — confirmed already correctly hardened from a
  prior round's fix, no new issues found.
- Corrected a documentation/code mismatch in a rate-limit docstring, a
  stale feature-count in the themes documentation, and a broken
  version-pinned download URL in the Raspberry Pi install guide, among
  numerous smaller documentation accuracy fixes found in the full
  `docs/` sweep.

## v1.0.76 — Eighth audit pass: security infrastructure, performance, docs (September 2026)

An eighth audit pass, this time focused less on finding one-off code
bugs (the last several rounds already covered a lot of that ground) and
more on infrastructure-level questions: were there whole categories of
security or performance hardening genuinely missing, not just individual
bugs in the code that's there. Same severity-tiered approach as the
seven prior rounds; this entry again omits vulnerability specifics in
the interest of responsible disclosure. Every finding has a dedicated
regression test.

- Added site-wide security response headers (Content-Security-Policy,
  X-Frame-Options, X-Content-Type-Options, Referrer-Policy,
  Permissions-Policy) — previously absent entirely. The public embed
  page is deliberately exempted from the framing restriction, and HSTS
  is only sent over an actual HTTPS connection so it can never lock out
  an install that hasn't set up TLS yet.
- Reviewed session cookie hardening, rate-limiting, and auto-ban
  coverage end to end — confirmed already correctly configured, no
  changes needed.
- Closed a couple more real database/query gaps found in a systematic
  audit of every foreign-key column in the schema: one more missing
  index on a routinely-queried per-user column, and an eager-loading
  fix for a file listing that was issuing one extra query per row.
- Added response compression and static-asset cache headers where they
  were missing, at both the reference reverse-proxy layer and as an
  application-level fallback.
- Reviewed the deliberate choice to auto-apply schema changes on every
  app start rather than use a manual migration-command workflow, and
  confirmed it's the right fit for this project's self-hosted-sysop
  deployment model; documented the pattern more completely for future
  contributors.
- Reviewed whether to add persistent (Redis/DB-backed) rate limiting or
  two-factor authentication — decided against both for now, for
  documented reasons, with the existing limitations already accurately
  described in `docs/SECURITY.md`.
- Fixed a real, live bug on the Release Downloads page: clicking the
  checksum button on an already-generated checksum sidecar file hashed
  the sidecar itself instead of refusing, letting repeated clicks pile
  up an unbounded chain of nested checksum files. Checksum/signature
  sidecars no longer appear as their own downloadable entry, and the
  checksum endpoint now refuses to checksum a checksum file outright.

## v1.0.75 — Seventh audit pass: templates, models, deploy hardening, CI coverage (September 2026)

A seventh audit pass, broader in scope than the two prior rounds:
Jinja templates across the whole app, the core data model and app
factory, the reference systemd deployment units, and CI's dependency
vulnerability scanning coverage. Same severity-tiered approach as the
six prior rounds (v1.0.38, v1.0.39, v1.0.48, v1.0.66, v1.0.71, v1.0.72);
this entry again omits vulnerability specifics in the interest of
responsible disclosure. Every finding has a dedicated regression test.

- Hardened several sysop- or peer-suppliable URL fields rendered as
  clickable links across the profile, RSS, peer-directory,
  ANSI/postcard editor, and IRC web-client pages against
  `javascript:`-URI and script-injection payloads — one of these was
  reachable by any registered user against a reviewing sysop's own
  browser session.
- Capped the size of an inbound message the MRC web chat client will
  parse, matching the same cap already applied server-side to the
  BinkP network listener.
- Closed a gap where a revoked account's already-open web session kept
  access until its next login, instead of losing access immediately —
  matching the existing behavior already in place for a banned or
  locked account.
- Fixed a missing foreign-key constraint on a message-tracking column,
  and added missing database indexes on two columns queried on every
  leaderboard view and door-game launch attempt, with an automatic
  backfill for existing installs.
- Extended CI's dependency vulnerability scanning to cover every
  requirements file this project ships, not just the runtime one —
  closing a gap where the Docker-image and developer-tooling
  dependency sets were unaudited.
- Brought the reference `deploy/*.service` systemd unit files (used as
  install documentation; the real install/update scripts always
  generate the actual units directly) back in sync with the
  sandboxing directives those scripts actually apply, and added the
  one previously undocumented unit that was missing entirely.

## v1.0.74 — CI-only fix: Node-dependent test didn't skip without Node (September 2026)

Fixed a genuine `Docker build` CI failure on v1.0.73: a new regression
test added during the sixth audit pass (verifying a generated
Synchronet-compat script is syntactically valid JavaScript) shelled
out to `node --check` unconditionally, unlike every other Node-
dependent test in the same file, which already skip gracefully when a
real Node.js binary isn't present. The CI Docker image doesn't (and
shouldn't need to) have Node.js installed, so the test failed there
with a plain "no such file" error rather than skipping. Brought into
line with the existing convention; the test's other half (a byte-level
check that needs no external tool at all) already fully verifies the
real fix and is unaffected. No runtime behavior change, no functional
bug.

## v1.0.73 — CI-only fix: unused import (September 2026)

Fixed a genuine `code-scan` CI failure on v1.0.72: dead-code removal in
`anetbbs/games/dos_bridge.py` during the sixth audit pass deleted the
code that used its `os` import but left the import itself behind.
Caught by pyflakes in CI, not by the local test suite (pyflakes/bandit
aren't part of the local pytest-based verification loop) — no runtime
behavior change, no functional bug.

## v1.0.72 — Sixth security/performance audit pass, network daemons and tooling (September 2026)

A sixth audit pass covered ground the fifth round (web + terminal)
didn't reach: the FidoNet-style echomail network daemons, the door-game
session/process-management layer, the MRC chat bridge, MSP, FTP, the
wiki, the sysop configuration tool, maintenance scripts, and the
install/update/build scripts. Same severity-tiered approach as the five
prior rounds (v1.0.38, v1.0.39, v1.0.48, v1.0.66, v1.0.71); this entry
again omits vulnerability specifics in the interest of responsible
disclosure. Around 17 real, independently-verified findings, every one
with a dedicated regression test. In summary, this pass:

- Closed a resource-exhaustion gap reachable by a fully anonymous,
  unauthenticated network peer, where inbound file receiving over one
  protocol had no overall cap across a whole session (only a per-file
  one), plus a related gap where an outbound network-polling download
  had no size cap at all.
- Fixed a rate-limiter that was keyed on a self-reported, spoofable
  field instead of the real connection source, and an unbounded
  parsing loop in the same subsystem.
- Fixed a case where disconnecting a caller's in-progress session could
  silently fail to actually terminate the underlying process while
  still reporting success and freeing its resources for immediate
  reuse — an internal process-management gap, not a user-facing
  feature change.
- Closed a path-traversal gap in a per-session working-directory
  template, and a socket/resource leak in an optional external-program
  bridge when the external program never actually connects.
- Fixed two real gaps in background daemon threads: one missing the
  same start/stop safeguard every sibling thread in its package already
  had, another that could turn into a tight busy-loop under a
  misconfigured setting.
- Fixed an N+1 database query pattern in an unauthenticated,
  peer-reachable status responder.
- Closed two credential-handling gaps in maintenance tooling: a
  diagnostic script printing a live secret to its own output, and a
  migration report (which intentionally contains one-time plaintext
  credentials, by design, for the sysop to relay) being created
  world-readable instead of locked down at birth — plus a matching
  fix in the install/update scripts, where a generated system
  configuration fragment briefly sat world-readable before its final
  permission lockdown.
- Corrected several stale documentation pages and added two missing
  ones (a maintenance-tools section, and a dedicated wiki-feature page
  that never existed despite the feature being referenced elsewhere),
  and completed a real-name sweep of the historical beta changelog that
  a prior pass had deliberately deferred.

New regression tests were added throughout — every fix in this pass
has one, verified against the pre-fix code before being counted as
done.

## v1.0.71 — Fifth security/performance audit pass, web and terminal (September 2026)

A fifth audit pass was carried out, focused specifically on the web
interface and the terminal (telnet/SSH/rlogin) client this time, using
the same severity-tiered approach as the four prior rounds (v1.0.38,
v1.0.39, v1.0.48, v1.0.66). As with those rounds, this entry
intentionally omits vulnerability specifics in the interest of
responsible disclosure; sysops running an older release should update
at their earliest convenience. This was the broadest single pass yet —
around 27 real, independently-verified findings, every one with a
dedicated regression test, including a second independent verification
pass over the highest-stakes fixes after the main sweep. In summary,
this pass:

- Closed several real access-control gaps, including a case where one
  user's live, in-progress door-game session could be manipulated by
  another logged-in user, a case where private mail was reachable
  through an unauthenticated public export path, and a case where a
  downstream network node could receive content scoped to a different
  hub identity than its own.
- Closed a recurring class of gap, found and fixed independently
  across roughly eight different subsystems (terminal chat, message
  composition and display, an internal network bridge, file/game-data
  import, and more), where remotely- or peer-supplied text could
  manipulate a caller's own terminal display in ways it shouldn't be
  able to.
- Closed a stored cross-site-scripting gap in a self-published content
  feature, and hardened file-upload integrity checking against a
  resource-exhaustion technique.
- Fixed two unauthenticated-connection resource-exhaustion gaps in the
  terminal server layer.
- Extended an existing self-protection guard (an admin action that
  already refused to let a sysop lock themselves out via the web
  panel) to the equivalent terminal-side admin screen, which was
  missing it.
- Fixed several real correctness bugs found along the way: a broken
  constructor call that silently killed a welcome-message feature and
  a bulk-messaging feature, a command-parsing bug in the sysop
  console, a menu dispatch path that could end a caller's whole
  session on one bad navigation, a resource-cleanup gap that left
  files accumulating on disk indefinitely in two unrelated features,
  and a separate gap where a hung external process spawned by a
  configurable feature wasn't being fully terminated on timeout.
- Removed a small amount of confirmed-dead code and corrected several
  stale documentation pages (outdated version references, missing
  coverage of recently-added features, and a couple of long-standing
  example/placeholder values that named a real person rather than a
  generic example).

New regression tests were added throughout — every fix in this pass
has one, verified against the pre-fix code before being counted as
done. A few lower-priority items were deliberately left as open
questions for a sysop's own judgment call rather than unilaterally
changed; see `docs/SECURITY.md` for the categories covered.

## v1.0.70 — MRC ghost-session fix, web session monitor (September 2026)

Fixed a bug where an MRC chat session could keep showing as connected
indefinitely after the MRC bridge process restarted, even though nobody
was actually there — the bridge persists its session state to disk and
was reloading it unconditionally on every startup, including sessions
left over from a previous process life with no live connection behind
them anymore. The bridge now discards any leftover session state right
after starting, and every place that reports "who's here" to the
upstream hub (the keepalive loop, periodic userlist/stat refreshes,
room-membership checks) now cross-checks against actually-live
connections rather than trusting the persisted list alone.

Added a new admin monitor for web sessions, alongside the existing
terminal node monitor: the "Web + terminal users" panel on Admin →
Control now includes a Kick action for web sessions. Unlike a terminal
session, a web session has no live server-side connection to close
immediately — the kick takes effect on that session's next page
request, with a message explaining that they were disconnected by the
sysop. A "Live Monitor" shortcut was also added to Admin → Users for
quick access to this panel.

## v1.0.69 — Classic "scan for new messages?" login preference (September 2026)

Added the classic BBS login-time new-message scan to the terminal (telnet/SSH/rlogin) client, as a new per-user preference:

- **New profile setting, "Scan for new messages at login"** (terminal: Edit Profile; web: Profile → Terminal Capabilities), with three modes:
  - **Ask each login** (the stock default) — prompts `Scan for new messages? [Y/n]:` right after logon-module screens, before the main menu. Pressing Enter (or Y) proceeds; N skips it silently for that session.
  - **Always scan automatically** — shows the summary every login with no prompt.
  - **Never scan** — skips it entirely, restoring the exact behavior of every version before this one.
- What gets scanned is unread items addressed to *you*: private messages, inter-BBS instant messages, and notifications (board replies/mentions, echomail replies, netmail, achievements) — the same summary the terminal already showed unconditionally on every login as of a recent release, now gated behind this preference instead of always appearing. It does not scan for general new activity in boards/echomail areas you haven't been replied to in — the web UI already covers that separately via its own always-on unread badges.
- **New:** when something is actually found (whether via "ask" + yes, or "auto"), the terminal now offers a one-key shortcut straight into the relevant reader — `[P]rivate Messages`, `[B]oards`, and/or `[E]chomail`, only listing whichever of those actually has something new — instead of just showing the list and dropping the caller back at the main menu with no way to act on it.
- ANSI/ASCII terminal sessions only. PETSCII sessions still see the notification summary itself, but not the new jump-in shortcut menu, since PETSCII's own dedicated menu system doesn't share the ANSI-native reader screens this reuses.
- The preference only affects the terminal — the web UI has no equivalent prompt, since its own always-visible nav-bar badges (PM/IM/notification bell) already serve the same purpose there without needing a login-time interruption.

## v1.0.68 — Door Games menu fixes (September 2026)

Fixed a cosmetic bug in the terminal Door Games menu where category section lines (e.g. "Puzzle / Casino") showed a literal `?` in place of a small arrow separator before the door count — a non-CP437-safe character that got mangled on the way to the terminal. Replaced with a plain ASCII arrow that renders correctly everywhere. Also added a screen clear before each Door Games menu/submenu redraw, so a menu shorter than a full screen no longer leaves the previous menu's leftover content stacked above it.

## v1.0.67 — Follow-up from the fourth audit pass, plus a CI-only test fix (September 2026)

Follows up on three items from the v1.0.66 audit pass that were deliberately left open pending a product decision rather than being fixed on the spot:

- The web IRC client's SASL EXTERNAL (TLS client-certificate) support was already fully implemented at the connection layer but had no way to actually reach it — no UI, no way to supply a certificate. It's now wired up end-to-end: a sysop-facing toggle in the web IRC client lets a user paste in certificate/key PEM text, which the server writes to a fresh, server-named, permission-locked temporary location for the duration of that one connection and removes on every disconnect path. The client never supplies a server-side file path — only the certificate content itself — so this can't be used to reference or probe any file already on the server.
- Closed a low-severity anonymous resource-exhaustion gap in inbound FidoNet file-request (FREQ) handling: a fully unauthenticated connection could queue an unbounded number of file-request entries with no realistic way for them to ever be delivered, since outbound delivery only ever happens to a real, already-configured node. Now rate-limited per source address and globally, matching the same bounding approach already used for other unauthenticated network responders in this codebase.
- A small number of historical changelog and documentation entries referenced the sysop by name; these have been reworded to be name-neutral, matching the rest of the project's documentation.

Also fixed a CI-only test failure (caught in an actual GitHub Actions run, not reproducible locally): a regression test added in v1.0.66 relied on a module-level constant in the ANetCraft door game that was computed once at import time, so redirecting it for the test didn't fully redirect where multiplayer save data actually got written — it silently succeeded locally (against a directory that happened to already exist) and failed outright against a fresh CI checkout. Fixed by removing the constant in favor of a small function that always re-derives the save path, closing the whole bug class rather than just working around it in the test.

## v1.0.66 — Fourth security/performance audit pass, plus correctness fixes and documentation cleanup (September 2026)

A fourth broad audit pass was carried out across the entire codebase — every service, every protocol handler, and the documentation/wiki — using the same severity-tiered approach as the three prior rounds (v1.0.38, v1.0.39, v1.0.58). As with those rounds, this entry intentionally omits vulnerability specifics in the interest of responsible disclosure; sysops running an older release should update at their earliest convenience. In summary, this pass:

- Closed several real gaps where a user-facing feature had no meaningful boundary check at all, including an outbound dial-out feature that could be pointed at internal infrastructure, and a case where banning or locking a user account had no effect on that user's already-connected terminal session.
- Fixed a case where a bulk network-fetch feature validated a destination once but then reconnected to it independently, reopening a timing gap the validation was meant to close.
- Closed a handful of smaller gaps in inbound network-protocol handling (FidoNet file distribution, echomail/netmail composition) where untrusted peer-supplied data wasn't fully constrained before being trusted or relayed further.
- Fixed several real correctness bugs found along the way: a broken menu link that could end a user's entire session instead of just failing that one navigation; a sysop-configurable setting that had no effect despite the admin UI showing it as active; a background task that could lose in-flight output under load; and a background delivery mechanism that was silently failing to record its own results.
- Removed a small amount of confirmed-dead code (superseded implementations with zero remaining callers) and closed several minor consistency/hardening gaps that weren't proven exploitable today but were worth tightening anyway.
- Corrected several inaccuracies in the documentation (an out-of-date architecture diagram, a stale claim about a security default, a couple of file-path references) and filled in a few real, previously-undocumented gaps (a user-migration tool, several configuration options, and the wiki feature itself never having its own entry in the doc index).

New regression tests were added throughout — every fix in this pass has one, verified against the pre-fix code before being counted as done.

## v1.0.65 — Fixed a CI-flaky output-truncation race (September 2026)

Fixed a timing race (caught via an intermittent CI failure on a busier build server, not a live report) that could truncate or drop the last bit of output from a custom menu item's "run an external program" action: the moment the child process exited, its output-forwarding task was cancelled immediately, with no guarantee the last already-buffered chunk had actually been read and sent to the caller yet. Now that task gets a short window to finish draining normally before being cancelled.

## v1.0.64 — rlogin direct-door goodbye-screen fix (September 2026)

Fixed a live-reported cosmetic bug: a caller who reached a door directly through the rlogin game-server target feature (`xtrn=<slug>`, added in v1.0.60) saw the sysop's goodbye screen and the plain "Goodbye!" text right before the connection hung up on exit. A game-server-style connection like this is expected to just hang up silently the moment the door exits — the same behavior a real Synchronet rlogin game-server target has — so the goodbye screen is now skipped for this specific connection type only; every other logoff path (normal menu logoff, idle timeout, dropped carrier) is unaffected.

## v1.0.63 — Who's Online / registration audit-trail fixes (September 2026)

Fixed Who's Online showing an actively-chatting MRC user on a confusing internal page ("/mrc/auth-check") with the wrong IP address (127.0.0.1) instead of their real page and IP — that endpoint is an internal check nginx makes on the server's own behalf, not something a real visit should ever be attributed to. (IP addresses on this page are sysop-only and have never been visible to other users.) A user chatting purely over the WebSocket, with no other page loads, still shows correctly as online the whole time — only the mistaken page/IP is corrected, not the activity heartbeat itself.

Fixed a gap where a newly self-registered account that lands straight into a session (no email/sysop-approval gate configured) never showed up in the caller log and its login count/last-login stayed stuck at "Never" — even while actively online — until its second-ever login. New accounts are now tracked from their very first session.

## v1.0.62 — A-Net Game Server credential fix, door-list pagination, and two more live fixes (September 2026)

Fixed a real bug in the A-Net Game Server bulk-import tool: it could pick the wrong credentials (host/password/BBS tag) to apply to imported games when more than one matching game-server entry existed on an install, silently applying stale or incorrect values across every imported door instead of the sysop's real, active configuration. The tool now requires an unambiguous, agreed-upon credential source across all matching active entries, and fails with a clear message rather than guessing when it can't determine one. A related gap meant the bundled "A-Net Game Server" entry could resurface active (with freshly-regenerated random credentials) after being removed; it now stays correctly deactivated whenever a sysop's own separate configuration is already active.

Fixed a UX problem with large door-game categories: a category with more entries than fit on one screen previously wrote everything to the terminal in one unpaginated block. Category listings now page through results with `[N]ext`/`[P]rev` navigation, sized to the actual terminal height.

Fixed the Backspace key not working when playing a door game through the web interface — the browser terminal was sending a byte classic BBS door software doesn't recognize as backspace; it's now translated to the byte those programs expect.

Fixed an Internal Server Error when deleting a user with any real activity history (game sessions, private messages, posts, etc.) from the admin panel — the delete now fails gracefully with guidance to use Ban/Deactivate instead, rather than crashing.

## v1.0.61 — Fixed a real rlogin/telnet door freeze, and A-Net Game Server bulk import (September 2026)

Fixed a live-reported freeze: playing a door through an external rlogin or telnet game server (including A-Net Online's own game server) could hang indefinitely if the remote server went quiet without actually closing the connection — a hung remote process, a stalled door. The bridge's own socket read had no timeout, so the session sat frozen with no way to recover short of the remote end eventually dropping the connection. Every other door-launch path in this codebase already enforced an idle timeout; this closes the one remaining gap, on both the rlogin and telnet terminal-bridge paths.

Added a bulk-import tool for A-Net Online's game server: Admin → Door Games → Add games from A-Net Game Server fetches the live game list, groups it by the remote site's own categories, and lets a sysop map each one onto a local category (or skip it, or create a new one) before importing. Every imported game reuses the host, password, and BBS tag already configured on the bundled A-Net Game Server entry, direct-launching via the existing `xtrn=` convention — nothing else to configure per game. Re-running the import later to pick up newly added games is safe; already-imported games are skipped, not duplicated.

## v1.0.60 — ANetBBS as an rlogin game-server target (inbound) (September 2026)

ANetBBS's inbound rlogin listener can now act as a game-server target for other BBSes, the mirror image of the existing outbound `door_rlogin` game type. A connecting client sends the same handshake convention ANetBBS's own outbound rlogin client already speaks — password and username in the (inverted) standard rlogin fields, plus an optional `xtrn=<slug>` in the terminal field naming one of this BBS's own `Game.slug` values. A caller who includes `xtrn=` authenticates and lands directly in that door, no menu-diving, and the connection hangs up automatically once the door exits. A caller connecting without `xtrn=`, or requesting an unknown/inactive/access-gated slug, gets a normal interactive session instead of being dropped, so ANetBBS keeps working as a full BBS rather than becoming a pure game-server appliance.

## v1.0.59 — Echomail area-tag case fix, and federation registry probe reliability (September 2026)

Fixed a live-caught echomail bug: inbound mail tagged with an area name in a different letter case than the locally configured area (e.g. `ann.test` vs. the stored `ANN.TEST`) was rejected as an unknown area and routed to the Bad Areas queue, even though the area genuinely existed. Inbound area tags are now normalized to uppercase before lookup, matching the case convention already used everywhere else area tags are stored and matched. A related lost-update race on each area's per-message counters and last-message timestamp — present in the same inbound-import code paths, plus the QWK hub's REP-packet importer — was also closed with an atomic update.

Fixed two issues with the federation registry (the directory that lists and cross-links other ANetBBS hubs): a mislabeled field in the `anetbbs-cfg` terminal tool meant a sysop entering their notification address under "Sysop Email" was actually writing to an unrelated setting, leaving the real join-request notification address unset without any obvious sign of the problem — the field is now correctly labeled and the right setting has its own entry. Separately, the periodic peer health check could delist a genuinely healthy peer after a small handful of single dropped UDP probes, with no way to adjust the timing short of hand-editing `.env` and restarting the service; the health check now retries a probe a few times before counting it as failed, the default thresholds are considerably more forgiving, and the interval/failure-threshold/staleness values are now editable live from Admin → Federation Registry, taking effect immediately with no restart required.

## v1.0.58 — Third security and performance audit pass, including the MRC bridge (August 2026)

A third, broader audit pass was carried out across the whole codebase, covering areas the first two rounds (v1.0.38, v1.0.39) didn't reach in depth — the standalone MRC↔IRC bridge daemon, echomail's netmail-command bots and hub-side message fan-out, the terminal config tool's own screen handling, and the web application's scheduled-job and background-sync paths, alongside a fresh pass over the areas the earlier rounds already covered. Real issues turned up and were fixed, again addressed in strict severity order: closing a shell-command-construction gap in the door-launch menu system, hardening several more network-facing and inter-process protocol handlers, fixing a handful of lost-update races in per-user counters and a couple of user-submission paths, improving responsiveness in the MRC bridge under concurrent load, closing a few more resource-growth and unbounded-query points in long-running background jobs, adding several more missing rate limits and size/dimension caps, tightening a login-required gap and a couple of self-service admin-account safeguards, and removing a confirmed-dead legacy code path along with the stale documentation that referenced it. New regression tests were added throughout for every fix — the full suite now sits at over 3,100 tests, all green. As with the previous two rounds, this entry intentionally omits specifics in the interest of responsible disclosure; sysops running an older release should update at their earliest convenience.

## v1.0.57 — Node monitor visibility fix, and BBSDEV.DRP dropfile support (August 2026)

Fixes a real bug in `anetbbs-monitor`, the live CLI node monitor: an
already-connected user could fail to show up at all, and a freshly
logged-in user could show correctly at first and then silently vanish
a few minutes later, even while still fully connected. Root cause: the
underlying presence data (`NodeActivity.last_seen`) was only ever
refreshed by active menu navigation, door play, chat, or an AFK-state
change — a session that just sat idle on one screen never touched any
of those, so it aged out of the 5-minute online window every presence
surface uses (the web NodeSpy panel and the in-BBS Node Monitor share
the same underlying data, and the same fix). The cross-process watchdog
that already polls every session every 5 seconds now also keeps its
presence timestamp fresh on each poll, closing the gap at the source.
`anetbbs-monitor` itself also got a small polish pass: an AFK session
now shows in a distinct color, a session that still hasn't checked in
after the fix above gets flagged rather than silently disappearing, and
a database hiccup on a refresh tick shows a warning instead of taking
down the whole screen.

Adds support for BBSDEV.DRP, a newer drop-file format for launching
door games (an alternative to DOOR32.SYS with a richer, UTF-8-aware
field set). A door game can now be configured with drop file type
`bbsdev.drp` in the Game Center admin; a standalone converter,
`tools/door32_to_bbsdev_drp.py`, is also included for turning an
existing DOOR32.SYS from another BBS package into a compatible
BBSDEV.DRP file.

## v1.0.56 — Fixed a real FidoNet hub queue that never drained (August 2026)

Reported live: a real FidoNet hub (`1:123/3003@fidonet`) had 1359
files / 66MB stuck in its queue for 9 days, resending the entire
backlog on every single poll even though ANetBBS logged every session
as a clean success. Watching a live session showed why: ANetBBS's own
code was disconnecting partway through a large receive, after going
through "quite many of the 1000+ files."

Root cause: `BinkPClient._receive_messages()`'s receive loop was
hard-capped at 5000 frames total. A 66MB transfer needs roughly 16,000
individual 4096-byte data frames alone, before even counting the 1359
per-file headers — more than 3x the cap. Once a real transfer grew
past that count, the loop gave up and moved on, leaving everything
still in-flight unacknowledged — which is exactly why the hub's queue
never shrank despite the session otherwise completing normally. This
is the same class of bug already fixed once elsewhere in this file (an
earlier `range(20)` cap on a different loop, replaced with a time-based
wait) — fixed the same way here: the fixed count is gone entirely, and
the loop is now bounded only by its existing 5-second per-frame idle
timeout, so a real stall still ends the session cleanly but a large,
healthy transfer is no longer cut off arbitrarily.

## v1.0.55 — Manual social posts, and a CI test-suite OOM fix (August 2026)

**New:** the auto-social-posting queue now has a manual compose option
(**+ New Post** on `/admin/social/`) for anything the automatic
triggers don't catch — a version bump, a new feature, an event. Text
plus an optional image, queued for review exactly like an automatic
draft; nothing posts until approved. Queuing any draft — automatic or
manual — now also notifies every admin (bell-badge + live toast for an
open tab), answering a real gap: there was previously no way to know a
post was waiting without checking the page yourself.

**Fixed:** the GitHub Actions Docker-build workflow's own test run
was failing from the same class of memory issue fixed in v1.0.54 —
running the full ~2,986-test suite as one continuous process
accumulates memory gradually (no single runaway test, roughly 5MB/file
compounding to ~2.85GB by the end) and was getting OOM-killed on the
CI runner. Now runs in 15 batches, each its own process, resetting
that accumulation between groups — confirmed locally to complete the
full suite at under 600MB peak instead.

## v1.0.54 — Fixed a real OOM: unbounded log reads and a logging-handler leak (August 2026)

Fixes the root cause of a severe memory problem found live: repeated
freezes and kernel OOM-kills of an 11-12GB `python` process during
test runs, traced to two bugs working together.

`anetbbs/web/admin.py`'s Settings page (and its sysop-console `tail`
command) read a log file's last N lines with `f.readlines()[-N:]` —
loading the *entire* file into memory before slicing. Fine on a fresh
install, but a log with no rotation grows unbounded, and this one had
reached 6.1GB / 80 million lines. Both call sites now share a helper
that seeks near the end of the file and reads a small, fixed-size
window instead, regardless of file size.

Separately — and the real reason the log got that large in the first
place — `_configure_logging()` added a new log handler on every app
instance created without ever removing the previous one, and Flask's
per-app logger is never garbage-collected by name, so handlers piled
up within one long-running process and every log line was written
once per accumulated handler. Fixed by clearing prior handlers before
adding new ones, and by capping the log file itself with real
rotation (20MB × 5 backups) so it can't grow unbounded again either
way.

Verified with a full ~3,000-test suite run, memory-capped and
monitored throughout: peak memory across the entire run is now ~570MB,
down from the ~12GB that was crashing the machine. New regression
tests cover both fixes.

## v1.0.53 — Node monitor fixes: live refresh, a real Peer bug, and Game Center status (August 2026)

Three real bugs found testing v1.0.52's new `anetbbs-monitor` live:

- **The screen never actually refreshed.** `anetbbs-monitor` opened one
  database session for its whole run instead of a fresh one per
  refresh tick (every other poller in this codebase already does the
  latter, for exactly this reason) — SQLAlchemy kept serving the
  first query's cached rows, so "Doing"/"Idle" looked permanently
  frozen the instant the tool started, even though the underlying
  data was updating correctly the whole time. Fixed, and confirmed
  with a 5000-iteration stress run that peak memory stays flat — the
  fix reuses one app instance the same way the rest of this codebase
  already does, not the create-a-new-app-per-call pattern that caused
  the real v1.0.21 memory leak.
- **The Peer column showed a timestamp instead of an address**, e.g.
  `2026-08-28 10:44` — a pre-existing bug in `core/session.py`: the
  real IP:port wasn't computed until after the node-slot was already
  claimed with a session timestamp standing in for it, so that
  timestamp is what ended up in `NodeActivity.peer` (and therefore in
  the web NodeSpy panel and the in-BBS Node Monitor too, not just this
  new tool). Fixed by computing the real address first and reusing it
  everywhere it's needed.
- **"Doing" never updated for anyone just browsing the Game Center**
  (only actually launching a door updated it) — Game Center runs its
  own menu loops entirely separate from the generic menu system that
  every other heartbeat hooks into. Now updates on entering Game
  Center, the door list, a category submenu, and the built-in Number
  Guessing game.

Also: the monitor's columns are wider (protocol now fits
`petscii40`/`petscii80`, not just `telnet`/`ssh`; the activity column
fits a full label like "Away From Keyboard (screensaver)" without
truncating), and "Doing" is relabeled "Action" for clarity. All four
fixes have new regression tests.

## v1.0.52 — Live node monitor, and a real fix to the presence-alert gap (August 2026)

**New:** `anetbbs-monitor`, a live auto-refreshing terminal node
monitor (Synchronet `uMonitor` / Mystic `nodespy` style) — who's
connected, on what protocol, from where, doing what, with a kick
action, no browser needed. It's a new front end onto the same
`NodeActivity` data the web admin's NodeSpy panel and the in-BBS Sysop
Tools Node Monitor already use, so a kick from any of the three looks
identical to the other two. See `docs/32-node-monitor.md`.

**Fixed:** a real gap in the live "X just logged in/out" presence
alerts (v1.0.48): an existing user's login/logout correctly notified
every other online user, but a brand-new account completing
registration and landing straight in a session never did — the
registration route logs the new user in directly and never had the
alert-recording step the separate login route has. Fixed by adding the
same step there. Covered by a new regression test.

## v1.0.51 — CI lint fix (August 2026)

Removes an unused import flagged by pyflakes in the CI code-scan job. No
functional change.

## v1.0.50 — Postcard/ANSI Editor save fix (August 2026)

Fixes a real bug from v1.0.49: the grid-editor widget shared by
`/postcards` and the admin ANSI Editor POSTed saves with no CSRF token,
so every save failed with `400 Bad Request` under real CSRF protection
(the test suite's own config disables CSRF, so this was never caught).
Fixed by attaching the page's existing CSRF token to the save request —
also fixes the same, previously-unnoticed bug in the admin ANSI Editor.
Also fixes an incorrect GitHub link in the `/watch` and Postcards page
footers, and a test asserting an exact tools-menu count that the new
Postcards entry had pushed past.

## v1.0.49 — Watch It Live, Postcards, guest play, auto-social-posting (August 2026)

Four features aimed at giving ANetBBS something new to show off and
lowering the friction between a social-media link and someone actually
trying the BBS — see `docs/29-watch-live.md`, `docs/30-postcards.md`,
`docs/31-social-posting.md`, and the new section in
`docs/24-game-center.md` for full details.

- **Watch It Live** (`/watch`, off by default): a public, no-login page
  showing real-time who's-online activity, styled as a retro terminal
  display, meant to be shared or embedded off-site.
- **Postcards** (`/postcards`): any logged-in user can compose retro
  CP437 art and get a public share link plus a downloadable PNG, built
  on the same grid editor as the admin ANSI Editor but kept in its own
  table so user postcards never clutter that admin tool.
- **Guest play**: 13 stateless web arcade games (Snake, Tetris, 2048,
  Minesweeper, and more) can now be played with no account — a social
  click leads straight to real gameplay instead of a login wall. Never
  enabled on the wallet/casino games or anything with a persistent save.
- **Auto-social-posting queue** (`/admin/social/`, off by default): a
  new #1 high score or a round-number BBS milestone queues a draft
  Bluesky/Mastodon post — with a rendered image and editable caption —
  for a sysop to review and approve. Nothing posts automatically.

## v1.0.48 — Live "X just logged in/out" presence alerts (August 2026)

Classic multi-node BBS behavior: every other currently-online user now
sees a real-time alert when someone logs in or logs out, wherever
they currently are on the BBS (a menu, a board, chat) — not just
inside a dedicated chat room. Works across every front-end and every
combination of them: a telnet login is seen live by users on SSH,
rlogin, or the web, and a web login is seen live by every terminal
user, and vice versa for logouts. Nobody is alerted about their own
login or logout.

Terminal and web run in separate processes in a real deployment, so
this required a small real-time relay between them rather than
piggybacking on a single in-process mechanism — see
`models.PresenceEvent`'s docstring for the design.

Every part of this has a dedicated regression test, including the
actual production watchdog code that prints the alert into an active
terminal session (not a re-implementation of its logic). Full test
suite green.

## v1.0.47 — MSP/federation registry security audit; three new themes (August 2026)

A full security and hardening pass over the MSP inter-BBS instant
messaging subsystem and the federation registry (never previously
targeted by a dedicated audit): tightened authentication on the
registry's hub-side API, closed several outbound and inbound
network-request validation gaps, added rate limiting and connection
bounds to the inbound MSP listener, and added a scheduled cleanup job
for stale registry entries. The federation registry's join-request
notification now also emails the hub sysop directly (previously
in-app only), and the Inter-BBS Instant Messages inbox's unread-row
styling is now theme-aware instead of a fixed color pair that could
clash with some themes.

Also: three new site themes — **Graphite Teal** and **Ivory Editorial**
(a dark and a light professional option, each with its own type
pairing), and **Retro Web '99** (a tiled-background, beveled,
Windows-95-era pastiche, for fun). Also fixed: a pre-existing bug on
the homepage where the Recent Posts and Message Boards lists had a
hardcoded color style that ignored the active theme entirely, and a
low-contrast admin dropdown menu specific to Retro Web '99.

Every fix in this pass has a dedicated regression test. Full test
suite green.

## v1.0.46 — ANetBBS Pulse: a read-only mobile status dashboard (August 2026)

A new admin-only status dashboard at `/admin/pulse/`, built for a phone:
live callers (terminal + web), per-service health with CPU/RAM pulled
from the existing metrics sampler, disk and host uptime, and 24-hour
activity totals, auto-refreshing every 15 seconds. Installable to a
phone's home screen as a standalone app on both Android and iOS.

Read-only by design. No service-control actions, no shell, no arbitrary
log access, and no unauthenticated status endpoint — every route
requires an authenticated admin account through the same gate already
used across the rest of the admin surface. API responses are marked
`private, no-store`; caller IP and peer addresses are never included in
the payload. The installable service worker caches only the dashboard's
own static assets and explicitly refuses to cache anything under
`/admin/`. Each data section degrades independently on a database
hiccup instead of failing the whole dashboard.

## v1.0.45 — Real BinkP outbound bundle compression and WaZOO FREQ support; a full anetbbs-cfg audit (August 2026)

Closes the two documented "Known BinkP limitations" from docs/06-echomail.md.

**Outbound bundle compression** — outbound `.pkt` bundles can now be
sent as real ZIP-compressed ArcMail bundles, per-hub/per-node, off by
default. Turn it on from Admin → Echomail / Hub Management, from
`anetbbs-cfg`, or remotely as a downstream node's own sysop via the
standard AreaFix `%COMPRESS GZIP` / `%COMPRESS OFF` command (previously
parsed but a documented no-op). Bundle naming verified against the
real, published FTS-0006 "WaZOO Filename Conventions" document and
Synchronet's own reference docs — day-of-week extension (`.Mo0`, etc.),
never `.zip`.

**WaZOO file requests (FREQ)** — ANetBBS can now both answer a peer's
FREQ and send its own, following the real FTS-0006 convention. This
turned out to be a different, older mechanism than BinkP's `M_GET`
command (which is spec'd only for resuming an in-progress transfer,
never for requesting an arbitrary file) — verified against the
published FTS-0006 document rather than assumed. Answering is opt-in
per file area (Admin → File Areas → "Allow FREQ", optional password);
sending is queued from a new Admin → Echomail → WaZOO FREQ page.
Matched files are delivered via the existing TIC-push queue on the
requester's next poll, not synchronously within the same session — a
deliberate scope choice (see `anetbbs/echomail/freq.py`'s docstring),
not full same-session Multiple-Batch-mode.

**A full audit of `anetbbs-cfg`** (the SSH/console terminal config
tool), requested directly, plus its first dedicated documentation page
(`docs/28-anetbbs-cfg.md`, all 16 sections covered in detail). Found
and fixed real gaps accumulated across several releases: the System
section's `.env` editor was missing MSP, MRC bridge, the file-upload
moderation queue, casino starting balances, the wiki edit gate, and QWK
hub identity fields entirely; File Areas was missing the new FREQ
toggle. Also found and fixed a real bug reaching beyond `anetbbs-cfg`
itself: `builtin_python` (the game type ANetCRAFT actually uses) was
missing from both `anetbbs-cfg`'s and the **web admin's own** game-type
choice list, meaning no admin surface at all could create a new
`builtin_python` game through its form.

## v1.0.44 — Full security/dependency/docs audit: two real path-traversal bugs fixed, dependency floors brought current, a dead config setting wired up (August 2026)

**A full sweep across security, dependency freshness, and documentation accuracy, requested directly.** Three parallel reviews (dependency/CVE audit against every pinned floor in `requirements.txt`, a code security review of everything shipped since the last audit plus a fresh broad sweep, and a docs-freshness sweep across the rest of `docs/`), with every finding independently re-verified before being acted on — CVE claims checked live against OSV.dev, code findings checked by reading the actual source, before any fix was written.

**Security fixes:**
- **Two real path-traversal bugs**, both a missing-path-separator bug in a directory-confinement check (`str(path).startswith(str(root))` instead of `startswith(str(root) + os.sep)`) — a sibling directory whose name happens to start with the same prefix (e.g. a gallery at `.../nasa` and an unrelated `.../nasa-secret`) passed the check. `anetbbs/web/gallery.py`'s image route was reachable by any logged-in user for `.zip`-gallery entries (the one file type that bypasses Werkzeug's own separately-safe `send_from_directory`); `anetbbs/web/gallery_admin.py`'s file-delete route had the identical bug, admin-gated. `anetbbs/web/file_areas.py`'s equivalent route already did this correctly, confirming these were a regression rather than an accepted pattern. Both fixed to match the correct existing pattern; regression tests confirm both are exploitable pre-fix and blocked post-fix.
- **Ebook reader's text-fetch shelled out to `curl` with an unsanitized third-party-API-supplied URL** (`anetbbs/web/ebooks.py`) — no scheme check, no private-address check, and no `--` end-of-options guard against an option-like URL. Now validated the same way every other attacker-influenceable fetch target in this app is (`core/net_safety.resolve_safe_destination`, the same helper the RSS poller's SSRF guard already used), plus a `--` separator.
- **No rate limiting on netmail's "Crash" immediate dial-out** (`anetbbs/web/netmail.py`) — ticking Crash (or replying to a crash-delivered netmail) spawns a background thread that dials out over BinkP immediately, bypassing the normal poll schedule; unlike every other route that can trigger repeated outbound network activity, `compose()` had no rate limit at all. Now capped at 20/5min per user, matching the established pattern already used elsewhere (file uploads).

**Dependency floors brought current** in `requirements.txt` — several had drifted stale since the last audit, including two that were themselves inside a newly-disclosed vulnerable range: `cryptography` (44.0.1 → 48.0.1, was in-range for CVE-2026-69247) and `urllib3` (2.2.2 → 2.7.0, was in-range for CVE-2026-44431). Also bumped: `Flask` (3.1.3, CVE-2025-47278), `aiohttp` (3.14.3, CVE-2026-69243/69244), `Pillow` (12.3.0, ~2 major versions stale, CVE-2026-59199/55798), `requests` (2.33.0, CVE-2026-25645). `Werkzeug` gained its own explicit CVE-floor comment and version pin (3.1.6) for the first time — it previously had none at all, sitting directly under a comment that actually covered a different package (Jinja2).

**A real, previously-silent config gap fixed**: `FILE_MOD_QUEUE_ENABLED` (upload moderation queue) was documented in `docs/07-file-areas.md` and `docs/11-spam-control.md` as a working `.env` setting, but `anetbbs/config.py` never defined it — setting it and restarting did nothing. Wired into `Config`, `admin.py`'s live-editable settings list, and both `.env.example` files. Fixing this surfaced a second, related bug: the setting takes effect without a restart, meaning the admin Settings page can write the raw string `'false'` into the live config — and `bool('false')` is `True` in Python. Both read sites in `file_areas.py` now parse via `str(...).lower() == 'true'` instead.

**Documentation fixes**: README's Game Center list was missing ANetDarkForces (a real, shipped 21st game) and gave the wrong path for the terminal gallery viewer (claimed `/home/<user>/`, actually `$INSTALL_DIR/`); `docs/17-development.md`'s door-types table was missing `builtin_python` (the exact precedent doc readers need for a from-scratch bundled Python door); `docs/SECURITY.md` dropped a stale "this is the alpha" framing left over from before the project reached its current stable v1.0.x line.

## v1.0.43 — Third-party license audit: accurate, complete attribution for the Synchronet compatibility layer and LORD (August 2026)

**A full audit of every third-party file bundled with ANetBBS's Synchronet door-game support (`anetbbs/games/sbbs_stubs/`, `anetbbs/games/sbbs_reference/`, and the pre-installed LORD door), and a rewritten `NOTICE` file reflecting exactly what was found.** No code changes — this is a licensing/attribution correctness pass, prompted by a closer read of Synchronet's own published copyright terms (GPLv2, with named LGPL exceptions that don't apply here).

- **GPLv2 attribution corrected and completed.** 8 files already carried an intact Synchronet GPLv2 header; roughly 60 more carry a Synchronet CVS revision tag proving the same origin but had lost their license text somewhere along the way — these are now explicitly documented as GPLv2 too, rather than left unaddressed. `cardlib.js`'s own separate third-party GPLv2 grant (Randolph E. Sommerfeld) is called out distinctly. The actual GPLv2 license text is now bundled at `anetbbs/games/sbbs_stubs/LICENSE-GPL2` — previously referenced by nothing in the repo.
- **Every other identifiable license correctly attributed**: MIT (`string.js`, `jpath.js`, `qrcode.js`), Creative Commons Attribution 3.0 (`sha1.js`), Creative Commons Attribution-ShareAlike 4.0 (`openweathermap.js`), and Public Domain (`json2.js`, embedded in `sbbs_reference/synchronet-json.js`).
- **The remainder — files with a named community contributor but no formal license statement, and files with no header at all — are now honestly documented as such**, rather than silently uncategorized, with an invitation for any author to get in touch.
- **LORD's own provenance is documented for the first time**: original design by Seth Able Robinson, JavaScript port by Stephen Hurd ("Deuce"), per an in-game credits screen — informally licensed per decades of BBS door-game community practice, not under any OSI or GPL license as bundled. Also flags that `pickle/LICENSE` (one of LORD's optional add-ons) is an unfilled GPLv3 template, not a completed license grant.
- `README.md` and `LICENSE` now both point to `NOTICE` for the full breakdown.

## v1.0.42 — A genuine no-root install path, documented and verified end to end (August 2026)

**New: a fully documented, verified no-root installation path** (`docs/01b-no-root-install.md`) for anyone without sudo/root access. The capability mostly already existed in `anetbbs-install` but was undocumented and had one real bug — its final instructions always said `sudo systemctl start ...` even after declining systemd entirely. Added a third, genuinely rootless service option (systemd **user** units, persisting via `loginctl enable-linger`), fixed the final instructions to match whichever choice was made, and fixed a real live bug found while proving this end to end: MSP/SYSTAT default to enabled and were never addressed by the wizard, so every install logged a permission-denied bind failure on every boot — now correctly disabled by default. Verified with a real install run as an ordinary non-root user, followed by actually booting the result and confirming clean HTTP 200s with zero permission errors. 22 new tests.

## v1.0.41 — Fixed a real bug where the MRC bridge always showed blank BBS info to the wider network; manual install docs now cover MRC setup (August 2026)

**Fixed a real bug where every BBS running the MRC bridge showed blank telnet/SSH/website/sysop/description info to the wider MRC network** — the default outcome for every install, not an edge case. `install.sh`/`update.sh` wrote the wrong config key names and never wrote telnet/SSH contact info at all; fixed in both, with real telnet/SSH strings now derived at install time. Existing installs need their `mrc/bridge/config.json` corrected by hand (neither script overwrites an existing one) — see `docs/INSTALL.md`'s troubleshooting section. 12 new tests.

**The manual install guide (`docs/INSTALL.md`) now covers MRC bridge setup**, the one real gap found in a full audit of the doc against current code (everything else already checked out).

## v1.0.40 — Fixed a live BinkP process-corruption bug; hub node polling and message flavor (Crash/Hold) now do what they say (August 2026)

**Fixed a real production incident where BinkP delivery silently stopped working after running clean for days.** The in-app notification helper's live-toast push imported `web_app` on the fly to reach its SocketIO instance — safe from the real web process (already running under eventlet from the start), but `anetbbs-binkp.service` is a plain asyncio process that was never meant to load eventlet at all. The first time an inbound BinkP session delivered netmail to a real local user, that import triggered `eventlet.monkey_patch()` mid-process, silently corrupting already-created threading primitives and breaking the SQLAlchemy connection pool for the rest of that process's life (`RuntimeError: cannot notify on un-acquired lock` on every DB write afterward) — so outbound TIC/echomail delivery on later sessions from that same process quietly stopped working, looking like a routing problem rather than what it actually was. Fixed by checking `current_app.extensions` instead of importing `web_app` fresh — the same safe pattern already used elsewhere in the codebase for this exact class of bug. Reproduced the production traceback exactly by reverting the fix locally before confirming it, and added a regression test that does the same.

**Hub-initiated polling of downstream BinkP nodes can now run on a real schedule, not just manually.** Each node can now be given its own auto-poll interval on its admin page; leaving it blank keeps the node exactly as it works today (manual/poll-in-only).

**Crash and Hold now actually change delivery timing, not just a cosmetic packet flag.** Crash now fires an immediate out-of-schedule delivery attempt the moment a netmail or file-echo item is queued; Hold now actually excludes an item from our own outbound dial-out, shipping only once that peer polls in to us. File-echo/TIC distribution gets these flags for the first time, exposed as Crash/Hold checkboxes on file-area uploads.

**New: inline in-place animation for sysop-defined ANSI/CP437 screens.** Any screen shown at login/logoff/etc. can now embed a short looping animation directly in its body (`@ANIMSTART@...@FRAME@...@ANIMEND@` markers, alongside the existing `@PAUSE@` pagination convention) instead of only ever being static art. No code changes needed to use it — drop an animated screen into `data/mods/text/` the same way any other custom screen override already works. Documented in `docs/04-ansi-screens.md` and the in-app wiki.

**Fixed a real live bug where a SAUCE-tagged `.ans` file showed its own metadata as literal garbage text on screen** — including the main menu's own file-based art override, and every welcome/goodbye/newuser/custom screen. SAUCE stripping previously only existed inline inside the ANSI Editor's import route; now a single shared `sauce.strip()` is used everywhere a raw `.ans`/`.asc` file is read from disk.

Over 2,780 tests, all green.

## v1.0.39 — Second, deeper security and performance audit pass, including docs (August 2026)

A follow-up audit was carried out across the whole codebase, documentation, and deployment tooling — broader in scope than v1.0.38's pass, this round also covered the wiki feature and every doc file, not just application code and scripts. Additional real issues turned up and were fixed, again addressed in strict severity order: further hardening of network-facing protocol handlers, closing a couple more resource-leak and unbounded-growth points in long-running background processes, tightening several more file-permission and credential-handling spots in the install/update/container tooling, adding a few more missing rate limits and size caps, and correcting some troubleshooting documentation that could otherwise lead a sysop toward a weaker configuration than intended. New regression tests were added throughout for every fix — the full suite now sits at over 2,750 tests, all green. As with the previous round, this entry intentionally omits specifics in the interest of responsible disclosure; sysops running an older release should update at their earliest convenience.

## v1.0.38 — Full security and performance audit, hardening pass across the codebase (August 2026)

A comprehensive, self-directed security and performance audit was carried out across the whole codebase, documentation, and deployment scripts — covering the web application, terminal/telnet/SSH session handling, echomail (FidoNet BinkP/QWK), MRC chat, door-game launching, and the install/update tooling. A number of real issues turned up and were fixed, addressed in order of severity: hardening of remote/cross-network-facing attack surfaces, closing several memory- and resource-leak points in long-running processes, tightening file and credential permissions across the install/update/backup scripts, adding missing resource limits and concurrency caps, and bumping several third-party dependencies to their current patched releases (see `requirements.txt`). New regression tests were added throughout — the suite now sits at over 2,600 tests, all green. In keeping with responsible disclosure, this entry intentionally omits specifics; sysops running an older release should update at their earliest convenience.

## v1.0.37 — install.sh/update.sh portability audit: real fixes for Alpine, Pi, and minimal/Docker hosts (August 2026)

A sysop report that `visudo` rejected `deploy/sudoers.anetbbs` on a host whose `sudo` build has no I/O-logging support (an "unknown setting: log_input" error) prompted a full portability audit of both `install.sh` and `update.sh` against the stated goal of working on any distro, including Raspberry Pi and Docker. Several real, independently-confirmed bugs were found and fixed:

- **Sudoers refresh no longer fails outright on sudo builds without I/O-logging support.** Both scripts now retry once with the offending `!log_input, !log_output` Defaults lines stripped if the full file fails `visudo -cf`, rather than leaving a stale sudoers file in place (which had been silently missing whatever commands changed since the sysop's last successful refresh).
- **`install.sh --uninstall` ran without checking it was root**, letting every destructive command fail silently while still reporting a clean "uninstalled" success.
- **`install.sh --defaults` (the documented non-interactive install path) could still block on an interactive prompt** and auto-abort on any OS not in the package-manager detection list — exactly the situation a non-interactive install (Docker build, CI) is most likely to hit.
- **Both scripts checked only that the `systemctl` binary exists, not that systemd is actually running as PID 1.** Some Docker images have the binary layered in without real systemd, causing both scripts to fail opaquely partway through instead of failing fast with a clear message — more dangerous in `update.sh`, which actively stops the live BBS mid-upgrade with no other restart path.
- **`update.sh`'s main file-sync step had no error checking at all**, printing "Files synced" unconditionally even if `rsync` failed — meaning a failure there could leave the database migrated against stale, un-synced application code. It now aborts cleanly and restarts whatever it had stopped.
- **`update.sh`'s database-migration fallback (used when `sudo` itself is missing) silently skipped all column-migration logic**, reporting "Database schema updated" while actually adding no new columns. It now runs the same real migration as the primary path.
- Fixed several GNU-coreutils-only constructs (`grep -oP`, `head -n -N`) that silently break on BusyBox/Alpine, and a missing `file` command dependency that silently defeated the ARM/x86 binary-architecture safety check for bundled doors.
- Raspberry Pi's older `ID=raspbian` releases, and other unlisted distro derivatives (via `/etc/os-release`'s `ID_LIKE`), are now correctly detected instead of falling through to "unknown package manager."
- **Added full Alpine (`apk`) package-manager support** to `install.sh` — detection, package installation, and per-package name mapping, plus installing Alpine's `shadow` package so the existing user/group-management commands work unchanged. Note: Alpine natively uses OpenRC rather than systemd, and both scripts still require systemd, so this support currently only applies to an Alpine host that also runs systemd.

`docker/` (Dockerfile, entrypoint scripts, compose file, single-container supervisord config) was also audited separately and found to already be in good shape, with no changes needed.

## v1.0.36 — New `data/mods/` sysop-override tree, matching Synchronet's own `mods/` convention (August 2026)

Added a central `data/mods/` directory where a sysop can drop a customized replacement for anything ANetBBS ships, guaranteed to survive a package update untouched — the same guarantee real Synchronet's own `/sbbs/mods/` tree gives (wiki.synchro.net/dir:mods), and built to the same unified layout: one root directory whose subdirectories mirror what's being overridden, not a scattered set of one-off override points.

Three things are covered:

- **Synchronet-compat door/game scripts.** `synchronet_compat.py`'s shim already computed a `mods_dir` value and threaded it through as `bbs.mods_dir`/`system.mods_dir` (real Synchronet API properties some doors read directly), but the internal `js.mods_dir` its own `load()` resolver needed to actually *use* that value never existed — so nothing ever consulted it. Fixed: `js.mods_dir` now exists and is checked first in `load()`'s search order, and `door_runner.py` applies the same override to a door's own top-level entry-point script (the one file that never goes through `load()` at all, since it's handed directly to jsexec/Node as the process entry point).
- **ANSI/menu screen overrides.** `data/mods/text/` and `data/mods/text/menus/` are now checked *ahead of* the existing `data/text/` and `data/text/menus/` override locations for welcome/goodbye/newuser/custom ANSI screens and built-in terminal menu art — matching real Synchronet's own `mods/text/`/`mods/text/menu/` convention. The older `data/text/` locations keep working unchanged for anyone already using them; `data/mods/text/` is simply preferred when both exist. See [doc 4 — ANSI screens](../docs/04-ansi-screens.md) and [doc 14 — door games](../docs/14-door-games.md).
- **ANetBBS's own native core Python screens.** Real Synchronet's `login.js`/`logon.js` are core system scripts (not doors) a sysop can customize in `mods/` the same way as anything else, because Synchronet's whole engine loads everything by filename. ANetBBS's own core isn't script-driven the same way, so a matching capability needed a new, explicit mechanism: `core/mods_override.py`'s `call_core_override()` checks `data/mods/core/<name>.py` for a full replacement Python file and falls back to the built-in version if it's missing, broken, or throws — never breaking the screen it's overriding. See [doc 14 — door games](../docs/14-door-games.md).

`data/mods/` (and its `text/`/`text/menus/`/`core/` subdirectories) sits inside the part of the install `update.sh` already excludes wholesale, so a sysop's dropped-in override survives a package update with zero extra deploy-script changes.

## v1.0.35 — Network-join credentials email now tracked, with a resend button (August 2026)

**"The last two people said they have not received [the join-approval credentials email]... should have a resend feature."** Real gap: the auto-send at approval time was always a one-shot, best-effort attempt with NOTHING persisted about whether it actually succeeded — just a flash message that's gone on the next page load, and a log line. If the sysop approved several requests in a row (or just didn't catch the banner), a silent SMTP-side failure (relay bounce, greylisting, quota) for one specific applicant was completely invisible and unrecoverable short of grepping the app log.

Added three tracking columns to `NetworkJoinRequest` (`email_sent_at`, `email_last_attempt_at`, `email_error`) and a shared `_send_join_approval_email()` helper used by both the automatic send-on-approval and a new **Resend** button (on both the Join Requests list and each request's detail page) — so the two paths can never drift apart on wording, and delivery status is now visible at a glance instead of relying on catching a transient banner. Resend deliberately re-sends the *same* already-generated credentials rather than regenerating a new password, since regenerating would silently invalidate whatever the applicant may have already received or configured their own mailer with from an earlier, partially-successful attempt.

## v1.0.34 — New BinkP outbound spool directory; fixed a redelivered-TIC sysop confusion (August 2026)

**Added a real BinkP outbound spool directory.** Real gap found live: ANetBBS's own echomail has always been entirely DB-queue-driven — outbound netmail/echomail as `EchomailMessage` rows, outbound file distribution as `HatchQueue` rows — with no way at all for an *external* program (e.g. a door that writes its own FTS-0001 netmail packets straight to disk, the same way any traditional FTN mailer's flat-file outbound spool works) to hand ANetBBS a file to transmit. Any file dropped in a peer's spool directory is now sent as-is on the next BinkP session with that peer (dial-out via `poller.py`, dial-in via `binkp_server.py` — both directions covered) and archived to a `sent/` subfolder on success, never deleted outright. Spool directories are keyed **per peer** (not one shared folder like the inbound directory), since a loose file has no address of its own to route by and more than one network/node can be configured at once — `<DATA_DIR>/binkp/outbound/<peer address>`, overridable via `BINKP_OUTBOUND_DIR`. The resolved path for each configured peer is now shown directly on the Echomail Networks list and a BinkP node's own detail page, so a sysop doesn't have to read source to find it.

**Fixed a real live bug: a redelivered TIC file that was already successfully filed weeks earlier looked stuck, but "Rescan Inbound Now" reported nothing was wrong.** Root cause, traced from a real report of a `.tic`/binary pair sitting in the inbound directory that the rescan button claimed didn't exist: some file echoes periodically redistribute already-delivered files unchanged, and `scan_inbound()`'s dedup-skip branch (correctly refusing to re-file something already marked `filed` in the DB) did a bare `continue` without ever reaching the cleanup step that moves a processed file out of the inbound directory — so a genuine redelivery piled up in inbound forever, invisible to the rescan button's "no unprocessed .tic files found" message. Fixed by extracting the existing cleanup logic into a shared `_move_to_processed()` helper and calling it from the dedup-skip path too, with the rescan count now reflecting files it swept.

## v1.0.33 — anetbbs-cfg now reachable from the terminal Sysop Menu, SSH only (August 2026)

**The standalone `anetbbs-cfg` full-screen config tool can now be launched directly from a live terminal session**, instead of needing separate shell access — a new "Config Tool" entry in the Sysop Menu. Restricted to SSH sessions only, by explicit design: the tool can edit user security levels, echomail/hub credentials, and other sensitive config, and telnet sends everything in plaintext. Gated twice — the menu entry itself only appears at all on an SSH session (not just hidden/greyed out on telnet), and the launch function independently re-checks the same thing, so there's no path that bypasses it even if the menu-gating logic changes later. Implemented by registering `anetbbs-cfg` as a hidden `Game` row (`is_active=False`, so it never appears in the normal games list to anyone) and reusing `door_runner.py`'s already-hardened PTY-bridging code — the same machinery every native door already uses, rather than reimplementing terminal I/O handling from scratch.

**Fixed a real crash found live testing the above**: launching anetbbs-cfg through the Sysop Menu immediately crashed with `_curses.error: curs_set() returned ERR`. Root cause: doors launched via `door_runner.py` inherit `TERM=ansi`, a minimal terminfo entry meant for the raw-ANSI-escape doors that are every OTHER door this launch path has ever run — it has no cursor-visibility (civis/cnorm) capability, and anetbbs-cfg is the first curses-based program to go through this path. New `anetbbs.cfg.ui.safe_curs_set()` wraps every `curs_set()` call site (5 in `ui.py`, 1 in `app.py`) so a missing capability degrades to "cursor stays visible" instead of crashing the tool.

## v1.0.32 — Fixed a dropfile username bug, door-config path trimming, and added CHAIN.TXT/SFDOORS.DAT support (August 2026)

**Every single-word username showed up inside doors with a phantom "User" suffix — "ExampleUser" became "ExampleUser User".** `generate_dorinfo()` and `generate_door32()` both used the literal string `'User'` as a placeholder last name whenever splitting the username produced no second word, instead of an empty string — `generate_door_sys()` already got this right, the other two just never matched it. Fixed to match; all three now produce a plain username when there's no real last name.

**A trailing space or two on a door's Working Directory (or any other path/command field) silently broke it.** Easy to pick up copy-pasting a path from elsewhere — nothing in the admin form flagged it, the value looked completely normal in the form — and `door_runner.py` then crashed with a raw `FileNotFoundError` on `os.chdir()` referencing a path that LOOKED right in every error message except for invisible trailing whitespace. `_populate_game()` now strips every path/command field (executable path, working directory, command-line args, drop-file path, Mystic/Synchronet script paths, BBS tag) before saving, for every game type.

**Added CHAIN.TXT and SFDOORS.DAT drop-file generation**, for launching doors that expect those formats — OpenDoors-based doors (including ANetCHESS) support both natively. Field layout for each verified directly against OpenDoors' own real parser source (`ODInEx1.c`'s `FOUND_CHAIN_TXT` branch and `ODInitReadSFDoorsDAT()`), not guessed from a spec, matching this project's established discipline for drop-file formats — same approach that caught real bugs in the DOOR.SYS/DOOR32.SYS generators previously. PCBOARD.SYS was also investigated for the same purpose, but turned out to be dead code inside OpenDoors itself (a struct and a pointer declared, never actually wired into its dropfile auto-detection) — not added, since it wouldn't do anything for any OpenDoors-based door.

## v1.0.31 — Fixed the actual root cause behind Minesweeper's missing DOVE-Net scores (August 2026)

**`iniGetObject()` silently discarded a sysop's whole `modopts.ini` override when called with real Synchronet's overloaded boolean-first-argument form.** After v1.0.30's `readAll()` fix, "view winners" still showed nothing — traced live with a real sysop, step by step, against real production data: file permissions checked out, and a pre-existing debug log line in Minesweeper itself revealed `options.sub` was resolving to `false` despite a correctly-placed, correctly-permissioned `modopts.ini` containing `sub=2013`. Root cause: real, unmodified Synchronet library code (`modopts.js`'s own `iniGetObject(/* lowercase */false, /* blanks */true)`, also used identically by `install-3rdp-xtrn.js`) routinely omits the `section` argument entirely and passes the boolean flags positionally instead — a boolean can never legitimately be a section name. The compat shim's `File.prototype.iniGetObject()` didn't account for this, so `section === false` fell through to looking up a section literally named `"false"`, found nothing, and returned `null` — discarding the entire root section (every plain `key=value` line before any `[header]`) with no error anywhere. Fixed by detecting a boolean first argument and treating it as the `lowercase` flag, defaulting `section` to root. This was the actual final blocker in the whole DOVE-Net score-sharing chain — Minesweeper's `get_winners()`, the `MsgBase` caching (v1.0.29), and the `readAll()` fix (v1.0.30) were all correct the entire time.

## v1.0.30 — Fixed a data-loss bug in the JSONL file-reading compat shim (August 2026)

**Minesweeper's "view winners" showed a totally empty list even after the v1.0.29 lockup fix — real report, traced all the way to a live data dump.** After ruling out every filtering/checksum step in `get_winners()` against real production data (confirmed live: the message's `To:`/`Subject:`/`direction` all matched correctly, and the MD5 checksum verified byte-for-byte), the actual culprit turned out to be `File.prototype.readAll()` in the JS compat shim (`anetbbs/games/synchronet_compat.py`): every line written via `writeln()` — the standard JSONL-append pattern `json_lines.js`'s `add()` uses — ends with a trailing `\n`, so a naive `content.split('\n')` produces one spurious empty-string "line" after the real content. `json_lines.js`'s own `get()` then calls `JSON.parse('')` on that phantom line, which throws — and since `get()` has no recovery flag by default, that ONE synthetic empty line made it return an error string instead of the parsed array, silently discarding every real entry. Confirmed live: Minesweeper's `netwins.jsonl` had 85+ correctly-imported real win entries from DOVE-Net the whole time — `get_winners()` was throwing all of them away every single call. Fixed by stripping exactly one trailing newline before splitting (a genuine blank line elsewhere in a file is still preserved). This affects any door using the standard JSONL-append idiom, not just Minesweeper.

**Added the missing `file_getcase()` global — real bug found live via LORD2.** `l2lib.js`'s `getfname()` calls it to resolve asset filenames case-insensitively, a legacy pattern from DOS/Windows-era door development that only ever mattered once running on a real case-sensitive filesystem (every Linux install, including ANetBBS). The global didn't exist in the compat shim at all, so any door calling it hit a `ReferenceError` immediately. Implemented to match real Synchronet's documented behavior (case-insensitive directory scan, returns the actual on-disk filename or `undefined`).

## v1.0.29 — Fixed a real lockup in InterBBS door score-sharing (August 2026)

**Minesweeper's "view winners" screen looked like a total lockup — real report after setting up DOVE-Net/syncdata score sharing.** Not an infinite loop: `get_winners()` scans a synced echo area and calls `get_msg_header()`/`get_msg_body()` once per matching message, and the JS `MsgBase` compat shim backed each of those with a *separate* subprocess spawn — a fresh Python process, fresh Flask app, fresh SQLAlchemy init, every single call. Against a DOVE-Net area with real accumulated InterBBS history, "view winners" meant potentially hundreds of sequential spawns before anything displayed — easily minutes with no progress indicator. `msgbase_bridge.py`'s `get_index` op now embeds each entry's header/body fields inline (the one query already has them loaded), and `MsgBase` caches them per message number in `anetbbs/games/synchronet_compat.py`, so `get_msg_header()`/`get_msg_body()` serve from memory instead of shelling out again — the whole scan is now one subprocess call instead of hundreds. Also added a 30s timeout to the subprocess spawn itself as a safety net, so a single genuinely-stuck call (e.g. real DB lock contention) fails cleanly instead of hanging forever. This fixes score-sharing for any door using the real `MsgBase` API against a configured echo area, not just Minesweeper.

## v1.0.28 — PETSCII new-user registration fixes (August 2026)

**The `newuser` welcome banner displayed as literal garbage on PETSCII — real bug found live on the Pi.** `_show_ansi_screen()` writes raw CP437/ANSI bytes directly to the socket, bypassing `write()`'s petscii translation branch entirely — the exact same limitation already guarded against for the `'welcome'` and `'goodbye'` screen slots, just missed for `'newuser'`. A real PETSCII session saw the sysop's `newuser.ans` banner as literal `ESC[...m` escape codes with case-inverted text instead of a rendered screen. Fixed with the same `if self.term_mode != 'petscii'` guard already used for the other two slots — "Registration successful!" (which already goes through `write()` correctly) still confirms the account was created; petscii users just don't get the customizable ANSI banner, the same tradeoff already accepted for `'welcome'`/`'goodbye'`.

**Security-question and newuser-questionnaire prompts broke mid-word on a 40-column PETSCII screen — another real bug from the same screenshots.** These prompts were written as long unwrapped lines via `session.write()` and left to the terminal's own hardware auto-wrap, with no word-boundary awareness. New `_prompt_width()`/`_wrap_text_lines()` helpers in `session.py` (petscii_width-aware, falling back to window_size/80 for every other term_mode) now word-wrap the security-question list, the "Question N of 3" selection prompt, and the sysop-defined newuser questionnaire prompts.

## v1.0.27 — ASCII MRC chat client; word-wrap fix for embedded newlines (August 2026)

**New `AsciiMRCChat` client for `term_mode == 'ascii'` sessions.** `ascii` has always been a real, selectable terminal mode, but it never had its own MRC client the way PETSCII now does — `chat.py`'s `ChatManager` handed every session the full ANSI split-screen `MRCChat` regardless of mode. `session.write()` strips every ANSI escape sequence outright for ascii sessions, so that split-screen mode's DECSTBM scroll-region setup, CPR terminal-size probe, and cursor-addressed status/input/ticker draws were all silently dropped — a real, structural bug (ascii+MRC had no usable layout at all), not just a missing feature. `AsciiMRCChat` (`anetbbs/features/mrc_chat_ascii.py`) is the same plain-scroll-mode override pattern already proven by `PetsciiMRCChat`, simplified since ASCII has no case-inversion, no color-byte translation, and no special DEL key — just standard `\x7f`/`\x08` backspace. `ChatManager.__init__` now picks `AsciiMRCChat` for `term_mode == 'ascii'` and `MRCChat` for everything else.

**`_word_wrap()` fix for embedded newlines — real bug found live on the Pi.** A multi-line MOTD/banner from the MRC bridge arrives as one string with its own intentional `\n` line breaks. The word-wrap tokenizer (shared by both `MRCChat`'s ANSI split-screen `_emit()` and `PetsciiMRCChat`/`AsciiMRCChat`'s plain-scroll `_emit()`) only charged an embedded `\n` 1 column against its width budget, but the terminal itself resets to column 0 there — so the algorithm's internal column count and the real cursor position diverged, leaving whatever word came right after the newline in the source text stranded alone at the left margin (seen live at 40 columns: "at", "!list", "or", and a URL each appearing as isolated fragments). Fixed by treating `\n`/`\r\n` in the input as hard breaks, word-wrapped independently, before the normal width-based reflow runs.

## v1.0.26 — PETSCII MRC chat: real word-wrap instead of raw terminal auto-wrap (August 2026)

**Another real bug found live-testing on the Pi, worse at 40 columns than 80.** `PetsciiMRCChat._emit()` was just writing each message's raw text and letting the terminal's own hardware auto-wrap break it wherever the physical column happened to land — no word-boundary awareness, so long messages could split mid-word and continuation text had no relationship to the original line. Fixed by reusing `MRCChat`'s own `_word_wrap()` helper (the same one the ANSI split-screen client already uses) so messages wrap cleanly at word boundaries regardless of screen width, written as a single atomic write (still serialized against incoming/outgoing keystrokes via the shared lock from the previous release).

## v1.0.25 — PETSCII MRC chat: password masking, AFK interruption, message-splicing fixes (August 2026)

**Three real bugs found live-testing v1.0.24's new PETSCII MRC client on the Pi, all traced to the same root cause.** `PetsciiMRCChat._read_chat_line()` originally delegated to the generic `session.read_line()` for simplicity — that turned out to be wrong three ways:

1. **`/identify <password>` echoed the password in the clear, unmasked.** `read_line()` has no masking; the real per-keystroke masking logic lives in the ANSI client's raw input loop, which the PETSCII override bypassed entirely.
2. **The AFK warning/screensaver could interrupt an active chat session.** `read_line()` always opts into AFK tracking internally — MRC is specifically designed to never go through that path at all.
3. **An incoming message arriving mid-keystroke spliced into the line being typed**, corrupting the display (the message actually sent was still correct — this was a rendering race, not data corruption). ANSI split-screen mode avoids this because incoming messages and the input line are drawn to separate cursor-addressed regions; plain-scroll mode has no such separation, so both now share the same lock the ANSI client already uses for this.

Fixed by replacing the delegated `read_line()` call with a proper PETSCII-safe character-by-character input loop — reading raw off the connection (matching the ANSI client's own approach, which also sidesteps AFK), reimplementing password masking at the single-character level, and serializing with incoming-message writes via the shared input lock. Also fixed `_term_columns` never being set for PETSCII sessions (stuck at its 80-column default), which affected a couple of width calculations.

## v1.0.24 — PETSCII MRC chat client; colored PETSCII menus (August 2026)

**New: MRC chat is now available on PETSCII (C64/128) sessions.** Previously MRC was never offered to PETSCII users at all — not gated, just never built. `anetbbs/features/mrc_chat.py`'s `MRCChat` class turned out to already have a complete, working plain-scroll fallback rendering mode built in and self-guarded throughout (`_emit()`, `_draw_status_line()`, etc. all already check `if not self._split_screen:`), just never reachable by a real terminal because the ANSI split-screen setup (CPR terminal-size probing, DECSTBM scroll regions, cursor-addressed draws) always ran first and silently failed on a real C64. New `anetbbs/features/mrc_chat_petscii.py::PetsciiMRCChat` subclasses `MRCChat` and overrides exactly three methods to force that plain-scroll mode instead — everything else (the bridge websocket connection, JSON protocol, ping/pong keepalive, slash commands) is inherited unchanged. Available from both the built-in PETSCII menu and sysop-built custom `PetsciiMenu` trees.

**PETSCII menus can show real color now.** The ANSI-to-PETSCII color translation added previously was already fully wired through `session.write()` — menu screens just never embedded any color codes to translate. New `anetbbs/features/petscii_theme.py` (the PETSCII counterpart to the ANSI side's `ansi_ui.py`) adds a colored reverse-video header bar and colored menu hotkeys to both the built-in menu and sysop-built custom menus, which also gain a per-menu color picker in the admin UI.

## v1.0.23 — "Who's online" now shows every simultaneous connection per user (August 2026)

**Fixed a real bug: a user logged in via both web and SSH at once only ever showed up once in "who's online."** Root cause: `UserSession.user_id` was `unique=True` — a hard one-row-per-user constraint — so a second simultaneous connection's presence write found and overwrote the first connection's row instead of getting its own. Removed the constraint and gave each *connection* its own identity (`session_key`, not `user_id`): a fresh UUID per terminal session (`anetbbs/core/presence.py::SessionPresence`), and one stashed in the signed session cookie per browser session (`anetbbs/web_app.py::track_user_session()`). `/who/`, the terminal Who's Online screen, the admin control panel, and the sysop `whoison` console command all now correctly show one row per connection instead of one row per user.

**Bounded the table's growth now that it's no longer implicitly capped at one row per user.** A clean disconnect (terminal `SessionPresence.disconnect()`, web logout) now deletes its own row outright instead of just marking it stale. For connections that never get a clean disconnect (dropped carrier, killed process, browser closed), a new scheduled-maintenance handler, `cleanup_stale_sessions`, deletes anything untouched for more than a day — auto-seeded on every install, not just fresh ones.

**Fixed two related bugs found in the same audit**: three "N users online" counters (the site-wide navbar badge, the admin dashboard, and the terminal sysop stats screen) were counting raw connection rows rather than distinct users, which would have double-counted anyone with two connections open; and `profile.py`'s `is_user_online()` picked an arbitrary session row with no ordering, which could report a genuinely-active user as offline if an older, stale row for the same account happened to be checked instead.

## v1.0.22 — Terminal echomail-reply network bug, live presence detail, activity log drill-down, echomail admin logging, calendar/board polish (August 2026)

**Fixed a real bug: replying to an echomail message from the terminal never actually reached the network.** `read_echo_area()`'s inline reply composer (`anetbbs/features/bbs_ui.py`) was a fourth local-compose write path into `EchomailMessage` that never got the `toss_message()` fix the other three composers (the dedicated Compose Echomail menu item, the web composer, and PETSCII's composer) already had — a terminal reply sat in the local DB, visible on read-back, but was never queued into any downstream node's hold queue at all. This was caught replying to a test message on a real network. Also fixed: none of the three terminal/PETSCII composers set `tear_line`/`origin_line` (the FTN `* Origin:` footer), even though the web composer always has — all three now read `ECHOMAIL_TEAR_LINE`/`ECHOMAIL_ORIGIN_LINE` from config like the web route does.

**"Who's on" now shows real detail instead of being frozen at "main" all session.** Root cause: `SessionPresence.set_page()` — the exact method built for this — was hardcoded to fire exactly once, at login, and never stored on the session for anything else to call again. Now updated from `menu_engine.py`'s central action dispatch (every top-level menu action: games, chat, boards, files, echo, pm, ...) plus finer detail from `games.py` (which door) and `mrc_chat.py` (which room) — both the terminal Who's Online command and the web `/who/` page benefit, along with the sysop's NodeSpy panel.

**New per-session activity log with a real drill-down.** The caller log now has a "View Activity" link per session, showing a full chronological timeline — login, menu actions, doors played/exited, MRC chat sessions with duration, logout — built on the existing (but nearly unused) `UserActivity` audit table rather than a new system. Also fixed a bug found along the way: `CallerLog.duration_seconds` was declared on the model and shown in two admin templates but never actually written anywhere — every row showed 0s; both web and terminal sessions now record real duration on logout.

**Echomail admin logging got substantially more detail**, driven by real needs found going through the hub over a weekend: poll logs are now filterable by downstream node, not just network; the AreaFix log gained a from-address (node) filter; and node detail pages gained a full File Area Subscriptions card — view what file areas a node is subscribed to and add/remove them, mirroring the existing message-area subscription UI, which didn't exist for file areas at all before this.

**Calendar**: a sysop can now delete past events from the main calendar view, not just upcoming ones — the delete button simply never rendered for the "Recent past events" list.

**Message boards**: added a "Recent Activity" sort option (web `?sort=activity`, terminal `A` hotkey) alongside the existing sysop-configured manual order, so recently-active boards are easy to find instead of requiring a scan of every category.

## v1.0.21 — Critical fix: unbounded memory/CPU leak in the terminal service; PETSCII ANSI color translation (August 2026)

**Critical live fix: `anetbbs.service` (telnet/SSH/rlogin/PETSCII/FTP)
leaked memory and CPU without bound** — observed growing to 19.8GB RAM
and 99.7% CPU after ~7 hours uptime with only a couple of concurrent
sessions, causing severe lag and dropped MRC chat connections. Root
cause: `anetbbs/features/bbs_ui.py`'s `_app()` helper built a brand-new
Flask app and registered a brand-new SQLAlchemy engine/connection pool
on *every single call*, never disposed — and `anetbbs/core/session.py`'s
sysop-kick watchdog calls it every 5 seconds for the entire lifetime of
every logged-in session (one of ~150 call sites across that module).
Over hours, with multiple concurrent sessions, that's tens of thousands
of leaked engines. Same root shape as a BinkP per-connection database
leak fixed earlier in this project's history — that fix was never
generalized to this helper. Fixed by caching the Flask app instead of
rebuilding it per call: reusing one shared app across many
`app_context()` pushes is the normal, correct Flask usage pattern (it's
exactly what the web/gunicorn process already does for every concurrent
web request) — building a fresh one on every call was the actual
anomaly. Found via a live user report ("I keep getting disconnected
from MRC" plus general terminal lag) traced in real time through
`systemctl status`/`journalctl` output showing RAM climbing while the
report was being investigated; hotfixed directly to the live server
ahead of this packaged release given the severity.

**PETSCII (Commodore 64/128) sessions now get real translated colors
instead of having ANSI color codes stripped outright.**
`anetbbs/features/petscii_codec.py` gained `ansi_to_petscii()`,
translating ANSI SGR color codes into real C64 color control bytes —
verified against Synchronet's own open-source PETSCII terminal
implementation (`src/sbbs3/petscii_term.cpp`) rather than invented from
scratch; every color byte matches theirs exactly. Replicates the same
reverse-video trick Synchronet uses for combined foreground+background
colors, since C64 text mode has no independent per-character background
color (only one foreground color per cell plus a whole-cell reverse
flag). Non-color ANSI sequences (cursor moves, erase, etc.) are still
dropped, same as before this change — PETSCII still can't honor
arbitrary cursor addressing from ANSI content.

**Audited the rest of the codebase for the same leak shape and fixed
three more call sites that copy-pasted it**, in
`anetbbs/games/door_runner.py` (`_write_msgbase_ini_override()`,
`_cleanup_session_safe()`, `play_door_game_telnet()` — the latter two
hit on every door game launch and exit) and
`anetbbs/features/games.py` (`show_door_menu()` and its game-launch
path). Unlike `bbs_ui.py`, these callers' own tests rely on getting a
genuinely fresh Flask app per call (to point `SQLALCHEMY_DATABASE_URI`
at a different temp DB per test case), so a shared-cached-app fix
wasn't an option here — instead added
`anetbbs/features/db_scope.py::transient_app_context()`, a small
context manager that disposes the fresh app's SQLAlchemy engine on
exit, modeled on `anetbbs/echomail/binkp_server.py`'s existing
`_new_app()`/`_dispose_app_engine()` pattern (which already handled
this correctly and was left untouched).

## v1.0.20 — anetbbs-cfg: standalone terminal admin tool (August 2026)

**New: `anetbbs-cfg`, a full-screen curses terminal admin tool** in the
spirit of Synchronet's `SCFG` / Mystic's `mystic -cfg` — a standalone
console command, independent of the web admin and of whether the
network services are even running. Run it with `python -m anetbbs.cfg`
from a checkout, or `anetbbs-cfg` once installed; it uses the same
`create_app()`/database as the web and BBS processes, so changes show up
immediately everywhere.

First version shipped 5 sections (Boards, Echomail Networks/Areas, File
Areas, Users & Security, System Settings); **expanded to 16 total
sections for near-full web-admin parity**, in priority order:

- **Boards & Message Areas** — add/edit/delete/reorder, access levels
- **Echomail Networks & Areas** — pick a network, drill into its echo
  areas; BinkP host/port/passwords, AreaFix password, poll interval
- **Echomail Hub** — AreaFix log, poll log, QWK node request approve/
  deny (mirrors the web admin's exact packet-id validation + random-
  password credential generation, not a loose reimplementation)
- **File Areas** — tag, storage path, upload permission, access levels
- **File Bulletins** — metadata (title/order/active/access) for files
  dropped into FILE_BULLETINS_DIR, auto-synced from disk on view
- **Users & Security** — search/edit users, one-time password reset, IP
  bans, word filters, login auto-ban thresholds, registration attempt log
- **Games** — door games (full field set: DOS/DOSBox/dosemu, Mystic,
  Synchronet, rlogin, telnet, web), categories, active session monitor
  with disconnect/clear-stale
- **Image Galleries** — add/edit/remove gallery collections (JSON-config
  backed, same store the web admin uses)
- **BBS Menus** / **PETSCII Menus** — two-level menu/item editors for
  the telnet/SSH/rlogin and C64/128 terminal menu trees
- **Scheduled Events** — cron-style task config, JSON schedule/params
  validated on save, [R]un Now
- **Graffiti Wall** — post moderation (delete/restore/clear-all)
- **Login Modules** — logon/logoff action config (wall, ANSI screen,
  file bulletins, shell command, native/Python doors)
- **Last Callers** — read-only login log
- **Backups** — browse/delete `update.sh`'s pre-update snapshots
- **System / Network Settings** — a grouped `.env` editor (server ports,
  application settings, logging, BinkP, files/FTP, games, echomail,
  NUV), preserving comments and untouched keys on save

Advanced/rarely-touched fields and a few genuinely risky operations stay
web-admin-only, flagged in the tool itself rather than silently missing:
ANSI board/menu banner screens, BinkP TLS/CRAM-MD5/packet password,
file-area network reassignment, IP whitelist, and — deliberately —
backup **restore** (goes through a privileged sudoers-gated helper
script and can overwrite a live `.env`/database; browsing and deleting
old backups is still available here) and InterBBS Wall/Last-Callers
sharing settings (each is a combined `.env` write + echomail-area
provisioning step in one web route).

**Fixed during Pi3 testing: launching `anetbbs-cfg` on a live install
started a second full copy of the entire BBS background service
stack** (echomail poller, RSS poller, MSP/SYSTAT listeners, the ANetBBS
directory refresher, the metrics sampler, the scheduled-events runner)
alongside the already-running `anetbbs-web` process — double-polling
echomail, double-firing scheduled events, extra CPU/network contention
on top of the real service — just to open a local config screen.
`create_app()` only ever gated these behind `TESTING`; extended the
existing `ANETBBS_SCHEMA_MIGRATE_ONLY` one-shot-CLI flag (already used
by `update.sh`'s schema-migration step) to also skip all of them.

**Then found the real cause of `anetbbs-cfg` still taking ~10 seconds
to start on a Pi3, plus the eventlet deprecation warning and an
exit-time `RuntimeError: greenlet is being finalized` crash report**:
profiling showed `create_app()` — built for the full web server — pulls
in eventlet (+ monkey-patches stdlib socket/threading/ssl), flask-
socketio, and flask-migrate, then registers **76 web blueprints** and
compiles their werkzeug URL-routing tables, none of which a local
config screen needs. `anetbbs-cfg` now uses a new, much smaller
`anetbbs.cfg.db_bootstrap.create_minimal_app()` instead — a bare Flask
app with just `db` bound to it, skipping web_app.py (and eventlet)
entirely. Cuts measured startup from ~3.6s to ~1.1s on a dev machine;
proportionally larger on a Pi3. Since eventlet is never imported at
all now, both the deprecation warning and the eventlet/greenlet
shutdown crash are structurally gone, not suppressed.

Built on a small reusable curses widget layer (`anetbbs/cfg/ui.py`) with
zero new dependencies (stdlib `curses` only) — a scrollable list editor,
a field-driven form (turns a set of model columns into a screen with no
per-section layout code), and confirm/message modals. The `.env` parser
round-trips a file byte-for-byte on a no-op edit and only ever rewrites
the keys actually changed.

## v1.0.19 — Web UI performance pass: message rendering, boards, echomail, wiki, file areas (August 2026)

**The trigger: a single echomail message with a large ANSI-art body was taking 30+ seconds to load.** Root cause was an O(n²) bug in `reflow_hard_wrapped_body()` (the code that rejoins hard-wrapped FTN message lines) — for a long run of qualifying lines with no blank-line/art/list breaks, it folded the whole run into one ever-growing string and then re-scanned that *entire* string on every single line join, twice over (once for a trailing-word regex, once for an art-detection regex). Confirmed 32.7s on a synthetic body shaped like the real report; bounding both re-scans to a small fixed window instead of the whole string dropped that to 0.23s — about 140x faster, with all existing tests still passing.

**That led to a broader pass across the web UI** looking for the same class of bug and other real request-path cost:

- The "Toggle Markdown view" button on every message-read page (echomail/netmail/boards/PM) used to render the *entire* body through python-markdown + bleach unconditionally into a hidden div on every page load, even though almost nobody ever opens it — now deferred to a small on-demand endpoint that only renders on first click.
- Wiki page rendering had the identical O(n²) shape in its own placeholder-restore step (fenced/inline-code protection) — 3.13s → 0.02s on a comparable synthetic page.
- `_linkify()`'s URL-substitution loop re-scanned the whole rendered output once per matched link — rewritten as a single pass; a 3,200-link body now renders in a fraction of the time.
- The public message-board index ran 3 separate count queries *per board* (unread/post/reply) — hit by every visitor, including anonymous ones — collapsed to a small, fixed number of grouped queries regardless of board count.
- The echomail network-chooser page reloaded the user's entire read-status history from scratch once *per network* shown — now one indexed join query for the whole page.
- Viewing a board thread issued one DB query per reply in the tree — now one query per tree depth, so a thread with hundreds of replies at one depth costs 2 queries instead of hundreds.
- The file-areas index page ran a full TIC-DB-query + archive-extraction scan per area just to show a count and total size — replaced with a lightweight directory scan that skips all the per-file description work the index page never needed.
- The wiki's "Wanted pages" / "Orphaned pages" utility pages re-scanned every page's full body on every single visit — now cached (and kept in sync) whenever a page is saved, with pre-existing rows self-healing on first view.

Also fixed a long-standing drift found along the way: `anetbbs/__init__.py`'s `__version__`, `setup.py`'s `version=`, and `FILE_ID.DIZ` had been stuck at `1.0.9` since that release — `VERSION`, `RELEASE.md`, `README.md`, and this changelog were correctly bumped every release since, but those three files were missed for 9 releases running. Back in sync as of this one.

## v1.0.18 — AFK warning + matrix-rain screensaver; MRC wide-terminal sizing fix (August 2026)

**AFK warning + screensaver for the terminal client.** New `AFK_WARNING_SECONDS` setting (`.env`, default `0` = off), mirroring a real Mystic Pascal AFK script used as a reference. After that many seconds of no keystrokes at any menu prompt, the caller sees a live countdown warning ("You've been idle a while..."); if nobody responds, a generated matrix-rain screensaver takes over the screen. A keystroke at either stage cancels/dismisses it — consumed, not passed through as a real menu selection — and returns to exactly where the caller was (prompt redrawn, plus any already-typed partial line for `read_line`). If the sysop also has `IDLE_TIMEOUT_SECONDS` set and nobody ever comes back, the existing hard idle-disconnect still fires afterward, unchanged.

Scoped deliberately narrow: only `read_key()`/`read_line()`/`read_key_arrow()` (the actual menu-navigation primitives) can trigger this. `read_raw()` is also called directly by several other features (door games' own poll loops, IRC/telnet bridges, the ANSI editor, dialout) with their own timeout/retry semantics and broad exception handlers that would have silently misinterpreted an AFK interruption as "the game/door ended" rather than "resume where you were" — a real risk found auditing every `read_raw()` call site before wiring this up. Those are completely unaffected; only the three intended entry points opt in via a new `allow_afk` parameter.

`AFK_WARNING_SECONDS` is also now a real Admin → Settings field, right alongside its sibling `IDLE_TIMEOUT_SECONDS` — no SSH/`.env` hand-editing needed. Both are read the same way (a direct per-session environment read, not routed through Flask's live-reloadable config) so a service restart is still needed after changing either one, same as `IDLE_TIMEOUT_SECONDS` already required.

Real fix from the first live test: dismissing the screensaver showed "Welcome back!" and a bare `Choice:` prompt with no menu — the caller had to press another key before the actual menu reappeared. `read_key()` only had the trailing prompt text to redraw with; the real menu content had been drawn by the caller beforehand and the screensaver's own screen-clear wiped it. Fixed with a new optional `on_afk_redraw` hook — `menu_engine.py`'s central menu loop (used for most of the BBS's screens) now passes its own full redraw routine, so one keystroke both wakes the session and redraws the menu it's serving.

**MRC wide-terminal sizing.** The Mystic MRC screen recreation always rendered the 80-column layout regardless of actual detected terminal size — `load_theme_layout()` always supported loading wider bundled `.ini` variants (`132x36`, `160x59`, etc.), it just was never wired up. New `best_fit_mode()` picks the largest variant that fits the caller's real terminal size (e.g. a 132x37 terminal now gets the `132x36` layout, with the nick-list sidebar, instead of silently falling back to the 80-col default).

## v1.0.17 — Doc fixes: door_mystic_mps still described the disproven -x flag (August 2026)

A full audit of everything added since GA turned up one real doc bug: `docs/14-door-games.md` and `docs/17-development.md` still described `door_mystic_mps` launching via `mystic -x` and never mentioned the mandatory `-u`/`-p` credentials — stale ever since the actual code was fixed to use the real flag (`-y<script>`; Mystic has no anonymous/no-login mode for scripts at all). Both docs now match what the code has actually done for a while. No code changes.

## v1.0.16 — Mystic MRC themes: full Mystic-style chat screen in the terminal (August 2026)

Added support for a set of MRC chat themes inspired by StackFault's (The Bottomless Abyss / Phenom Productions) Mystic BBS MRC client, plus an optional backend to run that real client directly. Full credit to StackFault for the original client and its five bundled themes — see `docs/27-mrc-chat.md`'s Credit section and `mrc/mystic_client/vendor/PROVENANCE.md`.

- Five new `/set palette` options (terminal) and matching web theme choices — `original`, `minimal`, `bitchx`, `2leet4u`, `least`. The terminal recreates the real Mystic screen layout (border art, room/topic/nick-list/latency/buffer/input positions, all sourced from the vendored theme files) rather than just swapping colors. Palette choice now persists per-handle across reconnects (default: `original`).
- Real round-trip MRC latency shown in both terminal and web clients, replacing the old local-loopback ping/pong number.
- Room topic now shows immediately on joining a room instead of a delayed, inconsistent pop-up.
- New `mrc_backend: "mystic"` option (default remains `native`) runs the real vendored `mrc_client.py` client as a subprocess against a synthetic Mystic directory ANetBBS builds automatically — no real Mystic install or account needed.
- `door_mystic_mps` (Mystic Pascal door scripts) gained ARM64 install support and admin-form fixes for running standalone `.mps`/`.mpx` scripts with real credentials.

## v1.0.13 — LORD (and every dorkit.js door) fixed after "sits stale, never loads" (August 2026)

**LORD — Legend of the Red Dragon — stopped loading entirely: the intro screen never appeared and the door looked completely frozen.** Root cause: `Queue.prototype.poll()` in the Node.js compat shim never flushed buffered terminal output before its wait loop, unlike every other blocking-read call site in the shim. LORD's whole "draw a screen, then wait for a keypress" flow runs through `dorkit.js`'s `waitkey()` → `poll()` — not the code path that was already covered — so the intro art and every prompt sat buffered indefinitely while the door correctly polled for input in the background the whole time, with the player staring at a blank screen with no idea a key was expected. This affects every door built on the shared `dorkit.js` library, not just LORD. Confirmed fixed against the real vendored door end-to-end.

Also this round:
- Door menu `sort_order` is now truly flat/global across the whole menu (terminal and web), not just within each game's own category. Categories used to always render grouped together in their own separate `sort_order`, so a sysop numbering every door 1-N as one flat list (the natural way to think about it) could add a new door with a "should be last" number and see it land in the middle instead, if its category happened to sort earlier. Category headers/sections now fall wherever the category naturally changes while walking that flat order.
- Minesweeper's title bar rendered a garbled `←5C` before the real title text. `console.right`/`left`/`up`/`down` (and `cursor_right`/`left`/`up`/`down`) were string-concatenating a raw fractional cursor-move count straight into the ANSI escape sequence — Minesweeper's title-bar centering math produces a non-integer for odd-width text, and a fractional CSI parameter isn't legal, so terminals abort the sequence mid-parse and print the tail literally. Now rounds before it hits the wire.
- The door-menu submenu screen (introduced in v1.0.12) now supports the same file-based ANSI art override as the top-level Door Games list — drop `door_games_<category-slug>.ans` into `data/text/menus/` to replace the generated layout for that category's second-level menu. See the slot-names reference on [`04-ansi-screens`](04-ansi-screens.md) for the full naming convention.

## v1.0.12 — Door menu sections (drill-down categories) (August 2026)

A game category can now be marked as a **submenu section** (Admin → Games → Categories → edit a category → "Show as a submenu section") instead of always listing its games inline — useful once a category has enough doors to run off the bottom of a real terminal screen. A section shows as one selectable line in both the terminal and web door menus; picking it opens a second screen listing just that category's games. Off by default — existing categories/installs render exactly as before until a sysop opts one in. (PETSCII's Games menu intentionally never listed real doors at all, so there's nothing to change there.)

Also fixed along the way:
- `console.charset` was missing from the Node.js compat shim's `console` object, crashing any door that reads it via the real vendored `modopts.js` (surfaced running Minesweeper) — now returns `"CP437"`, matching ANetBBS's encoding throughout.
- The InterBBS Score-Sharing Area dropdown (Admin → Games → edit a `door_synchronet` game) is now grouped by network (`<optgroup>` per network) instead of one flat alphabetical list — DOVE-Net's areas no longer get buried in a large FidoNet arealist.
- Adding a game whose auto-filled slug collided with an existing one (e.g. typing "Minesweeper" when the built-in browser minigame already owns slug `minesweeper`) crashed with a raw 500 instead of a friendly "slug already in use" message.

## v1.0.11 — Minesweeper InterBBS DOVE-Net score sharing (real MsgBase support) (August 2026)

Synchronet's own official Minesweeper door (bundled in v1.0.9) has a real, built-in feature to share game wins across BBSes via Synchronet's `MsgBase` message-base API — previously unimplemented in the Node.js compat shim (any door calling `new MsgBase(...)` would `ReferenceError`). Now real:

- New per-game admin setting, **"InterBBS Score-Sharing Area"** (Admin → Games → edit Minesweeper) — pick any real configured echo area, e.g. DOVE-Net's "Synchronet Data" conference (2013), to enable score sharing. Leave unset and the feature stays off, same as before.
- A win posts a JSON-encoded report to that area, and other BBSes' win reports read back the same way and merge into the door's own winners list — real `MsgBase` `open`/`save_msg`/`get_index`/`get_msg_header`/`get_msg_body` calls, backed by a new Python bridge (`msgbase_bridge.py`) that reaches ANetBBS's actual echomail data (`EchoArea`/`EchomailMessage`), not a stub.
- Uses the door's own documented `ctrl/modopts.ini` config path (`[minesweeper]` → `sub = <area-tag>`), auto-written before every launch — no changes needed to the door itself.

## v1.0.10 — File Bulletins: configurable .txt/.ans bulletin viewer (August 2026)

A new logon/logoff-style module for file-based bulletins — distinct from the existing DB-authored Bulletins feature. Drop `.txt`, `.asc`, or `.ans` files into `data/text/bulletins/` and they're auto-registered (inactive until enabled). Sysops manage them from Admin → Bulletins → Files: set a title, sort order, and minimum access level, and toggle visibility per file. Users browse a lightbar list and read through the same CP437/ANSI-aware ANView pipeline used elsewhere in the BBS — real file bytes, not DB text, so CP437/ANSI decoding is correct for genuine art bulletins (the kind door games often drop for scores/news). Wired into the LoginModule system as a new `file_bulletin` module type, attachable to logon/logoff sequences like any other module.

## v1.0.9 — Synchronet door game support (17 games tested) + MRC ping/latency display (August 2026)

ANetBBS's Node.js compat shim (`synchronet_compat.py`) can now run real, unmodified Synchronet `.js` door games, including ones using Synchronet's real JSON-RPC "JSON DB" protocol (port 10088) for shared, cross-BBS game state and scoreboards. Confirmed working end-to-end against real live JSON-RPC servers (including real cross-BBS data — existing scores, levels, and player history from other real BBSes already using these games):

- **Chicken Delivery** — real-time delivery arcade
- **Bubble Boggle** — word-search puzzle
- **Synchronetris** — real-time multiplayer Tetris-style
- **Jeopardized** — trivia game show, live rankings
- **Gooble Gooble** — real-time Pac-Man-style chase
- **Synkroban** — Sokoban warehouse puzzle
- **Star Trek** — real-time space combat arcade
- **Fat Fish** — fishing simulation
- **Dice Warz ][** — territory-conquest strategy (Risk-like)
- **Maze Race** — real-time multiplayer maze racing
- **Thirstyville** — café-owner economic simulation
- **Good Time Trivia** — trivia with multiple categories
- **Lemons** — "Lemmings"-style puzzle
- **Star Stocks** — galactic investment strategy
- **DrugLord** — "Dope Wars"-style economic sim
- **Uber Blox** — block-clearing puzzle
- **Minesweeper** — Synchronet's own official Minesweeper (by Digital Man), classic minefield-clearing puzzle with personal-best tracking — the one door in this list that doesn't use JSON-RPC

These games are **not bundled** in the release — they're real, free, open-source software from their own original authors, not ANetBBS's to redistribute. See [`docs/26-synchronet-json-rpc-doors.md`](26-synchronet-json-rpc-doors.md) for download links and setup instructions for each one.

**MRC**: The terminal client's status bar now shows real ping/latency instead of a clock (per-message timestamps already show the time on every line, so the status-bar clock was redundant). Turned out the latency widget already existed in the code but was silently broken — a wire-protocol field-name mismatch meant it never received a valid round-trip time, so only the clock ever showed. Fixed the mismatch and removed the now-redundant clock. The web UI now shows the same live latency figure next to the room topic in its status bar (previously only in the sidebar, which still also shows it).

## v1.0.8 — Poll log dedup guard could block a network's polls forever (August 2026)

Found live, right after the public release announcement: DOVE-Net (a QWK network) had simply stopped appearing in echomail poll activity, with no error anywhere — just silence for over a day.

Root cause: `_do_poll()`'s concurrent-poll dedup guard (`anetbbs/echomail/poller.py`, added in an earlier audit to stop a sysop's manual "Poll Now" from racing the scheduled poller's own tick for the same network) treats any `EchomailPollLog` row still at `status='running'` as proof a poll is genuinely in progress, and skips starting a new one. That's correct for a poll that's actually still running — but a poll interrupted mid-flight (a service restart landing while a session was still open, which is exactly what happens during any `update.sh` run) leaves its row stuck at `'running'` forever, since no exit path ever gets a chance to run and flip it. Every subsequent poll attempt for that network then silently self-skips, permanently, with nothing logged anywhere a sysop would think to look — confirmed live: DOVE-Net's last poll log row was `status='running'`, `started_at` over a day in the past, and nothing after it at all.

Fixed: a `'running'` row older than 30 minutes (`_STALE_RUNNING_POLL_MINUTES`) is now treated as abandoned rather than as a lock — it's flipped to `'error'` with a note explaining why, and the new poll proceeds normally instead of skipping forever. A genuinely recent `'running'` row still blocks a second concurrent attempt exactly as before. 2 new tests (stale-row recovery, and a sanity check that a fresh row still blocks normally) alongside the 3 existing dedup-guard tests, all passing.

This is the kind of bug an automated update can trigger on any network, not just QWK — any BinkP network poll interrupted by a service restart mid-session would hit the same silent-forever-skip. Sysops on `v1.0.6`/`v1.0.7` whose polling has quietly gone silent for a network should check Admin → Echomail → Poll Log for an old `'running'` row for that network; the fix here is automatic once updated, no manual DB edit needed.

## v1.0.7 — MRC bridge reconnect storm against a live hub (August 2026)

Found testing a fresh install on an otherwise-idle VM: the web MRC client showed "MRC upstream disconnected (reconnecting…)" in an endless loop. The bridge's own log showed why — a real TCP-level connection reset from the upstream hub, immediately after every single connect attempt, at a flat ~1-second retry cadence with no growing delay between attempts. A one-off manual TLS probe from the same machine got reset the exact same way, consistent with the hub's own flood/abuse protection having flagged the source IP in response to the retry storm itself.

Root cause: `MRCConnection._reconnect_loop()` (`mrc/bridge/main.py`) only grew its exponential backoff when the initial `connect()` call failed outright (a TCP/TLS-level error). But the actual failure mode here was different — `connect()` completes the TCP/TLS handshake, sends the handshake packet, and returns success immediately; the hub's reset is only noticed moments later by a separate, concurrently-running receive loop, which has no say in the backoff decision at all. Every such cycle reset the backoff delay straight back to its floor, so a hub that starts rejecting connections shortly after they're established got hammered at a constant rate forever instead of backed away from — turning one bad connection into a self-perpetuating one.

Fixed: a connection now has to stay up for a configurable minimum "stable" duration (`mrc_reconnect_stable_seconds`, default 10s) before the backoff resets. A connection that drops before then is treated as a failed cycle — same real delay-and-grow treatment as an outright failed `connect()` call — instead of silently falling through to the flat per-second retry. 2 new tests, confirmed to fail against the old code (zero backoff growth across five simulated fast-flap cycles) and pass against the fix.

**A second, more serious bug turned up once the backoff fix let the real rejection reason surface**: the hub was actively refusing every connection with an explicit `OLDVERSION` packet — `"our advertised version (ANETBBS/Linux.x86_64/v1.0.6) is too old ... hub wants: 1.2.9"`. Traced back through `docs/CHANGELOG-beta.md`: an earlier pre-release audit found `platform_info`'s version component hardcoded to a stale, disconnected `"1.3.7"` in three separate places and "fixed" it by deriving it from ANetBBS's own `VERSION` file instead, on the assumption the old value was meaningless drift. It wasn't — that field identifies MRC client/protocol compatibility to the hub in the hub's *own* numbering scheme, unrelated to ANetBBS's `v1.0.x` release series. Every fresh install from that point on was guaranteed to fail this check, since ANetBBS's version has nothing to do with whatever floor the hub currently enforces — and because `mrc/bridge/config.json` is deliberately never regenerated on an existing install, this was silent on already-running installs and only surfaced on a fresh one.

Fixed by decoupling `platform_info` from `BBS_VERSION`/`NEW_VERSION` entirely in both `install.sh` and `update.sh`, using a fixed, independent value (`1.3.9`, matching the real reference client's own version — comfortably above the hub's observed-live floor of `1.2.9`) via a new `MRC_CLIENT_COMPAT_VERSION` constant. Also fixed the shipped `mrc/bridge/config.example.json`'s placeholder, which previously read `"VERSION-HERE"` — an open invitation to fill in ANetBBS's own version, exactly the wrong instinct. 5 new tests extracting and running the real generation lines from both shell scripts in actual bash, confirming neither can leak the host's own release version into the field.

Also updated four docs files' install-command examples from `v1.0.6` to `v1.0.7` (`README.md`, `docs/01-installing.md`, `docs/INSTALL-PI.md`, `docs/preinstall-tutorial.html`) — same drift the previous release's docs sweep addressed, now current again.

**Note for any install whose `mrc/bridge/config.json` was generated between the original version-unification audit and this fix**: this source-code fix only changes what *new* config.json files get generated — an existing one is never touched by `update.sh`. If web MRC chat isn't connecting and the bridge log shows an `OLDVERSION` rejection, manually edit `platform_info` in that install's `mrc/bridge/config.json` to end in `1.3.9` (or whatever the hub currently requires) and restart `anetbbs-mrc-bridge`.

## v1.0.6 — Pre-release docs sweep: stale install-command versions (August 2026)

A final documentation pass ahead of the public release announcement, checking for exactly the kind of drift a fast string of patch releases (v1.0.1 through v1.0.5, all in the same week) tends to leave behind: install/update instructions still quoting an old tarball filename.

Found and fixed in four files: `README.md`'s two "Quick install" blocks, `docs/01-installing.md`'s Fresh Install section, `docs/INSTALL-PI.md`'s install and update sections, and `docs/preinstall-tutorial.html`'s walkthrough — all still hardcoded `ANetBBS-v1.0.0.tar.gz`/`cd ANetBBS-v1.0.0`, five patch releases stale. The most consequential of the four: `docs/INSTALL-PI.md`'s "Updating ANetBBS on Pi" section built its `wget` URL from `github.com/anetonline/ANetBBS/releases/latest/download/ANetBBS-v1.0.0.tar.gz` — GitHub's "latest" release alias resolves to whatever the current release actually is, but the literal asset filename in that URL has to match an asset that exists in it. With the latest release now shipping `ANetBBS-v1.0.5.tar.gz`, that link would 404 for any Pi user following the doc verbatim, right as the public announcement was about to send more people to it than usual.

Swept everything else that could plausibly carry a stale version claim in the same pass and found it already clean: the in-BBS wiki (`anetbbs/wiki/seed.py`) has no duplicated install instructions and no "current version" claims of its own; `banner.ans`/`banner.utf8.ans` and the welcome/goodbye ANSI screens contain no version text at all (or already use the existing `@VERSION@` template substitution); the main web templates already read the version dynamically rather than hardcoding it; and the various "as of v1.0b2.NNN" mentions scattered through the rest of the docs are legitimate historical notes about when a specific feature shipped, not claims about the current release — left alone on purpose.

**A real bug also caught in this window, before deploy.** A live TIC delivery (`tqwinfo.zip`, a legitimate file-echo distribution) sat unfiled for hours despite arriving cleanly and passing CRC. Root cause: `process_tic()` (`anetbbs/echomail/tic.py`) falls back to a default storage path whenever a `FileArea` doesn't have one explicitly configured — but that default was hardcoded to `/var/lib/anetbbs/file_areas/<TAG>`, a location the BBS service (running as an unprivileged user in every real install) has no permission to create. Every retry failed with a permission error one directory level deeper than the last, only ever recovering if someone manually built the path by hand as root — not something that happens unattended. This would hit any file area with no storage path set, including ones auto-created on the fly from an unrecognized TIC area tag, so it wasn't a one-off. Fixed: the default now lives under `{DATA_DIR}/file_areas/<TAG>`, the same convention every other on-disk default in the app already follows (uploads, avatars, echomail). Also updated the two admin-form placeholder examples that suggested the broken `/var/lib/anetbbs` path by example. 1 new test (`test_unset_storage_path_defaults_under_data_dir_not_var_lib`), confirming an area with no storage path files successfully with zero manual intervention.

Folded into the same v1.0.6 rather than a separate release, since it was caught before the docs-only build was deployed — same pattern as v1.0.5's `find_aka_for_network` fix landing before its own first deploy.

## v1.0.5 — MRC protocol audit: message-length and color bugs (August 2026)

A sysop-requested audit of ANetBBS's MRC chat implementation (`anetbbs/features/mrc_chat.py` terminal client, `anetbbs/templates/mrc/index.html`/`static/mrc/client.js` web client, and the standalone bridge `mrc/bridge/main.py`) against the published MRC protocol documentation, prompted by two real reports: room-chat messages losing their color partway through a long message, and not being able to type/send anywhere close to the documented 140-character limit.

**Color lost on split messages.** A room-chat line long enough to need splitting into multiple wire-safe chunks (`_split_for_wire()`) only had the sender's active color pipe-code at the very start of the pre-split string. Each chunk is sent as its own fully independent `send_message` call — a separate MRC packet on the wire, not a client-side word-wrap of one received message — so only the first chunk ever carried the color; every chunk after it arrived with none and rendered in whatever default/leftover color happened to be active on each recipient's own client. Fixed by giving `_split_for_wire()` a `repeat_prefix` parameter that gets budgeted into the per-chunk cap and re-applied to every chunk, not just the first, and updating the room-chat call site to use it instead of pre-concatenating the color onto the whole string before splitting.

**`/me` and `/broadcast` silently truncated.** Both commands budgeted their outgoing text against the bare 140-char hub limit with zero reservation for the wrapper the bridge adds before transmission: `/me` gets wrapped in a fixed-color `"|15* |13{nick} ...|07"` (not the user's own style), and `/broadcast` gets the literal `"BROADCAST "` prefixed onto Field 7 verbatim. Anything within that wrapper's length of the 140-char limit had its tail silently cut off server-side (`_truncate_wire_message()`) with no warning — in both the terminal and web clients — the exact class of bug `handle_overhead`/`dm_overhead` already existed to prevent for plain chat and DMs, just never extended to these two. Fixed by having the bridge compute and push a new `action_overhead` figure on join (same established pattern as the other two), consumed by a new `_action_wire_cap()` in the terminal client and `_actionTypedLimit()` in the web client; `/broadcast`'s fixed literal-prefix overhead needed no bridge round-trip, just a local constant matching the bridge's own string. The terminal's status-bar remaining-character counter for `/me` was also silently assuming zero overhead (showing more room than truly existed) — same fix closes that too.

**`USERNICK:` parsing bug**, found auditing the wire format directly against the spec rather than inferring it from behavior: the real packet carries exactly ONE nick value (`SERVER~~~CLIENT~~~USERNICK:nick~`), not an "old new" pair. The terminal client's handler split on whitespace expecting two tokens; a single-token value always produced only one element, so the code's "new nick" half was permanently empty while the "old nick" half (actually just the one real value) got unconditionally discarded from the local known-users roster every time this fired, never restored — a slow leak silently shrinking tab-completion and mention-highlighting coverage the longer a session ran. Fixed by parsing it as the single value it actually is and adding it to the roster, with no erroneous discard.

19 new tests (`test_mrc_terminal_wire_overhead_and_color.py`, `test_mrc_bridge_action_overhead.py`) covering the color carryover, the `/me`/`/broadcast` overhead accounting end-to-end through the real call sites, the status-bar counter, and the `USERNICK:` parsing fix.

**A separate, unrelated bug also caught in this release.** Found live while verifying v1.0.4's "reply via arrival network" fix actually worked end to end: the reply's own From address turned out wrong. Root cause: `find_aka_for_network()` (`anetbbs/echomail/routing.py`) picks the `UserAka` whose zone matches the network being sent through — correct when there's a match, but when there wasn't one, it fell back to the sysop's "primary" AKA (or just the first one on file) rather than giving up. Both real callers (`netmail.py`'s `compose()`, `telegram.py`'s `send()`) already have their own correct fallback for exactly this situation — `aka.address if aka else network.our_address` — but it never got a chance to run, since this function always returned *something* non-`None` as long as the user had any AKA configured at all, confidently wrong or not.

Confirmed live: a reply through a real, correctly-configured zone-1 Fidonet network went out From the sysop's zone-1200 AKA (configured for an entirely different, unrelated network, and happened to be marked "primary") instead of that Fidonet network's own `our_address`. The receiving peer's own upstream relay rejected the origin address as unroutable and explicitly warned against replying to it again — a real risk to nodelist standing, not just a cosmetic header mismatch. Fixed by returning `None` on no zone match (same as the pre-existing no-AKAs-at-all case) instead of guessing, letting the already-correct, already-tested fallback in both callers finally do its job. 6 new tests (`test_find_aka_for_network_zone_mismatch.py`).

## v1.0.4 — Reply to crash-delivered netmail with no configured network (August 2026)

Direct follow-up to v1.0.3: a sysop received real crashmail from an address covered by no configured `EchomailNetwork` (exactly the case v1.0.3 made ANetBBS newly compliant to accept), then tried to reply and hit "No active FTN network covers zone of ..." — `find_network_for_address()` (`anetbbs/echomail/routing.py`) requires a same-zone configured network to route outbound netmail through, which is correct for ordinary hub-routed mail but wrong here: there's no hub in this relationship at all. The sender crash-delivered straight to the BBS by dialing in directly; the only correct reply is to crash-deliver straight back, dialing them.

**Inbound side.** `NetmailMessage` gained an `origin_ip` column. `binkp_server.py`'s `_import_pkt_payload()` now accepts an `origin_ip` parameter and stores it on any netmail imported with `network_id=None` (the anonymous-crashmail case) — the real socket IP the peer connected from, threaded through from `_handle_connection()`'s own `peer` tuple via closure. Left `None` for every other case (known upstream hub, known downstream node), since those already have a real `hub_address`/`ftn_address` to route a reply through and don't need this.

**Outbound side.** `anetbbs/web/netmail.py`'s `compose()` route detects a reply to netmail with `network_id is None` and `origin_ip` set, and takes a different path entirely: skips `find_network_for_address()`, forces the destination address to the parent message's own `from_address`/`from_name` (never trusts the posted form fields for this — the only thing that can ever change where a direct-dial reply actually gets sent is the parent's own DB-stored `origin_ip`, which a request body can't influence), and queues the new `NetmailMessage` with `network_id=None` and `origin_ip` copied from the parent. A new `send_netmail_direct_now()` in `poller.py` then dials that IP directly on the standard BinkP port (24554 — there's no local nodelist INA/IBN entry to learn a custom one from) with no session password (there's no shared secret with an unlisted peer), fired in a background thread immediately on submit rather than waiting on a scheduled poll that can't exist for an address with no network row to attach one to — matches the existing "Poll Now" admin-button pattern. The compose template shows a banner explaining what's about to happen and renders the To fields read-only for this case.

Explicitly out of scope for this fix (by design, not oversight): echomail from an unlisted peer is still dropped, not accepted, same as v1.0.3 — this only restores netmail deliverability, not open echo distribution. And a peer's own nodelist INA/IBN port, if non-standard, still isn't looked up anywhere — a sysop mentioned a separate BinkD-format hostname list (`Z1BINKD.TXT`) that could seed a future nodelist-based lookup, but confirmed with him this isn't needed for this fix and deliberately left out to keep this change scoped to the actual reported problem.

13 new tests (`test_poller_direct_crash_reply.py`, `test_netmail_direct_crash_reply_compose.py`, plus 2 more in `test_binkp_anonymous_crashmail.py`), and 5 existing test files (`test_binkp_downstream_node_import_network_id.py`, `test_binkp_eob_sent_before_receive.py`, `test_binkp_finish_before_import_ordering.py`, `test_binkp_import_off_event_loop.py`, `test_binkp_node_network_disambiguation.py`) fixed after their mocked `_import_pkt_payload()` signatures didn't accept the new `origin_ip` keyword argument — caught by a full regression sweep before this shipped, not live.

**A second, related bug turned up live testing the first one.** A sysop's actual reply attempt still hit "No active FTN network covers zone", even after the above shipped — but the netmail he was replying to turned out to have a real, non-NULL `network_id`, not the anonymous-crashmail case at all. It had arrived via completely ordinary FTN store-and-forward routing: his own real, active network's hub relayed a netmail originally sent from a different zone than that network's own `our_address` — hubs commonly carry cross-zone traffic via zone gates, and this one had just proven exactly that by delivering the message in the first place. `find_network_for_address()` only matches a network whose *own* `our_address` zone equals the destination's zone — a reasonable test when composing a brand-new message with no prior routing evidence, but the wrong test for a reply, where the network that just delivered the original already demonstrated it can carry traffic for that zone.

Fixed in `compose()`: a reply (a `parent` message exists) with a real `parent.network_id` now routes through that same network directly, skipping the zone-matching gate entirely — falls back to `find_network_for_address()` only for a fresh compose with no parent, or if the parent's network is no longer active (with a clear "no longer active" error in that case, rather than silently falling through). 3 more new tests (`test_netmail_reply_uses_arrival_network.py`).

## v1.0.3 — BinkP crashmail compliance: accept netmail from unlisted addresses (August 2026)

Real report: a sysop forwarded a netmail from a net's nodelist coordinator flagging that ANetBBS's own node was non-compliant with standard FTN nodelist policy, which requires a listed node (not flagged `Hold` or `Pvt`) to accept crashmail from *any* address, not only addresses it has pre-configured as an upstream hub or downstream node. The coordinator's own connectivity test to the node got `Try result: unknown address ...`.

Root cause: `anetbbs/echomail/binkp_server.py`'s inbound BinkP listener matched the connecting peer's claimed AKA against `EchomailNetwork.hub_address` (configured upstream hubs) and `BinkPNode.ftn_address` (configured downstream nodes) only — anything else got `M_ERR unknown address` and an immediate disconnect, with no password check ever attempted (there was nothing to authenticate against). That's correct for echomail (distribution requires real network membership) but wrong for netmail, which FTN policy expects any listed node to accept from anyone.

Fixed by accepting the session for an unrecognized peer instead of rejecting it (`net_id` and `downstream_node_id` both stay `None` — no password is checked, matching how real binkd/ifcico treat unlisted callers, since there is no shared secret to verify with a peer we've never configured). The import path (`_import_pkt_payload()`) now accepts `network_id=None`: netmail imports normally (`NetmailMessage.network_id` is nullable) and, if addressed to a real local user, still resolves and notifies that user exactly as any other netmail would — this is the actual deliverable, since a sysop's own netmail inbox query filters by recipient only, not by network. Echomail in the same packet is logged and dropped rather than imported, since `EchoArea`/`EchomailMessage.network_id` is `NOT NULL` and an unlisted caller has no real subscription to route it against. AreaFix/FileFix netmail from an unrecognized peer still fails closed with "Network not configured" and applies no subscription change — that safeguard (`process_request(network=None, ...)`) already existed from an earlier audit and needed no changes, just confirmed it's reached safely with `network_id=None` instead of raising.

3 new tests (`tests/test_binkp_anonymous_crashmail.py`) cover the import-level netmail/echomail split and the AreaFix fail-closed path at the DB level; 1 existing test in `tests/test_binkp_multi_hub_identity.py` (`test_unknown_address_gets_err_not_ok`, renamed `test_unknown_address_now_accepted_as_anonymous_crashmail`) updated to assert the new `M_OK`/accept outcome instead of the old `M_ERR`/reject one. `tests/test_binkp_server_engine_disposed.py`'s disposal-count assertion needed no change — the per-connection engine still gets disposed exactly twice either way, just via the normal end-of-session `finally` block now instead of an early-return path.

## v1.0.2 — Real bug: a URL inside dense ANSI art corrupted the message layout (August 2026)

Found live: a sysop composed a CP437 ad screen (bordered box, shading bar, a centered `https://` URL inside one row) and posting it in the web UI corrupted the box border and everything at and after that row — the row's intended white padding turned into default-gray blanks with wrong spacing.

Root cause: the URL auto-linkifier (`_linkify()` in `anetbbs/web/render_msg.py`) split the message text into fragments around each matched `https?://` URL and ran the CP437/ANSI grid renderer (`_to_html_vt`/`_run_vt`) independently on each fragment. That renderer always pads a row out to the full 80-column width with default-color blanks when it reaches the end of its input mid-row — it has no way to know the row was artificially cut short by the URL split rather than genuinely ending there. Any row with a URL inside dense box-drawing/shaded art got its layout corrupted this way; plain-colored text or art with no shading characters never triggered the bug (the dispatch to the grid renderer is gated on the presence of solid block/shade glyphs `█▄▀▌▍▎▏░▒▓`, which is why a border-only repro didn't reproduce it during debugging, only the real shading-bar-containing ad screen did).

Fixed by rendering the full message as one continuous pass, then substituting the clickable link into the already-rendered HTML afterward — the grid renderer always sees the complete, uncut text now, so a URL landing mid-row can no longer corrupt that row's layout. 5 new tests, confirmed to fail against the old code and pass against the fix.

## v1.0.1 — Unclaimed-netmail AreaFix-reply noise; File Areas network filter (August 2026)

Two fixes/features found while wrapping up the v1.0.0 rollout.

**Unclaimed netmail piling up with AreaFix confirmation noise.** Admin → Echomail → Unclaimed Netmail was meant to exclude AreaFix/FileFix bot traffic from its review queue, but the filter only checked the *recipient* name (`to_name`). It missed the reverse case: a peer's AreaFix robot replying with an automated "AREAFIX response" confirmation, generically addressed `To: Sysop` (a common FTN default, not a real local username) rather than `To: AREAFIX`. Found live: 50+ of these had piled up unbounded on a single network, all pure noise. Fixed by checking both `to_name` and `from_name` against the bot-name list — extracted into a shared `_unclaimed_netmail_query()` helper so the list view and the new bulk-clear action below can't drift out of sync. Also added an admin-only "Clear All" button (same filter criteria as the list, not a raw wildcard delete) so an existing backlog can be discarded in one click instead of one-at-a-time. 6 new tests.

**File Areas had no way to filter by network.** A real usability complaint once a sysop has enough file areas (local + several FTN networks) that hunting through one long flat list gets tedious. New client-side "Show:" filter dropdown on Admin → File Areas — no new route, no server round-trip — reusing the same `data-network-id` values the existing bulk-select-network dropdown already relies on. "Select all" now only selects currently-*visible* areas (previously it selected everything regardless of any filter, which combined with a filtered view and a bulk-delete could have silently caught areas from a different network scrolled off-screen). 3 new tests.

## v1.0.0 — Full release (August 2026)

Primarily the version cutover from the internal beta build-number
scheme to standard semantic versioning, marking ANetBBS's first stable
release — no other behavior changes from v1.0b2.239.

One real fix caught live during this rollout: a sysop ran `update.sh`
and got a garbled warning — `nginx /mrcws proxy points at
port 127` followed by `0`, `0`, `1`, and `8080` each on their own line
— on an install that was actually configured correctly. The MRC
nginx-proxy verification check (added v1.0b2.232-235) extracted the
configured port with `grep -oE '127\.0\.0\.1:[0-9]+/ws;' ... | grep
-oE '[0-9]+'`, but that second grep matches *every* run of digits in
the matched line, not just the port — `127.0.0.1:8080/ws;` contains
five separate digit runs (`127`, `0`, `0`, `1`, `8080`), so the
extracted value could never equal the bridge's actual port and the
check false-positived on every correctly-configured install. Fixed by
capturing just the port group with `sed` instead. 3 new tests run the
real extraction line from `update.sh` in actual bash against synthetic
nginx configs, so this can't silently regress again.

A second real fix, also caught live: Admin → Upgrades 500'd with
`AttributeError: 'str' object has no attribute 'strftime'` the moment
it tried to display the upstream release's publish date.
`datetime.fromisoformat()` only accepts a trailing `Z` (the shape
`/api/releases/latest` actually emits) as of Python 3.11 — the live
server's venv is 3.10. Fixed by normalizing a trailing `Z` to `+00:00`
before parsing in `to_eastern()`. Also hardened `fmt_eastern()` to
check the value is actually a `datetime` before calling `.strftime()`
on it — `to_eastern()`'s own docstring already promised to fail open
and return the raw string on genuinely unparseable input, but
`fmt_eastern()` wasn't honoring that contract, so any malformed
timestamp (not just this one) would have crashed the same way. 2 new
tests, including one reproducing the exact reported crash.

Also rewrote `FILE_ID.DIZ`: the old one had grown to 18 lines, well
past the classic BBS-standard 10-line/45-char DIZ convention. Now 9
lines, leads with the version and "Full Release!", and calls out the
web UI explicitly right after the terminal-access list (telnet/SSH/
rlogin/PETSCII) rather than folding it in as just one more word among
them. Confirmed (with 2 new tests) that a `FILE_ID.DIZ` nested inside
the release tarball's own `ANetBBS-v1.0.0/` wrapper directory — not at
the archive root — still gets picked up correctly if a sysop uploads
the release tarball to a file area.
