# ANetBBS v1.2.5 — Windows doors save on hang-up, safer signups and logouts

- Windows: a door game now gets to save when the caller hangs up. Before,
  the door was ended the moment the connection dropped, so progress since
  its last save was lost. The door's connection is now closed first, and
  the door, with anything it started (such as a score upload), has up to
  10 seconds to save and exit before it is ended. The node stays in use
  until the door has exited.
- ANetTerm: logging out of the website, or being kicked by the sysop,
  now closes that browser's terminal connection right away, even when it
  is idle or still connecting. The same account's other browsers stay
  connected.
- New accounts: the website's signup limit of 3 attempts per hour from
  one address now also covers terminal signups, and the two are counted
  together. On the terminal, each corrected entry (a name already taken,
  a password that doesn't match) counts as an attempt. Terminal signups
  now also follow the IP ban and country rules that the website already
  applied.
- Two people signing up at the same moment can no longer claim the same
  name or email address in different letter case.
