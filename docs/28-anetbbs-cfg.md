# `anetbbs-cfg` — the terminal config tool

A full-screen curses admin tool for sysops who'd rather not leave a
terminal — think Synchronet's `SCFG` or Mystic's `mystic -cfg`, but
for ANetBBS. It edits the same database and `.env` file the running
BBS reads, so there's nothing separate to keep in sync with the web
admin — changes made here take effect the same way a web admin change
would (immediately for DB-backed settings; after a service restart for
`.env` settings, exactly like the web admin's own Settings page says).

It covers everything the web admin changes, apart from jobs that are
visual by nature: drawing ANSI art and building a theme's colours (use
the web editors, or any ANSI editor and load the file here). For
scripts and cron, the companion command `anetbbs-admin` does the common
jobs one command at a time; see [Scriptable commands](#scriptable-commands-anetbbs-admin)
below. [INSTALL-FREEBSD.md](INSTALL-FREEBSD.md#do-it-from-the-command-line)
has a table of every sysop task and its command-line way; it applies
to every platform.

## Launching it

Two ways in, both landing in the exact same tool:

1. **Directly, from a real shell** (SSH into the box, or console
   access):
   ```bash
   anetbbs-cfg
   # or, if the console-script entry point isn't on PATH for some reason:
   python -m anetbbs.cfg
   ```
   No login prompt of its own — whoever can already run a command on
   the box has at least as much access as this tool could grant them.
   Run it as the BBS's service account or as root. Started as root, it
   switches to the account that owns the database first, so SQLite's
   `-wal`/`-shm` files and anything else it writes never end up
   root-owned (which would lock the services out of their own database).

2. **From inside a live BBS session**, via the in-BBS Sysop Tools menu
   (`Sysop Tools → [X] Config Tool`). This runs the *same* `anetbbs-cfg`
   program, bridged into your terminal session through the same PTY
   machinery every other door game uses — so it looks and feels
   identical to launching it from a shell.

   **This menu option is SSH-only.** It's gated twice over: the sysop
   menu only ever *adds* the `[X]` entry when your current session is
   SSH (telnet users never see the key at all, so there's no key that
   could dispatch to it), and the launcher function re-checks the same
   thing independently before doing anything. The reason is direct:
   this tool edits user security levels and echomail/hub credentials,
   and telnet carries all of that in plaintext. If you try it over
   telnet, or the menu entry isn't there, that's why — connect over
   SSH instead.

Startup is fast on purpose — a couple of seconds even on a Raspberry
Pi 3. It deliberately skips loading the full web server (eventlet,
Flask-SocketIO, ~76 blueprints, the background service starters) and
only initializes a plain database connection, since a config screen
doesn't need any of that.

**One real prerequisite worth knowing:** this tool assumes the
database schema is already current. It calls `db.create_all()` (a
no-op on tables that already exist, so it's harmless — this covers
the one edge case of a brand-new install where the main service has
never booted yet), but it does **not** run the main service's own
column-migration sweep. In practice this is never an issue, because
the real `anetbbs`/`anetbbs-web` service applies that sweep on every
boot, and by the time you reach for this tool it's already run at
least once — but after an in-place *code* upgrade (`update.sh` /
`anetbbs-upgrade`) that adds new database columns, make sure the main
service has actually restarted at least once before relying on
`anetbbs-cfg` to see brand-new fields.

## How to drive it

Everything in this tool is one of two screen types, navigated the same
way everywhere:

**List screens** (pick a board, a network, a user, a game, ...):

| Key | Action |
|---|---|
| `Up`/`Down` (or `j`/`k`) | Move the selection |
| `A` | Add a new row (where adding makes sense) |
| `Enter` or `E` | Edit the selected row |
| `D` | Delete the selected row |
| `+` / `-` | Move the row up/down (where manual ordering applies) |
| *(section-specific keys)* | Shown right in the footer — e.g. `/` to search users, `R` to reset a password, `C` to run a scheduled event now |
| `Esc` or `Q` | Back out to the previous screen |

**Edit forms** (editing one row's fields):

| Key | Action |
|---|---|
| `Up`/`Down` | Move between fields |
| `Enter` | Edit a text or number field inline |
| `Space` | Toggle a yes/no field |
| `Left`/`Right` | Cycle a multiple-choice field |
| `F2` | Save and return |
| `Esc` | Cancel (discards changes to this form only) |

A blank value on a "nullable" field (shown as `(none)`) means
"unset," not the empty string — that distinction matters for a few
fields (e.g. a file area's `Min Upload Level` blank vs. `0`).

## The sections

### Boards & Message Areas
Local message boards: name, description, category, sort order, read/write
access levels, active flag. `M` on a board manages its moderators.

### Echomail Networks & Areas
Pick a network (BinkP or QWK) to get its own menu: echo areas, every
network setting the web admin has (including TLS, CRAM-MD5, the packet
password and netmail defaults), poll now, test the connection, import
areas from an echolist/backbone file, AreaFix (+TAG/-TAG), custom
AreaFix/FileFix commands, subscribe/unsubscribe/rescan everything, and
for QWK, adding conferences by number. In the area list, `U` toggles
the subscription, `R` rescans and `B` applies a change to every area
matching a pattern (like `FSX_*`).

Also here: **Bad Areas** (subscribe to one in a key), **Unclaimed
Netmail** (assign or clear), **Private Message Owners to Review**,
**FTN AKAs** and **File Requests (FREQ)**.

### Echomail Hub (AreaFix/Poll Log/QWK Requests)
The AreaFix log, the echomail poll log, and approve/deny for incoming
QWK node requests. When this install is a hub (`REGISTRY_MODE_ENABLED`),
it also manages downstream BinkP and QWK nodes (including per-node
compression and dial-out), the hold queue, network join requests, the
join form and infopack, hub identities, and generating the nodelist.

### File Areas
**File Areas** (tag, name, description, storage path, category, sort
order, access and upload levels, who may upload, flags, area password,
WaZOO FREQ settings, and the echomail network for TIC routing) and
**Categories** (name, slug, sort order, submenu flag — see
[07 — File Areas](07-file-areas.md#categories-and-submenu-sections)).
Also the **Upload Review Queue** (publish or reject), **Download
Quotas**, **File-Echo Subscriptions**, the **Inbound TIC Log** and
**Outbound Hatch Log**, and **Virus Scan All Files**.

### File Bulletins
Files dropped into `FILE_BULLETINS_DIR` are auto-registered here the
same way the web admin's own bulletins page does it — this section
just edits the metadata (title, sort order, active flag, minimum
access level) for files already found on disk; it doesn't manage file
content itself.

### Users & Security
- **Users** — search, then per account: status, level and flags;
  username and email; reset (random) or set a password; access flags
  (block echomail, chat, games ...); time budget; sysop notes; custom
  profile values; activity log; approve; delete (safe, or purge with
  the username typed back).
- **Awaiting Approval**, **Inactive Users**, **Online Now / Kick Web
  Session**, **Activity Log**.
- **IP Bans**, **IP Allowlist**, **Word Filters**, **Login Auto-Ban
  Settings**, **Registration Attempts** (read-only).
- **Custom Profile Fields**, **Built-in Profile Fields**, **New-User
  Questionnaire**, **Security Questions**, **Password Recovery
  Settings**, **Password Reset Links**.

The last active admin can't be demoted, locked or deleted, the same
rule the web admin enforces.

### Messaging & Announcements
Taglines, Message of the Day, sysop broadcasts (with an expiry),
newsletters (sent as private mail to every account), chat bans and IRC
presets.

### Internet Mail
The policy settings stored in the database, the same ones as the web
admin's Internet Mail settings page: enabled, mail domain, minimum
access level for users to opt in, maximum message size, maximum
recipients per message, per-user outbound limits per hour and per day,
mailbox quota, and attachment count/size limits. The SMTP receiver's
bind address and port are `.env` settings under **System / Network
Settings → Internet Mail (SMTP receiver)** and take effect when the
`anetbbs-mail` service restarts. See [19 — Internet Mail](19-email.md).

### Games
**Games** (the full `Game` field set, mirroring the web admin's game
form; the InterBBS score-sharing area is entered by echo tag, or
`NETWORK/TAG` when two networks share a tag), **Categories**, and
**Active Sessions** (disconnect one, or mark every active session stale
after an unclean shutdown). Also **InterBBS Sharing** (Graffiti Wall,
Last Callers, scores, fsxNet, and the fsxNet data received),
**DoorParty**, **The Shattered Realm (MUD) World** (rooms and exits,
items, monsters, quests), the **Door Error Log**, and the TW2 universe
reset.

### Website & Directory
Web themes, webhooks, RSS feeds, the social posting queue (Bluesky /
Mastodon), the BBS directory, dial-out destinations, a connection test
against any host, and this BBS's own listing in the federation
directory. On a hub it also manages the federation registry.

### Image Galleries
Not database-backed — this edits the same `gallery-config.json` file
the web admin's gallery pages read/write directly (label, slug,
directory path, description, active flag, sort order), so there's
exactly one implementation of that file format shared between both
UIs.

### BBS Menus
Two-level, like Echomail: pick a menu (name, title, prompt, default
flag, minimum access), drill into its items (hotkey, label, action
type, action args, minimum access, sort order, visible flag). All 54
action types are covered. In the menu list, `I` loads a menu's ANSI
screen from a `.ans` file and `C` clears it. A file at
`data/mods/text/menus/<name>.ans` is shown instead of the stored screen
(see [35 — mods directory](35-mods-directory.md)).

### PETSCII Menus
The equivalent tree for Commodore 64/128 sessions — a completely
separate, simpler menu system from the ANSI one above (PETSCII
sessions can't use most ANSI action types, so this has its own
smaller, purpose-built action-type list: goto, boards, echo, pm,
files, who, profile, games, logoff).

### Scheduled Events
Name, handler (picked from every currently-registered handler, so this
list can never drift from what the scheduler actually supports),
schedule and params as raw JSON (validated on save — see
[21 — Scheduled events](21-scheduled-events.md) for the JSON shapes),
enabled flag, and a `[R]un Now` action that fires the exact same
code path the web admin's "Run now" button uses.

### Graffiti Wall
Post moderation: browse/delete/restore individual posts, or clear
every active post at once. Sharing the wall between BBSes is set up
under Games → InterBBS Sharing.

### Login Modules
Logon/logoff action chains (wall prompt, ANSI screen, file bulletin,
shell command, Games-list door, native program, Python door) — name,
description, event type, module type, params (raw JSON, with per-type
example shapes shown in the form's help text), minimum access, sort
order, active flag.

To run a real interactive door at logon or logoff, set it up under
Games first, then add a `door_game` module with
`{"slug": "<the game's slug>"}`. It launches exactly like it does from
a menu: the Game's own drop file type, working directory, node and
time limit all apply, and the Game's own minimum access level is
enforced too. The `door_native` module type is output-only: it runs
a program as a shell command and shows what it prints, with no drop
file, no caller input and a 30-second limit.

### Last Callers
Read-only login-history viewer (most recent 300). Sharing it between
BBSes is set up under Games → InterBBS Sharing.

### Backups
Browse, delete and restore the update scripts' pre-update snapshots
(created, from and to version, size, file list). `R` restores the
`.env` or the database from one, after you type the snapshot's name
back; it runs the same privileged helper as the web admin's Restore
buttons. A database restore stops every ANetBBS service, puts the copy
in place and starts them again. A backup made by an older `update.sh`
may be root-owned; deleting one of those here fails with a message
pointing at the web admin, which can.

### Translations
CRUD over `MenuTranslation` rows — the `(language, key) → text`
overrides both the terminal menu engine and the web UI's `t()` Jinja
global read (see [17 — Development](17-development.md)'s "Translating
a web template string" section). Language code, key, and translated
text, one row per override. Mirrors the web admin's own Translations
page (Admin → Settings → Translations) field-for-field — same table,
same rules, just a curses front end instead of a browser.

### System / Network Settings
The odd one out — not database-backed at all, this is a grouped editor
directly over your install's `.env` file, organized into: Server
Ports, Application Settings, Logging, BinkP, MSP/Finger, Federation
Registry, Social Posting, Internet Mail, MRC Bridge, Files/FTP, Games,
Echomail, New User Verification, and Wiki Edit Gate. A setting that
isn't in `.env` yet shows the program's real default, and saving writes
only the settings already in `.env` or changed.
Editing here writes straight to `.env` with the same round-trip
guarantee the web admin's Settings page has — comments and unrelated
lines elsewhere in the file are never disturbed.

**This tool does not restart any service.** Like Synchronet's `SCFG`
or Mystic's `-cfg`, most of these settings are read once at process
start — after saving a change here, restart the affected service(s)
yourself (the tool tells you this on every save).

## Scriptable commands: `anetbbs-admin`

One command per job, for scripts, cron and quick fixes. Every command
takes `--help`; `--json` before the command gives machine-readable
output where it makes sense. Like `anetbbs-cfg`, it switches from root
to the database's owner first.

| Command | What it does |
|---|---|
| `anetbbs-admin preflight` | the health checks; exit status 1 if any fails |
| `anetbbs-admin backup db [--out FILE]` | a checked copy of the SQLite database, owner-only, never overwriting |
| `anetbbs-admin backup env [--out FILE]` | a copy of `.env`, owner-only |
| `anetbbs-admin backups` | list the update snapshots |
| `anetbbs-admin restore env\|db NAME --yes` | restore from a snapshot |
| `anetbbs-admin broadcast TEXT [--minutes N]` | a sysop broadcast |
| `anetbbs-admin user list [--search S] [--pending] [--inactive-days N]` | list accounts |
| `anetbbs-admin user show\|approve NAME` | one account; approve it |
| `anetbbs-admin user create NAME EMAIL [--admin]` | a new account |
| `anetbbs-admin user passwd NAME [--prompt\|--password-stdin]` | a new password (random if neither) |
| `anetbbs-admin user set NAME level=50 locked=no ...` | admin, active, locked, verified, hide-from-last-callers, level, display-name |
| `anetbbs-admin user rename\|email NAME NEW` | change the username or email |
| `anetbbs-admin user delete NAME [--purge --confirm NAME]` | delete an account |
| `anetbbs-admin poll NETWORK` | poll an echomail network; exit status 1 if it failed |
| `anetbbs-admin door-errors [--clear]` | the door error log |
| `anetbbs-admin connection-test HOST [--ports SPEC]` | which of a host's ports answer |
| `anetbbs-admin addon list\|install\|enable\|disable [ID]` | the add-ons on the web Add-ons page |

Passwords are read from standard input or a no-echo prompt, or made up
and shown once; never taken from the command line, where other users of
the box could see them.

## What stays in the browser

- Drawing ANSI art (the web ANSI editor) and designing a theme's
  colours. Load finished art with the BBS Menus `I` key or the
  `data/mods/` files; theme rows themselves are editable here.
- The Pulse dashboard. `anetbbs-monitor` is the shell's live view.
- Uploading an avatar or a file through the website. From a shell,
  files go in by FTP or the terminal file areas.
