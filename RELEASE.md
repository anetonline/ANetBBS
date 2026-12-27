# ANetBBS v1.2.9 — Doors save over telnet/SSH, ebook reader no longer freezes callers

- Ebook reader: choosing Classics could stop at "Loading classics", and
  while the book site was slow every telnet, SSH and PETSCII caller's
  screen froze with it, along with web MRC chat. The Classics list now
  comes from the built-in list without going online. Searches and book
  downloads run in the background with shorter time limits, so one
  slow reader no longer holds up anyone else. When the search site
  can't be reached, a book is fetched straight from Project Gutenberg.
  Two callers opening the same book download it once.
- Terminal: three more network waits that could hold up every caller
  now run in the background too: RSS images, QWK hub calls, and the
  address lookup when dialling out.
- Doors: a door that saves in its own folder (BBS Golf, for example)
  worked from the web terminal but failed over telnet/SSH with
  "Read-only file system". The telnet/SSH service may now write
  `doors/`, the bundled doors' save folders and any folders listed in
  `DOOR_WRITE_PATHS` in `.env`. The program files and `.env` stay
  read-only. Before, `update.sh` changed this only on new installs, so
  existing installs never got the fix. It now updates the setting on
  every run.
  **Upgrading:** if a door that saves files lives outside `doors/`, add
  its folder to `DOOR_WRITE_PATHS` in `.env` before running `update.sh`.
- Doors: launches are tidier and safer.
  - Every launch gets its own private scratch folder. Drop files can be
    read only by the BBS and are removed after the door exits.
  - On Linux, a door is hung up and given time to save before it is
    ended.
  - The daily cleanup no longer frees the node of a door that is still
    running.
  - A door over telnet/SSH now gets the caller's real screen size, and
    the terminal, the environment and the drop file always agree.
    DOS, Synchronet JavaScript and web-terminal doors stay at 80x25, and
    `DOOR_FORCE_80X25` in `.env` pins any door to 80x25.
  - A native door's error output is also kept in
    `logs/door_<slug>_node<N>.log`, so a door that fails to start leaves
    a record.
  - Menu commands that run programs now use the same drop file,
    environment and hang-up handling as doors.
- Drop files: checked against how OpenDoors and Synchronet read them.
  - New `door32.sys.local` type for current OpenDoors doors.
  - CHAIN.TXT's time left no longer wraps to a wrong value.
  - DOOR.SYS (GAP) no longer shows the caller as already expired.
  - DORINFO1.DEF carries the network type and the configured sysop
    name, and SFDOORS.DAT the COM port and sysop-next flag.
  - BBSDEV.DRP text fields follow its spec.
  - The classic drop files are written in CP437.
  - New user names can no longer start or end with a space. Existing
    ones are left alone.
- AFK screensaver: on a slow connection or a busy server, a key press
  sometimes didn't dismiss the screensaver. It now always does.
- Uninstall: `install.sh --uninstall` now also removes the service
  settings that `update.sh` adds next to each service. Before, they were
  left behind, and an old install's door write folders still applied
  after a fresh install. Settings a sysop added with `systemctl edit`
  are kept.
