# Graceful HTTP and SMTP shutdown (opt-in)

Set `ANETBBS_GRACEFUL_SHUTDOWN=true` before starting `deploy/serve.py` and/or
`python -m anetbbs.mail.smtp_server`. `Config` reads the flag at import/startup;
changing the environment after import does not enable it in an existing
process. The default is `false`; `1`, `true` and `yes` enable it, ignoring case.
Restart the affected services after changing the setting. Send SIGTERM or
SIGINT to each process you intend to stop.

The Eventlet web entry point rejects new ordinary HTTP requests with 503 and
`Retry-After: 60`. Requests admitted before the signal may finish, including
streaming responses and response close callbacks, within a total 15-second web
shutdown budget measured with a monotonic clock from the first shutdown signal.
Transport closure shares this budget; it does not start a second grace period.
Repeated signals do not extend it. On expiry the process exits with status 1
and attempts to log a warning; remaining work can be interrupted. A native
watchdog also covers a blocked Eventlet hub or transport-disconnect callback.
The final 100 ms are reserved for bounded warning emission and actual process
exit. A stuck log handler cannot prevent exit. Normal draining exits after
admitted responses close. This fits both the 20-second user-unit and 45-second
system-unit stop limits; the feature does not change those units. Under
Docker, the compose file gives the web service `stop_grace_period: 20s`
and the single-container supervisor `stopwaitsecs=20`; stop a single
container with `docker stop -t 25` (Docker's default is 10 seconds). See
[22 — Containers](22-containers.md).

Socket.IO transports, including Engine.IO polling and WebSocket connections,
are excluded from the ordinary HTTP request barrier. Engine.IO connections
are closed when draining starts; new transports are refused, including late
handshakes that have not yet reached Engine.IO. Clients with reconnection enabled
can reconnect after the service returns. This does not guarantee delivery of
in-flight Socket.IO messages or wait for Socket.IO application jobs.

The SMTP listener closes. Idle sessions receive 421; a transaction whose
MAIL FROM was already accepted may finish RCPT/DATA and its final reply.
No subsequent transaction is accepted. Existing protocol, quota, connection,
and session limits still apply. Native lookup and persistence workers are
waited for even if their awaiting session times out or is cancelled.

This is a request/transaction barrier, not a certificate that the entire BBS
is quiescent. It does not drain detached background jobs, scheduled events,
other protocol servers, or Socket.IO application jobs. Other WSGI hosts are
outside this entry point's signal handling.

SMTP has no additional forced drain deadline: existing protocol/session limits
still apply, and native workers are retained until their calls actually end.
A supervisor's SIGKILL or expired stop grace period can still interrupt work.
Allow for the web deadline and SMTP limits when choosing stop settings. This
feature does not change deployment scripts, reverse proxy behavior, or stop
settings.
