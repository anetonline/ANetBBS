# ANetBBS v1.1.98 — File uploads stay off after a simultaneous restart

- Fixed: when the services restarted together after updating from an
  older version, one of them finished the file queue upgrade and the
  web service, whose own attempt ran at the same moment, left file
  uploads disabled until it was restarted again. A service that finds
  the upgrade already finished by another one now carries on normally,
  and a service that did switch uploads off notices on the next request
  once the upgrade is complete.

