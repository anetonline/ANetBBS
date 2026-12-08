# ANetBBS v1.1.97 — Faster terminal file areas, file upload upgrade fix, documentation cleanup

- Faster: terminal (SSH/telnet/PETSCII) file areas now use the same
  saved listings as the web pages (v1.1.82). Opening an area, the area
  list, and every redraw of the file browser previously rescanned the
  area's folder, which was very slow for large areas or areas on a NAS.
  A first visit to an area waits briefly for the background scan.
- Fixed: on some installs the file queue upgrade from v1.1.95 refused to
  run at startup ("Unexpected file_queue foreign keys"), leaving file
  uploads disabled. Databases that had briefly run interim builds of the
  moderated-upload work have the new queue column without its database
  constraints; the upgrade now recognises that layout and finishes it,
  provided the column was never used. A column that already holds
  values still stops for manual review. Downloads were never affected.
- Fixed: an internal maintainer notes page could appear in the web
  Documentation section on upgraded installs, because updates never
  delete files removed from a release. The page is no longer listed or
  served, and the file is no longer part of the release.

