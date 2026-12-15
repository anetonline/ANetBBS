# anetbbs/features/wire_encoding.py
"""
Shared helper for encoding a message body/field for the FTN/QWK wire
(BinkP packets, QWK MESSAGES.DAT records) -- the outbound counterpart
of web/render_msg.py's _decode_charset().

Bodies are stored latin-1-wrapped (each byte becomes the matching
codepoint 0-255), EXCEPT for messages composed directly through the
web/terminal UI, which store genuine already-decoded Unicode text
instead (e.g. a user pasting real box-drawing characters). Real bug
found live: every outbound-encoding call site used a blanket
`text.encode('latin-1', errors='replace')`, which silently turns any
such genuine Unicode character (codepoint above 0xFF, which a real
latin-1-wrapped byte could never produce) into a literal '?' -- so a
locally-composed message with pasted CP437 art relayed out to another
BBS over BinkP/QWK arrived there corrupted, even though it displayed
correctly on this install's own web UI.
"""


def is_utf8_chrs(chrs) -> bool:
    """True when a CHRS kludge value declares UTF-8."""
    return (chrs or '').strip().upper().startswith(('UTF-8', 'UTF8'))


def utf8_text(text: str) -> str:
    """Text of a UTF-8-labelled message as real Unicode.

    Inbound UTF-8 is decoded on import and local messages are Unicode,
    but a body can also hold the raw UTF-8 bytes one per character. Those
    decode cleanly as UTF-8; real text such as 'cafe' with an accent does
    not (a lone 0xE9 byte is invalid UTF-8), so it is returned unchanged.
    """
    if not text or any(ord(c) > 0xFF for c in text) or text.isascii():
        return text
    try:
        return text.encode('latin-1').decode('utf-8')
    except UnicodeDecodeError:
        return text


def local_chrs(*parts) -> str:
    """CHRS value for a message written on this BBS (web, terminal editor
    or a local job), whose text is real Unicode.

    Same rule web netmail compose already used, and what Synchronet's
    sbbsecho does (ftn_charset(): UTF-8 for a UTF-8 message, else the
    8-bit default): any non-ASCII character in the body or a header field
    makes it 'UTF-8 4'; plain ASCII stays 'CP437 2'. Before this, local
    echomail was labelled CP437 while its text was Unicode, so an accented
    letter went out as its Latin-1 byte (e -> 0xE9, which is Theta in CP437)
    next to correctly converted box lines, and this BBS's own web page
    showed the same Theta.
    """
    for part in parts:
        if part and any(ord(c) > 0x7F for c in part):
            return 'UTF-8 4'
    return 'CP437 2'


def encode_field(text: str, chrs, max_bytes: int) -> bytes:
    """Encode a packed-message header field (To/From/Subject) of at most
    *max_bytes* bytes. A UTF-8 message writes its header fields as UTF-8
    cut on a character boundary, as sbbsecho's copy_hfield() does
    (utf8_strlcpy); anything else uses encode_body_cp437()."""
    if is_utf8_chrs(chrs):
        raw = utf8_text(text or '').encode('utf-8', errors='replace')
        if len(raw) <= max_bytes:
            return raw
        return raw[:max_bytes].decode('utf-8', errors='ignore').encode('utf-8')
    return encode_body_cp437(text or '', chrs)[:max_bytes]


def encode_body_cp437(text: str, chrs=None) -> bytes:
    """Encode *text* for a CP437 wire (QWK, or a non-UTF-8 FTN message).
    With a UTF-8 *chrs* the text is real Unicode and is converted to
    CP437. Otherwise: byte-representable characters
    (0-0xFF) go out as that exact byte value (the storage convention);
    genuine Unicode characters above 0xFF get CP437-encoded to recover
    the correct single byte for that glyph (e.g. box-drawing), falling
    back to '?' only for characters CP437 genuinely has no slot for
    (e.g. CJK, emoji) -- a real information loss, but the best any
    single-byte target charset can do, and no worse than the previous
    behavior for that case.
    """
    if not text:
        return b''
    if is_utf8_chrs(chrs):
        # A UTF-8-labelled body is stored as real Unicode text (inbound
        # UTF-8 is decoded on import; local messages are Unicode), so
        # every character is a glyph, never a byte to pass through.
        return utf8_text(text).encode('cp437', errors='replace')
    out = bytearray()
    for c in text:
        b = ord(c)
        if b <= 0xFF:
            out.append(b)
            continue
        try:
            out += c.encode('cp437')
        except UnicodeEncodeError:
            out.append(0x3F)  # '?'
    return bytes(out)
