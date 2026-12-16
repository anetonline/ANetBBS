# ANetBBS v1.2.1 — Faster Windows updates, Control Center fixes

### Windows updates

- Changed: a Windows update keeps the installed Python and its libraries
  when the new release needs the same ones: the same Python version, with
  libraries that meet `requirements.txt` and pass `pip check`, as
  `update.sh`'s `pip install -r` does on Linux. Every update used to
  download Python and reinstall all its libraries, which took about four
  minutes with the BBS stopped.
- Changed: when a new Python is needed, Setup builds it beside the
  running one, and unpacks Node.js, DOSBox-X, SEXYZ and ClamAV the same
  way, while the BBS stays on the air. The BBS is stopped only to swap
  folders and copy the program files, and is started again before
  Setup resets the folder permissions, the sysop command launchers and
  the firewall rules. On a test machine the BBS was off the air for
  under 30 seconds, down from about six and a half minutes.
- Changed: Node.js, DOSBox-X, SEXYZ and ClamAV are downloaded only when
  their pinned version changes. An installed one is kept up to date even
  if its box was unticked on a later run, and on an upgrade its box now
  shows ticked and greyed out. The first update from v1.2.0 downloads
  them once more, before the BBS is stopped.
- Fixed: an update could switch the ClamAV program back on after the
  sysop had turned it off; it is now switched on only when Setup first
  installs ClamAV.
- New: Setup writes each step of its setup stage, and how long it took,
  to `logs\setup.log`.

### Control Center

- Fixed: the Control Center window open during an update kept showing
  "Installing" after the update was done, because it belonged to the
  tray app Setup had closed. The window now says the update is running;
  when Setup finishes, the new tray closes the old window and opens a
  new one. A window whose tray app has gone for any other reason says so
  and offers to close.
- Fixed: the tray app started a new PowerShell firewall check every
  5 seconds while earlier ones, which can take 8 seconds or more, were
  still running. The processes piled up and kept Microsoft Defender
  busy. Only one check runs at a time now, and a failed check is not
  retried on every refresh.
- Fixed: if Setup stopped part-way through an update started from the
  Control Center, the tray app stayed closed; Setup now brings it back.

### Setup

- New: Setup's services page asks about inter-BBS instant messages
  (MSP, port 18, and SYSTAT, port 11), unticked by default, as
  `install.sh` does on Linux. Unattended installs take `"msp": true` in
  the answers file.

### Other changes

- Windows CI runs each test file in its own Python, so a test that hangs
  on Windows' event loop no longer stops the whole run.
- Linux installs have no changes in this release apart from the version
  number.
