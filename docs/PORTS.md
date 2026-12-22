# Ports used by ANetBBS

| Port  | Proto | Default | Service        | Purpose / required for                           | Config var          |
| ----- | ----- | ------- | -------------- | ------------------------------------------------ | ------------------- |
| 5000  | TCP   | yes     | Web (Flask)    | Browser interface — every web feature            | `WEB_PORT`          |
| 2233  | TCP   | yes     | Telnet         | Classic terminal login                           | `TELNET_PORT`       |
| 2234  | TCP   | yes     | SSH            | SSH terminal login                               | `SSH_PORT`          |
| 513   | TCP   | off     | rlogin         | Legacy rlogin (disable unless you need it)       | `RLOGIN_PORT`       |
| 21    | TCP   | off     | FTP            | FTP file-area access (anon + authenticated)      | `FTP_PORT`          |
| 40000-40050 | TCP | off  | FTP (passive)  | Data channels for the FTP control session above  | `FTP_PASV_PORTS`    |
| 24554 | TCP   | yes     | BinkP          | FidoNet echomail/netmail mailer — listener bind port. Per-network AKA/hub settings (outbound) are separate, configured in the DB. | `BINKP_LISTEN_PORT` |
| 18    | TCP   | yes     | MSP            | Inter-BBS Instant Message inbound (RFC 1312)     | `MSP_PORT`          |
| 11    | UDP   | yes     | SYSTAT         | "Who's online" lookup from peer BBSes (Finger-style) | `SYSTAT_PORT`   |
| 79    | TCP   | yes     | Finger         | RFC 1288 Finger — per-user info queries          | `FINGER_LISTEN_PORT`|
| 5001* | TCP   | yes     | MRC web bridge | Standalone service in `mrc/bridge/`              | `MRC_BRIDGE_PORT`   |
| 5010† | TCP   | off     | MRC bridge (native `umrc-client`) | Raw-TCP listener so `umrc-client` can connect directly to the same bridge, no separate `umrc-bridge` process — see `docs/27-mrc-chat.md` | `mrc_tcp_listen_port` (`mrc_tcp_enabled`) in `mrc/bridge/config.json` |
| 6400  | TCP   | off     | PETSCII (40-col) | Commodore 64/128 terminal support, fixed 40-column | `PETSCII40_PORT` (`PETSCII40_ENABLED`) |
| 6401  | TCP   | off     | PETSCII (80-col) | Commodore 64/128 terminal support, fixed 80-column | `PETSCII80_PORT` (`PETSCII80_ENABLED`) |
| 6402  | TCP   | off     | Enhanced Client | Optional Enhanced Client add-on listener (see `docs/37-enhanced-client.md`) | `ENHANCED_PORT` (`ENHANCED_ENABLED`) |
| 25    | TCP   | off     | Internet Mail (SMTP) | Inbound mail for `username@yourdomain` (`anetbbs-mail` unit; see `docs/19-email.md`) | `SMTP_LISTEN_PORT` (`MAIL_ENABLED`) |

\* `install.sh` always derives `MRC_BRIDGE_PORT` as `WEB_PORT + 1` (5001
on the standard `WEB_PORT=5000`) and writes it to both `.env` and
`mrc/bridge/config.json`'s `web_listen_port` — the `8080` seen as a
fallback constant in the code and in `mrc/bridge/config.example.json`
never applies on a real install and should not be treated as the
actual default. `mrc/bridge/main.py` reads its port from
`config.json`, not directly from the `.env` var, so if you ever hand-
edit one, update the other to match.

† `mrc_tcp_listen_host` defaults to `127.0.0.1` specifically
(loopback-only), unlike every other port on this page — see
"Listening interface" below for why that one's different from the
rest.

## Listening interface

All defaults bind `0.0.0.0`, **except** `mrc_tcp_listen_host` (the
native `umrc-client` listener above), which defaults to `127.0.0.1`
on purpose — it's brand new, unauthenticated-until-IDENTIFY surface,
so it stays loopback-only unless a sysop deliberately opts into
`0.0.0.0` for LAN/internet-reachable `umrc-client` connections.
Override the rest with `WEB_HOST`, `MSP_BIND_HOST`,
`SYSTAT_BIND_HOST`, `TELNET_HOST`, `SSH_HOST`, `RLOGIN_HOST`,
`FTP_HOST`, `FINGER_LISTEN_HOST`, and `BINKP_LISTEN_HOST` (the last one
is read directly by `anetbbs/echomail/binkp_server.py` rather than
through the shared `Config` class, but it's just as real and
overridable as the others).

## Privileged ports

Connection limits: rlogin accepts at most 64 connections at once and
8 from one IP address (`RLOGIN_MAX_CONNECTIONS`,
`RLOGIN_MAX_CONNECTIONS_PER_IP`). The browser terminal (`/terminal`)
won't connect out to well-known mail, DNS, file-sharing and database
ports; `WEB_TERMINAL_BLOCKED_PORTS` (a comma-separated list) replaces
that default list.

Ports < 1024 (Finger/79, MSP/18, SYSTAT/11, FTP/21, rlogin/513) require
root or the `CAP_NET_BIND_SERVICE` capability. See `docs/INSTALL.md` §6
for the three fix options. The MSP/SYSTAT/Finger services log a clear
`Permission denied` error and exit cleanly if the bind fails — the rest
of the BBS keeps running.

For the FTP server specifically, the cleanest fix is a systemd drop-in
— note this is `anetbbs.service`, not `anetbbs-web.service`: FTP runs
as a background thread inside the unified telnet/SSH/rlogin process
(`anetbbs/main.py`), not inside the Flask web process:
```bash
sudo systemctl edit anetbbs.service
# Add:
# [Service]
# AmbientCapabilities=CAP_NET_BIND_SERVICE
# CapabilityBoundingSet=CAP_NET_BIND_SERVICE
sudo systemctl daemon-reload && sudo systemctl restart anetbbs.service
```

Or run FTP on `FTP_PORT=2121` and put an iptables redirect / nginx-stream
proxy in front.

Running under Docker? See `docs/22-containers.md` for the container-
specific version of this (Finger uses a free port-remap trick already;
MSP/SYSTAT use `cap_add: [NET_BIND_SERVICE]` by default, with the same
port-remap escape hatch available if your platform doesn't allow that).

## Outbound ports the BBS uses

| Port  | Proto | When                                              |
| ----- | ----- | ------------------------------------------------- |
| 18    | TCP   | Sending an MSP message to another BBS             |
| 11    | UDP   | Querying SYSTAT on another BBS                    |
| 24554 | TCP   | BinkP poll to a FidoNet hub                       |
| 21    | TCP   | FTP fetch of `sbbsimsg.lst` from `vert.synchro.net` (daily) |
| 80/443| TCP   | QWK download from a hub that uses HTTP            |
| 587/465/25 | TCP | Outbound email (verification, password resets, Internet Mail) through the SMTP relay set in Admin |
| 53    | UDP   | DNS lookups for any hostname-based config         |

## Firewall rules (iptables)

Open the inbound services your BBS publishes. Example:

```bash
sudo iptables -A INPUT -p tcp --dport 5000  -j ACCEPT   # web, only without nginx (with it, open 80 and 443 instead)
sudo iptables -A INPUT -p tcp --dport 2233  -j ACCEPT   # telnet
sudo iptables -A INPUT -p tcp --dport 2234  -j ACCEPT   # ssh
sudo iptables -A INPUT -p tcp --dport 21    -j ACCEPT   # ftp control
sudo iptables -A INPUT -p tcp --dport 40000:40050 -j ACCEPT  # ftp passive data
sudo iptables -A INPUT -p tcp --dport 24554 -j ACCEPT   # binkp
sudo iptables -A INPUT -p tcp --dport 18    -j ACCEPT   # msp
sudo iptables -A INPUT -p udp --dport 11    -j ACCEPT   # systat
sudo iptables -A INPUT -p tcp --dport 79    -j ACCEPT   # finger
sudo iptables -A INPUT -p tcp --dport 6400  -j ACCEPT   # petscii 40-col (if enabled)
sudo iptables -A INPUT -p tcp --dport 6401  -j ACCEPT   # petscii 80-col (if enabled)
sudo iptables -A INPUT -p tcp --dport 5010  -j ACCEPT   # umrc-client (only if mrc_tcp_enabled
                                                          # AND mrc_tcp_listen_host is 0.0.0.0 --
                                                          # loopback-only by default, nothing to
                                                          # open here otherwise)
```

To get listed in the official `sbbsimsg.lst` directory on Vertrauen,
ports **18/TCP** and **11/UDP** must be reachable from the internet.
Test with:

```bash
nc -zv your-bbs-host 18           # TCP
echo | nc -uvw 2 your-bbs-host 11 # UDP
```
