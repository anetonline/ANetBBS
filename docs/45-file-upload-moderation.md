# File intake and moderation queue

Gallery, file-area, Smart Upload, SysOp and terminal contributions use one
intake path. Existing account and area permissions still apply. The queue is
off by default (`FILE_MOD_QUEUE_ENABLED=false`); ordinary uploads, including
SysOp uploads, can publish without ClamAV, as on existing installations.
Scanning remains optional: a positive infection is rejected, while an absent
scanner or scanner failure does not by itself block publication. Archive
integrity checks still apply. This phase adds no strict scan policy.

## Private review and publication

Set `FILE_MOD_QUEUE_ENABLED=true` to hold non-admin web/terminal contributions
for review. A pending contribution has a private queue entry and payload,
including a gallery contribution without a file area. It is not a public
gallery record, area file, share or queued network distribution. Only a SysOp
can download the private review attachment or approve it. SysOp contributions
retain the existing direct-publication exemption.

Approval rechecks the contributor and area permissions, invokes the optional
scanner again and validates the archive. An infection or corrupt archive leaves
the contribution private and pending; approval can be retried after resolving
the problem. An absent scanner is not presented as a completed clean scan and
does not prevent approval under this phase's compatibility policy.

Publication records the original contributor and the binary served by the
gallery and area. Repeated approval cannot create a second publication.
Withdrawal hides the gallery and area entry, revokes shares and cancels
distribution that has not already been admitted. It cannot retrieve copies
already downloaded or distributed. A transfer already admitted under the
publication lock can finish using its opened descriptor or private terminal
snapshot.

The upstream Compact/Full controls and background NAS cache remain in use.
Hot, stale and in-flight listings do not authorize a download or make private
or withdrawn payloads public. Publication invalidates the listing generation;
read paths also check current publication state while a refresh is pending.

## Normal SQLite upgrades and recovery

The normal application startup migration upgrades the previous `file_queue`
schema automatically: `file_area_id` becomes nullable and an optional unique
`published_upload_id` links a decision to one publication. The migrator keeps
a verified private SQLite backup, preserves existing queue history and public
file records, and validates integrity and foreign keys before committing.
Published and private pending payloads stay at their existing paths. A repeat
startup recognizes the completed schema and does not rebuild it again.
Automatic rebuilding is limited to SQLite. Other backends must already have
the required nullable columns, unique publication link and foreign key;
otherwise uploads stay disabled until an operator migrates that schema.

If the upgrade cannot complete, the BBS continues to start. File uploads and
queue actions are disabled in that process; existing published downloads remain
available. Administrators see a persistent warning and the operational log
records the failure. Human FTP writes are also refused in this recovery state;
the separate QWK packet protocol is unaffected. No partial queue alteration is
performed by the generic column migration sweep. Do not ignore the warning or
use old code to write into a partly reviewed schema.

Retain the reported backup and associated file storage. Resolve the cause
(permissions, storage, unsupported schema or integrity failure), stop all BBS
writers, then retry using the offline recovery command if needed:

```sh
python -m anetbbs.features.file_queue_schema \
  --database /absolute/path/to/anetbbs.db --offline-confirmed
```

The confirmation asserts that all writers have stopped; it does not detect
them. Restart affected services after successful recovery. The recovery flag
is internal process state, not an environment option. Returning to old code
requires a compatible database and file-storage recovery plan.

## FTP compatibility and deferred options

Human FTP uploads remain available under their existing authentication, area
permissions and overwrite protections. Its post-transfer optional scan and
accounting are unchanged. FTP is not routed through the web/terminal moderation
queue in this phase: enabling the queue does not quarantine FTP contributions.
QWK packet accounts retain their separate protocol.

Two independently reviewable opt-in follow-ups are deferred:

1. Require a completed clean ClamAV result before publication, including direct
   SysOp publication. Its default would preserve optional scanning; enabling it
   would require a working engine and current signatures, with unavailable or
   incomplete scans leaving a contribution private.
2. Let a SysOp block human FTP `STOR`/`APPE`/`STOU` before a destination is opened,
   while preserving QWK packet writes. Its default would preserve human FTP.

Neither setting is implemented or enabled by this PR.

## Laboratory checks

Use disposable storage, synthetic accounts and loopback services. Start from
the previous version's SQLite with both published and pending files; boot the
new application through its normal migration path, verify preserved rows and
bytes, and check pending privacy with a warmed listing cache. Repeat on a
separate copy with a deliberate SQLite DDL failure: startup must succeed,
uploads must fail and the administrator warning must be visible.

On a fresh default configuration without ClamAV, disable moderation and submit
ordinary and SysOp contributions through the web/terminal intake. Compare
publication with upstream. Use an authenticated real FTP client for new-file
uploads, permitted SysOp appends and rejected unauthorized writes. Run privacy,
terminal quota, publication, withdrawal and cache regressions separately.

These checks do not certify physical NAS hardware, production migrations,
power-loss atomicity, live modem sessions or a strict antivirus policy.
