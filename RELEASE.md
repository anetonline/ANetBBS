# ANetBBS v1.2.15 — Clean stops, with callers online

- Stopping, restarting or updating the BBS while someone was connected
  could take 90 seconds on Python 3.12 or later, after which the BBS was
  killed. Terminal workers took about 12 seconds. The BBS now hangs up on
  its callers and stops within seconds.
- Doors: at a stop, systemd also ended running doors at once, so a game
  could be lost instead of saved. Doors now get the same time to save as
  after a hang-up (up to 10 seconds). `anetbbs.service` has two new
  settings for this, `KillMode=mixed` and `TimeoutStopSec=45`. Updating
  adds them to an existing install, unless the sysop has set them.
- MRC bridge: a connected chat client could hold up a stop for 45
  seconds, or for good. The bridge now signs off from the hub and stops
  at once, and web and terminal chat reconnect by themselves.
- Downloads: asking for a file's checksum no longer writes a file on the
  server, and a large file is read only once until it changes. A
  published `.sha256` file next to a download is still used if it holds a
  real SHA-256 checksum.
