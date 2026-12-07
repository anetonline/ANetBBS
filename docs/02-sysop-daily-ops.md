# Sysop daily ops

Your two main panels:

## /admin — admin home

Shows total/active users, post counts, online users, 24-hour activity
totals, recent callers, file queue depth, and quick-action buttons.

Use this for: a quick "is everything OK" check.

## /admin/control — control panel

Shows:

- **Every anetbbs-* systemd service** with green/red badges plus
  Start / Stop / Restart buttons and a one-click journal viewer.
- **NodeSpy** — every active telnet/SSH/rlogin session, with live
  page + last action + idle time. Click the eye icon for a per-node
  detail screen with the last screen snapshot.
- **Live who's-online** for both web and terminal users, refreshed
  every 5 seconds — the "Web + terminal users" panel. Web sessions get
  a **Kick** action here too (alongside the terminal NodeSpy kick):
  since a web session has no live server-side connection to close
  immediately, the kick takes effect on that session's next page
  request, with a message explaining they were disconnected by the
  sysop. A **Live Monitor** shortcut on **Admin → Users** jumps
  straight to this panel.

For service start/stop/restart from the web to actually work, the
account the `anetbbs-web` *service* runs as (its systemd unit's
`User=`, `anetbbs` by default) needs sudoers permission for the units.

`update.sh` and `install.sh` set this up for you on every run. They
substitute the real service-account name into the template, install
it, and write the files described below. A sysop who has run at least
one update already has it working. To set it up by hand on an install
that hasn't been updated yet:

```
# Root-owned copies of the two privileged helpers. sudoers grants only
# these paths, never anything inside the install directory.
sudo install -d -o root -g root -m 0755 /usr/local/libexec/anetbbs
sudo install -o root -g root -m 0755 /opt/anetbbs/deploy/run_upgrade.sh \
    /opt/anetbbs/deploy/run_restore.sh /usr/local/libexec/anetbbs/
# The helpers' settings. Root-owned, not writable by anyone else.
printf '%s\n' INSTALL_DIR=/opt/anetbbs SERVICE_USER=anetbbs \
    REGISTRY_HOST=bbs.a-net.fyi REQUIRE_SIGNED_UPGRADES=yes \
    | sudo tee /etc/anetbbs.install > /dev/null
sudo chmod 0644 /etc/anetbbs.install
sudo sed "s/^__SERVICE_USER__ /anetbbs /" /opt/anetbbs/deploy/sudoers.anetbbs \
    | sudo tee /etc/sudoers.d/anetbbs > /dev/null
sudo chmod 0440 /etc/sudoers.d/anetbbs
sudo visudo -cf /etc/sudoers.d/anetbbs    # syntax check
```

The helpers read their settings only from `/etc/anetbbs.install`, never
from `.env`, because the BBS service account can edit `.env`. The file
holds these settings:

| Setting | Meaning |
|---|---|
| `INSTALL_DIR`, `SERVICE_USER` | where the BBS lives and which account runs it |
| `REQUIRE_SIGNED_UPGRADES` | `yes` (the default everywhere): web upgrades install only releases signed by a key in `/etc/anetbbs/release-signers`. |
| `REGISTRY_HOST` | used only when an operator turned signatures off: the one host unsigned releases may come from (default `bbs.a-net.fyi`) |
| `REQUIRE_SIGNED_SET_BY` | `operator` when a sysop chose the signing setting; `default` otherwise |

The installed release is recorded root-owned in
`/var/lib/anetbbs/release-state`. Web upgrades only move forward from
it: a release that is older than or the same as the installed one, or
older than the first release with the current upgrade checks, is
refused. Reinstalling or downgrading is done as root: extract the
release you want to a root-owned directory and run its `update.sh`.
**Roll back** is not offered on the web page for the same reason.

**Private release feeds.** Nothing in `.env` is trusted for upgrades,
`REGISTRY_URL` included. A private feed that redistributes official,
signed releases needs no setup. A feed that serves its own unsigned
releases needs the operator to allow it, once, as root:

```
sudo ANETBBS_REQUIRE_SIGNED_UPGRADES=no ANETBBS_REGISTRY_HOST=<feed host> bash update.sh
```

That choice is kept on later updates (`REQUIRE_SIGNED_SET_BY=operator`).
Run `update.sh` with `ANETBBS_REQUIRE_SIGNED_UPGRADES=yes` to turn
signatures back on. A feed that signs its own releases can instead add
its key to `deploy/release-signers` in the tree it builds from.

**Download URLs.**
- Web upgrades download over https. Plain http is accepted only to
  this machine's own loopback (`localhost`, `127.0.0.1`, `[::1]`), for
  a hub whose `REGISTRY_URL` is `http://localhost:<port>/`.
- If the feed advertises an `http://` link for the same host as your
  `https://` `REGISTRY_URL` (a hub behind a reverse proxy without
  `TRUST_PROXY_HEADERS=true`), the download uses https.

**Registry hubs.** A hub's releases directory is writable by the BBS
service account, and a hub's own feed is `http://localhost:<port>/`.
Signatures are what make that safe: keep the `.sig` file next to each
tarball in the releases directory, and peers and the hub's own
**Admin → Upgrades** button install it. A release without a valid
signature has to be installed with `sudo bash update.sh` from the
extracted release instead.

**Signed releases.**
- `/etc/anetbbs/release-signers` (root-owned) lists the keys whose
  release signatures web upgrades accept. A release signed by one of
  them installs from any https host, or this machine's loopback.
- `/etc/anetbbs/release-revoked-keys` lists withdrawn keys; a release
  signed by one of them is refused even if the key is still in
  `release-signers`. `/etc/anetbbs/release-denylist` lists the SHA-256
  of individual archives that must never install. `update.sh` installs
  all three from the release's `deploy/` directory; a release that
  ships one of them empty removes the installed copy.
- A missing, unknown or revoked signature is a refusal. There is no
  fallback to unsigned.
- The repository's `deploy/release-signers` ships the project's
  release key. To trust another key, add a line there in OpenSSH
  allowed-signers format with the principal `anetbbs-release`;
  `update.sh` installs the file to `/etc/anetbbs/`.
- `build-release.sh` builds from the current commit, only from a clean
  checkout, and the same commit always gives the same archive. It signs
  the release when the key `~/.config/anetbbs/release_signing_key`
  exists (or the path in `ANETBBS_SIGNING_KEY`), checks the signature
  against the checkout's own `deploy/release-signers` and revocation
  list, and writes `ANetBBS-vX.Y.Z.tar.gz.sig` next to the tarball. It
  refuses to sign a version it already signed with different contents
  (ledger: `~/.config/anetbbs/signed-releases`): bump the version
  instead. Publish the `.sig` alongside the tarball and its `.sha256`.
- **Key policy.** One release key, kept offline with a passphrase
  (`ssh-keygen -p -f <key>`). If it leaks, or a signed archive must be
  withdrawn: generate a new key, put the old public key in
  `deploy/release-revoked-keys` and the archive's SHA-256 in
  `deploy/release-denylist`, replace the line in
  `deploy/release-signers`, and ship that as a new version. Installs
  that update to it stop trusting the old key. Installs that never
  update keep trusting it, so a leaked key also needs an announcement
  asking sysops to run `sudo bash update.sh`.

Web upgrade progress goes to `/var/log/anetbbs/upgrade.log`, which is
root-owned. **Admin → Upgrades** shows it.

`update.sh` runs everything that executes the BBS's own code (pip, the
venv's Python, migrations, `git pull`) as the service account, never as
root. Prefer running `update.sh` from a release tarball extracted to a
root-owned directory.

Replace `anetbbs` (in `SERVICE_USER=` and the `sed` command) and
`/opt/anetbbs` with your actual service account and install directory
if you didn't use the installer's defaults. Don't just `cp` the
template directly — it ships with a literal `__SERVICE_USER__`
placeholder, not a real username, so a plain copy installs a rule that
matches nobody.

## /admin/pulse — ANetBBS Pulse (mobile status dashboard)

A read-only, mobile-first version of the two panels above, meant for
checking on the BBS from a phone rather than a desk. Shows live callers
(terminal + web), per-service health with CPU/RAM from the metrics
sampler, disk usage, host uptime, and rolling 24-hour totals — no
scrolling, no service-control buttons, just a quick "is everything OK"
glance, auto-refreshing every 15 seconds.

Open it once in a mobile browser while signed in as admin, then use
**Add to Home Screen** (Android/Chrome shows an in-page Install button;
iPhone/Safari needs the Share menu) to get a standalone app icon —
HTTPS is required for this to work, same as any installable PWA. It
reuses the existing admin session and Control Panel's own service
probes, so there's nothing separate to configure.

Deliberately has no write access anywhere: no start/stop/restart, no
shell, no log browsing, no caller IP/peer addresses in the payload.
For anything beyond a status glance — kicking a session, restarting a
service, reading a journal — use the full Control Panel above.

## /admin/checklist — first-launch checklist

Walks through what you've configured vs not (admin password changed,
custom board added, BBS_NAME customized, MOTD pool, default theme,
file area, bulletin posted). Re-runnable, read-only.

## /admin/users + /admin/users/:id/manage

The richer user editor — set access level (Mystic-style 0–255), time
budget, lock/verify toggles, sysop notes, password reset, file ratio
view. The basic edit page is fine for renames; use Manage for
fine-grained control.

## /admin/inactive-users

Bulk-cleanup interface for stale accounts. Pick a day cutoff, check
the boxes, mass-PM "we miss you" / soft-deactivate / hard-delete.

## /admin/pending-users (NUV)

When `NUV_ENABLED=true`, new users land here for approval.
One-click Approve sends a welcome PM automatically.

## Admin notifications

The bell-icon notification system (`/notifications/`) also fires for
five sysop admin-review events, so you don't have to manually check
each page for new work:

- **MSP federation registry join requests** — fires once a registrant
  verifies their contact email, not at the earlier unverified
  registration step. Links to `/admin/registry/`.
- **QWK node applications** — fires when a sysop applies for a QWK
  node number, via API or the terminal wizard. Links to
  `/admin/echomail/hub/qwk/requests`.
- **New users pending NUV approval** — fires on registration when NUV
  is enabled. Plain email-verification-only signups don't trigger
  this — those are fully self-service. Links to `/admin/pending-users`.
- **Unknown/bad echomail areas** — fires once per newly-discovered
  unknown area tag (not once per message) when inbound echomail
  arrives for an area this BBS doesn't carry. Links to
  `/admin/echomail/bad_areas`.
- **Network join applications** — fires when someone submits the
  public "apply to join this network" form (`/join/`; see
  echomail/federation docs for the feature itself). Links to
  `/admin/echomail/hub/join/requests`.

Every `is_admin=True` user gets these independently, and each can
toggle any of the five off in **Notification Settings**
(`/notifications/settings`) — an admin-only section that's invisible
to non-admin accounts. Default is ON for all five.

## /admin/newsletter

Compose a one-time newsletter. Fans out as a PM to every active
verified user. History kept.

## /admin/broadcast

Push a real-time toast to every connected web tab AND every
telnet/SSH/rlogin user's terminal. Optional TTL.

## /admin/events — scheduled events

Cron-style task scheduler. List view shows every configured event with
its handler, schedule (daily/hourly/weekly/interval, all in UTC),
enabled/disabled state, and computed next-run time.

- **Handlers** come from a fixed registry (`anetbbs/events/handlers.py`)
  — things like TW2 daily maintenance, SQLite `VACUUM`, log rotation,
  the security-update checker, and the InterBBS Wall/Last
  Callers/Game Scores inbound-sync jobs (auto-created when those
  features are enabled). You pick a handler and a schedule; you can't
  register arbitrary new handler code from the UI.
- **New / Edit** forms let you change the schedule (daily HH:MM,
  hourly at :MM, weekly day+time, or every-N-minutes interval) and
  per-handler params (e.g. `max_mb` for log rotation, `command` for
  the raw shell handler).
- **Enable/disable toggle** — flip an event off without deleting it.
- **Run now** — fires the handler immediately, in-request, so you see
  the result inline instead of waiting for the next scheduled tick or
  tailing the journal. Fine for quick jobs (noop, `db_vacuum`); the
  TW2 maintenance handler spawns a node process and can take a moment.
- **Delete** removes the row entirely.

A handful of default events are seeded on fresh installs; add your own
for anything else you want run on a schedule without cron/systemd
timers.

## Site language (English / Spanish)

Callers choose the web interface language with the language menu in the
navigation bar (it works before login too), or under **Profile → Edit
Profile → Language** once signed in. A signed-in account's saved
language wins over the menu and also picks the Spanish terminal menus
the next time that user connects by telnet/SSH. English is the default
and the fallback for anything not yet translated. Edit or add
translations under **Admin → Translations**; see
[17 — Development](17-development.md#translating-a-web-template-string)
for how translation keys work.

## Journals

Every `anetbbs-*` service writes to systemd journal. From the
control panel each service has a "list" icon showing the last 200
lines. Faster than `journalctl` alt-tab.

## Command-line maintenance tools

A few one-off tasks live in `tools/` as standalone scripts rather than
admin-UI buttons, run from the install directory:

- **`python -m tools.delete_user_and_related_data <username>`** —
  hard-deletes a user account and every row in every table that
  references it, discovered by introspecting the real schema (not a
  hardcoded table list, so it stays correct as new tables get added).
  For when you genuinely want an account and all its data gone (a
  test/duplicate account, say) rather than just banned or deactivated
  — the Admin → Users confirmation now previews the directly linked row
  counts and offers a separately confirmed purge after you type the exact
  username. The purge is transactional and rolls back if an unhandled
  database reference prevents deletion. Bulk, Pending Users, and Inactive
  Users delete actions show this dry-run command when dependent history
  blocks an ordinary deletion.
  Defaults to a dry run; review the listed tables and counts, then add
  `--apply` only when you intend to permanently erase those records too.

  Private messages (netmail and QWK netmail) are **kept** when an account
  is deleted, by any of these methods: they're unlinked from the account,
  become visible to admins only, and are listed under Admin → Echomail →
  Private Message Ownership. If you're deleting an account because its
  owner asked for their data to be erased, also remove those retained
  messages yourself:
  - **QWK netmail:** open the message from that page and use its admin
    **Delete** button, which removes it permanently.
  - **FTN netmail:** the netmail **Delete** button only hides a message
    from your own view. To erase one permanently, note its number on the
    Private Message Ownership page and take a backup. Then run this from
    the install directory, with `DB` set to the database file named by
    `DATABASE_URL` in your `.env` (`data/anetbbs.db` by default) and `N`
    set to the message number. It uses the install's own Python, so the
    `sqlite3` command-line tool isn't needed, and it also removes the
    message's bookmarks, votes, permalinks and review entry:

    ```
    venv/bin/python - <<'EOF'
    import sqlite3
    DB, N = 'data/anetbbs.db', 0
    c = sqlite3.connect(DB)
    c.execute("DELETE FROM netmail_messages WHERE id = ?", (N,))
    c.execute("DELETE FROM saved_messages WHERE kind = 'netmail' AND target_id = ?", (N,))
    c.execute("DELETE FROM message_votes WHERE message_type = 'netmail' AND message_id = ?", (N,))
    c.execute("DELETE FROM message_slugs WHERE kind = 'netmail' AND target_id = ?", (N,))
    c.execute("DELETE FROM private_ownership_reviews WHERE message_kind = 'netmail' AND message_id = ?", (N,))
    c.commit()
    EOF
    ```
- **`bash tools/download_jsdos.sh`** — downloads the js-dos/DOSBox-in-
  WebAssembly runtime files into `anetbbs/static/js-dos/`. Not stored
  in git (one file alone is several MB); run this once per install
  before using any in-browser DOS door game (see
  [14 — Door games](14-door-games.md)).

Two further one-shot scripts (`fix_anet_import_credentials.py`,
`align_anet_password.py`) exist only as historical repairs for a
specific real credential-drift incident already fixed and applied —
kept in the tree for reference, not something a new install needs to
run.
