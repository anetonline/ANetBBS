# Terminal workers: using every CPU core (`TERMINAL_WORKERS`)

`TERMINAL_WORKERS` lets the terminal server (telnet, SSH, rlogin and
PETSCII callers) use more than one CPU core. It is **off by default**:
`TERMINAL_WORKERS=1` runs everything in one process, exactly as earlier
versions did. Turn it on if your board gets busy enough to feel slow.

- [What it does](#what-it-does)
- [Should I turn it on?](#should-i-turn-it-on)
- [Choosing a value](#choosing-a-value)
- [Turning it on](#turning-it-on)
- [Checking that it works](#checking-that-it-works)
- [Turning it off again](#turning-it-off-again)
- [What changes, and what doesn't](#what-changes-and-what-doesnt)
- [Troubleshooting](#troubleshooting)

## What it does

With `TERMINAL_WORKERS=1`, all terminal callers share one Python
process. Python runs one process on one CPU core at a time, so on a
4-core machine three cores sit idle while the fourth does all the work.
When that core is full, every caller waits: keys echo late, menus take
seconds to draw and logins slow down.

With `TERMINAL_WORKERS` set to 2 or more, the `anetbbs` service starts
that many **worker processes**, and each can run on its own core:

- The main `anetbbs` process still owns the listening ports. It accepts
  each new call and hands it to the worker that currently has the
  fewest callers.
- The worker runs the whole session: the login, menus, doors, file
  transfers and chat. For SSH the encryption runs in the worker too.
- If a worker stops unexpectedly, only the callers on that worker are
  disconnected. The main process starts a new worker one second later
  (waiting longer, up to 30 seconds, if it keeps stopping straight
  away). Callers on the other workers carry on.

On Linux and FreeBSD the workers are **forked** from a small helper
process, the *fork server*, which loads ANetBBS's code once when the
service starts. A new worker is then ready almost at once with
everything already loaded, and the workers share the memory that code
takes up, so each costs far less memory than a separately started
process would. On macOS, or with `TERMINAL_WORKER_START=spawn` (see
[Troubleshooting](#troubleshooting)), each worker is started as a new
Python process instead; that works the same way but takes more memory,
and a new worker is slower to serve its first callers. If the fork server ever stops, the workers already running
carry on with their callers, and any worker started after that is
started as a new process.

Everything that has to be shared between callers is kept in the
database, so it works the same whichever worker a caller lands on:
node numbers, Who's Online, NodeSpy, kicking a caller, node chat and
whispers, sysop pages and replies, and the per-address login limit and
auto-ban.

## Should I turn it on?

Consider it if any of these sound familiar:

- Callers say the board feels sluggish when several people are on.
- The log shows warnings like `Event loop unresponsive for 2.31s (every
  caller waited that long)`.
- `top` shows one `anetbbs` Python process near 100% CPU while the
  machine's other cores are mostly idle.

Leave it at `1` if:

- Your board rarely has more than a handful of callers at once. One
  process copes easily with that.
- The machine has only one CPU core, or very little free memory (see
  below).
- You run ANetBBS on Windows. Windows always uses one process and
  ignores this setting.

Workers need Linux, FreeBSD or macOS. They have been load-tested on
Linux (a Raspberry Pi 3), and checked in the Docker image.

## Choosing a value

| Value | Meaning |
|---|---|
| `1` | One process (the default, same as earlier versions). |
| `2` to `16` | That many worker processes. |
| `auto` | One worker per CPU core this machine or container may use, up to 8. |

Workers need memory. On Linux and FreeBSD the fork server takes about
75 MB once, and each worker adds about 50 MB once it has callers. On
macOS (workers started as new processes) each worker adds about
120 MB. Pick by memory first, then by cores:

| Machine | Suggested value |
|---|---|
| 1 GB of memory (Raspberry Pi 3, small VPS) | `2` |
| 2 GB | `3` or `4` (not more than the number of cores) |
| 4 GB or more | `auto` |

More workers than CPU cores doesn't help, and costs memory.

### Measured on a Raspberry Pi 3

A Raspberry Pi 3 (4 cores, 1 GB of memory) running a standard install
(web, mail, MRC and BinkP services too), with 40 test callers each
pressing a key every 0.5 to 2 seconds, nonstop, for 3 minutes. A real
board's callers are much less busy than this. Memory is what the
`anetbbs` service's processes used together while busy.

| `TERMINAL_WORKERS` | Half of key presses answered within | 95% answered within | Memory used | Lowest free memory |
|---|---|---|---|---|
| 1 | 0.88 s | 1.32 s | 139 MB | 306 MB |
| 2 | 0.35 s | 0.71 s | 301 MB | 162 MB |
| 4 | 0.13 s | 0.42 s | 375 MB | 70 MB |

Two workers answered keys in less than half the time of one process.
Four workers were fastest, but left only 70 MB of memory free on the
1 GB Pi, too little to be safe once anything else needs memory. That's
why `2` is suggested for 1 GB machines.

The same runs with workers started as new processes (the macOS way, or
`TERMINAL_WORKER_START=spawn`): 2 workers used 330 MB, and 4 workers
needed more memory than the Pi had, pushing 358 MB out to swap. A
replacement worker is ready in a few hundredths of a second when forked,
against about 3 seconds when started as a new process, and a new
process still has to load most of ANetBBS while its first callers wait:
with 40 callers logging in at once, logins took about twice as long.

## Turning it on

Use any one of these. Each saves `TERMINAL_WORKERS` in your `.env`
file. The change takes effect when the terminal service restarts, and
**restarting disconnects everyone currently on a terminal node**, so
pick a quiet moment.

**Web admin:** Admin → Settings, set **Terminal worker processes**,
save.

**`anetbbs-cfg`:** System → **Terminal Worker Processes**, use the left
and right arrow keys to pick a value, save.

**Edit `.env` by hand:** open the `.env` file in your install directory
and add or change this line:

```
TERMINAL_WORKERS=2
```

Then restart the terminal service.

A standard install:

```
sudo systemctl restart anetbbs
```

A no-root install ([01b](01b-no-root-install.md)):

```
systemctl --user restart anetbbs
```

**Docker Compose:** set the line in the `.env` file next to
`docker-compose.yml`, then recreate the terminal container. A plain
`docker compose restart` does not re-read `.env`.

```
docker compose up -d terminal
```

**Single Docker container:** add `-e TERMINAL_WORKERS=2` to your
`docker run` command, then remove and start the container again. If you
limit the container's CPUs (`--cpus` or `--cpuset-cpus`), `auto` counts
only the CPUs it is allowed to use.

## Checking that it works

Look at the service log just after the restart:

```
sudo journalctl -u anetbbs --since "-2 min" | grep -i "terminal worker"
```

You should see lines like:

```
Starting 2 terminal workers
Terminal worker fork server ready: 143 modules preloaded in 11.3s
Terminal worker 0 started (pid 12675, forked)
Terminal worker 1 started (pid 12676, forked)
Terminal worker 0 ready (pid 12675)
Terminal worker 1 ready (pid 12676)
```

(On macOS, or with `TERMINAL_WORKER_START=spawn`, there is no fork
server line and the workers show `started (pid 12675)`.)

You can also see the workers as processes. They are named
`anetbbs-wrk0`, `anetbbs-wrk1` and so on, and the fork server is
`anetbbs-fork`, in `top`, `htop` and `ps`:

```
ps -e -o pid,ppid,rss,comm | grep anetbbs
```

If you see none of these lines, the service is running as one
process. Check the value you set (see
[Troubleshooting](#troubleshooting)).

## Turning it off again

Set `TERMINAL_WORKERS=1` (or remove the line from `.env`) and restart
the terminal service the same way. Nothing else needs undoing.

## What changes, and what doesn't

For callers, nothing looks different. For the sysop:

- **Node chat across workers:** chat lines, whispers and join/leave
  notices between callers on different workers arrive at once, as they
  do with one process. A sysop's reply sent from the web admin takes up
  to a second.
- **rlogin limits:** `RLOGIN_MAX_CONNECTIONS` and
  `RLOGIN_MAX_CONNECTIONS_PER_IP` apply to each worker separately, so
  with 2 workers up to twice as many rlogin connections are possible.
- **Main process:** FTP and the Enhanced Client listener stay in the
  main `anetbbs` process and don't use workers.
- **Memory:** the `anetbbs` service uses more memory in total: on
  Linux and FreeBSD about 75 MB for the fork server plus about 50 MB
  for each busy worker (about 120 MB each on macOS). With workers on,
  the service also uses more memory while idle, because the fork
  server loads all of the terminal code up front.
- **Logs:** log lines come from several process IDs instead of one. The
  `anetbbs` service log still collects them all.

## Troubleshooting

**`TERMINAL_WORKERS='…' is not a number; using 1`.** The value isn't
`auto` or a number. Fix the spelling in `.env` and restart.

**`TERMINAL_WORKERS needs Linux, FreeBSD or macOS; using one process`.**
This system can't hand connections between processes (Windows, for
example). Leave it at `1`.

**`Terminal worker 1 (pid …) exited with …; restarting in …s`.** A
worker stopped and is being restarted. Its callers were disconnected;
everyone else is fine. Once is not a concern. If it keeps happening:
- Check the log lines just before it for the reason.
- If the machine is running out of memory (`free -m`, or
  `Out of memory: Killed process` in `sudo dmesg`), lower the number of
  workers.
- Otherwise set `TERMINAL_WORKERS=1` to go back to one process, and
  report the log lines.

**`Terminal worker fork server stopped (exit …); running workers carry
on, new ones will be started as new processes`.** The fork server
stopped (most likely the system ran out of memory; check `sudo dmesg`
for `Out of memory`). No caller was disconnected by this. Workers that
need replacing from now on start as new processes, which takes longer
and uses more memory. Restarting the terminal service at a quiet moment
brings the fork server back.

**Workers misbehave in a way they don't when started as new
processes.** You can rule out the fork server by starting each worker
as a separate process: add `TERMINAL_WORKER_START=spawn` to `.env` and
restart the terminal service. Remove the line to go back. If that
fixes it, please report the log lines.

**The board is still slow with workers on.** Check whether the machine
itself is short of memory (`free -m`) or the disk is busy. Workers only
help when the CPU is the limit.
