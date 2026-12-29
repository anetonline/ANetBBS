# ANetBBS v1.2.11 — Faster with many callers, update.sh and install.sh fixes

- Performance: the telnet, SSH, rlogin and PETSCII server stays
  responsive with many callers on small hardware. On a Raspberry Pi 3
  with 40 callers pressing keys nonstop, the median time for a keypress
  to answer went from 5.6 seconds to 0.8 seconds, and login from 28
  seconds to 8 seconds. With 20 callers it is now under 0.2 seconds.
  - Node Spy only records a caller's screen while a sysop is watching
    that node, instead of every caller's screen all the time.
  - Password checks run in the background, a few at a time, so one
    caller logging in no longer pauses everyone else.
  - The board list, thread list and Who's Online each load in one
    database query.
  - A caller's node status and Who's Online entry are saved at most
    once every 2 seconds, not on every keypress. Who's Online can lag
    by up to 2 seconds.
  - The file list checks the caller's account once, not once per file
    area. File area access rules are unchanged.
- SSH: logins no longer stall when the BBS is busy, and SSH callers no
  longer receive telnet setup bytes when they connect.
- Login limits: a successful login no longer counts toward its
  address's failed-login limit, on the terminal or the web, so callers
  who share an address are less likely to be locked out.
- New `LOOP_STALL_WARN_MS` setting (default 500, 0 turns it off): when
  the terminal server stops answering callers for longer than this, the
  log says for how long and which part of ANetBBS was running.
- update.sh: `--install-dir` given without a folder now stops with an
  error. Before, it ran forever at full CPU.
- install.sh: no longer warns about the nginx security fix on Debian
  and Ubuntu systems whose nginx package already includes it.
- ANetBBS Console add-on 1.0.1: uses much less CPU while idle, and its
  Node Spy view works with the change above. Sysops using the Console
  add-on should update it from Admin → Add-ons after upgrading; the
  older add-on's Node Spy view stays blank.
