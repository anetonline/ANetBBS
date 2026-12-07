# Add-ons (Admin → Add-ons)

One admin page for the optional, not-in-the-stock-release pieces --
including [ANetBBS Console](42-anetbbs-console.md), [Lightbar Door Menus](41-lightbar-door-menus.md), the [Enhanced Client](37-enhanced-client.md) and the
[TheDraw font pack](36-ansi-editor.md#thedraw-tdf-font-picker) -- each
fetched from a GitHub Release asset URL you configure, with a single
**Download & Install** button per item instead of a manual scp +
extract.

Nothing here is fetched automatically or on a schedule. The page just
shows, for each add-on: whether it's already installed, whether a
Release URL is configured for it, and (if configured) a button that
downloads and extracts it on click.

## ANetBBS Console

[ANetBBS Console](42-anetbbs-console.md) is a full-screen sysop console
started with `anetbbs-console` from a shell on the BBS host. It includes
a live dashboard, node spy and kick, a log viewer, service status and
configuration editors. Installing it needs no restart. It is stored
under `DATA_DIR/addons/console/` together with its own copy of the
Textual library, and reinstalling replaces that directory as a whole.
`CONSOLE_ADDON_URL` selects the package and `CONSOLE_ADDON_SHA256` is
its optional integrity pin.

## Lightbar Door Menus

[Lightbar Door Menus](41-lightbar-door-menus.md) adds scrollable game
menus and category submenus across the supported terminal modes. Install
it, then enable **Use Lightbar Door Menus** on its card. The switch is
off by default, takes effect on the next Games visit and needs no restart.
When on, it bypasses game-menu artwork; off restores the normal menus.

The optional renderer is stored under `DATA_DIR/addons/lightbar_doors/`,
shared by the web and terminal services and preserved across core updates.
`LIGHTBAR_DOORS_ADDON_URL` selects the package and
`LIGHTBAR_DOORS_ADDON_SHA256` is its optional integrity pin.

## Enhanced Client

Works like the other add-ons. `ENHANCED_CLIENT_ADDON_URL` defaults to
the version-less `ANetBBS-EnhancedClient-addon.tar.gz` on the `addons`
release, and `ENHANCED_CLIENT_ADDON_SHA256` is its optional integrity
pin. Installing writes the files, keeping their `anetbbs/...` layout,
to `DATA_DIR/addons/enhanced_client/`. Only paths on a fixed allowlist,
kept in sync with `tools/build_enhanced_client_addon.sh`, are written,
and a reinstall swaps in a fresh copy. Core upgrades leave it in place.

The card has a **Run the Enhanced Client listener** switch.
`ENHANCED_ENABLED=true` in the environment still works too. The listener
starts with `anetbbs.service`, so after installing or changing the
switch, restart it: `sudo systemctl restart anetbbs.service`. The page
reminds you. See [37 — Enhanced Client](37-enhanced-client.md) for what
is in the package and how to use it.

## TheDraw Font Pack

`TDF_FONTS_PACK_URL` is the same kind of setting (see
[36 — Web ANSI Editor](36-ansi-editor.md) for details) and also
defaults to a real public Release asset out of the box -- install from
here or from the editor's own font picker panel, both trigger the
exact same download-and-extract. No restart needed: the font picker
scans `TDF_FONTS_DIR` fresh on every request.

## Download integrity

Each add-on's URL setting has a matching optional SHA-256 pin:
`CONSOLE_ADDON_SHA256`, `ENHANCED_CLIENT_ADDON_SHA256`,
`LIGHTBAR_DOORS_ADDON_SHA256`, and `TDF_FONTS_PACK_SHA256`. Set it
(64 hex characters) in `.env` and restart the web service; the download
is then refused unless it matches exactly. Without a pin, the URL must be
https. Plain http is accepted only when a pin is set, or when the host
is this machine (`127.0.0.1`, `::1`, `localhost`). The same rule
applies to the ANSI editor's font picker, which uses this install
route.

## Why no sudo, no service restart triggered automatically

ANetBBS's full self-upgrade mechanism (Admin → Check for Updates) uses
a privileged wrapper script invoked via plain `sudo` -- the wrapper
puts itself into a detached systemd unit internally once it's
running, so it survives the web service's own restart partway through
-- because a self-upgrade replaces every file in the install and must
swap atomically out from under the running service. An add-on install
only writes a small, fixed set of files under its own folder in the
data directory (or the font directory) and never touches the program
files -- the
same permission level the web process already writes `TDF_FONTS_DIR`,
the database, and the log file with is enough, so this page adds no
new privilege-escalation surface at all. Where a restart genuinely
matters (Enhanced Client), the page tells you the exact command to run
yourself, the same way Admin → Settings already does for other
restart-requiring changes.
