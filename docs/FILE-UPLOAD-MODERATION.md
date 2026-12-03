# File upload moderation and publication

The file library uses one intake policy for gallery, file-area, Smart Upload,
SysOp and terminal contributions. The existing account and area permissions
still apply. Changing an upload route does not bypass moderation.

Set `FILE_MOD_QUEUE_ENABLED=true` to hold ordinary users' contributions for
SysOp review. A pending contribution has a private queue entry and payload,
including when submitted to the top-level gallery without an area. It is not
a published gallery record, area file, share or queued network distribution.
Only a SysOp can download the private review attachment or approve it.

Pending intake does not claim that the file has been scanned. Approval runs a
new scan and archive-integrity check, and rechecks the contributor and area
permissions. Publication requires a completed **clean** scanner result.
Missing scanners, errors, timeouts, skipped/encrypted content and infections
do not authorize publication. A failed approval leaves the contribution
private and pending for review or retry. Direct and SysOp uploads require the
same successful validation; disabling the moderation queue does not disable
the publication checks. No antivirus engine or signatures are bundled by this
feature. Configure a working `CLAMSCAN_PATH` and maintain its signatures.

One approved publication records the original contributor and points to the
same binary served by the gallery and area. Repeated approval does not create
another publication. Replacement and withdrawal coordinate with readers;
withdrawal hides the gallery and area entry, revokes shared links and cancels
distribution that has not already been admitted. It cannot retrieve copies
already downloaded or distributed. A transfer already admitted under the
publication lock can finish using its opened file descriptor or, for terminal
transfers, its private copied snapshot.

The Compact/Full description controls and background NAS listings remain
available. Cached or in-flight listings do not authorize a download or make
a private/withdrawn contribution public. Publication changes invalidate the
listing generation; visibility also checks current database state while NAS
refresh is pending or unavailable.

## Storage and migration

Keep private queue storage outside public file roots. Private and published
storage may use different filesystems. Publication and restoration stage a
complete hidden file on the destination filesystem before atomic replacement;
public storage must support the required exclusive hardlinks and locks.
Unsupported storage fails closed. An unfinished publication journal blocks
new publication and guarded file reads until its state is explicitly
reconciled. Previously cached listing metadata can remain visible; it does
not authorize a file download. Do not delete the marker merely to bypass
the publication or download check.

An existing database needs the queue migration: `file_area_id` becomes nullable
and `published_upload_id` links a queue decision to one publication. Application
startup checks existing queue schemas without changing them and rejects an old
or partial schema before automatic migrations.

Stop **all writers** to the database, retain a verified backup and associated
file storage, and run the explicit offline migration:

```sh
python -m anetbbs.features.file_queue_schema \
  --database /absolute/path/to/anetbbs.db --offline-confirmed
```

The confirmation is the operator's assertion that writers are stopped; it does
not detect them. The migrator creates and verifies a private SQLite backup,
preserves queue history and related schema objects, validates integrity and
foreign keys, and is idempotent. Unknown or partially migrated schemas require
review. Returning to old code requires a compatible data/storage recovery plan;
changing the executable alone is not a schema rollback.

## Validation scope

The focused HTTP acceptance tests use synthetic accounts, real Flask login and
CSRF, SQLite, temporary storage and the native background listing cache.
Scanner outcomes are explicitly simulated. They cover pending privacy, fresh
approval, scanner failure, permissions and withdrawal with hot, stale and
in-flight NAS snapshots. Migration tests use synthetic legacy SQLite data.
These tests do not claim a live antivirus, production migration, physical NAS
hardware, power-loss atomicity or a coordinated service shutdown. BinkP/FREQ
implementations and distribution already in progress are unchanged; pending
hatch entries are cancelled, but those transfer paths are outside this lab.
