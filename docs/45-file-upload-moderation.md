# File intake and moderation queue

Every upload from the web (gallery, file areas, Smart Upload, the SysOp
upload page) and from the terminal goes through one intake path. FTP is
the exception; see [FTP uploads](#ftp-uploads) below.

## Who may upload

An upload is refused before anything is written unless all of these hold:

- `FILE_UPLOADS_ENABLED=true` (the default). Set it to `false` to turn off
  every web and terminal upload.
- The account is active and not locked, and its access level is at least
  `FILE_UPLOAD_MIN_ACCESS_LEVEL` (default `0`) and the area's own upload
  level.
- With `REGISTRATION_REQUIRE_VERIFIED_EMAIL=true`, the account has a
  verified email address.
- The account's **No files** access flag is off (Admin → Users → edit).
- The file queue database upgrade has finished (see
  [Upgrades](#upgrades-and-recovery)).

## The moderation queue

The queue is off by default (`FILE_MOD_QUEUE_ENABLED=false`): uploads
publish straight away, as on older installs. Set it to `true` to hold
uploads from non-SysOp callers for review. SysOp uploads always publish
directly.

A held upload is private. It is not in the gallery, the file area, shares
or network distribution until a SysOp approves it. Review it under
**Admin → File Queue** (`/admin/file-queue/`):

- **Download** the private copy to check it.
- **Approve** publishes it. Approval checks the uploader's and the area's
  permissions again, runs the optional virus scan again and checks the
  archive. If any check fails, the upload stays pending and you can try
  again later. If a file with the same name is already in the area, the
  new one is published as `name-<queue id>.ext` instead of replacing it.
- **Reject** discards it.
- **Withdraw** takes a published upload down again: it disappears from
  the gallery and file area, its shares stop working and network
  distribution that hasn't started is cancelled. Copies already
  downloaded or sent out can't be recalled.
- The filters show pending, approved, rejected and withdrawn entries.

Virus scanning (ClamAV) stays optional. A detected infection is always
rejected; a missing scanner or a scanner error doesn't block publication
on its own.

Private copies live in `DATA_DIR/file-queue`. That directory must not be
inside, or contain, any file area's storage path or `UPLOADS_DIR`;
uploads and reviews are refused with an error until the overlap is fixed.

## Housekeeping at startup

When the web service starts it:

- finishes or rolls back any publication that a crash or power cut
  interrupted, using the small journal each publication writes first, so
  a file is never left half-published;
- removes private files nothing refers to any more: unfinished uploads
  older than a day and private copies of deleted entries.

When a publication can't use a hard link (for example the queue and the
area are on different filesystems or a NAS share), the file is copied
and synced to disk instead.

## Upgrades and recovery

The first start after upgrading to v1.1.95 or later upgrades the
`file_queue` table automatically. On SQLite the table is rebuilt with a
verified backup kept until the rebuild succeeds; queue history, published
files and pending uploads are kept as they are. On PostgreSQL the missing
column, nullable area and unique index are added in place. Other database
engines are not supported for this step.

If the upgrade can't complete, the BBS still starts, but uploads and queue
actions are switched off and Admin shows a warning; downloads keep
working. FTP uploads are refused too (QWK packet uploads are not
affected). Each service checks again about every 30 seconds, so once the
problem is fixed uploads come back on without a restart.

Fix the cause (file permissions, a full disk, or a database integrity
error reported in the log). To retry by hand on SQLite, stop **all** BBS
services first, then run:

```sh
python -m anetbbs.features.file_queue_schema \
  --database /absolute/path/to/anetbbs.db --offline-confirmed
```

`--offline-confirmed` is your statement that nothing else is writing to
the database; the command can't detect other writers. Start the services
again afterwards. Going back to an older ANetBBS version after this
upgrade needs a database backup from before it.

## FTP uploads

FTP uploads keep their own login, area permissions and overwrite
protection, and publish immediately: the moderation queue does not hold
them. If you use the queue, consider giving untrusted callers no FTP
upload access. QWK packet uploads use their own protocol and are not
affected by any of this.
