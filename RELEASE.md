# ANetBBS v1.2.10 — macOS support (new), Spanish Settings and Tools pages, ANetDRAW v0.3.2

- macOS (new): ANetBBS now installs natively on Apple Silicon Macs
  (M1 and later) running macOS 15 or 26. `install-macos.sh` uses
  Homebrew for its packages and runs each service under launchd as a
  hidden service account, so the BBS starts at boot like it does on
  Linux and FreeBSD. It offers the same production, behind-a-proxy and
  test setups, including nginx and HTTPS. `update-macos.sh` updates an
  install, and the web admin's Upgrade, Restore and restart buttons
  work too. `docs/INSTALL-MACOS.md` covers the installer, and
  `docs/INSTALL-MACOS-MANUAL.md` covers installing by hand.
  Intel Macs are not supported: Homebrew no longer builds packages for
  them, and the install guide explains why.
  This is the first macOS release. Every install mode, update, upgrade
  and uninstall has been tested on Apple Silicon macOS 15 and 26
  machines in GitHub's automated tests, but not yet on a sysop's own
  Mac. Reports from Mac sysops are welcome.
- ANetDRAW: the bundled ANSI editor is now v0.3.2, which fixes ZMODEM
  uploads and downloads that could fail on slow or busy connections,
  and mouse clicks that were sometimes typed as text. Macs get
  ANetDRAW's own macOS build. Bundled Linux door programs are no
  longer offered on a Mac.
- Spanish: the System Settings page and the five Tools pages are now
  translated, including the restart notices.
- File transfers: lrzsz installs that keep the `l` program names
  (`lsz`, `lrz`, ...) now offer every protocol, not just ZMODEM. The
  hint shown when lrzsz is missing names the right package tool for
  the system.
- Synchronet doors: `file_getcase()` now returns a file's real spelling
  on case-insensitive disks, as Synchronet does.
- Control page: the SYSTAT (UDP) check works on systems without `/proc`
  (FreeBSD and Windows), where it always showed the port as down.
- Settings: without `NODEJS_PATH` or `DOSBOX_PATH` in `.env`, the
  defaults now match where FreeBSD and macOS install those programs.
- SYSTAT: shutting the service down no longer logs an error when a
  connection is closed at the same moment.
- FreeBSD: `update-freebsd.sh` no longer prints a harmless `chmod` error
  while updating doors.
