# ANetBBS v1.2.14 — Instant chat between workers, ANetSIMS on ARM, quieter logs

- Terminal workers: with `TERMINAL_WORKERS` set to 2 or more, node chat,
  whispers and join/leave notices between callers on different workers
  now arrive at once. Before, they could take up to a second. On a
  Raspberry Pi 3 with two workers, half the test messages arrived within
  21 milliseconds, and the slowest took 35.
- ANetSIMS now runs on 64-bit ARM Linux, such as a Raspberry Pi with a
  64-bit system. Only an x86-64 program was included before, so the door
  was listed on a Pi but could not start. Updating switches an existing
  entry to the right program. On 32-bit ARM, which has no ANetSIMS
  program, the door is no longer added, and an existing entry is turned
  off. An entry pointing to a sysop's own copy is left alone.
- Logs: when a caller hung up while the BBS was still sending, the log
  could fill with `socket.send() raised exception` lines. Output to a
  closed connection is now dropped. A door that is saving a game after a
  hang-up still gets its time to finish.
- FreeBSD: `update-freebsd.sh` now uses FreeBSD's ready-made
  `cryptography` and `bcrypt` packages, as `install-freebsd.sh` has since
  v1.2.13. Installs made before then would have had to compile them from
  source when a newer version was needed, which a board with 1 GB of
  memory can't do.
