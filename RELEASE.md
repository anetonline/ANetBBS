# ANetBBS v1.1.96 — Hide accounts from Last Callers, netmail routing fixes, audit pass

- New: a sysop can hide an account from Last Callers everywhere — the
  web and terminal lists, the admin dashboard, Pulse, InterBBS Last
  Callers and fsxNet IBLC. Tick **Hide from Last Callers** on the user's
  Admin edit page; useful for bots that log in often. The account's
  logins are still recorded in the caller log and activity logs. Hidden
  accounts are listed on Admin → Last Callers.
- Netmail: the network settings **Default: Crash** and **Default:
  Direct** are back to their meaning before v1.1.77. They set the crash
  attribute on netmail that still travels via the hub, instead of
  forcing all of the network's netmail onto direct delivery (which
  stranded mail to points, POTS-only nodes and anything without a
  nodelist entry). Ticking Crash on a single message still delivers it
  directly to the recipient.
- Netmail: a Crash message that can't be delivered is now retried with a
  growing delay (15 minutes, doubling up to 12 hours) and marked failed
  after 10 attempts, instead of being dialled on every poll forever. A
  direct send no longer delays the network's scheduled hub poll.
- Netmail: an address's `@domain` now matches a network whose name is
  longer than its FTN domain (for example `@fsxnet` on "fsxNet
  Network") when the FTN domain field is blank.
- Echomail: new MSGIDs use FTS-0009's eight-digit serial (they were 16
  digits since v1.1.81), still unique for messages created in the same
  second. A web reply to a received message that has no MSGID no longer
  gets an invented REPLY kludge.
- BinkP: new per-network option **Require CRAM-MD5**. When on, the
  password is never sent in plain text to a hub that doesn't offer
  CRAM-MD5. It replaces the old CRAM-MD5 checkbox, which was never used
  (CRAM-MD5 is still always used when the hub offers it).
- BinkP: a normal session end where the peer acknowledges our file
  between its two end-of-batch frames is now shown as completed in the
  poll log.
- Registration: with sign-up approval (NUV) and email verification both
  on, clicking the verification link confirms the address but leaves
  the account waiting for sysop approval; it used to approve it.
- File uploads (the v1.1.95 intake rework): interrupted publications
  are finished or rolled back at startup; unreferenced private files
  are cleaned up; uploads work where hard links aren't available;
  PostgreSQL installs get the file queue upgrade automatically; every
  service notices when the upgrade finishes; a name clash on approval
  publishes under a new name instead of failing; terminal and PETSCII
  downloads keep the real file name; slow checks no longer block other
  callers.
- NodeSpy mirrors PETSCII callers' screens again (they went blank in
  v1.1.95).
- Docs: anetbbs-mail added to the upgrade, install, ports and overview
  guides; door idle-timeout and Synchronet `jsexec` settings corrected;
  the file-moderation guide rewritten for sysops; netmail routing and
  poll-log columns documented; CHANGELOG entries since v1.1.81 now page
  correctly in the web docs; about 40 settings added to `.env.example`;
  Docker gets a 20-second stop allowance for graceful shutdown.
- Security and reliability hardening across BinkP, Internet Mail,
  account recovery, mail display, the add-ons page and door sessions,
  from a full audit of the changes since v1.1.76. Updating is
  recommended.
