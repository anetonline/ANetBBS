# Multinode + NodeSpy

## How nodes work

ANetBBS supports up to `BBS_NODES` (1–100, default 8) concurrent
terminal sessions across telnet/SSH/rlogin. Each connection claims a
slot 1..N at login. When all slots are full, new connections see
"all nodes are in use — try again later" and disconnect cleanly.

## Using every CPU core (`TERMINAL_WORKERS`)

By default every telnet, SSH, rlogin and PETSCII caller is served by one
process, which can use only one CPU core. On a busy board that core
fills up and every caller waits. Set `TERMINAL_WORKERS` in `.env` and
restart the `anetbbs` service to spread callers over several worker
processes:

| Value | Means |
| --- | --- |
| `1` (default) | one process, as before |
| `2`, `3`, ... | that many worker processes (up to 16) |
| `auto` | one per CPU core, up to 8 |

How it works:
- The `anetbbs` service keeps the listening ports.
- It hands each new caller to the worker with the fewest callers.
- If a worker stops, its callers are disconnected and the worker is
  restarted.
- Node numbers, node chat, whispers, sysop page replies and the
  per-address login limits are shared through the database, so they
  work across workers.
- FTP and the Enhanced Client listener stay in the main process.

Each worker needs about 150 MB of memory once it has callers. Suggested
settings:
- **1 GB Raspberry Pi 3:** `2`.
- **2 GB or more:** `auto`.

Measured on a Raspberry Pi 3 with 40 test callers each pressing a key
every 0.5 to 2 seconds, nonstop:

| `TERMINAL_WORKERS` | Key response, median / 95th | Free memory, lowest |
| --- | --- | --- |
| 1 | 0.74 s / 1.10 s | — |
| 2 | 0.35 s / 0.74 s | 252 MB |
| 4 | 0.14 s / 0.48 s | 82 MB |

Workers need Linux, FreeBSD or macOS. On Windows the setting is ignored.
`RLOGIN_MAX_CONNECTIONS` and `RLOGIN_MAX_CONNECTIONS_PER_IP` apply to
each worker separately.

## Multinode chat

Wire a menu item to `action_type = multinode` and your users get
real-time chat with every other terminal user.

Commands inside the chat:

| input             | does                                |
| ----------------- | ----------------------------------- |
| _any text_        | broadcast to all other nodes        |
| `/list`           | show online nodes                   |
| `/w <slot> <msg>` | private whisper to one node         |
| `/q`              | quit chat, back to menu             |

Join/part are announced automatically. Chat, whispers and `/list` reach
callers in every terminal worker (see above); lines from another worker
arrive within about a second. Web users do NOT appear in
multinode chat — they have IRC / MRC / shoutbox.

Every user's login/logout (any protocol, not just inside chat) also
triggers a separate, broader alert wherever they currently are in the
BBS — see [33 — Presence alerts](33-presence-alerts.md).

## NodeSpy (sysop)

**Admin → Control Panel → NodeSpy** (`/admin/control/`).

Each terminal session writes a `NodeActivity` row that's updated on
every menu render and every action. The sysop panel polls this
every 4 seconds and shows:

- Slot number
- Username + protocol (telnet/ssh/rlogin)
- Current page (`main`, `boards`, `door:lord`, ...)
- Last action label
- Idle seconds
- Eye-icon link → per-node detail, including a **live screen
  mirror** — the actual rendered content of that user's terminal,
  with real ANSI color, updating about once a second (same thing a
  sysop watches with WWIV's node spy or Synchronet's "spy on node").
  Admin-only, same `_require_admin()` gate as the rest of this panel
  — this is NOT the same data the public `/watch` page shows (see
  [29 — Watch It Live](29-watch-live.md)), which deliberately never
  mirrors a real screen for privacy reasons.
- Kick button → disconnects that node immediately
  (`/admin/control/nodespy/<slot>/kick`), logged to the admin audit
  trail as `kick_node`

Stale rows (>5 min) auto-hide.

## anetbbs-monitor (CLI)

The same `node_activity` data NodeSpy shows, live in a terminal —
`anetbbs-monitor` at a shell, no browser needed. Same kick mechanism,
same auto-hide-after-5-minutes rule. See
[32 — anetbbs-monitor](32-node-monitor.md) for launching it, reading
the screen, and kicking a node from it.

## Underlying tables

If you want to query directly:

- `node_activity` — current sessions
- `caller_log` — historical record (durable)
- `multinode chat queue` — in-process, not persisted
