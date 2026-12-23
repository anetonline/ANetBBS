# ANetBBS v1.2.8 — BinkP transcript privacy, backup restore on linked installs

- BinkP: poll transcripts no longer record login data. The session
  password, or the CRAM-MD5 challenge and response, is shown as
  [REDACTED] in new transcripts, both for polls this system makes and
  for sessions other systems open with it. Logins themselves work as
  before. Transcripts saved by earlier versions are cleaned the same
  way when the BBS starts. (PR #68, contributed by komete4)
- Backups: on an install whose folder is reached through a link (for
  example an install folder moved to a bigger disk and linked back), the
  web admin's backup Restore buttons were always refused, and so was
  Delete for older backups that need the restore helper. On such an
  install, the safety check that stops a database restore while a
  running service is using a different database also missed the open
  database, so it did not stop the restore. Both now work on linked
  installs, on Linux and FreeBSD. Installs not reached through a link
  were not affected.
