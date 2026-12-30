# ANetBBS v1.2.13 — FreeBSD on a Raspberry Pi, door and installer fixes

- FreeBSD: `install-freebsd.sh` now works on a Raspberry Pi 3 (1 GB of
  memory). Before, pip compiled the `cryptography` library from source,
  which needs more memory than the board has: after about two hours the
  compiler was stopped and the install failed. `cryptography` and
  `bcrypt` now come ready-made from FreeBSD's packages
  (`py312-cryptography`, `py312-bcrypt`), and the install takes about
  nine minutes on that board. Other machines install faster too. FreeBSD
  arm64 is now tested, so the installer no longer warns about it, and
  both FreeBSD install guides are updated to match.
- Installers: when the Python environment failed to install,
  `install.sh` and `install-freebsd.sh` still ended with "Your BBS is
  ready!" and showed a sysop password for an account that had not been
  created. They now say the install did not finish, show no password,
  and exit with an error. If only the web health check fails (a slow
  first start), they say to check the web service instead.
- Doors: a door that ended at once (one that could not start, for
  example) was not always cleaned up: its terminal connection and temp
  files could be left behind. On FreeBSD this happened every time. Such
  a door is now always cleaned up fully.
- Doors: on FreeBSD and macOS, the reason a door could not start was not
  written to the door's error log when the door was started from the
  website. It now is.
