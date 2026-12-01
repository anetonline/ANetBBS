# Lightbar Door Menus

Lightbar Door Menus is an optional terminal-menu add-on for ANetBBS
v1.1.84 or later. It provides a scrollable Game Center, door list and
category submenus. The stock menus remain the default.

## Install and enable

1. Upgrade the ANetBBS core to v1.1.84 or later.
2. Open **Admin → Add-ons → Lightbar Door Menus**.
3. Click **Download & Install**.
4. Turn on **Use Lightbar Door Menus**.
5. Open Games from a terminal session. The setting takes effect on the
   next Games visit; no service restart is required.

The package is the `ANetBBS-LightbarDoors-addon-v1.0.0.tar.gz` asset on
[ANetBBS Add-on Assets](https://github.com/anetonline/ANetBBS/releases/tag/addons).
`LIGHTBAR_DOORS_ADDON_URL` can point at a different HTTPS mirror.
`LIGHTBAR_DOORS_ADDON_SHA256` is an optional SHA-256 pin, following the
same download-integrity rules as the other [add-ons](38-addons.md).

Downloading does not enable it. To restore your regular game menus,
turn **Use Lightbar Door Menus** off. The add-on does not edit or delete
any existing artwork or menu definitions.

## Menu precedence

While installed and enabled, the add-on replaces the Game Center and
door-category menu presentation. It bypasses custom `.ans`, wide ANSI,
`.asc`, and other menu artwork under `data/text/`, `data/text/menus/`
and the matching `data/mods/text/` directories, as well as the saved
Game Center screen. Turning it off restores normal menu precedence.
Other BBS menus and in-game screens are unaffected.

The catalog still comes from **Admin → Games** and its categories:
active games, access requirements, ordering and category **Show as a
submenu** settings are reused. Game numbers retain their configured
sort-order values. Launching uses the existing door runner, accounting
and activity tracking; this add-on changes the menu, not the games.
Parent and category selections are remembered while browsing and after
returning from a game.

## Terminal sizes and modes

Every output row stops at **the reported column count minus one**:
80-column clients use 79 columns, 132-column clients use 131, and
40-column PETSCII clients use 39. The last physical column is never
printed into. The viewport uses the reported height and reserves the
last row to avoid accidental scrolling.

| Terminal | Menu presentation |
| --- | --- |
| ANSI / CP437 | Colored frame, blue selected row, scrollable list |
| Wide ANSI, such as 132×37 | 131-column layout with a selected-game details panel |
| Other negotiated sizes | Viewport adapts to width and height; narrow screens use a compact layout |
| Enhanced Client | The same cursor-addressed screen rendered by its existing terminal canvas; keyboard navigation |
| ASCII-only | ASCII frames and a visible `>` marker, redrawn as bounded pages without ANSI escapes |
| PETSCII, 40 or 80 columns | Native Commodore colors, reverse selection and cursor controls; no ANSI cursor codes |

PETSCII retains its current game availability: Number Guessing and
Back. This add-on does not make ANSI door games PETSCII-compatible.
It provides a native menu path that future PETSCII game support can use.

The active menu adjusts after a negotiated resize and the next keypress.
Cursor-capable clients redraw changed rows instead of clearing the
whole screen for each selection move.

## Controls

| Action | Keys |
| --- | --- |
| Move selection | Up/Down or K/J |
| Page through a long list | Page Up/Page Down or P/N |
| First/last entry | Home/End or G/E |
| Select / launch | Enter or Right |
| Select a configured game number | Type the number, then Enter |
| Back | Esc, Left, B or Q |
| PETSCII navigation | Native cursor keys; F1/F3 page, F5/F7 first/last; Return selects |

ASCII clients can use K/J and P/N when their terminal has no arrow keys.
Empty categories remain safe to leave with Enter or Back.

## Storage and upgrades

The installer writes only the add-on's allowlisted files under
`DATA_DIR/addons/lightbar_doors/`. The toggle is saved atomically in
`DATA_DIR/lightbar-door-menus.json`. Web and terminal processes must
share the same DATA_DIR, as they do for the normal BBS data.

Keeping the package in DATA_DIR makes it persist across core upgrades
and makes it available to the separate services in a Docker Compose
installation. The stock release archive and Docker image exclude the
optional renderer. Git source checkouts contain the authoring files,
but the add-on remains off until installed and enabled.

If enabled files are absent or a renderer fails to load, ANetBBS logs
the problem where applicable and uses the existing game menus.
Disconnections still end the session normally.

## Building the asset

From the source checkout:

```bash
bash tools/build_lightbar_doors_addon.sh
```

The script writes the versioned `.tar.gz` and `.sha256` to `/tmp`
(or `ANETBBS_ADDON_OUT_DIR`). It uses a fixed manifest, excluding
runtime data, caches and unrelated source. Publish these files on the
`addons` GitHub Release; this is separate from the ANetBBS core package.
