# ANetBBS v1.2.2 — Updates from GitHub, steadier MRC chat, ANetTerm modes

### Updates

- Changed: Admin → Upgrades and the Windows Control Center's **Check for
  updates** look for new releases on the project's GitHub Releases page
  first, and on the public hub (`bbs.a-net.fyi`) only if GitHub can't be
  reached, so updates keep working while either one is down. Both say
  which source answered.
- New: `UPDATE_GITHUB_REPO` (default `anetonline/ANetBBS`) names the
  GitHub repository; blank turns GitHub off. When `REGISTRY_URL` names
  the sysop's own server, that server stays the only source.
- The checks are unchanged: every download must match its published
  SHA-256 and carry a valid release signature where a trusted key is
  installed. An unsigned release is accepted only from the registry
  host, never from GitHub.
- Changed: the Windows updater follows a download redirect only to
  https.

### Downloads page

- New: `DOWNLOADS_GITHUB_REPO` (blank by default) adds a GitHub
  repository's five most recent stable releases to `/downloads/`, linking
  to GitHub's own downloads. GitHub is asked at most once an hour; if it
  can't be reached, the page shows the local files as before.

### MRC chat

- Fixed: the terminal MRC client read the bridge's messages and drew
  them on the caller's screen in the same loop, so the bridge's
  heartbeat pings were answered only between screen updates. A slow
  terminal could delay the answer past the bridge's deadline, and the
  bridge closed the connection ("*** Bridge closed the connection.").
  The client now reads from the bridge in a separate task.
- New: when the bridge connection drops unexpectedly, the terminal
  client reconnects and rejoins the room within the bridge's 12-second
  grace period. A rejoin to the same room within that period is not
  announced to the room again. A connection the bridge refuses (for
  example a revoked BBS login) is not retried.
- New: the client and the bridge log the WebSocket close code, and the
  error if any (such as an unanswered heartbeat), when a connection ends.
  The caller sees the close code too.
- Fixed: a stats file path the bridge can't write (for example one
  outside the bridge service's writable folders) logged a warning every
  20 seconds. The bridge now logs it once, and once more when writing
  works again. `docs/27-mrc-chat.md` now recommends a path under `data/`
  with a link from uMRC's folder.

### Logging

- Fixed: the BBS and the MRC bridge wrote each log line to the journal
  and `bbs.log` directly. When the disk stalled (for example during a VM
  snapshot backup), journald stopped reading, and the next log line
  stopped every caller's session until the disk came back; the bridge
  dropped its WebSocket clients at the same time. Log lines are now
  written by a background thread. If a stall lasts long enough to fill
  its queue, further lines are dropped and the number dropped is logged
  afterwards.

### Connections

- Fixed: a caller who hung up during a screen shown at a simulated baud
  rate (`@BPS:n@`) or an inline animation kept being sent the rest of it,
  and asyncio logged "socket.send() raised exception." for every piece:
  thousands of lines an hour from monitoring probes. The screen now stops
  when the connection closes.
- New: the "press ESC twice" bot check logs one line per connection:
  passed or failed, after how long, and why.

### ANetTerm web terminal (PR #61, contributed by komete4)

- New: Admin → Settings sets the web terminal's mode: off, this BBS
  only (`local`), or this BBS and external servers (`external`). In
  local mode the server picks the Telnet destination and ignores the
  browser's host, port and SSL fields. An existing install keeps its
  previous behavior until a mode is chosen. See `docs/43-web-terminal.md`.
- Fixed: when the remote end closed a web terminal connection in a way
  the web server reports as end-of-file, the session's reader stopped
  with an error instead of ending the session normally.
- Fixed: an older web terminal session that had been replaced could
  tell the browser's newer session that it was disconnected.

### Sign-in (PR #62, contributed by komete4)

- Fixed: opening the sign-in page counted as a login attempt, so
  reloading it could use up the login rate limit. Only submitted sign-ins
  count now.
- Fixed: a banned or country-blocked address got a redirect loop from the
  sign-in page; it now gets a 403 page with the reason.
