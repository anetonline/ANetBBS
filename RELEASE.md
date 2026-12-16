# ANetBBS v1.2.3 — Fix for upgrades and installs hanging

- Fixed: upgrading to v1.2.2 (Admin → Upgrades or `update.sh`) stopped at
  "Verifying anetbbs package imports..." and never finished, with the
  BBS's services already stopped; a fresh `install.sh` stopped at the same
  check. The check loads both the BBS and the web application in one
  Python process. The web application's eventlet library then took over
  the background thread that v1.2.2 added for writing log lines, and
  Python waited for that thread forever when the check exited. Python
  now waits at most 5 seconds for that thread at exit, and not at all once
  eventlet has taken over, so the check finishes. The running BBS and MRC
  bridge were not affected.
- If an upgrade to v1.2.2 is stuck at that step, stop the check's Python
  process (`pgrep -af "from anetbbs.main import main"`, then `sudo kill`
  the `python` one, not the `runuser` one); the upgrade then continues
  and restarts the services. It may report the import check as failed:
  that warning is expected after the stop.
