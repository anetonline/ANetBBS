# 43 — Web Terminal (ANetTerm modes and browser terminal)

ANetBBS has one browser terminal, ANetTerm, used in two places:

- **Door games** (`/games/<game>/play`): the door runs on the BBS and
  its screen is shown in the browser.
- **Web Terminal** (`/terminal/`, Tools menu): connects to this BBS or,
  when the SysOp permits it, external BBSes from the browser.

It is built on [xterm.js](https://xtermjs.org/) and modelled on SyncTERM
and fTelnet. No add-on or install is needed. The separate optional
[Enhanced Client](37-enhanced-client.md) is a different, menu-driven
client and is not affected.

## 1. SysOp mode and application boundary

In **Admin → Settings**, choose **ANetTerm mode**:

| Mode | Browser dial-out |
|------|------------------|
| Disabled (`off`) | Hides the tool, returns 404 for its page and rejects its Socket.IO namespace. |
| This BBS only (`local`) | Shows Connect with a server-selected Telnet destination. Browser host, port, SSL and Raw TCP fields are not offered or accepted. |
| This BBS and external servers (`external`) | Preserves the existing destination form, Telnet/Raw TCP and SSL choices, with the existing address and port rules. |

The selector uses the same `.env` writer as the other settings. The panel
shows both **saved** and **effective** modes. A save is pending until **all
web processes/workers have restarted**. Saving does not change policy in a
single worker while older workers keep another policy. The complete restart
closes existing ANetTerm connections, including external connections when
changing from external to local. Restart the service/container running the
web application; restarting only a separate Telnet or SMTP daemon does not
apply this setting. Door-game terminals use a separate path and are unaffected.

`WEB_TERMINAL_MODE=` is deliberately blank in `.env.example`: upgrades that
add missing example keys keep the previous effective behavior. An existing
`WEB_TERMINAL_ENABLED=false` stays disabled; other existing installations keep
external dial-out. An explicit valid mode takes precedence over that legacy
flag. An invalid explicit mode disables dial-out.

The local destination is configured on the server:

```ini
WEB_TERMINAL_MODE=local
WEB_TERMINAL_LOCAL_HOST=127.0.0.1
WEB_TERMINAL_LOCAL_PORT=
```

A blank local port follows `TELNET_PORT` (normally 2233), preserving custom
installation ports. It speaks Telnet without SSL. Address safety and blocked
port rules still apply; the configured local port is the loopback exception.
Loopback means the web process's network namespace. A separate terminal
container must share that namespace or be reachable through the configured,
permitted destination. This setting does not publish a Telnet port.

If a separate terminal container uses `network_mode: container:web`, recreate
that dependent container after the web service/container restarts or is replaced.
An existing peer can retain the previous network namespace even when Docker
reuses the web container ID. Before reopening access, verify that both processes
share the same network namespace and that the configured local Telnet endpoint
is reachable from the web process. Include this dependency in planned updates
and recovery after an unexpected Docker restart.

Process environment values take precedence over `.env`, as with other settings.
If Docker or another supervisor supplies `WEB_TERMINAL_MODE`, keep that override
aligned with the selected value or remove it to let the panel manage the mode.
The effective-mode display identifies a value that has not taken effect after
a restart.

## 2. What it does

- **Authentic screen.** A fixed 80×25 screen in the CGA palette and the
  IBM VGA font (int10h's aspect-corrected Ac437 version, so the screen
  has the 4:3 shape of the original CRT). CP437 block and box-drawing
  characters are drawn as solid shapes, so ANSI art has no seams or
  gaps.
- **Sixel graphics.** Shown in place, scaled to the screen's zoom.
- **SyncTERM pixel graphics.** The SyncTERM Application Program
  Commands a BBS uses to draw PPM and JPEG XL images and to cache them
  for the rest of the session: `SyncTERM:C;S` / `C;L` / `C;DrawPPM` /
  `C;DrawJXL` / `C;Load…` / `P;Copy` / `P;Paste`, with masks, flip and
  zoom. The behaviour follows SyncTERM's own source.
- **JPEG XL.** Decoded by the browser where it can (Safari, current
  Chrome). Elsewhere a WebAssembly decoder (jxl-oxide) is fetched from
  jsDelivr the first time a BBS sends a JPEG XL image. The browser
  checks it against a fixed SHA-384 hash before running it.
- **Scrollback.** Lines that scroll off the top are kept (2,000 by
  default). Browse them with the mouse wheel or **Shift+PgUp /
  Shift+PgDn** while the live screen keeps updating underneath. A yellow
  SCROLLBACK tag shows when you are looking at the past. **End**, **Esc**
  or any other key returns to the live screen. As in SyncTERM, clearing
  the screen (`ESC[2J` or a form feed) moves the screen into scrollback
  before clearing it, so earlier menus and screens stay there to scroll
  back to. Empty rows at the bottom are left out. A form feed clears the
  screen and homes the cursor, as BBS terminals do.
- **ANSI-BBS line wrap.** A character in column 80 moves the cursor to
  the next line at once, as in ANSI.SYS and SyncTERM. xterm.js would
  otherwise wait for the next character, and BBS art and door screens
  drawn for 80 columns depend on the immediate wrap.
- **Toolbar.** Zoom (Fit, or 1×–3×), scrollback length, the SyncTERM
  graphics switch, Save .ans (downloads the session so far as a CP437
  ANSI file), and full screen. Settings are saved in the browser.
- **Keys.** Backspace sends BS (0x08), as BBS software expects.
  **Ctrl+Shift+C / Ctrl+Shift+V** copy and paste. Plain Ctrl+C goes to
  the BBS.

## 3. How BBSes recognise it

Synchronet, and other software that uses Synchronet's `cterm_lib.js`,
only sends sixel, PPM or JPEG XL graphics to a terminal that identifies
as CTerm-compatible (SyncTERM's terminal engine). With **SyncTERM
graphics** on (the default), ANetTerm answers like SyncTERM:

| Query | Answer |
|-------|--------|
| `CSI c` (device attributes) | `CSI = 67;84;101;114;109;1;318;1 c`: "CTerm" revision 1.318, plus a fork number, as `cterm.adoc` asks of compatible terminals |
| `CSI < c` (CTerm attributes) | `CSI < 0;4 c`: pixel operations only. No loadable fonts, palette changes or iCE colours are claimed. |
| `CSI = 1…7 n` | Font state, mode, 8×16 character size, LCF and audio reports |
| `CSI 14/16/18 t`, `CSI ? 2;1 S` | 640×400 pixels, 8×16 cells, 80×25 |
| `APC SyncTERM:Q;JXL` | `CSI = 1;1 - n` when JPEG XL can be decoded |

Pixel sizes are always reported in SyncTERM's 640×400 space, and images
are scaled to the zoom you choose. An image therefore covers the
character cells the BBS expects at any zoom. ANetTerm doesn't answer
`SyncTERM:VER` or the audio APCs, because it doesn't support those.

Turn **SyncTERM graphics** off to make ANetTerm answer as a plain
xterm-style terminal with sixel support (`CSI ? 62;4;9;22 c`). The
change applies from the next connection.

ANetBBS's own sixel features (RSS images, profiles) recognise both
forms.

## 4. Dial-out (Web Terminal)

The Web Terminal speaks **telnet** by default. It agrees to binary mode
and suppress-go-ahead, lets the BBS echo, reports its terminal type as
`ansi-bbs`, then `ansi`, then `cp437` (the same list fTelnet uses), and
sends the window size (80×25). The **Local echo** box follows the BBS's
echo setting automatically, and you can still change it by hand. Choose
**Raw TCP** for a service that doesn't speak telnet. Keystrokes are sent
as CP437.

The SSRF and port rules from earlier releases are unchanged. The Web
Terminal can't reach private or internal addresses, except this BBS's
own telnet, SSH and rlogin ports on loopback, and it refuses mail,
database and similar ports. `WEB_TERMINAL_BLOCKED_PORTS` changes that
port list.

## 5. Content Security Policy

These two pages get a slightly wider policy than the rest of the site:
`'wasm-unsafe-eval'` (WebAssembly compilation only, not JavaScript
`eval`) and `https://cdn.jsdelivr.net` in `connect-src`. Both exist so
the JPEG XL decoder can load. xterm.js, its add-ons and the Socket.IO
client come from jsDelivr pinned to exact versions, with SRI hashes, in
`anetbbs/templates/_anetterm_assets.html`.

## 6. Files

| File | Purpose |
|------|---------|
| `anetbbs/static/js/anetterm/anetterm.js` | Terminal, CTerm replies, image placement, toolbar, scrollback |
| `anetbbs/static/js/anetterm/syncterm.js` | SyncTERM APC protocol, PPM/PBM decoding, MD5, blitting (no DOM, tested under Node) |
| `anetbbs/static/css/anetterm.css` | Look of the terminal frame and toolbar |
| `anetbbs/web/telnet_client.py` | Telnet option negotiation for dial-out |
| `anetbbs/static/js/vendor/jxl-oxide/` | JPEG XL decoder bindings (MIT or Apache-2.0) |
