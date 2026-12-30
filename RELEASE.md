# ANetBBS v1.2.12 — Use every CPU core (opt-in), door launch and sysop page fixes

- New `TERMINAL_WORKERS` setting (off by default): lets the telnet, SSH,
  rlogin and PETSCII server use more than one CPU core by spreading
  callers over several worker processes. The default, `1`, keeps the
  single process of earlier versions. On a Raspberry Pi 3 with 40
  callers pressing keys nonstop, the median time for a keypress to
  answer went from 0.88 seconds to 0.35 seconds with `2`, and to
  0.13 seconds with `4`.
  - On Linux and FreeBSD the workers are forked from a helper process
    that loads ANetBBS's code once, so they share that memory and a
    replacement worker is ready almost at once. The helper takes about
    75 MB and each busy worker about 50 MB more; on macOS each worker
    is a separate process of about 120 MB. `2` is the suggested value
    on a 1 GB Raspberry Pi 3, and `auto` (one per CPU core, up to 8) on
    machines with 4 GB or more. In a container, `auto` counts only the
    CPUs the container may use.
  - Set it in Admin → Settings, in `anetbbs-cfg` (System), or in
    `.env`, then restart the terminal service. Linux, FreeBSD and macOS
    only; Windows ignores it.
  - If a worker stops, only its own callers are disconnected, and it
    restarts by itself. If the helper process stops, no caller is
    disconnected.
  - Node numbers, node chat, Who's Online, NodeSpy, kick, sysop pages
    and login limits work the same across all workers.
  - Workers and the helper show in `top` and `ps` as `anetbbs-wrk0`,
    `anetbbs-wrk1`, … and `anetbbs-fork`.
  - See [`docs/46-terminal-workers.md`](docs/46-terminal-workers.md) for what
    it does, which value to pick, how to turn it on and off, and
    troubleshooting.
- Doors: when a door couldn't start (missing, not executable, or built
  for a different processor), the process started for it carried on as
  a second copy of the BBS instead of stopping. With terminal workers
  on, that copy could stop a worker from answering new callers. Such a
  door now simply fails to start, and the reason is written to the
  door's error log.
- Memory: the message editor and message reflow now share one spelling
  dictionary instead of loading one each (about 11 MB), and the
  slow-response warning no longer keeps the source files it quotes in
  memory (about 10 MB).
- Sysop pages: replies sent from the web admin now reach the caller.
  Before, the page showed the reply as queued, but the caller never
  received it.
- install.sh: a fresh install on a Raspberry Pi no longer reports the
  web health check as failed while the web service is still starting.
