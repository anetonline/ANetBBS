# ANetBBS Overview

ANetBBS is a modern reimagining of a 1990s bulletin board system.
Web-modern in the parts that should be (HTTPS, real-time chat, mobile
layout), and old-school in the parts that should be (telnet/SSH access,
ANSI art, FidoNet echomail, door games).

## Architecture at a glance

```
                         ┌───────────────────────┐
                         │   nginx (HTTPS / 80)   │
                         └──────────┬─────────────┘
                                    │
       ┌────────────────┬──────────┼───────────────┬──────────────────────┐
       ▼                 ▼                          ▼                      ▼
  anetbbs-web    anetbbs.service (ONE process)  anetbbs-binkp       anetbbs-mrc-bridge
  (Flask +       telnet + ssh + rlogin + ftp,    (asyncio            (aiohttp /
   eventlet      all four in a single process    listener)           WebSocket)
   native WSGI   -- see deploy/anetbbs.service)
   server, via
   deploy/serve.py)
       │                          │                        │                  │
       └──────────────────────────┴───────────┬────────────┴──────────────────┘
                                                │
                                         ┌──────▼──────┐
                                         │   SQLite     │   ← single shared DB
                                         │  /data/      │     all services agree on
                                         │  anetbbs.db  │     users, posts, sessions,
                                         └──────────────┘     menus, ratios, etc.
```

Each *service* (not each protocol) runs separately — telnet, SSH,
rlogin, and FTP all live inside ONE process (`anetbbs.service`), along
with the optional PETSCII 40/80-column listeners (ports 6400/6401) and
the Enhanced Client listener (port 6402). The web app, the BinkP
listener, the Finger responder (RFC 1288), the Internet Mail SMTP
receiver (`anetbbs-mail`, port 25, when `MAIL_ENABLED=true`) and the MRC
bridge each run as their own separate systemd unit. The diagram leaves out the optional
units. Run `systemctl list-units
--type=service | grep anet` to see exactly which unit owns what before
reading a journal — `journalctl -u anetbbs` covers telnet/SSH/rlogin/
FTP but never BinkP or the web app, a real mix-up worth avoiding. All
units read the same `.env`, use the same SQLite DB, and the BBS
terminal services sync their live presence into the same `UserSession`
table the web app uses, so the "who's online" widget shows everyone at
once.

## What it can do

- **Message boards** with categories / sub-conferences, threading,
  reactions, drafts, last-read tracking.
- **Echomail** (FidoNet-style) over BinkP and QWK packet networks.
  Per-user QWK offline-reader workflow.
- **File areas** with optional sysop moderation queue, ratios,
  TIC processor for hatched files, shareable expiring links.
- **Door games** — DOS via DOSBox bridge, native scripts, Synchronet
  JS, Mystic Pascal Script, plus generic `exec` for anything else.
- **Image galleries** — browser-native image viewer at `/gallery/`
  with admin CRUD for adding collections and managing files.
- **Chat** — multinode terminal chat between connected sessions,
  MRC bridge for inter-BBS chat, in-page shoutbox.
- **Real-time sysop control panel** — service start/stop/restart
  from the web, NodeSpy showing what every terminal user is doing.
- **Themes** — pick from 18 built-in or sysop builds custom.
- **Customizable everything** — every menu, hotkey, ANSI screen,
  external program, board category is data-driven, and the
  `data/mods/` tree covers what isn't (bundled door scripts, a
  handful of built-in menu screens, even the pre-login menu's own
  logic) with changes that survive every future update. See
  [35 — The mods directory](35-mods-directory.md).
- **PETSCII terminal support** — dedicated plain-text rendering path
  for real Commodore 64/128 hardware and PETSCII emulators, on its
  own opt-in ports. Boards, echomail, PMs, files (incl. XMODEM
  download), Number Guessing, and sysop-buildable custom menus.
- **Collaborative wiki** at `/wiki/` — markdown bodies, `[[Page]]`
  cross-links, per-page revision history/diff/revert, full-text
  search, 52 seeded reference pages. See the [README's Wiki
  section](../README.md#wiki) for the full feature list.
- **Achievements** — 18 built-in badges (login streaks, posting
  milestones, Game Center high scores, door-game variety, wiki
  edits, file uploads, and more) awarded automatically, shown on the
  Profile page and rolled up on the public Stats page. See the
  [README's Achievements section](../README.md#achievements).
- **The Shattered Realm** — a built-in native multiplayer text MUD
  (rooms, monsters, items, shop, leveling, live chat), reached from
  Game Center like any other door game. See
  [40 — The Shattered Realm](40-mud.md).

## Where to go next

- [01 — Installing](01-installing.md)
- [01b — No-root quick start](01b-no-root-install.md) — a complete, first-class path for anyone without sudo/root access
- [02 — Sysop daily ops](02-sysop-daily-ops.md)
- [03 — Menus and the data-driven engine](03-menus.md)
- [04 — ANSI screens (welcome / goodbye / custom)](04-ansi-screens.md)
- [05 — External programs (doors, weather, AI)](05-external-programs.md)
- [06 — Echomail / FidoNet](06-echomail.md)
- [07 — File areas](07-file-areas.md)
- [08 — Themes + theming](08-themes.md)
- [09 — Multinode + NodeSpy](09-multinode-nodespy.md)
- [10 — Personal web pages](10-personal-pages.md)
- [11 — Spam control (NUV, bot gate, IP bans, word filter)](11-spam-control.md)
- [12 — Upgrading](12-upgrading.md)
- [13 — Image galleries](13-image-galleries.md)
- [14 — Door games](14-door-games.md)
- [15 — Synchronet door compat](15-synchronet-compat.md)
- [16 — RSS reader](16-rss-reader.md)
- [17 — Development (extending ANetBBS)](17-development.md)
- [18 — Wiki (collaborative markdown pages)](18-wiki.md)
- [19 — Internet Mail (username@domain)](19-email.md)
- [20 — Federation directory (anetbbs.lst)](20-federation.md)
- [21 — Scheduled events (cron-style maintenance jobs)](21-scheduled-events.md)
- [22 — Running ANetBBS in Docker](22-containers.md)
- [23 — Webhooks (outbound event notifications)](23-webhooks.md)
- [24 — Game Center (built-in web games catalog)](24-game-center.md)
- [25 — PETSCII (Commodore 64/128 terminal support)](25-petscii.md)
- [26 — Synchronet door games (17 confirmed-working, download/setup guide)](26-synchronet-json-rpc-doors.md)
- [27 — MRC chat (inter-BBS chat network, native vs Mystic connection backends)](27-mrc-chat.md)
- [28 — `anetbbs-cfg` (terminal config tool, SSH/console)](28-anetbbs-cfg.md)
- [29 — Watch It Live (public no-login activity page)](29-watch-live.md)
- [30 — Postcards (shareable ANSI/PETSCII art)](30-postcards.md)
- [31 — Auto-social-posting queue (Bluesky/Mastodon)](31-social-posting.md)
- [32 — `anetbbs-monitor` (sysop console dashboard: nodes, stats, logs)](32-node-monitor.md)
- [33 — Presence alerts (real-time "X just logged in/out")](33-presence-alerts.md)
- [34 — JAM message base export (for classic door games)](34-jam-export.md)
- [35 — The mods directory (customization that survives updates)](35-mods-directory.md)
- [36 — Web ANSI editor (file browser, BIN/XBin/PCBoard/Renegade/Synchronet formats, TheDraw fonts)](36-ansi-editor.md)
- [37 — Enhanced Client (optional add-on: browser Canvas+WebSocket terminal)](37-enhanced-client.md)
- [38 — Add-ons (admin page for optional, not-in-the-stock-release pieces)](38-addons.md)
- [39 — fsxNet IBOL/IBLC (real InterBBS Oneliners + Last Callers)](39-fsxnet-interbbs.md)
- [40 — The Shattered Realm (built-in native multiplayer text MUD)](40-mud.md)
- [41 — Lightbar door menus (optional add-on)](41-lightbar-door-menus.md)
- [42 — ANetBBS Console (optional add-on: full-screen sysop console)](42-anetbbs-console.md)
- [43 — Web Terminal (ANetTerm modes, fixed local Telnet destination, restart boundary and browser graphics)](43-web-terminal.md)
- [44 — Graceful HTTP and SMTP shutdown (opt-in)](44-graceful-shutdown.md)
- [45 — File intake and moderation queue](45-file-upload-moderation.md)
- [46 — Terminal workers (use every CPU core on a busy board, opt-in)](46-terminal-workers.md)
- [Tagline localization (Spanish stock taglines)](tagline-localization.md)

### Reference

- [Installing (general)](INSTALL.md)
- [Installing on a Raspberry Pi](INSTALL-PI.md)
- [Installing on Windows (WSL2 / Docker Desktop)](INSTALL-WINDOWS.md)
- [Installing on FreeBSD](INSTALL-FREEBSD.md)
- [FreeBSD: installing by hand](INSTALL-FREEBSD-MANUAL.md) — what the script does, a no-root tryout, and every step as commands
- [Installing on macOS](INSTALL-MACOS.md) (Apple Silicon)
- [Ports reference](PORTS.md)
- [Security notes](SECURITY.md)
- [Changelog](CHANGELOG.md) / [beta build-number history](CHANGELOG-beta.md)
- [MSP loopback self-test](MSP_LOOPBACK_TEST.md)
- [Filebase migration notes](FILEBASE-MIGRATION.md)
