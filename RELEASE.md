# ANetBBS v1.1.99 — Spam protection for the network join form

- Added: spam protection on the public network join form (`/join/`).
  Automated submissions were reaching the hub's review queue despite
  the per-IP rate limit. The form now has a hidden field that people
  never see but form bots fill in, and a signed timestamp that rejects
  submissions sent within a few seconds of the page loading. Bot
  submissions get a normal confirmation page but are not saved, and no
  admin notification is sent. A real applicant who submits very quickly,
  or after leaving the page open for over a day, is asked to submit
  again. No third-party CAPTCHA service or JavaScript is involved.
