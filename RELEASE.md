# ANetBBS v1.1.95 — Door input is now byte-transparent, no pause after a door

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

# ANetBBS v1.1.94 — Restore DB restores the live database, plus graceful shutdown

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

# ANetBBS v1.1.93 — Durable echomail receipts and clearer poll results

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

# ANetBBS v1.1.92 — Logon/logoff modules can run a real door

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

# ANetBBS v1.1.91 — Enhanced Client installs like the other add-ons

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

# ANetBBS v1.1.90 — Web Terminal wraps at column 80 like a BBS terminal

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

# ANetBBS v1.1.89 — Web Terminal scrollback keeps cleared screens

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

# ANetBBS v1.1.88 — Web Terminal: sixel, SyncTERM graphics, JPEG XL and scrollback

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

# ANetBBS v1.1.87 — CI fix and local CI-tree check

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

# ANetBBS v1.1.86 — optional ANetBBS Console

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

# ANetBBS v1.1.85 — Spanish taglines and navigation language menu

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

# ANetBBS v1.1.84 — optional Lightbar Door Menus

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

# ANetBBS v1.1.83 — background scan logging and CI reliability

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

# ANetBBS v1.1.82 — responsive NAS file listings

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

# ANetBBS v1.1.81 — localization and echomail reliability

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

# ANetBBS v1.1.80 — documentation organization and navigation fixes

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

---

# ANetBBS v1.1.79 — terminal presentation and localized account emails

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

---

# ANetBBS v1.1.78 — federation setup and file-description views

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

---

# ANetBBS v1.1.77 — direct netmail delivery fixes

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

---

# ANetBBS v1.1.76 — security and reliability maintenance release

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
