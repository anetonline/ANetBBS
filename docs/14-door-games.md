# Door games

Optional menu presentation: [Lightbar Door Menus](41-lightbar-door-menus.md)
provides scrolling lists and category submenus. Install it from Admin →
Add-ons and enable its toggle to bypass game-menu artwork; disable it
to restore the normal menus. Door configuration and launching are shared.


ANetBBS runs several flavours of "door" — the BBS term for an
external program a caller can launch from the menu and interact with
through their terminal:

| Type                 | Source                  | Runtime                             |
|----------------------|-------------------------|-------------------------------------|
| `door_dos`           | DOS .EXE / .COM         | DOSBox (auto-detect staging/x/vanilla) + TCP nullmodem bridge to BNU FOSSIL. Snap-packaged DOSBox is auto-rejected. |
| `door_dosemu`        | DOS .EXE / .COM         | dosemu2, virtual COM1 (no FOSSIL) bridged to the caller's PTY. |
| `door_native`        | any Linux executable    | Direct fork inside a PTY. |
| `door_synchronet`    | Synchronet `.js`        | Real `jsexec` if installed, otherwise Node + our compat shim. See [`15-synchronet-compat.md`](15-synchronet-compat.md). |
| `door_mystic_mps`    | Mystic Pascal `.mps`    | `mplc` auto-compiles to `.mpx`, `mystic -y` runs it under a real Mystic account. |
| `door_mystic`        | Mystic Python `.mpy`    | Python with our `mystic_bbs` compat shim. |
| `door_rlogin`        | remote BBS              | Outbound rlogin TCP bridge to a Synchronet xtrn server / DoorParty / etc. The "door" lives on someone else's BBS. |
| `door_telnet`        | remote telnet server    | Outbound telnet TCP bridge (e.g. TWGS — Trade Wars Game Server). Same idea as `door_rlogin` but no pre-auth handshake; the remote handles login interactively. |
| `builtin_web`        | in-process              | Flask templates — for the built-in web mini-games. |
| `builtin_python`     | in-process               | Bundled Python game, no drop file or external process. Currently just ANetCRAFT — see below. |
| `door_dos_browser`   | DOS .ZIP bundle         | EmulatorJS + dosbox_pure core, runs entirely in the browser. No telnet/SSH — web only. |

All of them get added at **Admin → Subsystems → Door Games → Add Game**.

> ANetBBS can also work the other way — as an rlogin game-server
> *target* for other BBSes to launch any of the above door types
> directly, the same convention `door_rlogin` speaks outbound. See
> "Acting as an rlogin game-server target (inbound)" near the end of
> this doc.

## Categories and submenu sections

Every game/door belongs to a category (**Admin → Games → Categories**),
shown as a header on the Door Games list (terminal) and lobby (web).
By default a category's games are listed inline under its header —
fine for a handful of doors, but once a category grows large it can
run off the bottom of a real terminal screen.

Flip **"Show as a submenu section"** on a category to collapse it
instead: the top-level door menu shows one selectable line for that
whole category (e.g. "Synchronet Doors → (17 doors)"), and picking it
opens a second screen listing just that category's own games, with
`B`/`Q` (terminal) or the browser back button (web) returning to the
parent menu. One level deep only — a submenu category's own games are
always shown flat there, no further nesting. Off by default; existing
categories/installs render exactly as before until a sysop opts one
in.

An inline category's games are ordered within a flat, global sequence —
a game's own **Sort Order** field controls its absolute position in
the whole top-level list (lower numbers first), and a category header
is a side effect of walking that order and noticing where the
category changes, not a sort key of its own. A **submenu** category is
different: its own position in the top-level list is controlled by
*its own* Sort Order (set on the category itself, under **Admin →
Games → Categories**), not by any of its member games' numbers — drag
it in the web admin, or renumber the whole category list with one
click, and it moves as a single unit. Within a submenu category's own
second-level screen, its games keep the same flat Sort Order ordering
as any inline category. Numbering collisions (most commonly a
bulk-imported network that never set individual numbers) resolve
themselves automatically on the next restart; see `docs/CHANGELOG.md`'s
v1.1.48 entry.

The submenu screen supports the same file-based ANSI art override as
the top-level Door Games list — see
[`04-ansi-screens.md`](04-ansi-screens.md#slot-names-reference) for
the full slot-naming reference (`door_games_<category-slug>.ans`).

## ANetCRAFT — bundled Minecraft-inspired terminal game

`anetbbs/features/anetcraft.py` is ANetBBS's own 2D survival game —
mine blocks, craft tools, and explore a procedurally generated world
with ores, caves, trees, and water. It's a `builtin_python` door: no
external binary, drop file, or emulator involved, and it's seeded
`Active=True` by default (`anetbbs/web_app.py`), so it's playable at
`/games/` out of the box on every install. Each player gets their own
persistent world. It runs natively over SSH, telnet, or the built-in
[web terminal](43-web-terminal.md).

**Not to be confused with ANetCRAFT-Door** — a completely separate,
standalone project (a C# .NET 8 door game) that happens to share a
similar name. The two are unrelated codebases; ANetCRAFT-Door is not
bundled with ANetBBS and isn't the game described in this section.

## The Shattered Realm — bundled native MUD

Another `builtin_python` door, same shape as ANetCRAFT above (no
external binary, seeded active by default): a classic fantasy
dungeon-crawl MUD with rooms, monsters, items, a shop, a healer, real
leveling, and live multiplayer chat. See
[40 — The Shattered Realm](40-mud.md) for the full player and
world-building guide.

## Built-in web games — casino wallet economy

The `builtin_web` type covers several in-process casino-style mini-games
(blackjack, slots, video poker, hold'em). Instead of real money, each
of these shares a common **persistent wallet** system
(`WebGameWallet` in `anetbbs/models.py`, API in `anetbbs/web/games.py`):

- Each user gets one wallet row **per game** (`game_slug` +
  `user_id`), not one shared pool across all four games.
- **Starting balance** per game is configurable via `.env` / Admin →
  Settings: `CASINO_BLACKJACK_START` (default 500),
  `CASINO_SLOTS_START` (default 200), `CASINO_VIDEOPOKER_START`
  (default 200), `CASINO_HOLDEM_START` (default 1000).
- **Weekly reset**: the wallet tracks a `week_start` (the ISO week's
  Monday). Every time the wallet is loaded (`GET /games/<slug>/wallet`)
  or updated (`POST /games/<slug>/wallet`), if the stored `week_start`
  doesn't match the current week, the balance resets to that game's
  starting balance. This is a **lazy** reset — it happens the next
  time the user opens/plays the game after a Monday rolls over, not on
  a background schedule of its own.
- Going broke (`balance <= 0`) doesn't lock the user out — the wallet
  API reports a `resets` date (next Monday) alongside `broke: true` so
  the UI can tell the player when they'll get a fresh stake.
- `peak_balance` is tracked alongside the live balance (a high-water
  mark), separate from `starting_balance`.

## Achievements system

A lightweight badge/achievement engine lives in
`anetbbs/features/achievements.py` (models: `Achievement`,
`UserAchievement`) — not games-specific, but documented here for lack
of a more dedicated doc. Eighteen badges are seeded by default,
including three directly game-related ones:

| code            | name              | earned for                          |
|-----------------|-------------------|--------------------------------------|
| `first_login`   | First Login       | logged in once                       |
| `login_30`      | 30-Day Caller     | 30 total logins                      |
| `first_post`    | First Post        | first board post                     |
| `post_10`       | Frequent Poster   | 10 board posts                       |
| `post_100`      | Centurion Poster  | 100 board posts                      |
| `first_pm`      | PM Sent           | first private message sent           |
| `first_echomail`| Echomail Hatchling| first outbound echomail message      |
| `first_netmail` | Netmail Pioneer   | first outbound netmail message       |
| `shouter`       | Town Crier        | 25 shoutbox posts                    |
| `veteran`       | Veteran           | account older than 1 year            |
| `high_score`    | High Scorer       | held the #1 spot on a Game Center leaderboard |
| `game_explorer` | Game Explorer     | scored in 5 different Game Center titles |
| `door_diver`    | Door Diver        | played 5 different door games        |
| `wiki_editor`   | Wiki Editor       | first wiki edit                      |
| `wiki_scribe`   | Wiki Scribe       | 10 wiki edits                        |
| `file_uploader` | File Uploader     | first file upload                    |
| `file_librarian`| Librarian         | 10 file uploads                      |
| `town_legend`   | Town Legend       | 100 shoutbox posts                   |

`check_for_user()` re-runs **every** rule for a user and awards any
newly-qualifying badges, but it's only called from a handful of
trigger points: login (`anetbbs/web/auth.py`), board post
(`anetbbs/web/boards.py`), PM send (`anetbbs/web/pm.py`), and shoutbox
post (`anetbbs/web/shoutbox.py`). Nothing else — not a door-game
session ending, a wiki save, a file upload, or sending echomail/
netmail — triggers a check itself, so any badge keyed to one of those
actions (`high_score`, `game_explorer`, `door_diver`, `wiki_editor`,
`wiki_scribe`, `file_uploader`, `file_librarian`, `first_echomail`,
`first_netmail`) only actually gets awarded the next time the user
hits one of the four real trigger points afterward, not the instant
they qualify.
Newly-earned badges are flashed to the user at login; earned badges
are listed on the user's own profile page
(`anetbbs/web/profile.py`/`templates/profile/view.html`). There's no
dedicated admin view for achievements — only the per-user profile
listing and an aggregate count on the stats page
(`anetbbs/web/stats.py`).

## Scratch directories (`%P`)

Every door launch gets its own scratch directory,
`<install>/data/temp/s<id>/`, where `<id>` is that launch's session
number in base 36 (for example `temp/s2bi/`). The BBS writes the drop
file there and deletes the directory once the door has exited. So two
callers never share a drop file: not two callers in the same game, and
not two callers in *different* games who were both given node 1 (node
numbers are counted per game).

You reference it with the `%P` token (Mystic style) in the drop file
path, working directory or command line, for example `%PDOOR32.SYS`
plus `-D %f` on the command line. DOS doors see the same directory as
their scratch drive (`E:` in DOSBox, `I:` in dosemu2).

**If you're upgrading:** before this change `%P` was
`<install>/data/temp/nodeN/`. Doors set up with `%P`, `%f` or the
`E:`/`I:` drive need no change. A door whose *own* config file names a
fixed path such as `data/temp/node1/DOOR32.SYS` must be changed to take
the path from its command line (`-D %f` for OpenDoors doors) or to read
the scratch drive. A drop file path typed as a fixed directory, or with
the old `{node}` placeholder, still works, but two games can collide
there: use `%P`.

Don't keep anything in `%P` you want to keep: the directory goes when
the door exits. A door's saved games belong in its own directory or in
`<install>/data/games/doors/<slug>/`.

The `temp/node1` … `temp/nodeN` directories are still created at
startup for older setups, but the BBS no longer writes drop files there.

Drop files hold the caller's name, access level and (in `DOOR.SYS`)
email address, so the scratch directory is readable by the BBS account
only (mode 0700) and each drop file is 0600. A door that runs as a
different account, through `sudo` for example, can't read them unless
you give it access deliberately. A drop file path set outside `%P` is
also deleted once the door has exited, unless the door rewrote the file
while it ran.

## Screen size

Each launch picks one screen size and uses it for the door's terminal,
the `COLUMNS` and `LINES` variables, and every drop file with a size
field (CHAIN.TXT, BBSDEV.DRP, GAP DOOR.SYS):

- A native door (`door_native`) played over telnet or SSH gets the
  caller's real size, for example 132x37.
- DOS doors, Synchronet JS and Mystic doors, and anything launched from
  the web terminal get 80x25, the screen they are written for.

If a native door draws for 80x25 only and looks wrong on a bigger
screen, list its slug in `DOOR_FORCE_80X25` in `.env` (space or comma
separated) to give it 80x25 too.

## When a caller hangs up

When a caller disconnects, presses the abort key, hits the idle timeout
or is disconnected by the sysop, the BBS hangs up the door's line the
way a real line drop does, so the door can save:

- A door on a terminal (native, Mystic, Synchronet) gets `SIGHUP`.
  OpenDoors doors read that as lost carrier and run their own exit code.
  A program that doesn't handle `SIGHUP` ends, as on a real hangup.
- A DOSBox door loses its serial line (its carrier). DOSBox itself is
  left to finish.
- A dosemu2 door is ended at once, as before.
- On Windows, the door's socket is closed.

The door then has 10 seconds to exit. After that it gets `SIGTERM` and,
2 seconds later, `SIGKILL` (on Windows its whole job is ended), so a
stuck door can't be left running. The caller is back at the BBS at
once, but the door's node stays in use until the door has really gone.
Anything the door prints while it exits isn't shown to the caller.

## Drop files

| Drop type          | What gets written           | Used by                                      |
|--------------------|-----------------------------|----------------------------------------------|
| `door.sys`         | 52-line `DOOR.SYS`          | LORD and TradeWars 2002 (their own layout)   |
| `door.sys.gap`     | 52-line `DOOR.SYS`          | Most other DOOR.SYS doors (the common GAP layout); try it if a door says "no time left" |
| `dorinfo`          | `DORINFO1.DEF`              | Some 90s DOS doors                           |
| `door32.sys`       | `DOOR32.SYS`                | Modern doors that want comm/sock handles     |
| `door32.sys.local` | `DOOR32.SYS`, comm type 0   | Newest OpenDoors doors on Linux/macOS/FreeBSD — see below |
| `chain.txt`        | 30-line `CHAIN.TXT`         | WWIV-style doors                             |
| `sfdoors.dat`      | `SFDOORS.DAT`               | Spitfire-style doors                         |
| `bbsdev.drp`       | 19-line `BBSDEV.DRP`        | OpenDoors-based doors (RDQ3, ANetCHESS); the first choice for any OpenDoors door — see below |
| `none`             | (skipped)                   | Self-contained doors that read no drop file  |

`door.sys` and `door.sys.gap` are two different DOOR.SYS layouts.
`door.sys` is the one checked against LORD and TradeWars 2002; a door
that expects the common GAP layout reads its time-left line as 0 from
it. Leave LORD and TradeWars on `door.sys` and use `door.sys.gap` for
the rest.

Set `Game.drop_file_path` to where the door expects to read it. The
path is %-token expanded (see below) — so the canonical pattern is
`%Pdoor32.sys` for "the door32.sys file in this launch's scratch
dir".

`bbsdev.drp` is different from every other type here in one way: per
its own spec, the door is required to discover the file via a
`BBSDEV_DRP` environment variable, not just by finding a correctly
named file in its working directory — ANetBBS sets that variable
automatically for the launched door, so no extra configuration is
needed beyond picking `bbsdev.drp` as the drop file type.

**`door32.sys`, `door32.sys.local` and OpenDoors doors.** DOOR32.SYS
has no "stdio" communications type, only local (0), serial (1) and
telnet (2). For a door on the terminal (`door_native`, Mystic and
Synchronet doors on Linux, macOS and FreeBSD) `door32.sys` writes type
2 with handle -1, a convention some Free Pascal door kits (RMDoor,
DDPlus) read as "use stdio". Keep it for those doors.

OpenDoors 6.4 and later check the handle and refuse -1, so a door built
with them shows an error and exits as soon as it starts (older
OpenDoors versions showed a black screen instead). For those doors use
`bbsdev.drp`, which has a real stdio type. If the door can't read
BBSDEV.DRP, use `door32.sys.local`: it writes type 0 with handle -1,
as Synchronet does for stdio doors, and OpenDoors then talks to the
terminal, which is the caller. The door believes it is running
locally, though, so it may skip time limits or offer sysop keys to the
caller. `door32.sys.local` doesn't apply to Windows doors, which get a
real socket handle with `door32.sys`.

**OpenDoors doors on Windows:** prefer `bbsdev.drp` there too. With
`door32.sys` a Windows door is handed a socket as comm type 2, which
tells it the line is telnet, and OpenDoors then starts telnet option
negotiation of its own (bytes such as `FF FD 05`). ANetBBS passes a
Windows door's output to the caller unchanged, so those bytes can show
up as stray characters (`ÿý♣`) at the top of the screen. BBSDEV.DRP's
`socket` type means a plain connection, and OpenDoors sends no telnet
bytes with it. ANetBBS doesn't filter them out itself, because a door
can also send byte 255 as a CP437 blank in its art, which a filter
would damage.

When the drop file path is a folder (`%P`), ANetBBS names the file in
capitals, `DOOR32.SYS`. OpenDoors on Linux searches its folder only for
the lowercase name, so pass the path to the door (for example `-D %f`)
or set the drop file path to `%Pdoor32.sys`.

## Token vocabulary

You can use these in `Game.executable_path`, `Game.working_directory`,
`Game.command_line_args`, and `Game.drop_file_path`. They're expanded
at door-launch time. Both Synchronet (lowercase) and Mystic (uppercase)
conventions are accepted — pick whichever matches the door you're
configuring.

In `command_line_args`, the line is split on spaces *before* tokens are
expanded, so each token's value is exactly one argument, even when it
contains spaces: `--user %u` gives a native door `--user` and the whole
username, and `-D %f` works for a drop file path with spaces in it. Put
a space between a flag and its token (`-D %f`, not `-D%f`): OpenDoors
doesn't recognise `-D/path` as one word. A DOS door's command line is
a single line of text, so there a value with spaces still reaches the
door as several words; names, location, email and the BBS and sysop
names also lose `& | < > ^ % "` there, which DOS would treat as
commands.

### Synchronet `%`-codes

Reference: `wiki.synchro.net/ref:xtrn` and `xtrn.cnf` REPLACEMENT KEYWORDS.

| Token | Resolves to                                                        |
|-------|--------------------------------------------------------------------|
| `%a`  | User account / user ID number                                      |
| `%c`  | Connection description (`TELNET`)                                  |
| `%d`  | Baud rate (always `0` — local connection)                          |
| `%e`  | Node number (synonym of `%n`)                                      |
| `%f`  | Full path to the drop file the BBS just wrote (for a DOS door under DOSBox, its DOS path on `E:`, such as `E:\DOOR.SYS`) |
| `%g`  | SSH session active flag (always `0` — not modelled, same as `%h`/`%y`/`%z` below) |
| `%h`  | Socket handle (always `0` — we use a PTY, not a real socket)       |
| `%i`  | Caller's IP address                                                |
| `%j`  | Data dir (`<install>/data/`)                                       |
| `%k`  | Ctrl dir                                                           |
| `%l`  | Lines per screen                                                   |
| `%m`  | Minutes left in this session                                       |
| `%n`  | Node number (`1`..`BBS_NODES`)                                     |
| `%o`  | Sysop name (`SYSOP_NAME` env var)                                  |
| `%p`  | User phone (always blank)                                          |
| `%r`  | User real name                                                     |
| `%s`  | BBS name (`BBS_NAME`)                                              |
| `%t`  | Time left in seconds                                               |
| `%u`  | Username / alias                                                   |
| `%w`  | Working directory                                                  |
| `%y`  | Current date (blank — fill in if a door needs it)                  |
| `%z`  | Time of day (blank)                                                |
| `%!`  | Synchronet exec dir                                                |
| `%%`  | A literal `%`                                                      |

**Space or no space after a switch.** Door kits disagree on how they
read a switch with a value. OpenDoors doors need a space (`-D %f`);
others need none and print their usage screen if given one: BBS
Wordle's DOS build wants `-D%f` (it becomes `-DE:\DOOR.SYS`). If a door
shows only a black screen or exits straight away, try the other form;
for a DOS door, check its own screen in the DOSBox log or run it once
with `-L` (local mode) from DOSBox to read what it says.

### Mystic `%`-codes

Reference: Mystic's `MENU.MAC` and `MUTIL.PDF`.

| Token | Resolves to                                                        |
|-------|--------------------------------------------------------------------|
| `%P`  | Path to this launch's scratch dir, **with trailing `/`** (so `%Pfoo` = `<temp>/s<id>/foo`) |
| `%N`  | Node number                                                        |
| `%M`  | Minutes left                                                       |
| `%U`  | Username                                                           |
| `%T`  | Temp dir base (`<install>/data/temp/`)                             |
| `%H`  | User handle                                                        |
| `%R`  | User real name                                                     |
| `%E`  | User email                                                         |
| `%S`  | Security level (255 for sysops, 50 otherwise)                      |
| `%L`  | Location (from user profile)                                       |

Tokens are case-sensitive. `%P` (Mystic) and `%p` (Synchronet phone)
are different. Unknown tokens are passed through untouched, so a
literal `%X` in a path stays as `%X`.

## Environment variables passed to every door

Every door launch (any `door_native`, `door_dos`, `door_dosemu`,
`door_mystic`, `door_mystic_mps`) gets `BBS_USERNAME`, `BBS_USER_ID`,
`BBS_REAL_NAME`, `BBS_EMAIL`, `BBS_SECURITY`, `BBS_TIME_LEFT`,
`BBS_LOGIN_COUNT`, `BBS_NODE_NUMBER`, `BBS_NAME`, and (when a sysop
name is configured) `BBS_SYSOP_NAME` in its environment — useful for a
door that wants this info without parsing a drop file.

**`BBS_DOOR_DATA_DIR`** resolves to `data/games/doors/<slug>/` and is
always writable, however the door was launched. It's a good home for a
new door's save files.

A door may also save in its own folder. On a Linux install that uses
the systemd services, the telnet/SSH/rlogin service (`anetbbs.service`)
runs with a sandbox, so it can write only where its unit allows:
`data/`, `logs/`, everything under `doors/`, the bundled doors' save
folders (`vendor/games/`, for ANetSIMS, ANetDRAW and BotWars, and
`anetbbs/games/sbbs_doors/`), and any folder listed in
`DOOR_WRITE_PATHS` in `.env` (absolute paths, space or comma
separated). Everything else under `/home` is read-only to it. Keep your
doors under `doors/`, or, for a door kept elsewhere, add its folder to
`DOOR_WRITE_PATHS` and run `update.sh`. It writes the list to
`/etc/systemd/system/anetbbs.service.d/20-door-write-paths.conf` on
every run (folders outside the install also go to the web unit's
`anetbbs-web.service.d/`), so don't edit that file by hand. System
folders, the venv and any folder that holds the whole install are
refused.

Before v1.2.9 that unit could write only `data/` and `logs/`, while the
web terminal's unit could write the whole install. A door that saved
in its own folder (under `doors/`, or a bundled one such as ANetSIMS)
then worked from the web terminal but
failed over telnet/SSH with `EROFS` ("Read-only file system", errno
30), which many doors report only as a vague "check the game files".
Running `update.sh` applies the wider rule. When a door's folder still
can't be written, `bbs.log` says so at launch, naming the door and the
folder.

## DOS emulator drive layout

`door_dos` (DOSBox) and `door_dosemu` (dosemu2) mount the same three
roles — game dir, FOSSIL bundle, per-node scratch — but at
**different drive letters**, because dosemu2's FreeDOS boot layer
(FDPP) reserves `C:`–`F:` for itself before any of your mounts land,
while DOSBox's `mount` command puts your drives exactly where you
tell it to.

| Role | `door_dos` (DOSBox) | `door_dosemu` (dosemu2) | Host path |
|------|----------------------|---------------------------|-----------|
| Game working dir  | `C:` | `H:` | `Game.working_directory` (or dir of `executable_path` if blank) |
| FOSSIL bundle      | `D:` | `G:` | `anetbbs/games/dos_runtime/` (read-only) |
| Scratch (`%P`)     | `E:` | `I:` | `<install>/data/temp/s<id>/` — drop file goes here, one per launch |

**Drop file path differs by emulator.** In **LORDCFG**, **TWCFG**,
etc., point the dropfile path at `E:\` for a DOSBox (`door_dos`) game,
or `I:\` for a dosemu2 (`door_dosemu`) game. The BBS writes the drop
file to the right host path automatically
(`%PDOOR.SYS`, so `<install>/data/temp/s<id>/DOOR.SYS`); each emulator's generated
autoexec/batch step copies it from the scratch drive into the game
drive before launch, so the door finds it in its own working
directory either way. Multi-node Just Works.

**FOSSIL loading also differs.** DOSBox always loads `BNU.COM` on
COM1 via its autoexec, unconditionally. dosemu2 only loads a FOSSIL
driver if the game's **"Requires FOSSIL Driver"** checkbox is on —
this is deliberate, not a bug: dosemu2's own virtual COM1 (what
TW2002-style doors expect) conflicts with a FOSSIL driver, so leave
that checkbox off unless your specific door genuinely needs one.

**The game working dir (`C:`/`H:`) must itself be writable** — unlike
a `door_native` game (see "Environment variables passed to every
door" above), there's no env var to redirect writes to: these doors
are hardcoded, decades-old DOS binaries that look for their drop file
only in their own current directory, and most also persist save/score
state the same way. The drop-file copy step described above writes
into this directory every launch. If `Game.working_directory` (or
`executable_path`'s directory) resolves outside `data/`, launching
over SSH/telnet/rlogin now fails fast with a clear "directory is not
writable" error instead of a silent DOSBox/dosemu failure — install
these games under `<install>/data/doors/<slug>/` instead of
`<install>/doors/<name>/` to avoid it, or add the game's actual
directory to `anetbbs.service`'s `ReadWritePaths` if you'd rather keep
it where it is.

## LORD (Legend of the Red Dragon) — bundled, plays out of the box

As of v1.0b, **LORD ships pre-installed** as a `door_synchronet` game
(using Synchronet's JS port of the original DOS game). The game files
live at `anetbbs/games/sbbs_doors/lord/`, a `Game` row gets seeded
on first start, and the door is `Active=True` by default. Just open
`/games/` → **Legend of the Red Dragon** to play.

Under the hood: LORD runs on Node.js + our Synchronet compat shim
(`anetbbs/games/synchronet_compat.py`). No external `jsexec` binary
required for LORD specifically. If real Synchronet `jsexec` is present
on the host, `door_runner.py` auto-prefers it.

The worked example below is the **DOS** flavour of LORD (Borland-era
binary under DOSBox + TCP nullmodem). It's no longer the recommended
path — the bundled JS port renders identically, plays the same, and
needs no DOSBox — but the writeup is preserved for purists and as a
template for other DOS doors.

## Worked example: adding LORD (DOS, manual)

Legend of the Red Dragon — a DOS door that reads `DOOR.SYS` from a
sysop-configured directory.

1. Drop the LORD distribution somewhere on disk:

   ```
   /opt/anetbbs/doors/lord/
       LORD.EXE
       LORDCFG.EXE
       LORD.CFG
       *.DAT
       ...
   ```

2. Run `LORDCFG.EXE` once (under DOSBox manually) and set:

   - **(3) BBS Software** → `DOORSYS`
   - **(4) Path to the dropfile** → `E:\`  ← trailing backslash, points at our per-node mount
   - **(5) Fossil / Internal** → `Fossil`

   Save and quit LORDCFG. This writes the choices into `LORD.CFG`.

3. **Admin → Subsystems → Door Games → Add Game**:

   - Name: `Legend of the Red Dragon`
   - Slug: `lord`
   - Game type: `door_dos`
   - Executable: `/opt/anetbbs/doors/lord/LORD.EXE`
   - Working directory: `/opt/anetbbs/doors/lord` (so C: = the LORD dir)
   - Drop file type: `door.sys`
   - Drop file path: `%PDOOR.SYS` (writes to `<install>/data/temp/s<id>/DOOR.SYS`,
     visible inside DOSBox as `E:\DOOR.SYS`)
   - Max nodes: 4 (or however many simultaneous LORD games you want)

4. When a caller launches LORD, the BBS:

   - Allocates them a node (say node 3).
   - Makes this launch's scratch dir, say `<install>/data/temp/s2bi/`,
     and writes `DOOR.SYS` there.
   - Boots DOSBox with C: = the LORD dir, D: = our FOSSIL dir,
     E: = `<install>/data/temp/s2bi/`.
   - autoexec loads BNU on COM1 and runs `LORD.EXE`.
   - LORD reads `E:\DOOR.SYS` (per its LORDCFG setting), takes the
     caller's name, plays.
   - When LORD exits, the node is released.

A second caller's launch on node 4 gets E: = `node4/`. Their DOOR.SYS
is in their node4 dir; they don't see node3's. Save state and lock
files (LORD.NOD) live there too — clean separation.

## ANetDRAW — bundled, plays out of the box

[ANetDRAW](https://github.com/anetonline/ANetDRAW) is a separate
project (like RDQ3 and ANetCHESS), but — unlike those — its static
Linux binaries **do ship inside ANetBBS's own release tarball**
(`vendor/games/anetdraw/anetdraw-x64` and `anetdraw-arm64`), and a
`Game` row (slug `anetdraw`, `door_native`) is seeded automatically on
first boot, active by default, the same way `anetsims` already is —
`_anetdraw_binary_name()` in `web_app.py` picks the right binary for
whatever the install is actually running on (x86-64 live server, or an
aarch64 Raspberry Pi) with no sysop action needed. FreeBSD amd64 gets
its own native build, `anetdraw-freebsd-x64`; there is no FreeBSD
arm64 build yet. On macOS the Linux builds can't run, so macOS gets
ANetDRAW's own macOS build, `anetdraw-macos`: one universal program
that runs natively on Apple silicon and Intel Macs. ANetSIMS ships only as Linux
programs (x86-64, and arm64 for a 64-bit Raspberry Pi), so it is not
added on 32-bit ARM, FreeBSD, macOS or Windows. Just open `/games/`
→ **ANetDRAW** to draw — text/font/line/box/fill/shading tools, mouse
support, TheDraw fonts, block ops, image import, ZMODEM, a gallery and
a live shared wall.

The terminal Sysop Tools menu (any protocol) also gets a direct
`[D] ANetDRAW` shortcut for free, once that Game row exists and is
active — no need to go through the general Games list. This is driven
purely by the Game row's presence (`bbs_ui.py`'s
`_anetdraw_available()` looks for slug `anetdraw`), so it works
identically whether the row came from the bundled seed above or a
sysop's own manual setup.

**Want a newer/different ANetDRAW build than what shipped in this
release** (or to point at TheDraw fonts — see
[36 — Web ANSI editor](36-ansi-editor.md) for the *web* editor's own,
separate font picker), or you're running on a platform the bundled
binaries don't cover? Register it as an ordinary door_native game
yourself, same as any other:

- Name: `ANetDRAW`
- **Slug: `anetdraw`** — reuse this exact slug to keep the Sysop Tools
  shortcut; a sysop's own row with this slug simply takes over from
  the bundled one (matching how any other bundled door's fields
  self-correct on upgrade, see the `BUNDLED_DOORS` loop in
  `web_app.py`).
- Game type: `door_native`
- Executable / Working directory: wherever you unpacked it
- Drop file type: `bbsdev.drp` — **not** `door32.sys`: real gap found
  live (2026-09-30) testing on a Raspberry Pi. door32.sys has no
  screen-size fields, so OpenDoors auto-detects the terminal size via
  a DSR cursor-position query-and-wait; that works fine over a real
  terminal (SyncTerm, SSH) but produced a black screen over ANetBBS's
  own web terminal (xterm.js via a websocket relay). bbsdev.drp
  declares width/height explicitly, so OpenDoors never needs to query
  anything — confirmed working over both terminal and web.
- Drop file path: `%PBBSDEV.DRP`
- Command line arguments: `--sysop-level 200` (gives ANetBBS admins
  its sysop file browser, per ANetDRAW's own `docs/SYSOP_GUIDE.md` —
  no `-D <path>` needed for bbsdev.drp: door_runner.py sets the
  `BBSDEV_DRP` environment variable to the real path instead, which
  OpenDoors reads directly per that drop file format's own spec)

## Worked example: a Synchronet `.js` door

For a stock Synchronet door pack (e.g., a clone of Synchronet's
`oneliner.js`):

- Game type: `door_synchronet`
- Synchronet script path: `/opt/anetbbs/doors/oneliner/oneliner.js`
- Synchronet exec dir: `/opt/anetbbs/doors/oneliner` (where `*.cfg` and any
  `load()`-ed helpers live)

If you have real Synchronet installed at `/sbbs/`, the BBS auto-detects
`/sbbs/exec/jsexec` and uses it directly — full Synchronet API. If not,
it falls back to Node + our compat shim, which covers the most common
Synchronet APIs but is not 100% complete (see
[Synchronet door compat](#synchronet-door-compat) below).

## Worked example: a Mystic `.mps` door

- Game type: `door_mystic_mps`
- Mystic script path: `/opt/anetbbs/doors/yourdoor/yourdoor.mps`
- Working directory: `/opt/mystic` (or wherever your Mystic install
  lives — `mystic` needs to find its own `mystic.dat` here)
- Username / Password: `USERNAME_OR_@USER@ PASSWORD` — Mystic has no
  anonymous/no-login mode for scripts, so this is required, not
  optional. `@USER@` substitutes the real ANetBBS caller's username;
  a single shared account (a literal username, no `@USER@`) is the
  realistic default unless every caller already has a matching Mystic
  account. Mystic only accepts this password as a `-p` command-line
  argument, so other local accounts on the machine can read it in the
  process list while the door runs. Use a dedicated, low-privilege
  Mystic account and a password you don't use anywhere else.

When the door launches, the runner:

1. Looks for `mplc` (Mystic Pascal compiler). Comes from the optional
   Mystic install step in `install.sh` (or set `MYSTIC_MPLC_PATH`).
2. If the `.mps` is newer than its `.mpx` bytecode, recompiles.
3. Runs `mystic -u<username> -p<password> -y<yourdoor.mpx>` — `-y`
   (not `-x`, which isn't a real Mystic flag; it silently falls
   through to a full interactive local-login session instead of
   running your script) launches a compiled MPL script standalone
   under the given account.

If `mplc` isn't installed, the runner falls back to running an existing
`.mpx` next to the source. If neither is present, you get a clear
`Mystic .mps script not found` error in the logs.

## Synchronet door compat

We ship a Node.js compat shim (`anetbbs/games/synchronet_compat.py`)
that implements ~151 fields across `console`/`bbs`/`system`/`user`/
`js`/`File`/`Queue` — real Synchronet's own surface across those same
objects is roughly ~270, so this is partial, not full, coverage; see
[15 — Synchronet compat](15-synchronet-compat.md)'s per-object table
for the exact breakdown. Enough to run many stock doors that don't
need full BBS internals. Highlights:

- `bbs.sys_*` properties (sys_name, sys_op, etc.)
- `console.write/print/getstr/getkey/getkeys`, color codes, `home/cls`
- `system.exec`, `system.spawn`, dropfile env vars
- `js.exec_dir`, `js.global`, `load()` cache
- `File` class with most read/write/seek/iniGet*/iniSet* methods
- `dd_lightbar_menu` (for menu-driven doors)
- `mouse_getkey` (with arrow key parsing)

What's not covered (and where stock doors will fail):

- `msg_area`, `file_area` (door needs to query message bases)
- `xbase` / `recordfile` (Synchronet record-file primitives)
- `client.socket` direct access
- Most `bbs.*` actions that mutate BBS state (start/end conf,
  goto_xtrn, etc.)

When in doubt: if the door pack is a self-contained JS file with its
own data directory, it'll likely work. If it's something Synchronet
ships *with* Synchronet (like the message reader), it won't.

**Security note, confirmed in an audit**: this compat shim is
deliberately unsandboxed — a door script has real filesystem and
`child_process` access (`bbs.exec()`, `system.exec()`/`system.popen()`
run real shell commands) with no jail or restricted view. This mirrors
real Synchronet's own door model exactly (doors have always run with
the BBS's own OS privileges there too, on every mainstream BBS
platform) — it's not an ANetBBS-specific gap. The practical
consequence: setting a Game's `synchronet_script_path` in Admin →
Games grants arbitrary code execution as the BBS service account, the
same trust level as `data/mods/core/` overrides (see above) or the
`anetbbs-cfg` tool. Only ever point it at scripts from a source you
trust as much as you'd trust a sysop with a shell account.

### `data/mods/` — the sysop override tree (v1.0.36+)

> See [35 — The mods directory](35-mods-directory.md) for a
> consolidated overview of everything `data/mods/` covers, including
> the ANSI-art overrides documented separately in
> [doc 4](04-ansi-screens.md).

`data/mods/` is ANetBBS's answer to real Synchronet's own `/sbbs/mods/`
directory (wiki.synchro.net/dir:mods) — **one central place** for a
sysop to drop a customized replacement for anything the BBS ships,
guaranteed to survive an `update.sh` run untouched (only the `data/`
tree is excluded from the update's file sync, and `data/mods/` lives
inside it). This doc covers the Synchronet-compat-door half; ANSI/menu
screen overrides under `data/mods/text/` work the same way and are
covered in [doc 4 — ANSI screens](04-ansi-screens.md); ANetBBS's own
native core Python screens (not Synchronet-compat, not static ANSI
art) are covered further below in this same section.

Bundled Synchronet-compat door scripts (`anetbbs/games/sbbs_doors/`)
and the compat shim's own stub/library files (`anetbbs/games/sbbs_stubs/`,
things like `sbbsdefs.js`) ship as part of the package itself — a
sysop hand-patch to one of these (fixing a door-specific quirk,
tweaking behavior) would normally get silently overwritten on the next
update. Drop a same-named replacement in `data/mods/` and it's used
**instead of** the bundled copy, checked first before anything else.
Two things this covers:

- **A door's own top-level entry-point script** (`Game.synchronet_script_path`,
  e.g. `lord.js`) — matched by filename only, e.g. drop
  `data/mods/lord.js` to override
  `anetbbs/games/sbbs_doors/lord/lord.js` regardless of that file's
  actual package-tree location.
- **Anything loaded at runtime via `load("somefile.js")`** — a door's
  own sibling files, or a compat-shim stub/library file — matched
  against the exact filename/relative-path string the door itself
  passed to `load()`, so overriding `load("dorkit/screen.js")` means
  dropping a file at `data/mods/dorkit/screen.js`, not just
  `data/mods/screen.js`.

No admin-UI step needed — `update.sh`/`install.sh` both ensure
`data/mods/` (and its `text/`/`text/menus/`/`core/` subdirectories)
exist (empty by default; nothing is seeded into it the way `data/text/`
seeds stock ANSI screens — mods/ only ever contains what a sysop
deliberately puts there), and every override is checked automatically,
no restart required.

#### `data/mods/core/` — overriding ANetBBS's own native code

Synchronet's `login.js`/`logon.js` aren't doors — they're core system
scripts Synchronet's own engine loads by filename, and a sysop's
customized copy in `mods/` is preferred automatically, no special-case
distinction from a door script. ANetBBS's core isn't script-driven the
same way (`login_screen()` etc. are compiled-in Python methods, not
files loaded by name at runtime), so getting the same capability for
ANetBBS's own code needs an explicit override point per screen rather
than falling out for free — `anetbbs/core/mods_override.py`'s
`call_core_override()` is that mechanism, and the ANSI telnet login
menu (the interactive Up/Down lightbar shown before login) is the
first screen wired up to it.

Drop a complete replacement file at `data/mods/core/login_menu.py`
defining an async `render_login_menu(session, bbs_name) -> str`
(returning `'1'` Login / `'2'` New User Registration / `'3'` Exit) and
it's used **instead of** the built-in menu, checked fresh from disk on
every login attempt — no restart needed to pick up an edit, and
deleting the file falls straight back to the built-in version.
`session` is the live session object: `session.write(text)` sends raw
ANSI/text, `session.read_key_arrow()` reads one keystroke and returns
`'UP'`/`'DOWN'`/`'LEFT'`/`'RIGHT'`/`'ENTER'`/`'ESC'`/`'CTRL_C'`/
`'PGUP'`/`'PGDN'`/`'HOME'`/`'END'` or an uppercase printable character.
A syntax error, a missing function, or an exception raised while the
override runs all degrade gracefully to the built-in menu instead of
breaking login — check the BBS log if an edit doesn't seem to be
taking effect.

Two real lessons from building this against a real terminal, worth
keeping if you're editing the layout: raw CP437 control-picture bytes
(0x10/0x18/0x19, the classic DOS convention for arrow/triangle glyphs)
only render correctly on a legacy terminal emulator that does
control-range glyph substitution — a modern or web-based ANSI client
can just as reasonably show a Unicode "control picture" placeholder
instead, so stick to real printable cp437 characters (e.g. `»`, 0xAF)
for cursor markers. And because this menu uses absolute cursor
positioning (`\x1b[row;1H`) rather than the old scroll-with-the-page
`read_line()` style, it must clear the screen itself before returning
a choice — otherwise the next screen's text bleeds into the
still-visible box instead of a clean redraw.

Other core screens can opt into the same mechanism later by calling
`call_core_override('<name>', '<func>', stock_fn, *args)` from their
own call site — see `login_screen()` in `core/session.py` for the
reference wiring.

## In-browser DOS games (`door_dos_browser`)

`door_dos_browser` runs classic DOS games directly in the user's web
browser via **EmulatorJS** (the dosbox_pure libretro core). No DOSBox
install on the server, no telnet session — the game plays inside a
dedicated browser tab with sound, pointer-lock mouse, and fullscreen.

> These games are **web-only**. They do NOT appear in the telnet/SSH
> door menu.

### How it works

1. The game's DOS files are packaged into a ZIP bundle with a generated
   `dosbox.conf` and `launch.bat`.
2. The ZIP lives at `<install>/data/dos-games/<slug>.zip`.
3. When a web user clicks Play, the BBS serves the ZIP from
   `/games/dos-data/<slug>.zip` and opens a full-page frame at
   `/games/dos-frame/<slug>`. A ZIP is served only if an active game's
   **Web Game URL** points at it and the user meets that game's access
   level. A ZIP in `data/dos-games/` with no game using it isn't served
   at all.
4. The frame loads EmulatorJS from CDN
   (`https://cdn.emulatorjs.org/stable/data/`) with `EJS_core =
   'dosbox_pure'`, fetches the ZIP, and runs the game.
5. The frame needs `Cross-Origin-Opener-Policy: same-origin` and
   `Cross-Origin-Embedder-Policy: require-corp` headers for
   `SharedArrayBuffer` (multi-threaded dosbox_pure). The BBS sets
   these on the `/games/dos-frame/` route automatically.

### Exit / replay loop

dosbox_pure intentionally blocks the `exit` command from the top-level
DOS shell (the shell that reads the [autoexec] block). Games are
therefore wrapped in a `launch.bat` loop:

```bat
@echo off
:restart
GAME.EXE
echo.
echo  ==========================================
echo       G A M E   O V E R
echo  ==========================================
echo    Press any key to play again
echo    -- or --
echo    Close this tab to exit
echo  ==========================================
echo.
pause > nul
goto restart
```

When the game exits, the GAME OVER banner appears and the user can
press any key to restart or close the tab to quit. A pointer-lock
overlay in the browser also shows a "Close Tab" button when the
emulator releases the mouse cursor.

### DOOM and Duke Nukem 3D (shareware)

The release archive doesn't include any DOS game ZIPs. To offer the
DOOM or Duke Nukem 3D shareware episodes, build the ZIP yourself with
`tools/prepare_dos_games.py` (the commands are under
[Bundling DOOM and Duke Nukem 3D](#bundling-doom-and-duke-nukem-3d) below)
and place it at `<install>/data/dos-games/doom.zip` or
`<install>/data/dos-games/duke3d.zip`.

When one of those files exists at startup, the matching
`door_dos_browser` Game row is created automatically. You can also
add the rows yourself via **Admin → Door Games → Add Game**:

| Field | DOOM | Duke Nukem 3D |
|-------|------|--------------|
| Name | `DOOM (Shareware)` | `Duke Nukem 3D (Shareware)` |
| Slug | `doom` | `duke3d` |
| Game Type | `door_dos_browser` | `door_dos_browser` |
| Web Game URL | `/games/dos-data/doom.zip` | `/games/dos-data/duke3d.zip` |

### Adding a new browser DOS game

**Step 1 — Bundle the game files**

Use `tools/prepare_dos_games.py` from the source tree:

```bash
python3 tools/prepare_dos_games.py \
    --source-dir "/path/to/GameDir" \
    --exe GAME.EXE \
    --output myslug \
    --name "My Game (Shareware)" \
    --exclude SETUP.EXE        # optional: strip out extra EXEs dosbox_pure would pick up
```

The tool packages all files plus a generated `dosbox.conf` +
`launch.bat` into `data/dos-games/myslug.zip`.

Key flags:

| Flag | Purpose |
|------|---------|
| `--source-dir` | Root directory of the DOS game |
| `--exe` | Primary EXE (used for validation only — must appear in the bundle) |
| `--output` | Output slug (also the ZIP filename without extension) |
| `--exclude` | One or more filenames to omit (case-insensitive), e.g. `SETUP.EXE INSTALL.EXE` |
| `--gus` | Add GUS/UltraSound emulation section to dosbox.conf — required for Duke Nukem 3D and other Build Engine games |
| `--dry-run` | List files that would be packaged without writing anything |
| `--out-dir` | Override output directory (default: `<install>/data/dos-games/`) |

> **Multiple EXEs in the bundle root?** dosbox_pure will show a
> selection menu instead of auto-starting the game. Use `--exclude`
> to remove extras (SETUP.EXE, INSTALL.EXE, etc.) so only one EXE
> remains at the root.

**Step 2 — Deploy the ZIP**

The web service runs as `anetbbs` (uid 998). SCP to `/tmp/` first,
then move with sudo:

```bash
scp data/dos-games/myslug.zip user@your-bbs-host:/tmp/
ssh user@your-bbs-host \
  "sudo mv /tmp/myslug.zip /opt/anetbbs/data/dos-games/ && \
   sudo chown anetbbs:anetbbs /opt/anetbbs/data/dos-games/myslug.zip"
```

**Step 3 — Add the game in admin**

**Admin → Door Games → Add Game**:

- Game Type: `In-Browser DOS Game (js-dos)`
- Web Game URL: `/games/dos-data/myslug.zip`

### Duke Nukem 3D — GUS / UltraSound requirement

Duke Nukem 3D v1.3D (and other Build Engine games from that era)
compiled their audiolib with a specific set of sound devices. The
only FX device that works under dosbox_pure is **FXDevice = 9**
(UltraSound/GUS). Devices 3, 5, and 13 are compiled out or silent.

GUS emulation in dosbox_pure requires `gusirq=7` (Duke3D refuses IRQ
values > 7) and the `ULTRASND` environment variable. The `--gus` flag
on `prepare_dos_games.py` adds both automatically:

```ini
[gus]
gus=true
gusrate=22050
gusbase=240
gusirq=7
gusdma=3
```

```bat
SET ULTRASND=240,3,3,7,7
```

The game's `DUKE3D.CFG` must also have `FXDevice = 9` and matching
IRQ/DMA values. Run `SETUP.EXE` under real DOSBox first, set
FXDevice to 9, then bundle with `--exclude SETUP.EXE --gus`.

### Bundling DOOM and Duke Nukem 3D

```bash
# DOOM (Shareware)
python3 tools/prepare_dos_games.py \
  --source-dir "/path/to/Doom" \
  --exe DOOM.EXE \
  --output doom \
  --name "DOOM (Shareware)" \
  --exclude SETUP.EXE DWANGO.EXE IPXSETUP.EXE SERSETUP.EXE DM.EXE

# Duke Nukem 3D (Shareware)
python3 tools/prepare_dos_games.py \
  --source-dir "/path/to/DUKE3D" \
  --exe DUKE3D.EXE \
  --output duke3d \
  --name "Duke Nukem 3D (Shareware)" \
  --exclude SETUP.EXE SETMAIN.EXE COMMIT.EXE DN3DHELP.EXE \
  --gus
```

## Troubleshooting

**Start with the door's error log.** A native door (`door_native`) on
Linux, macOS or FreeBSD prints its errors to stderr. ANetBBS still
shows them to the caller and also keeps a copy in
`logs/door_<slug>_node<N>.log`, with a line per launch giving the time,
node, session and caller. The file appears only once a door has
written an error, and `bbs.log` names it when that happens. When a
caller reports a vague "ask your Sysop" or "check the game files",
this log usually says what really failed, for example a permission
error or "Read-only file system" (see
[the door write paths](#environment-variables-passed-to-every-door)).
One launch writes at most 256 KB; past that size the file moves to
`.1` at the next launch. DOSBox and dosemu2 doors have their own logs,
`logs/dosbox_<slug>_node<N>.log` and `logs/dosemu_<slug>_node<N>.log`.

Copying stderr means the door's stderr is a pipe rather than the
terminal. If a door draws its screen on stderr, or behaves differently
when stderr isn't a terminal, list its slug in `DOOR_ERROR_LOG_SKIP` in
`.env`, or set `DOOR_ERROR_LOG=off` for every door.

- **`snap-confine is packaged without necessary permissions / cap_dac_override not found`** —
  your `dosbox` / `dosbox-staging` is a snap symlink. Snap-packaged
  binaries can't run from systemd services that grant only
  CAP_NET_BIND_SERVICE. Fix:
  ```
  sudo snap remove dosbox dosbox-staging dosbox-x   # whichever is installed
  sudo apt install dosbox                            # apt vanilla works for BBS doors
  # OR install dosbox-staging from a GitHub release tarball into /opt/dosbox-staging
  # OR change the Game type to door_dosemu and install dosemu2:
  #   Debian/Ubuntu: sudo apt install dosemu2
  #   Fedora/RHEL:   enable RPM Fusion or a COPR providing dosemu2, then dnf install dosemu2
  #   Arch:          AUR-only — yay -S dosemu2 (or paru)
  #   openSUSE:      check the Packman repo, or build from source
  #                  (https://github.com/dosemu2/dosemu2)
  ```
  As of v278, the BBS auto-rejects snap-packaged binaries up front
  with this exact message instead of letting you discover it the hard
  way mid-launch.

- **Door 404 / "executable not found"** — `executable_path` doesn't
  point at a real file. Check the path with `ls`. Tokens are expanded
  before the file check. To try the command by hand, put any existing
  directory in place of `%P`.

- **Drop file written but door reads garbage** — wrong drop file type.
  LORD wants `door32.sys`. Older doors want `dorinfo` or `door.sys`.
  Check the door's docs.

- **`mplc` failures** — set `MYSTIC_MPLC_PATH` to the absolute path of
  a known-good `mplc`, or re-run `install.sh` and accept the Mystic
  download step. Errors are logged to `journalctl -u anetbbs-web` (web
  launches) or `bbs.log` (terminal launches).

- **DOSBox doors freeze on launch** — likely the TCP nullmodem bridge
  isn't binding. Check the DOSBox config the runner writes to the
  system temp directory (`*_dosbox.conf`) — `serial1=nullmodem
  port:NNNN` should match what the bridge is listening on.

- **`door_dosemu` game crashes with `ERROR: MFS: failed to get xattrs
  for /opt/anetbbs/data/games/.../SOMEFILE.LOG, Numerical result out
  of range`** — dosemu2's MFS (host filesystem passthrough) layer
  needs the `user_xattr` mount option on whatever filesystem your DOS
  game data actually lives on. Most distros don't enable it by
  default. Fix is an `fstab` mount-option change, not an ANetBBS
  setting — find the mount backing your install dir (e.g. `/opt`) and
  add `user_xattr`:
  ```
  # /opt was on /dev/nvme1n1p1 in this example
  UUID=f99cf1b0-b2c7-4bdf-9d75-4e19b30bf558 /opt   ext4   defaults,user_xattr   0   2
  ```
  then `sudo mount -o remount /opt` (or reboot) and relaunch the door.

See also: [`05-external-programs.md`](05-external-programs.md) for
ad-hoc menu `exec` items (which use a different, simpler substitution
vocabulary — `{user}`, `{userid}`, `{dropdir}`).

## Worked example: A-Net Game Server (`door_rlogin`)

`door_rlogin` is different from the other types — there's no local
subprocess. The "door" is actually another BBS reachable via rlogin
that hosts a pile of games (Synchronet xtrn server, DoorParty,
A-Net Online's game server, etc.). Your BBS opens a TCP connection,
sends the rlogin handshake, and bridges bytes between the socket and
your user's terminal — they appear to teleport into the remote BBS's
door menu, no second login prompt.

Configuration uses three fields:

- **Server (host:port)** → `executable_path`, e.g.
  `game.a-net-online.lol:513`
- **User template + password [+ optional terminal]** →
  `command_line_args`, space-separated.
- **BBS Tag** (optional) → `rlogin_bbs_tag`, e.g. `ANET`. Kept as its
  own field rather than folded into `command_line_args` — see "Wire
  format quirk" below for why.

### Bundled by default

As of v1.0b2.28+, A-Net Online's game server ships pre-installed and
active, the same way LORD does — a `Game` row (slug
`a-net-game-server`) gets seeded automatically on first boot, with a
**randomly generated password and a randomly generated 4-character BBS
tag**. Each install gets its own — both are generated once, locally,
the first time your BBS boots, and never touched again afterward, so
they're private to your install and not something a stranger could
guess from reading the ANetBBS source.

The remote server doesn't validate the password against anything in
particular — it just needs to be present and hard to guess, since
every user on your BBS shares it to connect. The tag just needs to be
short and reasonably unique so the remote server can tell your BBS's
users apart from everyone else's. You're free to change either at
**Admin → Door Games → A-Net Game Server**.

### Adding A-Net Online's game server

**Admin → Door Games → Add Game**:

| Field | Value |
|-------|-------|
| Name | `A-Net Online Game Server` |
| Slug | `anet-games` |
| Game Type | `A-Net Game Server (rlogin)` |
| Server (host:port) | `game.a-net-online.lol:513` |
| User template + PASSWORD [+ TERMINAL] | `@USER@ YOUR_PASSWORD` |
| BBS Tag | `ANET` (pick your own short tag) |
| Max nodes | 4 |

Coordinate `YOUR_PASSWORD` and your BBS Tag with the remote sysop. The
tag namespaces inbound users from each visitor BBS.

### Bulk-importing all of A-Net Online's games

Hand-adding one `Game` row per door on a 450+-game server isn't
realistic, so **Admin → Door Games → Add games from A-Net Game
Server** does it for you: it fetches the live game list straight from
`a-net-online.lol/gameserver/`, groups it by that site's own
categories, and lets you map each category onto one of your own local
categories (or skip it, or create a new local category with the same
name) before importing anything. Every imported game is created as a
`door_rlogin` type that direct-launches via `xtrn=<code>` — see
"Direct-to-door" below — and reuses the exact same host, password, and
BBS tag already configured on the bundled "A-Net Game Server" entry
above, so there's nothing else to set up per game.

The import is idempotent: a game whose computed slug (`anet-<code>`,
lowercased) already exists from a previous run is skipped rather than
duplicated, so re-running it later to pick up newly added games on the
remote server is always safe. Requires the `beautifulsoup4` package
(added as a regular dependency — `pip install -e .` again after
upgrading if this page 404s or errors on a bare-metal install that
predates this feature).

### Direct-to-door

For a per-game menu entry that drops the user straight into a
specific door instead of the remote BBS's door menu, append a third
field to `command_line_args` (BBS Tag stays in its own field either way):

| Door | command_line_args |
|------|-------------------|
| LORD 4.08 | `@USER@ YOUR_PASSWORD xtrn=LORD408` |
| Assassin | `@USER@ YOUR_PASSWORD xtrn=ASSASSIN` |
| RPG menu | `@USER@ YOUR_PASSWORD xtrn_sec=RPG` |

The `xtrn=NAME` and `xtrn_sec=NAME` codes match Synchronet's xtrn.cnf
internal codes — get the list from the remote sysop's website.

### Token vocabulary in user template

- `@USER@` → BBS user's username
- `@ALIAS@` → display_name (falls back to username)
- `%U` / `%u` → username (Synchronet/Mystic convention)

### Wire format quirk

Synchronet's BBS-mode rlogin server uses INVERTED field order vs
RFC 1282 — password goes in the client-user-name slot (1st), the BBS
username goes in server-user-name (2nd). Our `RloginConnection`
already sends in this order; you don't need to think about it.

If a **BBS Tag** is set, it's appended to the client-user-name value as
`username-TAG` (hyphen-joined, no space) — the Mystic-style convention
ANetBBS presents its rlogin connections as. This is different from
Synchronet's own native `?rlogin -s-TAG` client convention (a space
plus `-s-` prefix), which only applies when a real Synchronet BBS
calls another real Synchronet BBS. `rlogin_bbs_tag` is a separate
field from `command_line_args` purely so you don't have to hand-type a
combined string — not because the wire format itself needs it.

If you're connecting to a non-Synchronet rlogin daemon and auth fails,
that's the most likely culprit (since standard Unix rlogind expects
client-name first). The fix is in `anetbbs/games/rlogin_bridge.py:RloginConnection.connect()`
— swap `self.password` and `self.client_user`.

### Abort + idle timeout

**Ctrl+]q** aborts the session immediately and returns to the BBS
menu, on every path.

The abort key is the one place the BBS looks at what a caller types
while a door is running. It is deliberately minimal and byte-transparent:
every other byte (including 0xFF, NUL and a doubled Ctrl+]) reaches the
door unchanged. Ctrl+] followed by anything other than `q`/`Q` forwards
**both** bytes, and a Ctrl+] with no following key is released to the
door after about 1.5 seconds instead of being held back. Telnet
keepalives and other protocol traffic do not count as activity for the
idle timeout; only keys the caller types do.

For a door that needs Ctrl+] itself (a terminal client, a MUD client),
set `DOOR_ABORT_KEY` in the environment of the BBS service:

| Value | Effect |
| --- | --- |
| *(unset)* | Ctrl+] then `q` (default) |
| `Ctrl-^`, `Ctrl-\`, or `0x1e` style hex | Use that control key instead (`Ctrl+^`, `^^`, `Ctrl+\` and `^\` also work) |
| `none` (also `off`, `disabled`, `false`) | Interception off: the door gets a fully transparent stream. The only ways out are the door exiting, the idle timeout, or the caller disconnecting. |

Unrecognised values fall back to Ctrl+] so a typo can never remove the
caller's way out of a stuck door. Only control codes are accepted
(not Tab, Enter, Esc, Backspace, XON/XOFF or printable keys).

**Telnet callers.** Telnet clients mix protocol traffic into the byte
stream (option replies, window-size reports, a doubled 0xFF for a real
0xFF, and a NUL after Enter). ANetBBS decodes that before the door sees
it, so a door receives exactly what the caller typed. A window resize
during a door is applied to the door's terminal (SIGWINCH) for local
doors. SSH, WebSocket and rlogin callers are not decoded: on those
transports a 0xFF byte is real data and passes through unchanged.
PETSCII callers are also passed through raw, because 0xFF is a printable
PETSCII character.
For remote telnet doors a literal 0xFF is sent on as IAC IAC.

**Leaving a door.** When a door exits normally you go straight back to
the menu you launched it from; there is no "Game ended / Press Enter"
pause. Anything typed ahead while the door was closing is discarded so
it cannot trigger a menu action. A door that fails to start, or a
remote door dropped for idling, still shows its message and waits for
Enter; an aborted or idle-aborted local door shows its message and
returns to the menu. Idle-timeout behavior, however, is **not** the
same everywhere:

- **Local doors** (native, DOS, DOSEMU): 60-second idle timeout
  (`DOOR_IDLE_TIMEOUT`); the door is closed if no traffic flows in
  either direction. A game can opt out by unticking **Auto-abort on inactivity** on
  its edit page (for chat doors such as MRC or IRC clients).
- **rlogin and telnet game servers** (terminal and web play, including
  A-Net Online's own server above): 300-second idle timeout, the same
  `DOOR_IDLE_TIMEOUT` variable with a longer default for these paths.
  Setting `DOOR_IDLE_TIMEOUT` overrides both defaults.

## Acting as an rlogin game-server target (inbound)

Everything above is ANetBBS as the *client*, dialing out to someone
else's game server. ANetBBS's own inbound rlogin listener
(`RLOGIN_ENABLED=true` in `.env`; see `docs/01-installing.md` for the
port default — 513 — and firewall implications of enabling rlogin at
all) understands the exact same wire convention in reverse, so another
BBS (or a script, or a sysop's own outbound `door_rlogin` config
pointed at this install) can rlogin straight into ANetBBS and land
directly in a specific door — no menu-diving, and the connection hangs
up automatically when the door exits. This is what makes ANetBBS
itself usable as an A-Net Game Server-style target for other BBSes,
mirroring exactly how A-Net Online's own game server behaves for
inbound game-server-style rlogin connections.

Implemented in `anetbbs/core/rlogin_server.py` (handshake parsing +
field wiring) and `anetbbs/core/session.py` (`BBSSession`'s
`direct_door_slug` param and `_launch_direct_door()` method, called
from `start()` right after login/presence/multinode setup but before
logon modules or the main menu are ever reached).

### Handshake field meaning

Interpreted exactly like the "Wire format quirk" section above
(Synchronet-style, inverted from plain RFC 1282 rlogin):

| Handshake field    | Meaning here                                              |
|---------------------|------------------------------------------------------------|
| client-user-name    | the caller's BBS **password**                              |
| server-user-name    | the caller's BBS **username**                              |
| terminal/speed      | `xterm/57600` for an ordinary login, or `xtrn=<slug>/<speed>` for a direct door launch |

`<slug>` is that game's `Game.slug` value from **Admin → Door Games**
— an ANetBBS-native identifier, *not* a Synchronet xtrn.cnf code, and
not tied to any particular `game_type`. Any active game your BBS can
already launch from the Game Center — `door_native`, `door_dos`,
`door_mystic`, `builtin_python`, even another `door_rlogin`
pass-through to a third BBS — works as an `xtrn=` target, because the
direct-launch path calls the exact same `GameManager._launch()`
function the Game Center menu uses.

### Worked example

Say you've added Trade Wars 2002 at slug `tw2` with `min_access_level`
0. A game-server-style rlogin client (another sysop's `door_rlogin`
config pointed at your BBS, or a raw rlogin call) connects as:

```
client-user-name: mypassword123
server-user-name: sysop
terminal/speed:   xtrn=tw2/57600
```

`sysop` authenticates silently with `mypassword123` (falling back to
an interactive password prompt on a wrong guess, same as SSH), then
lands directly in Trade Wars 2002 — no Game Center, no main menu. When
the door exits, the connection closes.

To hand this to another sysop, give them:
- Your host:port (`RLOGIN_HOST`/`RLOGIN_PORT`, default port 513)
- A username + password on your BBS for their users to share (a
  dedicated low-access-level account works well here, the same
  pattern A-Net Online's own bundled game server uses — see "Bundled
  by default" above)
- The `Game.slug` for each door you want to expose this way

They configure it exactly like the "Adding A-Net Online's game
server" worked example above, just pointed at your BBS instead —
`command_line_args` = `SHARED_USERNAME SHARED_PASSWORD xtrn=tw2`.

### Fallback behavior (unknown/inaccessible slug)

If the requested slug doesn't exist, isn't active, or the user's
access level doesn't meet the game's `min_access_level`, the caller
sees a short message explaining why and lands in the normal main menu
instead of being disconnected — ANetBBS is a full BBS, not just a game
server, so a stale or mistyped door code shouldn't strand an
otherwise-valid login with no way in.

### Plain interactive rlogin clients are unaffected

A real interactive `rlogin` client (no `xtrn=`, and whose
client-user-name slot holds the caller's own local OS username rather
than a real BBS password) still works normally — the one silent
auto-login guess just fails and falls through to the ordinary
interactive password prompt, the same fallback SSH already relies on
today for a client that sends a wrong/empty password.

### Security note

rlogin carries no encryption (see the top of this doc's rlogin
warnings, and `RloginServer`'s own startup warning) — the password
sent in the client-user-name field is plaintext on the wire, same as
every other rlogin credential. Only enable `RLOGIN_ENABLED` on a
trusted network path, and treat any shared game-server credential the
same way you'd treat A-Net Online's own bundled game server password:
easy to rotate, not reused anywhere sensitive.

## Standalone game-server mode (a whole install, no BBS menus at all)

The `xtrn=` direct-door launch above is *per connection* — a specific
client has to ask for it. `GAMESERVER_MODE_ENABLED` is the *site-wide*
version: every login (telnet, SSH, or rlogin — all three funnel into
the exact same post-login code path) skips the normal BBS main menu
entirely and goes straight to the door menu instead. This is for
running a whole ANetBBS install dedicated to being a game server —
the same role some sysops run a separate Synchronet install for today
(rlogin-only, straight to the door menu, no boards/mail/files) — not a
toggle you'd flip on a normal full BBS.

```ini
# .env
GAMESERVER_MODE_ENABLED=true

# Optional: skip the door menu too and launch ONE specific door on
# every single connection (mirrors Synchronet's own rlogin_auto_xtrn
# convention) -- leave blank to show the full door menu instead.
GAMESERVER_DEFAULT_DOOR_SLUG=tw2
```

Both keys are read live from `.env` on every login (no restart
needed) — the same mechanism `FAST_LOGON_ENABLED` already uses.

- Account creation/login itself is unchanged — only what happens
  *after* a successful login changes. A new caller still goes through
  the normal new-user flow.
- A per-connection `xtrn=<slug>` request (the feature above) still
  takes priority over the site-wide default, since it's the more
  specific ask.
- If `GAMESERVER_DEFAULT_DOOR_SLUG` is set but the slug is unknown,
  inactive, or access-gated, the caller sees why and lands on the
  door menu instead — never stranded, and never a bare BBS main menu
  either, since this install is still a dedicated game server even
  with a misconfigured default.
- Recommended setup: run this as its own separate ANetBBS install/data
  directory (its own `.env`, its own database) rather than flipping it
  on for your main BBS — matching how a game-server-only Synchronet
  install is normally a separate box/instance from a sysop's main BBS,
  not a mode switch on it.

## Door networks (shared multi-BBS door catalogs)

Instead of hosting every door locally, a sysop can join a shared
network that hosts a big catalog of doors centrally. **Admin → Door
Networks** (`/admin/door-networks/`) wires up DoorParty
(`dp.throwbackbbs.com`), the one network with a confirmed, documented
connection mechanism.

### How DoorParty actually works

A member BBS does **not** connect to DoorParty's real server directly.
Instead:

1. You run a separate daemon on your own box, **DoorParty Connector**
   (`github.com/echicken/doorparty-connector`, Node.js + npm):
   ```sh
   git clone https://github.com/echicken/doorparty-connector.git
   cd doorparty-connector
   npm install
   ```
   Edit its `settings.json` with the real SSH username/password
   DoorParty issued you at signup, and pick a **local** port it should
   listen on (e.g. `9999`):
   ```json
   {
       "username": "doorparty_ssh_username",
       "password": "doorparty_ssh_password",
       "interface": "localhost",
       "port": 9999,
       "SSHServer": "dp.throwbackbbs.com",
       "SSHPort": 2022,
       "RLoginServer": "dp.throwbackbbs.com",
       "RLoginPort": 513
   }
   ```
   Then run it (`node index.js`, or under `pm2`/`forever` for a real
   install) as its own long-lived service.
2. This connector daemon holds your *real* DoorParty credentials and
   does the actual upstream connection — **ANetBBS never needs to know
   them.**
3. In **Admin → Door Networks**, configure:
   - **Local connector port** — the port from step 1 (`9999` above).
   - **Your DoorParty BBS tag** — assigned when you sign up for
     DoorParty.
   - **Local shared secret** — a long random string *you* make up.
     Only ever checked between ANetBBS and your own connector daemon;
     never sent to DoorParty.
4. Click "Add" to create a game entry (leave the door code blank for
   one generic entry that drops into DoorParty's own in-menu door
   picker — the confirmed, documented behavior). ANetBBS then makes an
   ordinary local rlogin connection to `127.0.0.1:<your port>` using
   the exact wire shape DoorParty's own setup docs specify.

Sign up for DoorParty itself at `wiki.throwbackbbs.com` ("DoorParty
Sign-up") — restrict access to regular users and above (DoorParty's own
stated requirement: no guest/new accounts).

### BBSLink and CombatNet

Both are real, active door networks (confirmed via ENiGMA½'s own
open-source `bbs_link`/`combatnet` modules, which list the credential
fields each needs — BBSLink: a sysCode/authCode/schemeCode trio plus a
per-door code; CombatNet: a `bbsTag`/password pair) but their
wire-level connection mechanism wasn't confirmed — ENiGMA's own docs
page doesn't describe it, and that detail is gated behind each
service's own sysop registration. Not wired up yet; flagged honestly
rather than guessed at.
