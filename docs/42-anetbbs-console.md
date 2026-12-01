# ANetBBS Console

ANetBBS Console (`anetbbs-console`) is an optional full-screen sysop
console for a shell on the BBS host, over SSH or at the local terminal.
It puts a live dashboard, node spy, log viewer, service status and
configuration editors in one windowed screen with mouse support,
colour themes and a command palette.

It is an add-on. The stock [`anetbbs-monitor`](32-node-monitor.md) and
[`anetbbs-cfg`](28-anetbbs-cfg.md) tools are unchanged and still work.
For a screen reader they remain the better choice, because their output
is plain and line-based.

## Install

1. Upgrade the ANetBBS core to v1.1.86 or later. That version adds the
   `anetbbs-console` command.
2. Open **Admin → Add-ons → ANetBBS Console**.
3. Click **Download & Install**. No restart is needed.
4. From a shell on the BBS host, run `anetbbs-console`.

The add-on is stored in `DATA_DIR/addons/console/`, so core upgrades
leave it in place. It brings its own copy of the
[Textual](https://textual.textualize.io/) interface library and its
dependencies in `_vendor/`. All of them are pure Python, so the same
download works on x86-64, Raspberry Pi, Alpine and Docker with nothing
to `pip install`. Reinstalling swaps in a fresh copy of the whole
directory, so files from an older version never linger.

The download is the `ANetBBS-Console-addon.tar.gz` asset on
[ANetBBS Add-on Assets](https://github.com/anetonline/ANetBBS/releases/tag/addons).
`CONSOLE_ADDON_URL` can point at a different HTTPS mirror.
`CONSOLE_ADDON_SHA256` is an optional SHA-256 pin, following the same
download-integrity rules as the other [add-ons](38-addons.md).

Running `anetbbs-console` before the add-on is installed prints how to
install it and exits.

## Views

Switch views with the number keys, the sidebar, or the mouse. The
footer always lists the keys that work in the current view.

| Key | View | What it shows |
|-----|------|---------------|
| `1` | Dashboard | Today's stats (online, calls, new users, posts, mail, uploads), a 24-hour calls graph, every node slot, and the newest log lines |
| `2` | Last Callers | The most recent 300 logins, in Eastern time |
| `3` | Logs | `bbs.log`, following new lines as they are written |
| `4` | Services | Each `anetbbs*` systemd unit's state, PID, memory and start time |
| `5` | Configure | Editors for BBS settings |

Other keys: `T` switches theme, `Ctrl+P` opens the command palette,
`Q` quits.

### Dashboard: spy and kick

Select a node and press `Enter` or `S` to watch that caller's screen.
This is the same live snapshot the web NodeSpy panel uses, refreshed
every second. `K` disconnects the selected caller, with an optional
reason they will see. It uses the same kick mechanism as NodeSpy and
the in-BBS Node Monitor, so the session ends within about 5 seconds and
the kick is recorded in the activity log.

The dashboard and node list refresh every 2 seconds. Nodes are colour
coded: active callers in bold, Away-From-Keyboard callers in yellow,
and in red a session that hasn't checked in for over 4 minutes (it is
close to dropping off the list).

### Logs

Type in the filter box and press `Enter` to show only matching lines.
The level picker narrows the view to warnings or errors. `/` jumps to
the filter box, `C` clears it and `F` pauses or resumes following. The
viewer reads `bbs.log` in small chunks and keeps at most 5,000 lines, so
a very large log can't use up memory. It also notices when the log is
rotated.

### Services

A read-only list of the `anetbbs*` systemd units. Press `Enter` or `J`
to see a unit's recent journal. Reading the journal usually needs your
account in the `systemd-journal` or `adm` group. To restart a service,
use `sudo systemctl restart <unit>` as usual. On hosts without systemd,
such as Docker, this view says so.

### Configure

**Quick editors** work entirely inside the console: Boards & Message
Areas, File Areas, File Area Categories, Scheduled Events and Login
Modules. Each list has Add, Edit, Delete and, where the order matters,
Move up/Move down. You can use the buttons or the keys `A`, `Enter`/`E`,
`D`, `-` and `+`. Forms have real **Save** and **Cancel** buttons
(`Tab` to reach them) as well as `Ctrl+S` and `Esc`. They apply the same
rules as `anetbbs-cfg`: required fields, JSON checks and duplicate-name
errors.

Every other `anetbbs-cfg` section, such as Users & Security, Echomail
and System, is listed under **Classic anetbbs-cfg**. Choosing one hands
the terminal to that section's classic screen and returns to the
console when you leave it.

## Themes and terminal size

Two themes are built in: **anet-modern** (dark slate and teal, the
default) and **anet-classic** (the blue-field, cyan-and-yellow look of
DOS-era sysop consoles). `T` switches between them. The command
palette (`Ctrl+P`, then type "theme") lists every built-in Textual
theme as well. The choice is saved in `DATA_DIR/console-settings.json`.

Terminals smaller than 100×30, including the classic 80×24, get a
compact layout. The sidebar is hidden (use the number keys), the stat
tiles become a single status line, and the spy view drops its border
so a full 80-column screen fits. Any terminal with 256 colours or
truecolor works best. Over SSH, make sure `TERM` is set to something
like `xterm-256color`.

## Building the add-on

`tools/build_console_addon.sh` builds `ANetBBS-Console-addon.tar.gz`
(plus a `.sha256` file). It downloads the libraries listed in
`tools/console_addon_requirements.txt`, which are pinned by version and
SHA-256 hash and resolved for Python 3.10, ANetBBS's minimum. It then
unpacks them into `_vendor/` next to the console's own files. Install
paths are restricted to a fixed allowlist in `anetbbs/web/addons.py`
that matches the script's file list. The asset name has no version in
it, so `CONSOLE_ADDON_URL`'s default keeps working after a rebuild. The
add-on's version is in its `README.txt` and `__init__.py`.
