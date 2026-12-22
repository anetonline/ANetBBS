# ANetBBS v1.2.6 — FreeBSD by hand, safer web port, clearer MRC errors

- FreeBSD: a new page, "Installing on FreeBSD by hand", explains what
  `install-freebsd.sh` does and why, which parts run as root, and what
  connects out. It then walks through the same install one step at a
  time, for sysops who would rather not run an installer script as root.
  It also covers trying ANetBBS without root, upgrading by hand, and
  removing it.
- Web server: when nginx is set up in front of the website, new installs
  now have the website listen only on this machine, so it can be reached
  only through nginx. Existing installs are not changed. The updater and
  the Preflight Checklist now warn when the website's port is open to
  other machines while nginx is in front, including on older setups
  whose service file sets its own address.
- MRC: when the MRC bridge can't check a website login, for example
  because it can't read the BBS settings, it now logs the actual reason,
  and the browser gets "MRC bridge can't check BBS logins right now".
  Before, every web MRC visitor was told their login had expired.
- Updater: it now warns when a BBS service runs as a different account
  from the one that owns the BBS files. Such a service may not be able
  to read the BBS settings.
