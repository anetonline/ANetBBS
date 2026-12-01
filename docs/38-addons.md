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

`ENHANCED_CLIENT_ADDON_URL` already defaults to a direct-download URL
for `ANetBBS-EnhancedClient-addon-<version>.tar.gz` on the upstream
repo's own `addons` Release (see
[37 — Enhanced Client](37-enhanced-client.md) for what's in that
archive and how it's built), so a stock install's button works with no
configuration -- override it to point at a different version or a
self-hosted mirror if needed. Installing writes the archive's files to
their real paths under the install root -- only paths matching a fixed
allowlist kept in sync with `tools/build_enhanced_client_addon.sh`'s
own file manifest; anything else in the archive is skipped and never
written, regardless of what the archive claims to contain.

**A restart is required afterward** (`sudo systemctl restart
anetbbs.service`) -- the install response says so plainly. This isn't
a file-permission limitation; it's simply that Python only imports
`enhanced_server.py` once, at process startup, so a process already
running won't pick up a just-added file. You still need to set
`ENHANCED_ENABLED=true` separately, same as a by-hand install.

## TheDraw Font Pack

`TDF_FONTS_PACK_URL` is the same kind of setting (see
[36 — Web ANSI Editor](36-ansi-editor.md) for details) and also
defaults to a real public Release asset out of the box -- install from
here or from the editor's own font picker panel, both trigger the
exact same download-and-extract. No restart needed: the font picker
scans `TDF_FONTS_DIR` fresh on every request.

## Download integrity

Each add-on's URL setting has a matching optional SHA-256 pin:
`ENHANCED_CLIENT_ADDON_SHA256`, `LIGHTBAR_DOORS_ADDON_SHA256`, and
`TDF_FONTS_PACK_SHA256`. Set it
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
only *adds* a small, fixed set of new files under well-known
subdirectories and never touches or replaces anything existing -- the
same permission level the web process already writes `TDF_FONTS_DIR`,
the database, and the log file with is enough, so this page adds no
new privilege-escalation surface at all. Where a restart genuinely
matters (Enhanced Client), the page tells you the exact command to run
yourself, the same way Admin → Settings already does for other
restart-requiring changes.
