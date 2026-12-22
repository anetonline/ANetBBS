# ANetBBS v1.2.7 — BinkP connection-loss notes, steadier tests

- BinkP: when the connection to a hub or node drops before the session
  ends, the poll history now says "Connection lost before end of
  session". Messages the other side acknowledged before the drop stay
  marked as sent, and those it did not acknowledge are sent again on
  the next poll. Before, a poll could look complete when mail waiting
  for this system had not been picked up. (PR #66, contributed by
  komete4)
- Tests: a set of tests that relied on exact timing could fail on a
  busy or briefly paused machine, most often in the Docker build
  check. They now wait for what they are checking, or check the order
  of events, instead of elapsed time. Each one still catches the
  problem it was written for. No BBS behaviour changes.
