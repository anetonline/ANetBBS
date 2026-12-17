# ANetBBS on Windows

There are three ways to run ANetBBS on Windows:

- **The Windows installer** (recommended): a native 64-bit Windows
  build. One setup program installs ANetBBS, downloads its own Python,
  runs it as a Windows service that starts with the PC, and adds the
  ANetBBS Control Center to the notification area. No Linux, WSL or
  Docker needed.
- **WSL2 + Ubuntu**: a real Linux kernel running alongside Windows,
  with the normal Linux `install.sh` inside it.
- **Docker Desktop**: the container build; see
  [`docs/22-containers.md`](22-containers.md).

## The Windows installer

### Requirements

| | Minimum | Recommended |
| --- | --- | --- |
| Windows | 64-bit Windows 10 version 1809, or Windows Server 2019 | Windows 10 22H2, Windows 11, or Windows Server 2022/2025 |
| Processor | Any 64-bit (x64) processor | 2 or more cores |
| Memory | 2 GB | 4 GB or more |
| Disk | 500 MB free | 1 GB or more free, plus room for files and message bases |

- **Why 1809.** Python 3.14 and Node.js both need Windows 10 or Server
  2016. ANetBBS sets the floor a little higher, at Windows 10 1809 /
  Server 2019, because update checking uses Windows' own OpenSSH
  `ssh-keygen` (see below), which those versions have. The installer
  refuses older Windows.
- **Measured use.** A full install with Python, Node.js, DOSBox-X and
  SEXYZ takes about 380 MB; Python alone with ANetBBS about 200 MB.
  With every service running (web, terminal, MRC bridge, BinkP,
  Finger, Internet Mail and the Control Center), ANetBBS used about
  650 MB of memory; with only the website and terminal server, about
  360 MB. Door games and callers add to both.
- **Windows on ARM.** The installer runs on 64-bit ARM Windows 11
  through its x64 emulation, but this has not been tested.
- **OpenSSH Client.** **Services → Check for updates** needs Windows'
  OpenSSH Client (it checks the release signature with `ssh-keygen`).
  Windows 10 and 11 normally have it. On Windows Server, or if
  updating reports that `ssh-keygen` is missing, add it from an
  administrator PowerShell:

  ```powershell
  Add-WindowsCapability -Online -Name OpenSSH.Client~~~~0.0.1.0
  ```

  The BBS itself runs without it.
- An administrator account to install. Day-to-day use of the Control
  Center doesn't need administrator rights.
- An internet connection while installing. The installer itself is
  small (about 8 MB): Setup downloads Python 3.14 and the libraries
  ANetBBS uses, and, if you tick them, Node.js (for the Synchronet
  JavaScript games: LORD, TW2, BotWars), DOSBox-X (for DOS doors),
  Synchronet's SEXYZ (ZMODEM, YMODEM and XMODEM transfers for terminal
  callers) and ClamAV (virus scanning of uploads). Each installer
  release downloads exact versions, chosen and checked against their
  publishers when it was built, and refuses any file whose SHA-256
  differs; the Python libraries come from PyPI, as on Linux. SEXYZ
  needs Microsoft's Visual C++ runtime (x86); Setup installs it if
  Windows lacks it. Nothing else needs installing first.
- **ClamAV** (optional) adds about 180 MB (the program, plus its
  virus signatures in `data\clamav`). Each upload scan loads every
  signature, which takes about 20 seconds and up to 1 GB of memory, so
  leave it unticked on a small machine; Microsoft Defender scans
  uploads either way, and also catches what ClamAV can't open.
- The Control Center opens in your default web browser: as its own
  app window when that browser is Chrome, Edge, Brave, Vivaldi or
  Chromium, otherwise (Firefox, for example) as an ordinary browser
  window.

### Expect a Windows warning: this is normal

The installer isn't signed with a paid Windows code-signing
certificate (Synchronet's Windows builds aren't either), so Windows
doesn't know who published it. Expect two prompts when you run it:

1. **"Windows protected your PC"**, a blue SmartScreen box with only a
   **Don't run** button. Click **More info**: the box then shows
   *Publisher: Unknown publisher* and a **Run anyway** button. Click
   **Run anyway**. It appears for every new version you download with
   a web browser.
2. **"Do you want to allow this app to make changes to your
   device?"**, the yellow administrator prompt, showing *Publisher:
   Unknown*. Click **Yes**.

Neither is a virus warning. Microsoft Defender scans the installer and
lets it through; SmartScreen only says the file is new and unsigned.

If you want to be sure your copy is the real one, compare it with the
`.sha256` file published beside it on the release page. In PowerShell:

```powershell
Get-FileHash .\ANetBBS-vX.Y.Z-win64-setup.exe
```

The `Hash` it prints must match the `.sha256` file exactly. If it
doesn't, delete the download and don't run it.

### Installing

1. Download `ANetBBS-vX.Y.Z-win64-setup.exe` from the release page and
   run it, answering the two prompts above.
2. The setup asks for:
   - your board's name and description;
   - the sysop account (name and a password of at least 8 characters);
   - the ports (telnet 2233, SSH 2234 and web 5000 by default);
   - which extra services to run (the MRC bridge, finger, BinkP mail,
     the internet mail server and inter-BBS instant messages, MSP and
     SYSTAT, are off unless you tick them);
   - who may reach the BBS: **your local network only** (the default),
     or **the whole internet**;
   - whether to download Node.js, DOSBox-X and SEXYZ (all ticked by
     default) and ClamAV (unticked).
3. Setup downloads Python and the extras (a few minutes), installs to
   `C:\ANetBBS`, creates the database, the sysop account and the
   Windows Firewall rules, then starts the **ANetBBS** service. If a
   download fails, Setup stops before changing anything; if only
   Node.js, DOSBox-X, SEXYZ or ClamAV fails, the BBS is installed
   without it.

Everything lives in the install folder, as with Synchronet's
`C:\sbbs`:

| Folder / file | What it is |
|---|---|
| `.env` | The settings (as on Linux) |
| `data\` | The database, uploads, message bases and other board data |
| `logs\` | One log per service, plus `service.log` for the service itself |
| `data\backups\` | The backups Setup takes before each upgrade |
| `python\` | The Python Setup downloaded. Don't change it |
| `node\`, `dosbox-x\`, `sexyz\`, `clamav\` | Node.js, DOSBox-X, SEXYZ and ClamAV, if Setup downloaded them |

Setup locks `.env`, `data\` and `logs\` so only administrators and the
service can read them; the sysop who installed is allowed to read the
service status the Control Center needs.

**Unattended install:** `ANetBBS-vX.Y.Z-win64-setup.exe /VERYSILENT
/ANSWERS=C:\path\answers.json`, where the JSON file holds any of
`bbs_name`, `bbs_description`, `domain`, `sysop_name`, `sysop_user`,
`sysop_password`, `telnet_port`, `ssh_port`, `web_port`, `programs`
(for example `["web","terminal","binkp"]`), `msp` (`true` turns on MSP
and SYSTAT) and `reach` (`lan` or `internet`). Delete the file afterwards: it holds the password. Without
`/ANSWERS` and a password, the first start creates the sysop account
`admin` with a random password in `data\admin_password.txt`, as on
Linux.

**Upgrading:** run the newer setup over the old one. It keeps `.env`,
the database and all board data, skips the questions and restarts the
service. Or use **Check for updates** in the Control Center (see
below). Setup downloads only what changed: it keeps the installed
Python when it is already the version the new release uses and its
libraries meet `requirements.txt` (as `update.sh`'s `pip install -r`
does on Linux), and keeps Node.js, DOSBox-X, SEXYZ and ClamAV when they
are already the pinned downloads; an installed one shows ticked and
greyed out, because Setup keeps it up to date by itself. When a new
Python is needed, Setup builds it beside the old one while the BBS
stays on the air. The BBS is stopped only to swap folders and copy the
program files (usually under a minute); Setup starts it again before
it resets the folder permissions, the sysop command launchers and the
firewall rules. Before replacing anything, Setup backs up `.env` and the
database to `data\backups\anetbbs-backup-<date and time>`, as
`update.sh` does on Linux, and keeps the three newest. If the backup
fails, Setup stops and leaves the BBS as it was.

**Restoring a backup:** web admin → **Backups** lists them, with
buttons to restore `.env` or the database. A database restore stops
every service for the swap and starts them again (callers on the BBS
are dropped); the database it replaced is kept beside it as
`anetbbs.db.pre-restore-<time>`.

### The service

The BBS runs as the Windows service **ANetBBS**, under its own built-in account `NT SERVICE\ANetBBS`
rather than as SYSTEM. Inside it, a supervisor runs each part of the
BBS as its own process and restarts it if it crashes, like the Linux
build's systemd units:

| Service | Linux unit | Default |
|---|---|---|
| Web server and admin | `anetbbs-web` | always on |
| Telnet / SSH terminal server | `anetbbs` | on |
| MRC bridge | `anetbbs-mrc-bridge` | off |
| Finger | `anetbbs-finger` | off |
| BinkP mailer | `anetbbs-binkp` | off |
| Internet mail (SMTP) | `anetbbs-mail` | off |

A service that keeps crashing on start is given up on after 10 tries
and shown as failed in the Control Center, with its log. The web
admin's **Service Control** page works on Windows too and starts,
stops and restarts these the same way.

From an administrator command prompt in `C:\ANetBBS`:

```
python\python.exe -m anetbbs.winsvc status
python\python.exe -m anetbbs.winsvc restart terminal
python\python.exe -m anetbbs.winsvc enable binkp
python\python.exe -m anetbbs.winsvc logs terminal
python\python.exe -m anetbbs.winsvc firewall internet
```

The Windows **Services** tool works too: `sc stop ANetBBS`,
`sc start ANetBBS`.

### The Control Center

The ANetBBS icon in the notification area (beside the clock) shows
whether the BBS is on the air: colored while it runs, grey when it is
stopped. Right-click it for **Start BBS**, **Restart BBS**,
**Restart services**, **Shut Down BBS** and **Open web admin**;
double-click it to open the Control Center window. It warns you if the
BBS stops or a service keeps failing.

The Control Center window has:

- **Live**: whether the BBS is on the air, the four Start / Restart /
  Restart Services / Shut Down buttons, today's calls by hour, every
  caller on a node with a live view of their screen and their time
  left, which listeners are up, and the recent callers.
- **Services**: each service's state, start / stop / restart, whether
  it starts with the BBS, its log, the firewall reach setting, and
  updates.
- **Users, Doors, Messages, Files, Networks, Backups, Settings**: these
  open the matching page of the web admin in your browser, signed in
  as a sysop account.

It has light and dark modes and four color themes. Setup can start the
tray icon when you sign in to Windows; the shortcut is in the Start
menu as **ANetBBS Control Center**.

The window is served only to this PC (127.0.0.1) by the tray app
itself, which is why it still opens and can start the BBS while the
BBS is stopped. It needs no web login: it uses the service's own
control key, which only administrators, the service and the installing
sysop can read.

### Updates

**Services → Check for updates** looks for a newer stable release on
the project's GitHub Releases page first, then on the public hub
(`https://bbs.a-net.fyi`) if GitHub can't be reached. It says which one
answered. `UPDATE_GITHUB_REPO` in `.env` names the GitHub repository
(blank: never ask GitHub). If `REGISTRY_URL` in `.env` names your own
server, only that server is asked. Before anything runs, the installer
must:

- match the SHA-256 checksum published with it;
- carry a valid release signature from a key listed in
  `deploy\release-signers`, and not one in
  `deploy\release-revoked-keys` (checked with Windows' own OpenSSH
  `ssh-keygen`; see "OpenSSH Client" under Requirements).

Only then does it start the installer. Windows shows its yellow
administrator prompt (*Publisher: Unknown*, as above); click **Yes**.
The blue SmartScreen box doesn't appear for updates, because they are
downloaded by the Control Center and not by a web browser.
The Control Center window says the update is running; the BBS
restarts by itself, and when the update is done the tray icon and a new
Control Center window come back, and the old window closes.
Pre-releases and older versions are never offered.

### Firewall

Setup adds an inbound Windows Firewall rule, named **ANetBBS ...**, for
every port the services you run listen on, using the ports in `.env`:

| Rule | Port (default) | Opened when |
|---|---|---|
| Web | TCP 5000 (`WEB_PORT`) | always |
| MSP | TCP 18 (`MSP_PORT`) | `MSP_ENABLED=true` |
| SYSTAT | UDP 11 (`SYSTAT_PORT`) | `SYSTAT_ENABLED=true` |
| Telnet, SSH | TCP 2233, 2234 | the terminal server runs and that protocol is on |
| Rlogin, PETSCII 40/80, Enhanced | TCP 513, 6400, 6401, 6402 | the terminal server runs and that protocol is on (the Enhanced Client also when switched on in Admin → Add-ons) |
| FTP, FTP passive | TCP 21, 40000-40050 (`FTP_PASV_PORTS`) | `FTP_ENABLED=true` |
| MRC web chat | TCP 8080 (`MRC_BRIDGE_PORT`) | the MRC bridge runs (the web MRC page connects to it directly; it accepts only signed-in users) |
| BinkP | TCP 24554 (`BINKP_LISTEN_PORT`) | the BinkP service runs |
| Finger | TCP 79 (`FINGER_LISTEN_PORT`) | the finger service runs |
| Mail | TCP 25 (`SMTP_LISTEN_PORT`) | the mail service runs |

The rules only let in connections to ANetBBS's own Python, and only from
your local subnet unless you chose the whole internet. Upgrades keep
that choice.

The BBS runs without administrator rights, so it can't change the
firewall itself. When you turn a service or protocol on, or change a
port, the Control Center notices that the rules no longer match and
offers **Update firewall** (Windows asks you to confirm), and the tray
icon tells you too. Change who may connect with **Services → Who can
reach the BBS**, or from an administrator prompt:
`python\python.exe -m anetbbs.winsvc firewall` (bring the rules up to
date), `firewall lan` or `firewall internet`. For callers from the
internet you still need to forward the ports on your router.

### Door games on Windows

| Door type | On Windows |
|---|---|
| Native Win32/Win64 DOOR32 doors (`door_native`) | Yes: the door gets the caller's connection as a real Windows socket handle in `DOOR32.SYS`, like Synchronet and Mystic on Windows. Works for telnet, SSH and rlogin callers. |
| DOS doors (`door_dos`) | Yes, through [DOSBox-X](https://dosbox-x.com/) with the usual FOSSIL / nullmodem bridge. Setup downloads DOSBox-X if you tick it; it runs hidden, with no window on the desktop. Inside DOSBox the game folder is `C:`, the FOSSIL driver `D:` and the node's own folder, where the drop file goes, `E:` (so `%f` becomes `E:\DOOR.SYS`); see [14 — Door games](14-door-games.md). |
| Synchronet JavaScript doors (LORD, TW2, BotWars and others) | Yes, with the Node.js Setup downloads |
| ANetDRAW (bundled) | Yes |
| ANetSIMS | Linux only |
| dosemu2 doors (`door_dosemu`) | Linux only |
| Mystic MPL doors | Not on Windows yet |
| Built-in games, web doors | Yes |

The game form in the web admin shows the Windows help for each type
and marks the Linux-only ones.

### Differences from Linux

Almost everything works the same; these parts work differently:

- **Terminal file transfers** (ZMODEM, YMODEM, XMODEM) use
  Synchronet's SEXYZ instead of lrzsz, which has no Windows build.
  Callers see the same menus. Without SEXYZ (the Setup box unticked,
  or its download failed) callers are offered the web download link;
  run Setup again to add it. `SEXYZ_PATH` in `.env` points at another
  copy of `sexyz.exe`.
- **The configuration tool** (`anetbbs-cfg`) runs on the server
  itself: open a command prompt there and run it, or use the web
  admin. It isn't offered from the BBS's sysop menu over SSH.
  `anetbbs-admin` (one command per job, for scripts and Task
  Scheduler: backups, accounts, broadcasts, preflight and more) runs
  there too. Every admin task and its command-line way is listed in
  [INSTALL-FREEBSD.md](INSTALL-FREEBSD.md#do-it-from-the-command-line);
  on Windows, restart from the Control Center instead of `service`.
- **Virus scanning of uploads** uses ClamAV if you ticked it in
  Setup, otherwise Microsoft Defender, which is part of Windows.
  With ClamAV, the service's **clamav** program downloads its virus
  signatures into `data\clamav\db` when it starts and checks for new
  ones every two hours (the job `clamav-freshclam` does on Linux);
  until the first download finishes, Defender scans uploads. Defender
  blocks every program from opening a file it holds infected, so for
  such a file ANetBBS takes Defender's verdict instead. Infected
  uploads are refused, and web admin → **Bulk Virus Scan** works as on
  Linux. If another antivirus product has replaced Defender and you
  didn't tick ClamAV, uploads are not scanned: run Setup again and
  tick it. `CLAMSCAN_PATH` in `.env` overrides both with another
  `clamscan.exe`.
- **Web admin → Console:** `uptime` shows the time since Windows
  started, and `tail <service>` shows a service's log (for example
  `tail binkp`).
- **MRC chat:** turning the MRC bridge on in the Control Center (or
  `python\python.exe -m anetbbs.winsvc enable mrc-bridge`) also sets
  `MRC_BRIDGE_ENABLED=true` in `.env` and restarts the terminal and
  web services so callers see it. Configure the bridge in
  `mrc\bridge\config.json` as on Linux.
- **The ANetBBS Console add-on** runs in a command prompt on the
  server (`anetbbs-console`); its Services tab shows the ANetBBS
  service's parts and their logs.

### Uninstalling

**Settings → Apps → ANetBBS → Uninstall** stops and removes the service
and its firewall rules and deletes the program files, Python, Node.js,
DOSBox-X, SEXYZ and ClamAV. It **keeps** `.env`, `data\`, `logs\` and any other
settings or game data the BBS wrote in `C:\ANetBBS` (such as
`mrc\bridge\config.json` and door games' saved players), so
reinstalling picks up where you left off; delete the folder yourself
to remove the board for good.

### Building the installer yourself

On a 64-bit Windows machine with [Inno Setup 6](https://jrsoftware.org/isinfo.php):

```
powershell -ExecutionPolicy Bypass -File tools\windows\build-windows.ps1 -Tarball ANetBBS-vX.Y.Z.tar.gz
```

This writes `build\windows\ANetBBS-vX.Y.Z-win64-setup.exe` and its
`.sha256`. The installer holds only the release's own files. The build
picks the newest Python 3.14, Node.js LTS, DOSBox-X and ClamAV (plus
SEXYZ 3.5 and Microsoft's Visual C++ runtime), checks each against its
publisher's hash or signature (`tools\windows\runtime-pins.ps1`), and
builds their URLs and SHA-256 into the installer, which downloads
exactly those files when it runs; the downloads are kept in
`build\windows\downloads`. `-CheckRuntime` also installs them into a
scratch folder and checks that ANetBBS imports, as the Windows CI
does. Build releases
from the release tarball: `-SourceDir` copies whatever else is in the
folder. Two kinds of
signing are separate and both optional:

- **Release signature** (what the updater checks): on the machine with
  the release key, `bash tools/windows/sign-installer.sh
  ANetBBS-vX.Y.Z-win64-setup.exe` writes the `.sig`. Attach the
  `.exe`, `.exe.sha256` and `.exe.sig` to the GitHub release, and put
  them beside the release tarball on the update server too (the
  fallback). The server's `DOWNLOADS_EXTENSIONS` must include
  `exe`, as the default now does.
- **Authenticode** (what SmartScreen checks): set `ANETBBS_SIGN_PFX`
  and `ANETBBS_SIGN_PASSWORD`, or `ANETBBS_SIGN_THUMBPRINT`, before
  building; needs a code-signing certificate.

## Option 1 — WSL2 + Ubuntu

### Install WSL2

From an elevated (Administrator) PowerShell:

```powershell
wsl --install -d Ubuntu-24.04
```

This enables the WSL2 feature, downloads Ubuntu, and asks you to set a
Unix username/password on first launch. Requires Windows 10 version
2004+ or Windows 11 — recent installs already meet this.

### Run the normal Linux install inside it

Open the "Ubuntu" app from the Start menu — you're now at a real Bash
prompt in a real (if virtualized) Linux kernel. From here, everything
in [`docs/INSTALL.md`](INSTALL.md) applies exactly as written: same
`apt install` prerequisites, same `install.sh`, same systemd units
(WSL2 supports systemd as of Windows 11 22H2 / recent Windows 10
updates — Ubuntu 24.04's default WSL image has it enabled already; if
`systemctl` doesn't work, add `systemd=true` under `[boot]` in
`/etc/wsl.conf` and run `wsl --shutdown` from PowerShell, then reopen
Ubuntu).

```bash
tar xzf ANetBBS-vX.Y.Z.tar.gz
cd ANetBBS-vX.Y.Z
sudo bash install.sh
```

Pick **test** mode when the wizard asks for install mode unless you've
actually got a domain pointed at this machine — WSL2's networking sits
behind Windows' own NAT, so treat it the same as any other NAT/behind-
a-router install (`docs/01-installing.md`'s **test**/**behind** mode
guidance applies).

### Reaching it from Windows and the rest of your network

WSL2 gets its own internal IP, separate from Windows' — `localhost`
from a Windows browser or terminal client generally reaches WSL2's
services automatically on recent WSL2 builds (`localhost` forwarding),
so `telnet localhost 2233` / `http://localhost:8080` from Windows
itself should just work. Reaching it from a **different** machine on
your LAN (or the internet) needs a port-forward from Windows to the
WSL2 VM's IP, since WSL2's networking is NAT'd behind Windows the same
way a VM's would be:

```powershell
# Find WSL2's current internal IP (changes on reboot unless pinned)
wsl hostname -I

# Forward each port you want reachable from outside Windows
netsh interface portproxy add v4tov4 listenport=2233 listenaddress=0.0.0.0 connectport=2233 connectaddress=<wsl-ip>
netsh interface portproxy add v4tov4 listenport=8080 listenaddress=0.0.0.0 connectport=8080 connectaddress=<wsl-ip>
```

Repeat per port (telnet 2233, SSH 2234, web 5000/8080, etc. — see
[`docs/PORTS.md`](PORTS.md) for the full list), and open the matching
Windows Firewall rule. This mirrors exactly what a router's port-
forward table does for a normal home-network install — WSL2 is just
one more layer of NAT to punch through.

### Filesystem performance note

Keep the ANetBBS install directory (and `data/`) inside WSL2's own
filesystem (`~/anetbbs` or similar, under `/home/<user>/`), not on a
Windows drive mounted at `/mnt/c/...`. SQLite's frequent small writes
are notably slower across the WSL2↔Windows filesystem boundary — same
underlying reason the Pi install guide recommends an SSD over a slow
SD card for `data/` (see
[`docs/INSTALL-PI.md`](INSTALL-PI.md#why-ssd-matters)).

## Option 2 — Docker Desktop

Follow [`docs/22-containers.md`](22-containers.md) — the build steps,
`docker run`/`docker compose` commands, and troubleshooting are
identical. Three things differ specifically under Docker Desktop on
Windows:

- **Enable the WSL2 backend.** Docker Desktop → Settings → General →
  "Use the WSL 2 based engine" — this is the default on current
  Docker Desktop versions, but worth confirming; the older Hyper-V
  backend has real networking/volume-mount quirks that WSL2 mode
  avoids.
- **Bind-mount paths use Windows drive syntax** if you're running
  `docker`/`docker compose` from PowerShell rather than from inside a
  WSL2 shell — e.g. `-v C:\Users\you\anetbbs-data:/app/data` instead
  of a Linux-style path. Simplest fix: run the `docker compose`
  commands from inside your WSL2 Ubuntu shell instead (Docker Desktop
  integrates with WSL2 distros automatically, sharing the same Docker
  engine) — then every path in `docs/22-containers.md` works exactly
  as written, no translation needed.
- **Privileged low ports (18, 11, 79)** for MSP/SYSTAT/Finger need the
  same `docker-compose.yml` capability grants `docs/22-containers.md`
  already documents — nothing Windows-specific there, just easy to
  miss if you're skimming.

## Which option to pick

The Windows installer for most boards: it's native, needs no Linux
knowledge and is managed from the Control Center. WSL2 if you want
the full Linux sysop experience (systemd units, `anetbbs-cfg`/
`anetbbs-monitor` on the console, `ufw`, the `install.sh` wizard), or
need dosemu2 doors. Docker Desktop if you already run containers. All
three run the same ANetBBS code.
