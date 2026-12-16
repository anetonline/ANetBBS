# ANetBBS v1.2.0 — Native Windows version, MRC matches uMRC, DOS door fixes

### Native Windows version

- New: ANetBBS runs natively on 64-bit Windows 10 (version 1809 or
  newer), Windows 11 and Windows Server 2019 or newer, with no WSL or
  Docker. A small installer (about 8 MB) sets up the BBS in `C:\ANetBBS`
  and runs it as a Windows service. Requirements, measured on a running
  install, are in [INSTALL-WINDOWS.md](docs/INSTALL-WINDOWS.md#requirements).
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
