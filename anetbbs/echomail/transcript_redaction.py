"""Mask BinkP authentication data in poll transcripts stored before it was
masked at the source.

New transcripts never record it: the BinkP client and listener replace the
whole M_PWD argument (a plain password or a CRAM-MD5 response) with
[REDACTED], and a CRAM-MD5 challenge token in an M_NUL OPT line with
CRAM-MD5-[REDACTED]. Rows written by older versions still hold them in
echomail_poll_logs.transcript; this applies the same masking to those rows
once, at startup. Only those two kinds of line change; everything else in a
transcript is kept as it was.
"""

import re

# "<ts> >> CMD PWD: secret" / "<ts> << CMD PWD: secret"
_PWD_LINE = re.compile(r'(?m)^([^\n]*?(?:>>|<<) CMD PWD): [^\n]*$')
# "<ts> >> CMD NUL: OPT NR CRAM-MD5-0123abcd ..." (either direction)
_NUL_LINE = re.compile(r'(?m)^[^\n]*?(?:>>|<<) CMD NUL: [^\n]*$')
_CRAM_TOKEN = re.compile(r'(?i)(?<!\S)CRAM-MD5-(?!\[REDACTED\](?!\S))\S+')

_BATCH = 200


def redact_transcript(text):
    """Return text with stored authentication data masked (idempotent)."""
    if not text:
        return text
    text = _PWD_LINE.sub(r'\1: [REDACTED]', text)
    return _NUL_LINE.sub(
        lambda m: _CRAM_TOKEN.sub('CRAM-MD5-[REDACTED]', m.group(0)), text)


def redact_stored_poll_transcripts():
    """Mask authentication data in stored poll transcripts.

    Returns the number of rows changed. Cheap once done: rows already
    masked are skipped by the query itself.
    """
    from ..models import db, EchomailPollLog
    col = EchomailPollLog.transcript
    candidates = (
        (col.like('%CMD PWD: %') & ~col.like('%CMD PWD: [REDACTED]%'))
        | (col.ilike('%CRAM-MD5-%') & ~col.ilike('%CRAM-MD5-[REDACTED]%'))
    )
    ids = [row_id for (row_id,) in
           db.session.query(EchomailPollLog.id).filter(candidates).all()]
    changed = 0
    for start in range(0, len(ids), _BATCH):
        chunk = ids[start:start + _BATCH]
        for log in EchomailPollLog.query.filter(EchomailPollLog.id.in_(chunk)):
            masked = redact_transcript(log.transcript)
            if masked != log.transcript:
                log.transcript = masked
                changed += 1
        db.session.commit()
    return changed
