# Graceful HTTP and SMTP shutdown (opt-in)

Set `ANETBBS_GRACEFUL_SHUTDOWN=1` for `deploy/serve.py` and/or
`python -m anetbbs.mail.smtp_server`. The default behavior is unchanged.
Send SIGTERM or SIGINT to each process you intend to stop.

The Eventlet web entry point rejects new WSGI requests with 503 and
`Retry-After: 60`. Requests admitted before the signal may finish, including
streaming responses and response close callbacks. The process exits only
after those response lifetimes have ended.

The SMTP listener closes. Idle sessions receive 421; a transaction whose
MAIL FROM was already accepted may finish RCPT/DATA and its final reply.
No subsequent transaction is accepted. Existing protocol, quota, connection,
and session limits still apply. Native lookup and persistence workers are
waited for even if their awaiting session times out or is cancelled.

This is a request/transaction barrier, not a certificate that the entire BBS
is quiescent. It does not drain detached background jobs, scheduled events,
other protocol servers, or Socket.IO application jobs. Long-lived WSGI
connections, including WebSocket upgrades, can delay web exit indefinitely.
Other WSGI hosts are outside this entry point's signal handling.

There is no forced drain timeout. A supervisor's SIGKILL or expired stop
grace period can still interrupt work; allow enough time for existing
request and SMTP limits. This feature does not change deployment scripts,
reverse proxy behavior, or stop settings.
